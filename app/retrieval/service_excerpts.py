"""Wikipedia acceptance and bounded excerpt enrichment."""

import asyncio
import re
import time

from . import content, multihop, routing, wiki
from .excerpts import cap_service
from .search import site_query as _site_query
from .urls import URLRejected, host_of, normalize
from .service_common import (
    EXCERPT_EARLY_TIMEOUT, EXCERPT_FETCH_TIMEOUT, EXCERPT_MAX_BYTES, EXCERPT_MAX_PAGES,
    EXCERPT_PDF_MAX_PAGES, EXCERPT_QUORUM_OK, QUOTED_PHRASE_RE, _can_excerpt, _is_structured_doc,
    _phrase_hits, _quoted_phrases, ms,
)


class ExcerptMixin:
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
        # Predicate threshold scales naturally with query length: short/medium queries need high
        # predicate agreement (prevents false EC when 1 of 4 key predicates is absent); longer
        # descriptive queries tolerate synonym phrasing once >=65% of predicates hit.
        if pred_cov >= 0.99:
            if cov < 0.65:
                return False
        elif pred_cnt <= 3:
            if cov < 0.80 or pred_cov < 0.85:
                return False
        elif pred_cnt <= 5:
            if cov < 0.78 or pred_cov < 0.80:
                return False
        else:
            if cov < 0.74 or pred_cov < 0.65:
                return False
        names = [best.get("wiki_title") or "", *(best.get("wiki_aliases") or [])]
        qtoks = set(content.tokens(focus_obj))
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
        # Strong entity grounding: either an extracted entity matches the article title / official
        # Wikipedia redirect alias (handles middle names, nicknames like "James Brain"->"Jimmy Brain",
        # and acronyms like "SIGPLAN"), while blocking false-premise matches like "Tenth Crusade".
        title_grounded = False
        for nm in names:
            nml = nm.lower()
            ntoks = set(content.tokens(nm))
            if not ntoks or not (ntoks & qtoks):
                continue
            if not entities:
                title_grounded = True
                break
            for ent in entities:
                etoks = set(content.tokens(ent))
                if (
                    ent.lower() in nml
                    or (etoks and etoks.issubset(ntoks))
                    or (ntoks.issubset(etoks) and (len(ntoks) >= 2 or len(nm) >= 5))
                ):
                    title_grounded = True
                    break
            if title_grounded:
                break
        if not title_grounded:
            return False
        # Every extracted proper-noun entity in the query must appear in the returned Wikipedia
        # excerpt(s) (or match an official redirect alias of a returned page).
        alias_toks = set(content.tokens(" ".join(
            nm for r in non_dab[:2] for nm in [r.get("wiki_title") or "", *(r.get("wiki_aliases") or [])]
        )))
        all_ex_toks = ex_toks | alias_toks
        for ent in entities:
            etoks = [w for w in content.tokens(ent) if len(w) >= 3]
            if etoks and not all(w in all_ex_toks or w in ex_text_l for w in etoks):
                return False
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
        if lines and (pred_toks or re.search(r"\b(?:when|what year|what date|which year|how many|how much|how old)\b", ql)):
            needs_year = bool(re.search(r"\b(?:when|what year|what date|which year|born|died|founded|released)\b", ql))
            needs_num = bool(re.search(r"\b(?:how many|how much|how old|how long|how tall|population|age)\b", ql))
            has_local = False
            for seg in lines:
                seg_toks = set(content.tokens(seg))
                if pred_toks and not any(pt in seg_toks or pt in seg for pt in pred_toks):
                    continue
                if needs_year and not re.search(r"\b(?:1[0-9]{3}|20\d{2})\b", seg):
                    continue
                if needs_num and not re.search(r"\b\d[\d,.]*\b", seg):
                    continue
                has_local = True
                break
            if not has_local:
                return False
        return True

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
    ) -> list[dict]:
        """Fetch top diverse candidate pages in parallel and attach BM25 query-focused excerpts.

        Wikipedia URLs are batch-fetched in ONE ~70ms MediaWiki API call instead of scraping HTML;
        non-Wikipedia URLs reuse any speculative fetches already started during search streaming
        and enforce a tight adaptive quorum so slow hosts never drag p95.
        """
        if not results:
            return results
        t = time.monotonic()
        focus_obj = objective or _site_query(query)[1]
        enriched = [dict(r) for r in results]
        prefetched = prefetched_tasks or {}
        q_phrases = _quoted_phrases(query)

        def attach(row: dict, text: str, matched: bool, cov: float | None, published_at: str | None) -> bool:
            text = text.strip()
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

        # Check cheaply whether any candidate URL is cached before handing decompression/focusing
        # off to a worker thread (avoids thread-pool contention and miss inflation on cold searches).
        cached_indices: set[int] = set()
        if not fresh:
            cand_canons: list[tuple[int, str]] = []
            for i, r in enumerate(enriched):
                url = r.get("url") or ""
                if not url or not _can_excerpt(url):
                    continue
                try:
                    cand_canons.append((i, normalize(url)))
                except URLRejected:
                    continue
            present = self.cache.present("doc", [c for _, c in cand_canons]) if cand_canons else set()
            if present:
                def refocus_cached() -> set[int]:
                    hits: set[int] = set()
                    for i, canon in cand_canons:
                        if canon not in present:
                            continue
                        doc = self._cached_doc(canon, EXCERPT_PDF_MAX_PAGES)
                        if not doc or doc.get("error") or doc.get("incomplete") or not doc.get("content"):
                            continue
                        text, matched, cov = content.focus_with_coverage(doc["content"], focus_obj, excerpt_chars)
                        if text.strip():
                            hits.add(i)
                            attach(enriched[i], text, matched, cov, doc.get("published_at"))
                    return hits

                cached_indices = await asyncio.to_thread(refocus_cached)

        # Count excerpts already attached (e.g. from parallel Wikipedia search) separately from web
        # fetches so pre-attached Wikipedia excerpts never prematurely cancel live web page fetches.
        pre_ok = sum(1 for r in enriched if r.get("excerpts"))
        pre_matched = sum(1 for r in enriched if r.get("excerpts") and r.get("excerpt_matched"))
        web_ok = 0
        web_matched = 0

        # Batch-fetch any Wikipedia URLs in results that don't yet have an excerpt (~70ms for up to 4).
        # When Keenable already supplied >=5 rich excerpts, only batch-fetch if rank #1 is a
        # Wikipedia URL missing an excerpt so secondary stubs never add +150ms after Keenable.
        is_neural_pre = any(r.get("backend") == "keenable" for r in enriched)
        missing_wiki_top8 = sum(
            1 for r in enriched[:8]
            if not r.get("excerpts") and wiki.wikipedia_title_from_url(r.get("url") or "")
        )
        if is_neural_pre and pre_ok >= 5:
            wiki_scan = 8 if (missing_wiki_top8 >= 2 or multihop.is_multihop_query(query)) else 1
        elif is_neural_pre and pre_ok >= 3:
            wiki_scan = 8 if (missing_wiki_top8 >= 2 or multihop.is_multihop_query(query)) else 3
        else:
            wiki_scan = len(enriched)
        ready_map = ready_wiki or {}
        wiki_indices: list[tuple[int, str]] = []
        for i, r in enumerate(enriched[:wiki_scan]):
            if i in cached_indices or r.get("excerpts"):
                continue
            if wt := wiki.wikipedia_title_from_url(r.get("url") or ""):
                canon = r.get("canonical_url") or ""
                cached_w = ready_map.get(canon) or ready_map.get(wt.lower().replace(" ", "_"))
                if cached_w and cached_w.get("excerpts"):
                    enriched[i]["excerpts"] = list(cached_w["excerpts"])
                    m = bool(cached_w.get("excerpt_matched"))
                    enriched[i]["excerpt_matched"] = m
                    pre_ok += 1
                    if m:
                        pre_matched += 1
                    continue
                wiki_indices.append((i, wt))

        wiki_batch_task: asyncio.Task | None = None
        if wiki_indices and self.s.wikipedia_fast_path and "_read_one" not in self.__dict__:
            wiki_batch_task = asyncio.create_task(
                wiki.fetch_wikipedia_titles(
                    self.fetcher, [wt for _, wt in wiki_indices[:4]], focus_obj, excerpt_chars,
                )
            )

        # Only shorten the fetch budget when we already have enough passages.
        rich_pre = pre_ok >= 2 if is_neural_pre else pre_ok >= 3
        max_live = 1 if rich_pre else EXCERPT_MAX_PAGES
        eff_timeout = 0.65 if rich_pre else EXCERPT_FETCH_TIMEOUT
        is_fast_single = routing.classify_fast_first(query) == "realtime"
        scan_limit = 5 if rich_pre else len(enriched)
        picked: list[int] = []
        per_host: dict[str, int] = {}
        wiki_idx_set = {i for i, _ in wiki_indices[:4]} if wiki_batch_task is not None else set()
        for i, r in enumerate(enriched[:scan_limit]):
            if len(picked) >= max_live:
                break
            if i in cached_indices or i in wiki_idx_set:
                continue
            url = r.get("url") or ""
            if not url or not _can_excerpt(url):
                continue
            exs = r.get("excerpts") or []
            # Never retry ordinary HTML just because its excerpt is short or misses a quote.
            upgrade = (
                is_neural_pre and rich_pre and i < 3
                and (not is_fast_single or pre_matched < (5 if i == 0 else 3))
                and _is_structured_doc(url) and not wiki.wikipedia_title_from_url(url)
                and (sum(map(len, exs)) < 500 or float(r.get("_cov") or 0.0) < 0.35)
            )
            if not upgrade:
                if exs:
                    continue
                if is_neural_pre and rich_pre and r.get("backend") not in ("direct", "pmc"):
                    if i > 0 or pre_matched >= 5:
                        continue
            host = host_of(url).removeprefix("www.")
            if per_host.get(host, 0) >= 2:
                continue
            per_host[host] = per_host.get(host, 0) + 1
            picked.append(i)

        view = {"objective": focus_obj, "max_chars": excerpt_chars, "offset": 0, "section": None, "format": "auto", "_track_cov": True}

        async def fetch_one(idx: int):
            url = enriched[idx]["url"]
            canon = enriched[idx].get("canonical_url") or url
            if canon in prefetched:
                try:
                    return idx, await prefetched[canon]
                except Exception:
                    return idx, None
            try:
                return idx, await self._read_one(
                    url, view, "never", fresh,
                    http_timeout=eff_timeout, http_retries=0,
                    http_max_bytes=EXCERPT_MAX_BYTES, pdf_max_pages=EXCERPT_PDF_MAX_PAGES,
                )
            except Exception:
                return idx, None

        tasks: set[asyncio.Task] = {asyncio.create_task(fetch_one(i)) for i in picked}
        if wiki_batch_task is not None:
            tasks.add(wiki_batch_task)

        deadline = t + eff_timeout
        early_at = t + (0.25 if rich_pre else EXCERPT_EARLY_TIMEOUT)
        if first_batch_at is not None:
            early_at = max(t + 0.22, min(early_at, first_batch_at + 1.05))
        web_quorum = min(len(picked) + len(wiki_indices[:4]), EXCERPT_QUORUM_OK)
        web_early_need = min(len(picked) + len(wiki_indices[:4]), 3)
        try:
            while tasks:
                now = time.monotonic()
                if now >= deadline:
                    break
                if web_matched >= web_early_need and (web_ok >= web_quorum or now >= early_at):
                    break
                wait_for = min(deadline - now, max(0.05, early_at - now) if web_matched >= web_early_need else deadline - now)
                done, tasks = await asyncio.wait(tasks, timeout=wait_for, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    if task is wiki_batch_task:
                        try:
                            wmap = task.result() or {}
                        except Exception:
                            wmap = {}
                        for idx, wt in wiki_indices[:4]:
                            hit = wmap.get(enriched[idx].get("canonical_url") or "") or wmap.get(wt.lower().replace(" ", "_"))
                            if hit and hit.get("excerpts"):
                                web_ok += 1
                                m = bool(hit.get("excerpt_matched"))
                                if m:
                                    web_matched += 1
                                enriched[idx]["excerpts"] = hit["excerpts"]
                                enriched[idx]["excerpt_matched"] = m
                        continue
                    try:
                        idx, doc = task.result()
                    except Exception:
                        continue
                    if not doc or doc.get("outcome") != "ok":
                        continue
                    matched = bool(doc.get("focused"))
                    if attach(
                        enriched[idx], doc.get("content") or "", matched, doc.get("_focus_cov"), doc.get("published_at"),
                    ):
                        web_ok += 1
                        if matched:
                            web_matched += 1
        finally:
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

        # Preserve neural ranking order when Keenable supplied the primary results; only apply
        # bag-of-words post-fetch reranking and excerpt redistribution on non-neural results.
        is_neural = any(r.get("backend") == "keenable" for r in enriched)
        if not is_neural:
            q_phrases = [m.group(1).lower().strip() for m in QUOTED_PHRASE_RE.finditer(query) if m.group(1).strip()]
            orig_rank = {id(r): idx for idx, r in enumerate(enriched)}

            def _post_score(r: dict):
                exs = r.get("excerpts") or []
                matched = bool(r.get("excerpt_matched"))
                has_ex = bool(exs)
                text_l = " ".join(exs).lower() if exs else (r.get("snippet") or "").lower()
                ph_hits = sum(1 for ph in q_phrases if ph in text_l) if q_phrases else 0
                cov = float(r.get("_cov") or 0.0)
                tier = 0 if (matched and ph_hits > 0) else (1 if matched else (2 if has_ex else 3))
                return (tier, -ph_hits, -round(cov, 2), orig_rank[id(r)])

            enriched.sort(key=_post_score)

        cap_service(enriched, excerpt_chars, is_neural=is_neural)
        route.append({
            "step": "excerpts",
            "attempted": len(picked) + len(wiki_indices[:4]),
            "ok": sum(1 for r in enriched if r.get("excerpts")),
            "matched": sum(1 for r in enriched if r.get("excerpts") and r.get("excerpt_matched")),
            "ms": ms(t),
        })
        return enriched
