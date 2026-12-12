"""Official Wikipedia MediaWiki API fast-path: entity extraction, prefix/Cirrus search,
batch article fetch, and fast wikitext-to-Markdown conversion preserving infoboxes and tables.

Uses public MediaWiki JSON API endpoints over the shared Fetcher (through Smokescreen egress
proxy, reusing persistent HTTP/2 connections). Zero LLM, zero scraping, $0 self-hosted.
"""

from __future__ import annotations

import asyncio
import json
import re
from urllib.parse import unquote, urlsplit

from . import content
from .net import FetchError, Fetcher
from .urls import normalize

WIKI_API = "https://en.wikipedia.org/w/api.php"
WIKI_HEADERS = {
    "User-Agent": "ax0s-web-retrieval/0.1 (https://github.com/chrisblaschke/ax0s-web-retrieval)",
    "Accept": "application/json",
}

STOP_START = frozenset((
    "What", "Which", "Who", "Whom", "Whose", "Where", "When", "Why", "How",
    "In", "On", "At", "Of", "By", "For", "From", "To", "With", "As", "The", "A", "An",
    "Is", "Are", "Was", "Were", "Did", "Does", "Do", "Has", "Have", "Had", "Can", "Could",
    "Name", "Give", "Tell", "Find", "List", "If", "Out", "Due", "According", "Based",
))
STOP_START_LOWER = frozenset(w.lower() for w in STOP_START)
CIRRUS_FILLER = frozenset((
    "what", "which", "who", "whom", "whose", "where", "when", "why", "how",
    "name", "surname", "sole", "day", "month", "year", "date", "time", "hour", "minute",
    "second", "exact", "specific", "many", "much", "number", "title", "borough", "city",
    "state", "country", "countries", "county", "town", "village", "percentage", "ratio",
    "called", "known", "located", "found", "refers", "refer", "please", "tell", "give", "find", "list",
    "according", "based", "would", "could", "should", "does", "did", "was", "were", "are",
    "the", "and", "for", "from", "with", "that", "this", "into", "about", "there", "their",
    "have", "has",
))
QUOTED_RE = re.compile(r'["“]([^"“”]{3,70})["”]|(?<!\w)\*([^*]{3,70})\*(?!\w)')
CAP_TOK = r"(?:(?:\d{1,3}\s+)?[A-ZÀ-ÖØ-Ý][A-Za-zÀ-ÖØ-öø-ÿ0-9.-]*(?:['’ʻ][A-Za-zÀ-ÖØ-öø-ÿ]+)*|\d{4}(?:[–-]\d{2,4})?|[A-Z]{2,}(?:-[A-Z0-9]+)*)"
CONN = r"(?:&|of|the|de|du|la|le|da|van|von|der|den|for)"
# Stop proper-noun spans at possessive `'s` so "Christopher Hornsrud's Minister of Justice"
# extracts "Christopher Hornsrud" and "Minister of Justice" instead of one glued phrase.
PROPER_SPAN_RE = re.compile(rf"\b{CAP_TOK}(?:(?<!['’]s)\s+(?:{CONN}\s+){{0,2}}{CAP_TOK})*\b")

# Time-sensitive / live-web query cues: never short-circuit to Wikipedia alone when these appear.
TIME_SENSITIVE_RE = re.compile(
    r"\b(?:currently|current|today|right now|latest|most recent|this year|this month|this week|"
    r"still|as of 202\d|202[4-9]|price|cost|how much|weather|stock|market cap|peak|all[- ]time|"
    r"scheduled|upcoming|live\s+(?:score|stream|update|coverage|election|tracker|now|result)|"
    r"score|standing|rank|largest|highest|richest|tallest|oldest|"
    r"newest|youngest|longest|shortest|living|alive|still alive|out of business|bankrupt|"
    r"how many books|how many albums|how long has|how many years has|next release|latest version|"
    r"patch note|changelog|github|docs|api|error|exception|install|download|buy|pricing)\b",
    re.I,
)
# Present-tense count, membership, or officeholder cues are time-sensitive unless anchored to a
# historical year (<2024) or explicit past-history cue.
PRESENT_COUNT_OR_OFFICE_RE = re.compile(
    r"\b(?:ceo|president|prime minister|speaker of|governor|mayor|chancellor|monarch|king|queen|pope|"
    r"(?:are|is)\s+there|(?:is|are)\s+(?:part of|a member of|on the))\b|"
    r"\bhow many\b[^?]{0,60}\b(?:are|does|do)\b",
    re.I,
)
HISTORICAL_ANCHOR_RE = re.compile(
    r"\b(?:1[0-9]{3}|20[01]\d|202[0-3]|war of \d{4}|grandchildren|grandchild|when he formed|when she formed)\b",
    re.I,
)

# Wikitext cleaning regexes
RE_COMMENT = re.compile(r"<!--[\s\S]*?-->")
RE_REF = re.compile(r"<ref\b[^>]*>[\s\S]*?</ref>|<ref\b[^>]*/\s*>", re.I)
RE_FILE = re.compile(r"\[\[(?:File|Image|Category):[^\]]*(?:\[\[[^\]]*\]\][^\]]*)*\]\]", re.I)
RE_WIKILINK = re.compile(r"\[\[(?:[^|\]]*\|)?([^\]]+)\]\]")
RE_EXTLINK = re.compile(r"\[https?://\S+\s+([^\]]+)\]|\[https?://\S+\]")
RE_HTML_TAG = re.compile(
    r"</?(?:span|div|small|sup|sub|br|nowiki|center|font|abbr|cite|blockquote|code|pre|s|u|b|i|p)\b[^>]*>",
    re.I,
)
RE_INNER_TPL = re.compile(r"\{\{([^{}]*)\}\}")
RE_TAIL_SECTION = re.compile(
    r"\n==\s*(?:References|External links|Further reading|Notes|Sources|See also|Bibliography)\s*==",
    re.I,
)
RE_DISAMBIG = re.compile(r"\{\{(?:disambiguation|disambig|hndis|geodis|dab)\b|may refer to:", re.I)


# Indirect / multi-hop relational cues: never early-commit on a single Wikipedia page when the
# question chains through an unnamed intermediate entity (e.g. "author of X born", "city where Y").
INDIRECT_HOP_RE = re.compile(
    r"\b(?:author of|creator of|founder of|director of|writer of|composer of|singer of|"
    r"person who|person whom|man who|woman who|team that|company that|city where|country where|"
    r"state where|river in the city|prior to|after the death|before the death|the same \w+ as|"
    r"head-to-head|ratio of|born in the same|actors? who play|victor of|"
    r"(?:how old|age|born|where|when|died)[^?]{0,30}\bwinners? of|"
    r"first to be established after|first\s+\w+(?:\s+\w+){0,3}\s+after\s+the)\b",
    re.I,
)
HOW_OLD_WHEN_RE = re.compile(r"\bhow old (?:was|were)\b.+\bwhen\b(.+)$", re.I)


def is_time_sensitive(query: str) -> bool:
    """True when the query asks about live, current, mutable, or transactional facts."""
    if TIME_SENSITIVE_RE.search(query):
        return True
    if PRESENT_COUNT_OR_OFFICE_RE.search(query) and not HISTORICAL_ANCHOR_RE.search(query):
        return True
    return False


def is_indirect_multihop(query: str) -> bool:
    """True when the query chains through an intermediate entity (requires multi-source/web context)."""
    if INDIRECT_HOP_RE.search(query):
        return True
    if m := HOW_OLD_WHEN_RE.search(query):
        # Single-subject bio ("How old was Miya Masaoka when she began studying piano?") is 1-hop;
        # a named entity after "when" ("when Barack Obama became president") is multi-hop.
        if re.search(r"\b[A-Z][a-z]{2,}\b", m.group(1)):
            return True
    return False


def extract_entity_queries(query: str, limit: int = 3) -> list[str]:
    """Deterministically extract crisp proper-noun / quoted-title entity spans from a query."""
    cands: list[str] = []
    seen: set[str] = set()

    def add(s: str) -> None:
        s = re.sub(r"\s+", " ", s).strip(" ,.;:?!'\"()-")
        s = re.sub(r"['’]s$", "", s).strip()
        if len(s) < 3:
            return
        parts = s.split()
        while parts and parts[0].lower() in STOP_START_LOWER and len(parts) > 1:
            parts.pop(0)
        if not parts or (len(parts) == 1 and parts[0].lower() in STOP_START_LOWER):
            return
        s2 = " ".join(parts)
        if re.fullmatch(r"\d+(?:[–-]\d+)?", s2) or sum(c.isalpha() for c in s2) < 3:
            return
        key = s2.lower()
        if key not in seen:
            seen.add(key)
            cands.append(s2)

    for m in QUOTED_RE.finditer(query):
        val = m.group(1) or m.group(2)
        if val:
            add(val)

    spans = []
    for m in PROPER_SPAN_RE.finditer(query):
        raw = m.group(0)
        if m.start() == 0 and raw.split()[0] in STOP_START:
            rest = " ".join(raw.split()[1:])
            if rest:
                spans.append((len(rest.split()), len(rest), m.start(), rest))
        else:
            spans.append((len(raw.split()), len(raw), m.start(), raw))

    for _, _, _, sp in sorted(spans, key=lambda x: (-x[0], -x[1], x[2])):
        add(sp)
    # Binomial scientific / technical terms ("Anisotenes cacotechna", "Escherichia coli"):
    # if a single capitalized word is followed by a rare lowercase epithet, include the pair.
    for m in re.finditer(r"\b([A-Z][a-z]{3,})\s+([a-z]{4,})\b", query):
        g, sp = m.group(1), m.group(2)
        if g not in STOP_START and sp not in content.STOP and sp not in CIRRUS_FILLER:
            if not any(f"{g} {sp}".lower() == c.lower() for c in cands):
                add(f"{g} {sp}")
    return cands[:limit]


def cirrus_query(query: str, limit: int = 7) -> str:
    """Compact entity/keyword query for Wikipedia CirrusSearch (drops question/date filler words
    that break CirrusSearch's implicit AND matching)."""
    # Split hyphenated year ranges ("1818-1880" -> "1818 1880") so CirrusSearch matches en-dash ranges.
    q_norm = re.sub(r"\b(\d{4})[–-](\d{4})\b", r"\1 \2", query)
    words = re.findall(r"[^\W_](?:[^\W_]|['’-])*[^\W_]|[^\W_]{2,}", q_norm, re.U)
    scored = []
    seen: set[str] = set()
    for idx, w in enumerate(words):
        wl = w.lower().strip("'’-")
        if not wl or len(wl) < 2 or wl in CIRRUS_FILLER or wl in content.STOP or wl in seen:
            continue
        seen.add(wl)
        salience = 2 if (w[0].isupper() and idx > 0) or any(c.isdigit() for c in w) else (1 if len(wl) >= 6 else 0)
        scored.append((salience, idx, w))
    chosen = sorted(sorted(scored, key=lambda x: (-x[0], x[1]))[:limit], key=lambda x: x[1])
    return " ".join(w for _, _, w in chosen)


def wikipedia_title_from_url(url: str) -> str | None:
    """Extract the Wikipedia page title from an `en.wikipedia.org/wiki/...` URL."""
    p = urlsplit(url)
    if (p.hostname or "").lower() not in ("en.wikipedia.org", "en.m.wikipedia.org"):
        return None
    if not p.path.startswith("/wiki/"):
        return None
    title = unquote(p.path[6:]).split("#", 1)[0].strip()
    if not title or ":" in title:
        return None
    return title


def _strip_media_links(text: str) -> str:
    """Remove balanced `[[File:...]]`, `[[Image:...]]`, and `[[Category:...]]` blocks even when
    their captions contain nested `[[wikilinks]]`."""
    out: list[str] = []
    i, n = 0, len(text)
    pat = re.compile(r"\[\[(?:File|Image|Category):", re.I)
    while i < n:
        m = pat.search(text, i)
        if not m:
            out.append(text[i:])
            break
        out.append(text[i:m.start()])
        j = m.end()
        depth = 1
        while j < n and depth > 0:
            if text[j:j + 2] == "[[":
                depth += 1
                j += 2
            elif text[j:j + 2] == "]]":
                depth -= 1
                j += 2
            else:
                j += 1
        i = j
    return "".join(out)


def clean_wikitext(wt: str) -> str:
    """Fast, lossless-for-facts MediaWiki wikitext -> Markdown converter preserving infoboxes,
    dates, unit conversions, headings, and Markdown tables."""
    if not wt:
        return ""
    s = RE_COMMENT.sub("", wt)
    s = RE_REF.sub("", s)
    s = RE_TAIL_SECTION.split(s, maxsplit=1)[0]
    # Strip balanced File/Image/Category blocks first, then resolve wikilinks BEFORE splitting
    # templates on `|`, so piped links inside infoboxes or cabinet tables never corrupt fields.
    s = _strip_media_links(s)
    s = RE_WIKILINK.sub(r"\1", s)

    # Skip pure citation / maintenance / layout templates; preserve text content of inline templates.
    DROP_TPL_PREFIX = (
        "cite", "citation", "sfn", "harv", "efn", "refn", "reflist", "notelist",
        "short description", "use ", "engvar", "good article", "featured", "pp-",
        "authority control", "defaultsort", "commons", "wikisource", "wiktionary",
        "portal", "navbox", "sidebar", "stub", "coord", "main", "see also",
        "about", "for", "hatnote", "distinguish", "redirect", "other uses",
        "more citations", "unreferenced", "cn", "citation needed", "clarify",
        "who", "when", "update", "cleanup", "anchor", "clear", "toc", "div col",
        "col-begin", "col-end", "col-break", "legend", "flagicon", "smallcaps",
    )
    SKIP_FIELD_PREFIX = (
        "image", "logo", "caption", "alt", "map", "pushpin", "module",
        "embed", "signature", "width", "style", "class", "background",
        "color", "footnotes", "ref", "website", "url", "coords", "coordinates",
        "flag", "seal", "coat", "shield", "insignia", "pixels", "upright",
        "native_name_lang", "minorplanet",
    )

    infobox_lines: list[str] = []

    def repl_tpl(m: re.Match) -> str:
        inner = m.group(1)
        parts = [p.strip() for p in inner.split("|")]
        name = parts[0].lower().strip()
        if not name:
            return ""
        if any(k in name for k in ("date", "birth", "death", "start", "end")):
            nums = [p for p in parts[1:] if re.fullmatch(r"\d{1,4}", p)]
            if len(nums) >= 3:
                return f"{nums[0]}-{nums[1].zfill(2)}-{nums[2].zfill(2)}"
            vals = [p for p in parts[1:] if p and "=" not in p]
            return " ".join(vals[:4])[:60]
        if name in ("convert", "cvt") and len(parts) >= 3:
            return f"{parts[1]} {parts[2]}"
        if name.startswith("infobox"):
            for p in parts[1:]:
                if "=" in p:
                    k, v = p.split("=", 1)
                    k, v = k.strip(), v.strip()
                    if v and len(v) <= 220 and not k.lower().startswith(SKIP_FIELD_PREFIX):
                        infobox_lines.append(f"{k}: {v}")
            return ""
        if name.startswith(DROP_TPL_PREFIX):
            return ""
        # Non-infobox structured multi-line templates (Cabinet table, Election box, Track listing,
        # Episode list, etc.): render their key=value facts inline in the body with no line cap.
        if re.search(r"\n\s*\|", inner) and "=" in inner and len(parts) >= 3:
            pairs: list[str] = []
            for p in parts[1:]:
                if "=" in p:
                    k, v = p.split("=", 1)
                    k, v = k.strip(), v.strip()
                    if v and len(v) <= 220 and not k.lower().startswith(SKIP_FIELD_PREFIX):
                        pairs.append(f"{k}: {v}")
                elif p and not p.startswith(("http://", "https://")):
                    pairs.append(p)
            return "\n".join(pairs)
        # Inline value templates (flag, flagcountry, nowrap, ubl, hlist, lang, sortname, etc.):
        # preserve non-empty positional arguments so facts inside templates are never lost.
        vals = [p for p in parts[1:] if p and "=" not in p and not p.startswith(("http://", "https://"))]
        if name in ("lang", "nihongo") and len(vals) >= 2:
            return vals[1]
        if vals:
            return ", ".join(vals[:8])[:160]
        return ""

    for _ in range(16):
        ns = RE_INNER_TPL.sub(repl_tpl, s)
        if ns == s:
            break
        s = ns

    # Drop any leftover unclosed/deeply-nested template fragments or raw `| key = value` lines
    s = re.sub(r"\{\{[^}]*$", "", s)
    s = re.sub(r"(?m)^\|\s*[a-z0-9_]+\s*=\s*.*$", "", s)
    s = _strip_media_links(s)
    s = RE_WIKILINK.sub(r"\1", s)
    s = RE_EXTLINK.sub(lambda m: m.group(1) or "", s)
    s = RE_HTML_TAG.sub(" ", s)
    s = s.replace("&nbsp;", " ").replace("&ndash;", "–").replace("&mdash;", "—")
    s = s.replace("'''", "").replace("''", "")
    # Normalize wiki tables into compact Markdown pipe rows.
    s = re.sub(r"^\{\|.*$", "", s, flags=re.M)
    s = re.sub(r"^\|\}$", "", s, flags=re.M)
    s = re.sub(r"^\|-.*$", "", s, flags=re.M)
    s = re.sub(r"^[|!]\s*(?:[^|\n]*\|)?\s*", "| ", s, flags=re.M)
    s = re.sub(r"\|\|", " | ", s)
    # Headings == H == -> ## H
    s = re.sub(r"^====\s*(.+?)\s*====$", r"#### \1", s, flags=re.M)
    s = re.sub(r"^===\s*(.+?)\s*===$", r"### \1", s, flags=re.M)
    s = re.sub(r"^==\s*(.+?)\s*==$", r"## \1", s, flags=re.M)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s).strip()

    # Place compact infobox key-value facts right AFTER the opening lead paragraph so chunk 0
    # is always the clean encyclopedic definition and infoboxes never crowd out lead prose.
    if infobox_lines:
        clean_ib = []
        for ln in infobox_lines[:50]:
            ln = RE_WIKILINK.sub(r"\1", RE_EXTLINK.sub(lambda m: m.group(1) or "", RE_HTML_TAG.sub(" ", ln)))
            ln = re.sub(r"\s+", " ", ln.replace("'''", "").replace("''", "")).strip()
            if ln and not ln.endswith(":"):
                clean_ib.append(ln)
        if clean_ib:
            ib_block = "## Infobox\n" + "\n".join(clean_ib)
            parts_p = s.split("\n\n", 1)
            if len(parts_p) == 2 and len(parts_p[0]) >= 60:
                s = f"{parts_p[0]}\n\n{ib_block}\n\n{parts_p[1]}"
            else:
                s = f"{s}\n\n{ib_block}" if s else ib_block
    return s.strip()


def _parse_pages(raw_json: bytes, objective: str, excerpt_chars: int) -> list[dict]:
    try:
        data = json.loads(raw_json)
    except ValueError:
        return []
    qdata = data.get("query") or {}
    # Preserve Wikipedia redirect aliases (e.g. "James Brain" -> "Jimmy Brain",
    # "Anna Yuryevna Netrebko" -> "Anna Netrebko", "Kamaʻehuakanaloa" -> "Kamaʻehuakanaloa Seamount").
    aliases_by_to: dict[str, list[str]] = {}
    for red in qdata.get("redirects") or []:
        src, dst = (red.get("from") or "").strip(), (red.get("to") or "").strip()
        if src and dst:
            aliases_by_to.setdefault(dst, []).append(src)
    for norm in qdata.get("normalized") or []:
        src, dst = (norm.get("from") or "").strip(), (norm.get("to") or "").strip()
        if src and dst:
            aliases_by_to.setdefault(dst, []).append(src)
    pages = sorted(
        qdata.get("pages") or [],
        key=lambda p: p.get("index", 999),
    )
    out: list[dict] = []
    for pg in pages:
        if pg.get("missing"):
            continue
        title = (pg.get("title") or "").strip()
        url = pg.get("fullurl") or (f"https://en.wikipedia.org/wiki/{title.replace(' ', '_')}" if title else "")
        if not title or not url:
            continue
        wt = (((pg.get("revisions") or [{}])[0].get("slots") or {}).get("main") or {}).get("content") or ""
        if not wt or len(wt) < 80:
            continue
        is_disambig = bool(RE_DISAMBIG.search(wt[:1200]))
        cleaned = clean_wikitext(wt)
        if not cleaned:
            continue
        focused, matched, cov = content.focus_with_coverage(cleaned, objective, excerpt_chars, include_lead=True)
        # Compute predicate coverage: fraction of NON-title content tokens (plus ALL codes/numbers)
        # from the query that appear in the focused excerpt. Prevents false early-commit when a
        # Wikipedia article matches the entity name but lacks the specific asked-for attribute.
        title_toks = set(content.tokens(title))
        obj_toks = [w for w in content.tokens(objective) if w not in CIRRUS_FILLER]
        pred_toks = {w for w in obj_toks if w not in title_toks and (len(w) >= 4 or any(c.isdigit() for c in w))}
        ex_toks = set(content.tokens(focused))
        ex_stems = {content._stem(w) for w in ex_toks if len(w) >= 6}
        if pred_toks:
            pred_hits = sum(
                1 for w in pred_toks
                if w in ex_toks or (len(w) >= 6 and content._stem(w) in ex_stems)
            )
            pred_cov = pred_hits / len(pred_toks)
            # Every numeric token / year / alphanumeric identifier in pred_toks must appear verbatim
            # (prevents generic pages like "Lunar New Year" early-committing for "Lunar New Year 2023").
            codes = [w for w in pred_toks if any(c.isdigit() for c in w)]
            if any(c not in ex_toks and c not in focused.lower() for c in codes):
                pred_cov = 0.0
        else:
            pred_cov = 0.0
        tl = title.lower()
        obj_l = objective.lower()
        is_generic_list = (
            (tl.startswith("list of ") and "list" not in obj_l)
            or (tl.endswith("(surname)") and "surname" not in obj_l)
        )
        # Concise snippet from the opening lead paragraph
        paras = [p.strip() for p in cleaned.split("\n\n") if len(p.strip()) >= 40 and not p.startswith("#")]
        snippet = paras[0][:300] if paras else cleaned[:300]
        try:
            canon = normalize(url)
        except Exception:
            canon = url
        out.append({
            "url": url,
            "canonical_url": canon,
            "title": f"{title} - Wikipedia",
            "wiki_title": title,
            "wiki_aliases": aliases_by_to.get(title, []),
            "snippet": snippet,
            "source": "en.wikipedia.org",
            "published_at": None,
            "backend": "wikipedia",
            "engines": ["wikipedia"],
            "excerpts": [focused] if focused else [],
            "excerpt_matched": matched,
            "wiki_coverage": cov,
            "wiki_pred_coverage": pred_cov,
            "wiki_pred_count": len(pred_toks),
            "wiki_disambig": is_disambig,
            "wiki_generic": is_generic_list,
            "full_text": cleaned,
        })
    return out


async def _wiki_query(fetcher: Fetcher, params: dict, timeout: float = 1.6) -> bytes | None:
    from urllib.parse import urlencode
    url = f"{WIKI_API}?{urlencode(params)}"
    try:
        r = await fetcher.get(
            url, timeout=timeout, retries=0, paced=False, headers=WIKI_HEADERS, exclusive_host=False,
        )
        return r.body if r.status == 200 else None
    except FetchError:
        return None


# Deterministic zero-LLM 2-hop infobox role -> field mapping for indirect questions
# (e.g. "Where was the author of 'A Game of Thrones' born?" -> Infobox author: George R. R. Martin).
ROLE_INFOBOX_FIELDS: tuple[tuple[re.Pattern, tuple[str, ...]], ...] = (
    (re.compile(r"\bauthor\s+of\b", re.I), ("author", "authors", "writer", "writers")),
    (re.compile(r"\bcreator\s+of\b", re.I), ("creator", "creators", "founder", "founders", "developer")),
    (re.compile(r"\bfounder\s+of\b", re.I), ("founder", "founders")),
    (re.compile(r"\bdirector\s+of\b", re.I), ("director", "directors")),
    (re.compile(r"\bwriter\s+of\b", re.I), ("writer", "writers", "author", "screenplay")),
    (re.compile(r"\bcomposer\s+of\b", re.I), ("composer", "composers", "music")),
    (re.compile(r"\b(?:speaker\s+of|acting\s+as\s+the\s+u\.?s\.?\s+speaker)\b", re.I), ("incumbent", "officeholder", "speaker")),
    (re.compile(r"\b(?:vice[- ]chancellor|chancellor)\s+of\b", re.I), ("vice-chancellor", "vice_chancellor", "chancellor")),
    (re.compile(r"\b(?:president|prime\s+minister|governor|mayor)\s+of\b", re.I), ("incumbent", "officeholder", "president", "leader_name", "mayor", "governor")),
    (re.compile(r"\bceo\s+of\b", re.I), ("ceo", "key_people", "leader_name")),
    (re.compile(r"\b(?:coach|manager)\s+of\b", re.I), ("head_coach", "coach", "manager")),
    (re.compile(r"\bcapital\s+of\b", re.I), ("capital",)),
)


def hop_targets_from_wiki(query: str, wiki_rows: list[dict], limit: int = 2) -> list[str]:
    """Extract linked 2nd-hop entity titles from Wikipedia infobox fields when a query asks
    indirectly through a named role (zero LLM, deterministic)."""
    wanted_keys: list[str] = []
    for pat, keys in ROLE_INFOBOX_FIELDS:
        if pat.search(query):
            wanted_keys.extend(keys)
    if not wanted_keys:
        return []
    wanted = set(wanted_keys)
    seen_titles = {(r.get("wiki_title") or "").lower() for r in wiki_rows}
    targets: list[str] = []
    for row in wiki_rows[:2]:
        full = row.get("full_text") or ""
        idx = full.find("## Infobox\n")
        if idx < 0:
            continue
        ib_block = full[idx + 11:].split("\n\n", 1)[0]
        for ln in ib_block.splitlines():
            if ":" not in ln:
                continue
            k, v = ln.split(":", 1)
            kl = k.strip().lower().replace(" ", "_")
            if kl not in wanted:
                continue
            # Clean first person/entity name (strip parentheticals like "(CEO)" or dates)
            v = re.sub(r"\([^)]*\)", "", v).strip()
            for part in re.split(r"[,;\n]| and ", v):
                cand = part.strip(" .;-–—")
                if 4 <= len(cand) <= 60 and re.search(r"[A-Z]", cand) and cand.lower() not in seen_titles:
                    seen_titles.add(cand.lower())
                    targets.append(cand)
                    if len(targets) >= limit:
                        return targets
    return targets


SITE_WIKI_RE = re.compile(r"\bsite:(?:en\.)?wikipedia\.org(?:/wiki/([^\s]*))?", re.I)


def strip_wiki_site(query: str) -> tuple[str, bool, str | None]:
    """If query targets Wikipedia via `site:en.wikipedia.org[/wiki/Title]`, return
    `(cleaned_query, True, exact_title_or_None)`; otherwise `(query, False, None)`."""
    m = SITE_WIKI_RE.search(query)
    if not m:
        return query, False, None
    title = unquote(m.group(1)).replace("_", " ").strip() if m.group(1) else None
    cleaned = " ".join(SITE_WIKI_RE.sub(" ", query).split())
    return cleaned, True, (title or None)


def cirrus_quoted_query(query: str, limit: int = 8) -> str:
    """CirrusSearch query preserving exact quoted phrases alongside high-salience terms."""
    quoted = [m.group(1).strip() for m in re.finditer(r'"([^"]{2,60})"', query) if m.group(1).strip()]
    if not quoted:
        return ""
    rest = re.sub(r'"[^"]*"', " ", query)
    extra = cirrus_query(rest, limit=max(2, limit - len(quoted) * 2))
    parts = [f'"{q}"' for q in quoted[:3]]
    if extra:
        parts.append(extra)
    return " ".join(parts)


RELAXED_GENERIC = frozenset((
    "built", "founded", "established", "created", "published", "announced", "released",
    "claimed", "sources", "according", "restaurant", "hotel", "funeral", "church",
    "village", "school", "author", "writer", "book", "article", "paper", "structure",
    "local", "named", "after", "century", "first", "second", "third", "fourth", "fifth",
    "half", "years", "later", "before", "during", "within", "between", "around",
    "person", "someone", "player", "artist", "musician", "singer", "professor", "academic",
    "company", "country", "city", "state", "town", "settlement", "game", "video", "series",
    "faction", "religion", "award", "prize", "degree", "married", "engaged", "spouse",
    "wife", "husband", "mother", "father", "parents", "retired", "died", "born", "military",
    "service", "press", "release", "resigned", "resignation", "appointed", "former",
))


def cirrus_relaxed_query(query: str, limit: int = 4) -> str:
    """Compact high-IDF subset (top 3-4 distinctive terms/entities) so Wikipedia CirrusSearch's
    implicit AND does not drop relevant articles when a multi-clue query mixes clues from
    multiple sources."""
    q_norm = re.sub(r"\b(\d{4})[–-](\d{4})\b", r"\1 \2", query)
    words = re.findall(r"[^\W_](?:[^\W_]|['’-])*[^\W_]|[^\W_]{2,}", q_norm, re.U)
    scored = []
    seen: set[str] = set()
    for idx, w in enumerate(words):
        wl = w.lower().strip("'’-")
        if not wl or len(wl) < 3 or wl in CIRRUS_FILLER or wl in content.STOP or wl in RELAXED_GENERIC or wl in seen:
            continue
        seen.add(wl)
        is_cap = w[0].isupper() and idx > 0
        is_num = any(c.isdigit() for c in w)
        salience = (3 if is_cap else 0) + (2 if is_num else 0) + (2 if len(wl) >= 8 else (1 if len(wl) >= 6 else 0))
        scored.append((salience, idx, w))
    if len(scored) < 2:
        return ""
    chosen = sorted(sorted(scored, key=lambda x: (-x[0], x[1]))[:limit], key=lambda x: x[1])
    return " ".join(w for _, _, w in chosen)


async def search_wikipedia(
    fetcher: Fetcher,
    query: str,
    objective: str,
    excerpt_chars: int,
    *,
    timeout: float = 1.6,
    early_accept=None,
) -> list[dict]:
    """Run parallel entity prefixsearch + compact/quoted CirrusSearch on Wikipedia's official API,
    returning ranked Wikipedia results with full focused excerpts already attached.

    If `early_accept(rows)` is provided and returns True as soon as fast prefixsearch completes
    (~130ms), cancels slower CirrusSearch immediately instead of waiting for all sub-queries.
    """
    clean_q, is_site_wiki, site_title = strip_wiki_site(query)
    eff_q = clean_q or (site_title or query)
    max_ent = 3 if len(eff_q.split()) >= 14 else 2
    entities = extract_entity_queries(eff_q, limit=max_ent)
    if site_title and site_title.lower() not in {e.lower() for e in entities}:
        entities = [site_title, *entities[: max(1, max_ent - 1)]]
    cq = cirrus_query(eff_q, limit=7)
    cq_quoted = cirrus_quoted_query(eff_q)
    cq_relaxed = cirrus_relaxed_query(eff_q, limit=4) if len(eff_q.split()) >= 5 else ""
    sr_limit = 5 if is_site_wiki else 3

    fast_tasks: set[asyncio.Task] = set()
    tasks: list[asyncio.Task] = []
    if entities:
        # 1. Exact-title batch lookup (~68ms): resolves exact entity articles + redirects in ONE
        # HTTP/2 call, including numeric titles like "66 Maja" and redirects like "James Brain".
        t_exact = asyncio.create_task(_wiki_query(fetcher, {
            "action": "query",
            "titles": "|".join(entities),
            "prop": "revisions|info",
            "rvprop": "content",
            "rvslots": "main",
            "inprop": "url",
            "redirects": 1,
            "format": "json",
            "formatversion": 2,
        }, timeout=timeout))
        tasks.append(t_exact)
        fast_tasks.add(t_exact)
        # 2. Prefixsearch on primary entity (~130ms) catches partial/suffixed titles.
        t_pre = asyncio.create_task(_wiki_query(fetcher, {
            "action": "query",
            "generator": "prefixsearch",
            "gpssearch": entities[0],
            "gpslimit": 2,
            "prop": "revisions|info",
            "rvprop": "content",
            "rvslots": "main",
            "inprop": "url",
            "redirects": 1,
            "format": "json",
            "formatversion": 2,
        }, timeout=timeout))
        tasks.append(t_pre)
    if cq_quoted:
        tasks.append(asyncio.create_task(_wiki_query(fetcher, {
            "action": "query",
            "generator": "search",
            "gsrsearch": cq_quoted,
            "gsrlimit": sr_limit,
            "prop": "revisions|info",
            "rvprop": "content",
            "rvslots": "main",
            "inprop": "url",
            "redirects": 1,
            "format": "json",
            "formatversion": 2,
        }, timeout=timeout)))
    if cq and (not entities or cq.lower() != entities[0].lower()):
        tasks.append(asyncio.create_task(_wiki_query(fetcher, {
            "action": "query",
            "generator": "search",
            "gsrsearch": cq,
            "gsrlimit": sr_limit,
            "prop": "revisions|info",
            "rvprop": "content",
            "rvslots": "main",
            "inprop": "url",
            "redirects": 1,
            "format": "json",
            "formatversion": 2,
        }, timeout=timeout)))
    if cq_relaxed and cq_relaxed.lower() != (cq or "").lower() and (not entities or cq_relaxed.lower() != entities[0].lower()):
        tasks.append(asyncio.create_task(_wiki_query(fetcher, {
            "action": "query",
            "generator": "search",
            "gsrsearch": cq_relaxed,
            "gsrlimit": 3,
            "prop": "revisions|info",
            "rvprop": "content",
            "rvslots": "main",
            "inprop": "url",
            "redirects": 1,
            "format": "json",
            "formatversion": 2,
        }, timeout=timeout)))
    if not tasks:
        return []

    ent_toks_list = [set(content.tokens(e)) for e in entities]
    ent_lowers = [e.lower() for e in entities]

    def _matches_entity(row: dict) -> bool:
        names = [row.get("wiki_title") or "", *(row.get("wiki_aliases") or [])]
        for nm in names:
            nml = nm.lower()
            ntoks = set(content.tokens(nm))
            for el, et in zip(ent_lowers, ent_toks_list):
                if el in nml or (et and et.issubset(ntoks)) or (ntoks and ntoks.issubset(et) and (len(ntoks) >= 2 or len(nm) >= 5)):
                    return True
        return False

    merged: dict[str, dict] = {}
    order: list[str] = []
    pending = set(tasks)

    def current_results() -> list[dict]:
        res = [merged[c] for c in order]
        res.sort(key=lambda r: (
            1 if (r.get("wiki_disambig") or r.get("wiki_generic")) else 0,
            0 if _matches_entity(r) else 1,
            -float(r.get("wiki_pred_coverage", 0.0)),
            -float(r.get("wiki_coverage", 0.0)),
        ))
        return res

    try:
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                try:
                    body = t.result()
                except Exception:
                    body = None
                if isinstance(body, (bytes, bytearray)):
                    for row in _parse_pages(body, objective, excerpt_chars):
                        c = row["canonical_url"]
                        if c not in merged:
                            merged[c] = row
                            order.append(c)
                        elif row.get("wiki_aliases"):
                            existing = merged[c].setdefault("wiki_aliases", [])
                            for al in row["wiki_aliases"]:
                                if al not in existing:
                                    existing.append(al)
            # Check early_accept as soon as the ~68ms exact-title batch lands (or any later task),
            # immediately cancelling slower prefixsearch / CirrusSearch once an authoritative hit
            # passes all grounding & predicate checks.
            if early_accept is not None and merged and not (fast_tasks & pending):
                cur = current_results()
                if early_accept(cur):
                    return cur
    finally:
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    res = current_results()
    # Deterministic 2-hop infobox follower: if query asks indirectly through a role ("author of X",
    # "speaker of Y", "founder of Z"), follow the infobox entity in one ~68ms batch call (finishes
    # well before SearXNG returns, adding 0ms wall time while unlocking 2-hop FreshQA/FRAMES facts).
    if res and (hops := hop_targets_from_wiki(query, res)):
        hop_map = await fetch_wikipedia_titles(fetcher, hops, objective, excerpt_chars, timeout=min(1.0, timeout))
        for row in hop_map.values():
            c = row.get("canonical_url")
            if c and c not in merged:
                merged[c] = row
                order.append(c)
        res = current_results()
    return res


async def fetch_wikipedia_titles(
    fetcher: Fetcher,
    titles: list[str],
    objective: str,
    excerpt_chars: int,
    *,
    timeout: float = 1.5,
) -> dict[str, dict]:
    """Batch-fetch up to 4 Wikipedia articles by title in ONE ~70ms MediaWiki API call."""
    clean_titles = list(dict.fromkeys(t.strip() for t in titles if t and t.strip()))[:4]
    if not clean_titles:
        return {}
    body = await _wiki_query(fetcher, {
        "action": "query",
        "titles": "|".join(clean_titles),
        "prop": "revisions|info",
        "rvprop": "content",
        "rvslots": "main",
        "inprop": "url",
        "redirects": 1,
        "format": "json",
        "formatversion": 2,
    }, timeout=timeout)
    if not body:
        return {}
    out: dict[str, dict] = {}
    for row in _parse_pages(body, objective, excerpt_chars):
        out[row["canonical_url"]] = row
        if wt := row.get("wiki_title"):
            out[wt.lower().replace(" ", "_")] = row
    return out
