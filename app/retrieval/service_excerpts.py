"""Wikipedia acceptance and bounded excerpt enrichment."""

import asyncio
import re
import time
from collections import Counter, deque
from functools import partial
from urllib.parse import urlsplit

from . import content, multihop, routing, wiki
from .excerpts import BranchReserve, Start, cap_service
from .search import is_query_echo_spam, site_query as _site_query
from .search_focus import SearchFocus
from .urls import URLRejected, host_of, normalize
from .service_read import whole_text
from .service_common import (
    DOCUMENT_SHARE, EXCERPT_EARLY_TIMEOUT, EXCERPT_FETCH_TIMEOUT, EXCERPT_MAX_BYTES, EXCERPT_MAX_PAGES,
    EXCERPT_PDF_MAX_PAGES, EXCERPT_QUORUM_OK, QUOTED_PHRASE_RE, _can_excerpt, _is_structured_doc,
    _domain_excluded, _excluded_source, _phrase_hits, _quoted_phrases, ms,
)


FACT_QUESTION = re.compile(r"\s*(?:who|whom|whose|what|which|when|where|how (?!to\b|do\b|can\b|should\b))", re.I)
LOGIN_PATH = re.compile(r"/(?:wp-)?(?:log[-_]?in|sign[-_]?in|sso)(?:[/.]|$)", re.I)
WIDE_PAGES = 9
DOCUMENT_SECONDS = 5.0
MAX_STARTS = 12  # Includes speculative reads, residual API batches, HTML fallbacks and refills.


def _rerank(rows, query):
    phrases = [m.group(1).lower().strip() for m in QUOTED_PHRASE_RE.finditer(query) if m.group(1).strip()]

    def score(row):
        passages = row.get("excerpts") or []
        text = (" ".join(passages) if passages else row.get("snippet") or "").lower()
        hits = sum(phrase in text for phrase in phrases)
        if row.get("excerpt_matched"):
            tier = 0 if hits else 1
        else:
            tier = 2 if passages else 3
        return tier, -hits, -round(float(row.get("_cov") or 0.0), 2)

    rows.sort(key=score)
    # Keep the best answer and the existing match/quote tiers. Within a
    # tier prefer a new clue to another copy of evidence already displayed.
    terms = set(content.tokens(query))

    def evidence(row):
        text = " ".join(row.get("excerpts") or []).lower()
        words = set(content.tokens(text))
        covered = words & terms
        if covered and words.intersection({"never", "not", "without", "neither", "no"}):
            covered.add("<negative>")
        if covered and re.search(r"\b(?:1\d{3}|20\d\d)\b", text):
            covered.add("<dated>")
        return covered

    ranked = [(score(row)[:2], evidence(row), row) for row in rows if row.get("excerpt_matched")]
    seen = set()
    for i in range(len(ranked)):
        # Stable on ties, including when there are no new clues.
        best = 0
        if i:
            best = min(range(len(ranked)), key=lambda j: (ranked[j][0], -len(ranked[j][1] - seen)))
        _, clues, rows[i] = ranked.pop(best)
        seen.update(clues)


def _excerpt_counts(rows):
    available = [r for r in rows if r.get("excerpts")]
    return len(available), sum(bool(r.get("excerpt_matched")) for r in available)


def _attach_wiki(row, title, articles, excluded) -> bool | None:
    """Return None for a miss, False for an available but unmatched passage."""
    project = wiki.wiki_project(row["url"])
    key = wiki.article_key(project, title)
    hit = articles.get(key) or articles.get(row.get("canonical_url") or row["url"])
    if not hit and project == "en":
        # Older title maps use folded keys. Do not conflate US and Us.
        hit = articles.get(title.lower().replace(" ", "_"))
        if hit and hit.get("wiki_title") and key not in {
            wiki.article_key(project, name) for name in wiki._wiki_names(hit)
        }:
            return None
    if not hit or not hit.get("excerpts") or _excluded_source(hit, excluded):
        return None
    row["excerpts"] = list(hit["excerpts"])
    row["excerpt_matched"] = bool(hit.get("excerpt_matched"))
    return row["excerpt_matched"]


def _wiki_batch(query, rows, cached_indices, neural, ready, excluded):
    # Pre-attached passages shorten the budget but never count toward the live fetch quorum.
    available, matched = _excerpt_counts(rows)
    scan = len(rows)
    if neural and available >= 3:
        missing = sum(
            1 for r in rows[:8]
            if not r.get("excerpts") and wiki.wikipedia_title_from_url(r.get("url") or "")
        )
        if missing >= 2 or multihop.is_multihop_query(query):
            scan = 8
        else:
            scan = 1 if available >= 5 else 3
    pending = {}
    keys = set()
    for i, row in enumerate(rows[:scan]):
        if i in cached_indices or row.get("excerpts"):
            continue
        if title := wiki.wikipedia_title_from_url(row.get("url") or ""):
            project = wiki.wiki_project(row["url"])
            if _domain_excluded(wiki.WIKI_APIS[project], excluded):
                continue
            hit = _attach_wiki(row, title, ready, excluded)
            if hit is None:
                key = wiki.article_key(project, title)
                if key in keys or len(keys) < wiki.VISIBLE_TITLES:
                    keys.add(key)
                    pending.setdefault(project, []).append((i, title))
            else:
                available += 1
                matched += hit
    return available, matched, pending


def _ordered_starts(service, candidates, started, *, keep_order=False):
    """Reuse running work first. Prefer an unpaced origin before a second read."""
    now = time.monotonic()
    host_next = getattr(getattr(service, "fetcher", None), "host_next", {})
    counts = Counter(host_of(url).removeprefix("www.") for url in started)
    seen = set()
    ranked = []
    for index, item in enumerate(candidates):
        if item.canonical in seen:
            continue
        seen.add(item.canonical)
        host = item.host
        running = item.canonical in started
        if not running and counts[host] >= 2:
            continue
        delayed = counts[host] > 0 or host_next.get(host_of(item.url), 0) > now
        priority = (index,) if keep_order else (not running, delayed, index)
        ranked.append((priority, item))
        if not running:
            counts[host] += 1
    return [item for _, item in sorted(ranked)]


class Speculation:
    """One bounded read pool per search, with optional quotas for fused branches."""

    def __init__(self, service, query, focus, chars, fresh, excluded, limit, branches=None):
        self.service, self.query, self.excluded = service, query, excluded
        self.focus, self.chars, self.fresh = focus, chars, fresh
        # Fused branches already have their own quotas. For a single broad
        # search leave roughly half the pool for the next independent engine.
        self.wide = branches is None
        self.engines = set()
        self.reserve = BranchReserve(branches or 1, min(limit, WIDE_PAGES if self.wide else EXCERPT_MAX_PAGES))
        self.tasks = {}
        self.first_batch_at = None

    def _start(self, items):
        for item in items:
            self.tasks[item.canonical] = asyncio.create_task(
                self.service._read_excerpt(item.url, self.focus, self.chars, self.fresh, EXCERPT_FETCH_TIMEOUT)
            )

    def offer(self, rows, index=0):
        if self.first_batch_at is None:
            self.first_batch_at = time.monotonic()
        if len(self.tasks) >= self.reserve.limit:
            return
        capacity = self.reserve.limit
        if self.wide:
            engines = {e for row in rows for e in row.get("engines") or ()}
            self.engines.update(engines or {len(self.engines)})
            if len(self.engines) == 1:
                capacity = (capacity + 1) // 2
            if len(self.tasks) >= capacity:
                return
        candidates = []
        for row in rows:
            url = row.get("url") or ""
            if not url or not _can_excerpt(url, self.query) or wiki.wikipedia_title_from_url(url):
                continue
            if _excluded_source(row, self.excluded) or is_query_echo_spam(url, row.get("title") or "", self.query):
                continue
            candidates.append(Start(url, row.get("canonical_url") or url, host_of(url).removeprefix("www.")))
        ordered = _ordered_starts(self.service, candidates, self.tasks)
        if self.wide:
            # Save repeated hosts for live selection after final ranking.
            seen = set(self.reserve.hosts)
            diverse = []
            for item in ordered:
                if item.host not in seen and item.canonical not in self.tasks:
                    diverse.append(item)
                    seen.add(item.host)
            ordered = diverse[:capacity - len(self.tasks)]
        self._start(self.reserve.offer(index, ordered))

    def finish(self, index):
        if not asyncio.current_task().cancelling():
            self._start(self.reserve.finish(index))


def _sent_elsewhere(asked: str, final: str | None) -> bool:
    """True when a page's address led to the site's front page or a login form instead."""
    old, new = urlsplit(asked), urlsplit(final or asked)
    if new.path.rstrip("/") == old.path.rstrip("/"):
        return False
    same_site = (new.hostname or "").removeprefix("www.") == (old.hostname or "").removeprefix("www.")  # example.com/docs may move to docs.example.com
    front = same_site and new.path in ("", "/") and not re.fullmatch(r"/(?:index|default)\.\w+", old.path)
    return front or bool(LOGIN_PATH.search(new.path)) and not LOGIN_PATH.search(old.path)


class ExcerptMixin:
    async def _read_excerpt(self, url, focus, chars, fresh, timeout):
        view = {"objective": focus, "max_chars": chars, "offset": 0, "section": None, "format": "auto", "_track_cov": True}
        if isinstance(focus, SearchFocus):
            # Use the bounded document without altering /read views or the shared focus LRU.
            view.update(objective=None, max_chars=EXCERPT_MAX_BYTES, _whole=True)
        doc = await self._read_one(url, view, "never", fresh, http_timeout=timeout, http_retries=0,
                                   http_max_bytes=EXCERPT_MAX_BYTES, pdf_max_pages=EXCERPT_PDF_MAX_PAGES)
        if isinstance(focus, SearchFocus) and doc.get("outcome") == "ok" and doc.get("content"):
            text, matched, cov = await asyncio.to_thread(focus.page, doc["content"], chars)
            return {**doc, "content": text, "focused": matched, "_focus_cov": cov}
        return doc

    async def _read_named(self, url, focus, chars, fresh, excluded=()) -> dict | None:
        """The one document a site: search names: whole if it fits, else a long passage. None if it doesn't match."""
        view = {"objective": focus, "max_chars": min(12_000, chars * DOCUMENT_SHARE), "offset": 0, "section": None, "format": "auto"}
        # Not the shared read: that one outlives its caller, and would hold the host's slot after we give up.
        read = partial(self._read_one, url, render="never", http_timeout=DOCUMENT_SECONDS, http_retries=1)
        try:
            async with asyncio.timeout(DOCUMENT_SECONDS):
                doc = await read(view=view, fresh=fresh)
        except TimeoutError:
            return None
        text = doc.get("content")
        if doc.get("outcome") != "ok" or not text or _excluded_source(doc, excluded) or _sent_elsewhere(url, doc.get("final_url")):
            return None
        # A page that fits comes back whole, without a word on whether it matches.
        if not (doc["focused"] if "focused" in doc else content.focus(text, focus, view["max_chars"])[1]):
            return None
        out = {"excerpts": [doc["content"]], "excerpt_matched": True, "excerpt_source": "live", "document": True}
        return {**out, **{k: doc[k] for k in ("title", "published_at") if doc.get(k)}}

    @staticmethod
    def _clean_wiki_row(r: dict) -> dict:
        return {
            k: v for k, v in r.items()
            if k not in (
                "wiki_coverage", "wiki_pred_coverage", "wiki_pred_count",
                "wiki_disambig", "wiki_generic", "wiki_title", "wiki_aliases",
                "full_text", "_wiki_links",
            )
        }

    @staticmethod
    def _wiki_can_early_commit(query: str, focus_obj: str, wiki_rows: list[dict]) -> bool:
        """True when Wikipedia already returned an authoritative, non-disambiguation page that
        grounds the target entity AND covers the specific asked-for predicate terms in the excerpt."""
        if not wiki_rows or wiki.is_time_sensitive(focus_obj) or wiki.is_indirect_multihop(focus_obj):
            return False
        # Never early-commit multi-clue or quoted queries (e.g. BrowseComp/DeepSearchQA) where
        # web sources are needed to corroborate secondary constraints.
        q_words = len(query.split())
        if '"' in query or q_words >= 7:
            return False
        if re.search(r"^(?:can|may)\b|\b(?:allowed|legal|illegal|barred|permitted|banned|eligible)\b", query, re.IGNORECASE):
            return False
        entities = wiki.extract_entity_queries(query, limit=3)
        non_dab = [
            r for r in wiki_rows
            if not r.get("wiki_disambig") and not r.get("wiki_generic") and r.get("excerpt_matched")
        ]
        if not non_dab:
            return False
        best = non_dab[0]
        cov = float(best.get("wiki_coverage") or 0.0)
        pred_cov = float(best.get("wiki_pred_coverage") or 0.0)
        pred_cnt = int(best.get("wiki_pred_count") or 0)
        if pred_cnt == 0:
            return False
        if q_words == 6 and (pred_cov < 0.99 or cov < 0.78):
            return False
        # Short predicates need near-complete agreement; tolerate more synonyms in longer ones.
        if pred_cov >= 0.99:
            min_cov, min_pred = 0.65, 0.99
        elif pred_cnt <= 3:
            min_cov, min_pred = 0.80, 0.85
        elif pred_cnt <= 5:
            min_cov, min_pred = 0.78, 0.80
        else:
            min_cov, min_pred = 0.74, 0.65
        if cov < min_cov or pred_cov < min_pred:
            return False
        names = wiki._wiki_names(best)
        # The article must be about the question's subject. Beyond its name, allow a fact question or one
        # attribute ("mercury density"). "css container queries syntax" needs its manual, not the CSS article.
        q_toks = set(content.tokens(query))
        subjects = [t for nm in names if (t := set(content.tokens(re.sub(r"\(.*?\)", " ", nm)))) and t <= q_toks]
        if not subjects or (not FACT_QUESTION.match(query) and min(len(q_toks - t) for t in subjects) > 1):
            return False
        ex_text_l = " ".join(
            ex for r in non_dab[:2] for ex in (r.get("excerpts") or [])
        ).lower()
        ex_toks = set(content.tokens(ex_text_l))
        # Standalone numeric / model identifier guard (content.tokens drops single digits like "9" in "iPhone 9").
        title_and_ex = f"{' '.join(names).lower()} {ex_text_l}"
        for num in re.findall(r"\b\d+\b", query):
            if not re.search(rf"\b{re.escape(num)}\b", title_and_ex):
                return False
        # Reject short current-status / premise questions when the excerpt lacks concrete local evidence
        # or refers to superseded/historical state (e.g. "headquarters", "IPO", "still", "CEO").
        ql = query.lower()
        if re.search(r"\b(headquarters|hq|ceo|president|prime minister|ipo|went public|publicly traded|currently|still|does .* have|is there|release date|released)\b", ql):
            if not re.search(r"\b(?:19|20)\d{2}\b", ex_text_l) and not re.search(r"\b(headquartered|based in|located in|went public|ipo|released)\b", ex_text_l):
                return False
            if re.search(r"\b(former|formerly|previously|moved|relocated|old headquarters)\b", ex_text_l):
                return False
        # Quoted/italicized work guard: when the query asks about a specific quoted work (e.g.
        # "UMBRAGE Component Library" or *Pause*), don't short-circuit on a broader entity page
        # (e.g. WikiLeaks or P-Model) unless the quoted title matches the article OR pred_cov>=0.92.
        quoted = [m.group(1) or m.group(2) for m in wiki.QUOTED_RE.finditer(query) if (m.group(1) or m.group(2))]
        if quoted and pred_cov < 0.92:
            if not any(
                qt.lower() in nm.lower() or (set(content.tokens(qt)) and set(content.tokens(qt)).issubset(set(content.tokens(nm))))
                for qt in quoted for nm in names
            ):
                return False
        terms = wiki._entity_terms(entities)
        if not wiki._matches_entity(names, terms, set(content.tokens(focus_obj))):
            return False
        # Every extracted proper-noun entity in the query must appear in the returned Wikipedia
        # excerpt(s) (or match an official redirect alias of a returned page).
        alias_toks = set(content.tokens(" ".join(
            nm for r in non_dab[:2] for nm in wiki._wiki_names(r)
        )))
        all_ex_toks = ex_toks | alias_toks
        for _, words in terms:
            if not all(w in all_ex_toks or w in ex_text_l for w in words if len(w) >= 3):
                return False
        return ExcerptMixin._local_answer(best, names, focus_obj, ql)

    @staticmethod
    def _local_answer(best, names, focus_obj, ql):
        # Local sentence/infobox-line co-location: require the asked-for answer type (date/year or
        # numeric count) and at least one predicate term to appear in the same sentence/line so
        # sparse Wikipedia stubs don't prematurely cancel the already-running web search.
        title_toks = {w for nm in names for w in content.tokens(nm)}
        ec_filler = {"year", "date", "time", "many", "much", "long", "tall", "old", "number", "name"}
        pred_toks = [w for w in content.tokens(focus_obj) if w not in title_toks and w not in ec_filler and len(w) >= 3]
        lines = [
            seg.strip().lower()
            for ex in (best.get("excerpts") or [])
            for line in ex.splitlines()
            for seg in re.split(r"(?<=[.!?])\s+", line)
            if seg.strip()
        ]
        founder = bool(re.search(r"\bwho founded\b|\bfounders?\b", ql))
        dated = bool(re.search(r"\b(?:when|what year|what date|which year)\b", ql))
        if dated:
            pred_toks = [pt for pt in pred_toks if pt not in {"make", "made", "take", "took"}] or pred_toks
        count = "how many" in ql
        needs_year = dated or (not founder and bool(re.search(r"\b(?:born|died|founded|released)\b", ql)))
        needs_num = bool(re.search(r"\b(?:how much|how old|how long|how tall|population|age)\b", ql))
        subject = title_toks.intersection(content.tokens(focus_obj))
        for seg in lines:
            words = set(content.tokens(seg.replace("_", " ")))
            if founder or count or dated:
                # A labelled field belongs to its article. In prose require
                # the entity here, not just somewhere else on the page.
                field = re.match(r"^[a-z][a-z _-]{0,39}:\s*\S", seg)
                if not field and (not subject or not subject.issubset(words)):
                    continue
                if founder:
                    if not re.search(r"\b(?:founders?\s*:|founded\s+by)\s*[a-z]", seg):
                        continue
                else:
                    if pred_toks and not any(pt in words for pt in pred_toks):
                        continue
                    if dated and not field and pred_toks:
                        # In a sentence naming several actors, a relation in
                        # another clause may describe someone else's event.
                        clauses = (set(content.tokens(c)) for c in re.split(r"[,;:]", seg))
                        if not any(subject.issubset(c) and c.intersection(pred_toks) for c in clauses):
                            continue
                # An unrelated year is not evidence of a quantity.
                if count and not re.search(r"\b(?:\d{1,3}|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\b", seg):
                    continue
            elif pred_toks and not any(pt in words or pt in seg for pt in pred_toks):
                continue
            if needs_year and not re.search(r"\b(?:1\d{3}|20\d\d)\b", seg):
                continue
            if needs_num and not re.search(r"\b\d[\d,.]*\b", seg):
                continue
            return True
        return False

    async def _reuse_excerpts(self, rows, prefetched, fresh, focus, chars, attach, completed, excluded):
        hits = set()
        candidates = {}
        for i, row in enumerate(rows):
            url = row.get("url") or ""
            task = prefetched.get(row.get("canonical_url") or url)
            if task and task.done():
                # A failed or cancelled task is spent, not a live pick or a retry.
                hits.add(i)
                doc = None if task.cancelled() or task.exception() else task.result()
                if doc and doc.get("outcome") == "ok" and doc.get("content") and not _excluded_source(doc, excluded):
                    if attach(row, doc["content"], bool(doc.get("focused")), doc.get("_focus_cov"), doc.get("published_at")):
                        row["excerpt_source"] = "cached" if doc.get("cached") else "live"
                        completed[row.get("canonical_url") or url] = row["excerpt_matched"]
                    continue
            elif task:
                # A running read already owns cache lookup and focus selection.
                continue
            if not fresh and url and _can_excerpt(url, focus.query if isinstance(focus, SearchFocus) else focus):
                try:
                    candidates[i] = normalize(url)
                except URLRejected:
                    pass

        present = self.cache.present("doc", list(candidates.values()))
        if present:
            def refocus():
                for i, canon in candidates.items():
                    if canon not in present:
                        continue
                    doc = self._cached_doc(canon, EXCERPT_PDF_MAX_PAGES)
                    if (not doc or doc.get("error") or doc.get("incomplete") or not doc.get("content")
                            or _excluded_source(doc, excluded)):
                        continue
                    if isinstance(focus, SearchFocus):
                        text, matched, cov = focus.page(whole_text(doc), chars)
                    else:
                        text, matched, cov = content.focus_with_coverage(whole_text(doc), focus, chars)
                    if text.strip():
                        hits.add(i)
                        if attach(rows[i], text, matched, cov, doc.get("published_at")):
                            rows[i]["excerpt_source"] = "cached"

            await asyncio.to_thread(refocus)
        return hits

    def _pick_live(self, query, rows, skip, neural, rich, matched, prefetched):
        fast = routing.classify_fast_first(query) == "realtime"
        candidates = {}
        for i, row in enumerate(rows[:5] if rich else rows):
            url = row.get("url") or ""
            if i in skip or not url or not _can_excerpt(url, query):
                continue
            exs = row.get("excerpts") or []
            # Only structured documents warrant upgrading an existing excerpt.
            upgrade = (
                neural and rich and i < 3 and (not fast or matched < (5 if i == 0 else 3))
                and _is_structured_doc(url) and not wiki.wikipedia_title_from_url(url)
                and (sum(map(len, exs)) < 500 or float(row.get("_cov") or 0.0) < 0.35)
            )
            if not upgrade:
                if exs:
                    continue
                if neural and rich and row.get("backend") not in ("direct", "pmc") and (i > 0 or matched >= 5):
                    continue
            host = host_of(url).removeprefix("www.")
            item = Start(url, row.get("canonical_url") or url, host)
            candidates.setdefault(item, i)
        # Preserve the provider's structured upgrade priority and host ceiling.
        return [candidates[item] for item in _ordered_starts(self, candidates, prefetched, keep_order=neural)]

    async def _attach_excerpts(
        self,
        query: str,
        results: list[dict],
        excerpt_chars: int,
        route: list[dict],
        fresh: bool,
        *,
        objective: str | None = None,
        prefetched_tasks: dict[str, asyncio.Task] | None = None,
        first_batch_at: float | None = None,
        ready_wiki: dict[str, dict] | None = None,
        excluded: tuple[str, ...] = (),
        evidence: SearchFocus | None = None,
        request_start: float | None = None,
    ) -> list[dict]:
        """Fetch top diverse candidate pages in parallel and attach BM25 query-focused excerpts.

        Wikipedia articles are batched by edition via the official API;
        non-Wikipedia URLs reuse any speculative fetches already started during search streaming
        and enforce a tight adaptive quorum so slow hosts never drag p95.
        """
        if not results:
            return results
        t = time.monotonic()
        focus_obj = objective or _site_query(query)[1]
        enriched = [dict(r) for r in results if not _excluded_source(r, excluded)]
        prefetched = prefetched_tasks or {}
        # Invisible speculation cannot contribute. Release its slots before
        # starting live work, but still charge those starts to this request.
        if prefetched:
            visible = {row.get("canonical_url") or row.get("url") for row in enriched}
            for url, task in prefetched.items():
                if url not in visible and not task.done():
                    task.cancel()
        q_phrases = _quoted_phrases(query)

        def attach(row: dict, text: str, matched: bool, cov: float | None, published_at: str | None) -> bool:
            text = text.strip()
            if len(text) > excerpt_chars:
                # Enforce the page bound at generation, before rank protection.
                text = content.focus(text, focus_obj, excerpt_chars)[0]
            if not text:
                return False
            old_exs = row.get("excerpts") or []
            passages = [text]
            if old_exs:
                old_cov = float(row.get("_cov") or 0.0)
                phrase_gain = _phrase_hits(q_phrases, passages) > _phrase_hits(q_phrases, old_exs)
                richer = matched and len(text) > sum(map(len, old_exs)) + 120
                if not ((cov or 0.0) > old_cov + 0.05 or phrase_gain or richer):
                    return False
                if row.get("backend") == "keenable":
                    combined = list(dict.fromkeys([text, *old_exs]))
                    if sum(map(len, combined)) <= max(excerpt_chars, 2400):
                        passages = combined
                        matched = matched or bool(row.get("excerpt_matched"))
            row["excerpts"] = passages
            row["excerpt_matched"] = matched
            if cov is not None:
                row["_cov"] = cov
            if not row.get("published_at") and published_at:
                row["published_at"] = published_at
            return True

        completed = {}
        page_focus = evidence or focus_obj
        cached_indices = await self._reuse_excerpts(enriched, prefetched, fresh, page_focus, excerpt_chars, attach, completed, excluded)

        is_neural_pre = any(r.get("backend") == "keenable" for r in enriched)
        pre_ok, pre_matched, wiki_batch = _wiki_batch(query, enriched, cached_indices, is_neural_pre, ready_wiki or {}, excluded)
        # Count result rows, not physical requests: one wiki batch can serve
        # several titles, and several attempts can serve a single result.
        considered = {i for i, row in enumerate(enriched) if row.get("excerpts") or i in cached_indices}
        web_ready = {
            r.get("canonical_url") or r.get("url") for r in enriched
            if r.get("excerpts") and r.get("url") and not wiki.wikipedia_title_from_url(r["url"])
        }
        # Credit successful speculative reads once toward the page quorum,
        # without changing how live Wiki matches count toward early exit.
        successes = set() if is_neural_pre else web_ready.intersection(completed)
        credit = len(successes)
        spec_matched = sum(completed[url] for url in successes)
        quorum_met = not is_neural_pre and credit >= EXCERPT_QUORUM_OK and spec_matched >= 3

        if quorum_met:
            wiki_batch = {}
        rich_pre = pre_ok >= (2 if is_neural_pre else 3)
        eff_timeout = 0.65 if rich_pre else EXCERPT_FETCH_TIMEOUT
        deadline = t + eff_timeout
        early_at = t + (0.25 if rich_pre else EXCERPT_EARLY_TIMEOUT)
        extended_at = min(deadline, early_at + (.07 if rich_pre else .08))
        if first_batch_at is not None:
            batch_cap = max(t + 0.22, first_batch_at + 1.05)
            early_at = min(early_at, batch_cap)
            extended_at = min(extended_at, batch_cap)

        # One request per edition. Never send a Simple English title to English Wikipedia.
        batches = {}
        sources = dict(ready_wiki or {})
        starts_left = MAX_STARTS - len(prefetched)
        if self.s.wikipedia_fast_path and "_read_one" not in self.__dict__:
            for project, group in wiki_batch.items():
                if starts_left <= 0 or time.monotonic() >= deadline:
                    break
                starts_left -= 1
                titles = {}
                for i, title in group:
                    titles.setdefault(wiki.article_key(project, title), title)
                    cached_indices.add(i)
                    considered.add(i)
                options = {"project": project} if project != "en" else {}
                task = asyncio.create_task(wiki.fetch_wikipedia_titles(
                    self.fetcher, list(titles.values()), focus_obj, excerpt_chars, include_links=False, **options,
                ))
                batches[task] = group

        # A rich Wiki batch can shorten the wait, but must not reduce the
        # independent web pool to one pick. Keep neural upgrades unchanged.
        throttle = rich_pre if is_neural_pre else len(web_ready) >= EXCERPT_QUORUM_OK
        picks = self._pick_live(
            query, enriched, cached_indices, is_neural_pre, throttle and is_neural_pre, pre_matched, prefetched,
        )
        # Harvest every in-flight pick, even if faster peers already met quorum.
        running, new = [], []
        top_up = throttle and not is_neural_pre and not quorum_met
        seen = {host_of(url).removeprefix("www.") for url in web_ready.union(prefetched)} if top_up else set()
        for idx in picks:
            row = enriched[idx]
            if (row.get("canonical_url") or row["url"]) in prefetched:
                running.append(idx)
            elif top_up:
                # Five available pages need not be five matches. Don't let lower
                # ranked speculation crowd out distinct gaps in the visible six.
                host = host_of(row["url"]).removeprefix("www.")
                if idx < 6 and len(new) < 2 and host not in seen:
                    new.append(idx)
                    seen.add(host)
            elif not quorum_met:
                new.append(idx)
        wide = not is_neural_pre and len(enriched) >= 8
        limit = 1 if throttle else (WIDE_PAGES if wide else EXCERPT_MAX_PAGES)
        capacity = len(new) if top_up else max(0, limit - len(running))
        reserve = deque(new[capacity:] if not is_neural_pre else ())
        started_hosts = Counter(host_of(url).removeprefix("www.") for url in prefetched)
        # Count titles in batches that started, plus live picks. An unsent
        # batch cannot succeed, so it must not raise the exit thresholds.
        attempted = sum(map(len, batches.values()))
        pages = {}
        tasks = set(batches)
        host_next = getattr(getattr(self, "fetcher", None), "host_next", {})
        wiki_hits = wiki_fallbacks = 0
        refills = 0

        def start(idx, *, refill=False):
            nonlocal attempted, starts_left
            row = enriched[idx]
            url = row["url"]
            task = prefetched.get(row.get("canonical_url") or url)
            if not task:
                host = host_of(url).removeprefix("www.")
                if starts_left <= 0 or started_hosts[host] >= 2 or (refill and host_next.get(host_of(url), 0) >= deadline):
                    return False
                timeout = deadline - time.monotonic() if refill else eff_timeout
                if timeout <= 0 or time.monotonic() >= deadline:
                    return False
                task = asyncio.create_task(self._read_excerpt(url, page_focus, excerpt_chars, fresh, timeout))
                starts_left -= 1
                started_hosts[host] += 1
            tasks.add(task)
            pages[task] = idx
            considered.add(idx)
            attempted += 1
            return True

        for i in [*running, *new[:capacity]]:
            start(i)
        # Freeze the exit thresholds before refilling: failures never buy more time.
        web_quorum = min(attempted + credit, EXCERPT_QUORUM_OK)
        web_early_need = min(attempted + credit, 3)
        web_ok = credit
        web_matched = spec_matched

        def enough(now):
            return web_matched >= web_early_need and (web_ok >= web_quorum or now >= early_at)

        def distinct_in_flight():
            return any(
                task in batches or started_hosts[host_of(enriched[pages[task]]["url"]).removeprefix("www.")] == 1
                for task in tasks
            )

        grace_until = None
        try:
            while tasks:
                now = time.monotonic()
                done = {task for task in tasks if task.done()}
                if done:
                    tasks -= done
                else:
                    if now >= deadline:
                        break
                    wake = min(deadline, early_at) if web_matched >= web_early_need else deadline
                    if enough(now):
                        if is_neural_pre or request_start is None or not distinct_in_flight():
                            break
                        attached = pre_ok + web_ok - credit
                        if grace_until is None:
                            # Spend one interval, never reset it after a completion.
                            # Only very fast searches wait beyond five solid matches.
                            if attached < 6 and now + .085 <= request_start + .75:
                                grace_until = min(deadline, now + .085)
                            elif web_matched < EXCERPT_QUORUM_OK:
                                grace_until = min(extended_at, now + .08, request_start + 1.30)
                            else:
                                break
                        if now >= grace_until or (web_matched >= 4 and attached >= 6):
                            break
                        wake = grace_until
                    done, tasks = await asyncio.wait(tasks, timeout=wake - now, return_when=asyncio.FIRST_COMPLETED)
                vacancies = 0
                fallbacks = []
                for task in done:
                    result = None if task.cancelled() or task.exception() else task.result()
                    if task in batches:
                        if evidence and result:
                            sources.update(result)
                        missing = []
                        for idx, title in batches[task]:
                            matched = _attach_wiki(enriched[idx], title, result or {}, excluded)
                            if matched is None:
                                missing.append(idx)
                            else:
                                enriched[idx]["excerpt_source"] = "live"
                                wiki_hits += 1
                                web_ok += 1
                                web_matched += matched
                        # Replace a failed batch slot with at most one paced,
                        # robots-checked HTML read, not a retry of every title.
                        if missing and not is_neural_pre:
                            fallbacks.append(missing[0])
                        continue
                    idx = pages.pop(task)
                    if result and result.get("outcome") == "ok" and not _excluded_source(result, excluded) and attach(
                        enriched[idx], result.get("content") or "", bool(result.get("focused")),
                        result.get("_focus_cov"), result.get("published_at"),
                    ):
                        enriched[idx]["excerpt_source"] = "cached" if result.get("cached") else "live"
                        web_ok += 1
                        web_matched += enriched[idx]["excerpt_matched"]
                    else:
                        vacancies += 1
                now = time.monotonic()
                if enough(now) or now >= deadline:
                    continue
                for idx in fallbacks:
                    wiki_fallbacks += start(idx, refill=True)
                while vacancies and reserve:
                    if start(reserve.popleft(), refill=True):
                        refills += 1
                        vacancies -= 1
        finally:
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

        # Preserve neural ranking order when Keenable supplied the primary results; only apply
        # bag-of-words post-fetch reranking and excerpt redistribution on non-neural results.
        if not is_neural_pre:
            if evidence and sources:
                await asyncio.to_thread(evidence.wiki, enriched, sources, excerpt_chars)
            _rerank(enriched, query)

        # Only distinct matched passages earn more room. No extra reads or
        # waiting for this; ordinary allocator callers retain the six-page cap.
        witnesses = {tuple(r["excerpts"]) for r in enriched if r.get("excerpts") and r.get("excerpt_matched")}
        cap_service(enriched, excerpt_chars, is_neural=is_neural_pre, objective=focus_obj,
                    focused_pages=len(witnesses))
        ok, matched = _excerpt_counts(enriched)
        route.append({
            "step": "excerpts",
            "attempted": attempted,
            "rows_considered": len(considered),
            "speculative_ok": credit,
            "fetch_starts": MAX_STARTS - starts_left,
            "refills": refills,
            **({"wiki_batch": {
                "rows": sum(map(len, batches.values())), "hits": wiki_hits,
                "cancelled": sum(len(group) for task, group in batches.items() if task.cancelled()),
                "html_starts": wiki_fallbacks,
            }} if batches else {}),
            "ok": ok,
            "matched": matched,
            "ms": ms(t),
        })
        return enriched
