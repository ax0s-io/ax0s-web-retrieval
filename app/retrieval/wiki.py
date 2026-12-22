"""Official Wikipedia MediaWiki API fast-path: entity extraction, prefix/Cirrus search,
batch article fetch, and fast wikitext-to-Markdown conversion preserving infoboxes and tables.

Uses public MediaWiki JSON API endpoints over the shared Fetcher (through Smokescreen egress
proxy, reusing persistent HTTP/2 connections). Zero LLM, zero scraping, $0 self-hosted.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import unicodedata
from urllib.parse import parse_qs, unquote, urlsplit

from . import content
from .net import FetchError, Fetcher, retry_after_seconds
from .search import WORD_TOKEN, _ranked_keywords
from .urls import normalize

WIKI_API = "https://en.wikipedia.org/w/api.php"
WIKI_APIS = {"en": WIKI_API, "simple": "https://simple.wikipedia.org/w/api.php"}
VISIBLE_TITLES = 6
WIKI_HEADERS = {
    "User-Agent": "ax0s-web-retrieval/0.2.1 (https://github.com/chrisblaschke/ax0s-web-retrieval)",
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
REF_START = r"""<ref\b(?>=\s*(?:"[^"<]*"|'[^'<]*')|[^<>])*"""
RE_REF_REUSE = re.compile(REF_START + r"/\s*>", re.I)
RE_REF = re.compile(REF_START + r">.*?</ref\s*>", re.I | re.S)
RE_REF_REUSE_LOOSE = re.compile(r"<ref\b[^>]*/\s*>", re.I)
RE_REF_LOOSE = re.compile(r"<ref\b[^>]*>.*?</ref\s*>", re.I | re.S)
RE_TABLE = re.compile(r"^[ \t]*\{\|[^\n]*\n(.*?)^[ \t]*\|\}", re.M | re.S)
CELL_ATTR = (
    r"(?:style|class|align|colspan|rowspan|scope|width|data-[\w-]+|bg(?:color)?|valign)"
    r"""\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'|]+)"""
)
RE_CELL_ATTRS = re.compile(rf"^{CELL_ATTR}(?:\s+{CELL_ATTR})*\s*\|", re.I)

RE_WIKILINK = re.compile(r"\[\[(?:[^|\]]*\|)?([^\]]+)\]\]")
RE_EXTLINK = re.compile(r"\[https?://\S+\s+([^\]]+)\]|\[https?://\S+\]")
RE_HTML_TAG = re.compile(
    r"</?(?:span|div|small|sup|sub|br|nowiki|center|font|abbr|cite|blockquote|code|pre|s|u|b|i|p)\b[^>]*>",
    re.I,
)
RE_INNER_TPL = re.compile(r"\{\{([^{}]*)\}\}")
RE_NUMBERED_LIST = re.compile(r"(?m)^#+(?![#:;*]|REDIRECT\b)[^\n]*(?:\n#+(?![#:;*])[^\n]*)*")
RE_TAIL_SECTION = re.compile(
    r"(?:\A|\n)==\s*(?:References|External links|Further reading|Notes|Sources|See also|Bibliography)\s*==",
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


# Search-only spans accept Unicode surnames and numbered titles. Leave the
# conservative entity detector used by early acceptance and graph traversal alone.
_ARTICLE_TOKEN = r"(?:(?:\d{1,3}\s+)?[A-ZÀ-ÖØ-Ý][\w.-]*(?:['’ʻ]\w+)*|\d{4}(?:[–-]\d{2,4})?)"
_ARTICLE_SPAN = re.compile(rf"\b{_ARTICLE_TOKEN}(?:(?<!['’]s)\s+(?:{CONN}\s+){{0,2}}{_ARTICLE_TOKEN})*(?:\s+\d{{1,2}})?\b")
_ARTICLE_FILLER = frozenset({"within", "each", "please", "using", "original", "my", "her", "his", "plus", "minus"})
_CALENDAR = re.compile(
    r"(?:\d{1,2}(?:st|nd|rd|th)? )?(?:January|February|March|April|May|June|July|August|September|October|November|December)"
    r"(?: \d{1,4})?"
)


def extract_entity_queries(query: str, limit: int = 3, *, article_search: bool = False) -> list[str]:
    """Deterministically extract crisp proper-noun / quoted-title entity spans from a query."""
    cands: list[str] = []
    seen: set[str] = set()

    def add(s: str, *, literal=False) -> None:
        s = re.sub(r"\s+", " ", s).strip(" ,.;:?!'\"()-")
        if not literal:
            s = re.sub(r"['’]s$", "", s).strip()
        if len(s) < 3:
            return
        parts = s.split()
        while not literal and parts and parts[0].lower() in STOP_START_LOWER and len(parts) > 1:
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
            add(val, literal=article_search)

    spans = []
    for m in (_ARTICLE_SPAN if article_search else PROPER_SPAN_RE).finditer(query):
        raw = m.group(0)
        if article_search and (_CALENDAR.fullmatch(raw) or raw.lower() in _ARTICLE_FILLER):
            continue
        if m.start() == 0 and raw.split()[0] in STOP_START:
            rest = " ".join(raw.split()[1:])
            if rest:
                spans.append((len(rest.split()), len(rest), m.start(), rest))
        else:
            spans.append((len(raw.split()), len(raw), m.start(), raw))

    for _, _, _, sp in sorted(spans, key=lambda x: (-x[0], -x[1], x[2])):
        add(sp)
    if article_search:
        # A relation can glue two independent titles together. Keep the full
        # name first, but offer its components before speculative binomials.
        for name in cands[:limit]:
            if len(name.split()) >= 5:
                for part in reversed(re.split(r" (?:of the|for) ", name)):
                    add(part)
    # Binomial scientific / technical terms ("Anisotenes cacotechna", "Escherichia coli"):
    # if a single capitalized word is followed by a rare lowercase epithet, include the pair.
    for m in re.finditer(r"\b([A-Z][a-z]{3,})\s+([a-z]{4,})\b", query):
        g, sp = m.group(1), m.group(2)
        if article_search and (g not in cands or sp in _ARTICLE_FILLER or sp in RELAXED_GENERIC):
            continue
        if g not in STOP_START and sp not in content.STOP and sp not in CIRRUS_FILLER:
            if not any(f"{g} {sp}".lower() == c.lower() for c in cands):
                add(f"{g} {sp}")
    return cands[:limit]


def _cirrus_text(query: str) -> str:
    # Split hyphenated year ranges ("1818-1880" -> "1818 1880") so CirrusSearch matches en-dash ranges.
    return re.sub(r"\b(\d{4})[–-](\d{4})\b", r"\1 \2", query)


_ANCHOR = re.compile(WORD_TOKEN.pattern + r"|\b\d\b")
_ORDINALS = frozenset(("first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth"))


def cirrus_query(query: str, limit: int = 7, *, names: frozenset[str] = frozenset()) -> str:
    """One short AND query. Keep numeric anchors and names, in source order."""
    ranked = []
    seen = set()
    for i, word in enumerate(_ANCHOR.findall(_cirrus_text(query))):
        key = word.lower().strip("'’-")
        if key in seen:
            continue
        numeric = any(c.isdigit() for c in word)
        if numeric:
            weight = 5 if any(c.isalpha() for c in word) else 4
        elif word in names or key in _ORDINALS or _CALENDAR.fullmatch(word):
            weight = 3
        elif key in content.STOP or key in CIRRUS_FILLER or key in _ARTICLE_FILLER:
            continue
        else:
            weight = 2 if word[0].isupper() else int(len(word) >= 6)
        seen.add(key)
        ranked.append((-weight, i, word))
    return " ".join(word for _, _, word in sorted(sorted(ranked)[:limit], key=lambda item: item[1]))


def wiki_project(url: str) -> str | None:
    host = urlsplit(url).hostname
    if host in ("en.wikipedia.org", "en.m.wikipedia.org"):
        return "en"
    if host in ("simple.wikipedia.org", "simple.m.wikipedia.org"):
        return "simple"
    return None


def wikipedia_title_from_url(url: str) -> str | None:
    """Only current article views. Templates need rendered HTML, not raw template code."""
    p = urlsplit(url)
    if not wiki_project(url) or not p.path.startswith("/wiki/"):
        return None
    if p.query and {"oldid", "diff", "action", "redirect"} & parse_qs(p.query, keep_blank_values=True).keys():
        return None
    title = unquote(p.path[6:]).strip()
    if not title or re.search(r"[:|#\\\x00-\x1f]", title):
        return None
    return title


def article_key(project: str, title: str) -> str:
    # MediaWiki uppercases the first character only. US and Us can be different articles.
    name = unicodedata.normalize("NFC", "_".join(title.replace("_", " ").split()))
    return f"{project}:{name[:1].upper()}{name[1:]}"


def index_articles(out: dict, rows: list[dict]) -> None:
    for row in rows:
        url = row.get("canonical_url") or row.get("url") or ""
        if not (project := wiki_project(url)):
            continue
        out[url] = row
        for name in _wiki_names(row):
            if name:
                out[article_key(project, name)] = row
                if project == "en":  # Preserve the public batch map's lowercase lookup.
                    out.setdefault(name.lower().replace(" ", "_"), row)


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


def _wiki_table(match: re.Match) -> str:
    """Join physical lines into rows before emitting a separate Markdown table paragraph."""
    rows: list[list[str]] = []
    caption = ""
    has_header = False
    for block in re.split(r"(?m)^[ \t]*\|-[^\n]*", match[1]):
        row: list[str] = []
        header = True
        for line in block.splitlines():
            line = line.strip()
            if line.startswith("|+"):
                caption = RE_CELL_ATTRS.sub("", line[2:].strip()).strip()
            elif line.startswith(("!", "|")):
                if line.startswith("!"):
                    cells = re.split(r"!!|\|\|", line[1:])
                else:
                    header = False
                    cells = line[1:].split("||")
                row.extend(RE_CELL_ATTRS.sub("", cell.strip()).strip() for cell in cells)
            elif line and row:
                row[-1] = f"{row[-1]} {line}".strip()
        if row:
            if not rows:
                has_header = header
            rows.append(row)

    prefix = f"\n\n{caption}\n\n" if caption else "\n\n"
    if not rows:
        return prefix
    # Markdown takes its column count from the header. Never promote data to a repeated header.
    width = max(map(len, rows))
    if not has_header:
        rows.insert(0, [])
    rows[0].extend([""] * (width - len(rows[0])))
    rows.insert(1, ["---"] * width)
    lines = ["| " + " | ".join(cell.replace("|", r"\|") for cell in row) + " |" for row in rows]
    return prefix + "\n".join(lines) + "\n\n"


def _numbered_list(match: re.Match) -> str:
    """Give each MediaWiki # item a stable position before splitting into excerpts."""
    counts: list[int] = []
    lines = []
    for line in match[0].split("\n"):
        item = line.lstrip("#")
        depth = len(line) - len(item)
        del counts[depth:]
        counts.extend([0] * (depth - len(counts)))
        counts[-1] += 1
        lines.append(f"{'   ' * (depth - 1)}{counts[-1]}. {item.strip()}")
    return "\n".join(lines)


def _compact_value(value: str, limit: int = 600) -> str:
    """Keep complete facts where possible, including a useful prefix of oversized fields."""
    if len(value) <= limit:
        return value
    prefix = value[:limit - 1]
    cut = max(prefix.rfind(sep) for sep in (", ", "; ", ". "))
    if cut < 0:
        cut = prefix.rfind(" ")
    return (prefix[:cut] if cut > 0 else prefix).rstrip() + "…"


def _article_body(wt: str) -> str:
    """Drop citations and media once, while article links still have their destinations."""
    s = RE_COMMENT.sub("", wt)
    # A reused citation must not pair with a later citation's closing tag.
    s = RE_REF_REUSE.sub("", s)
    s = RE_REF.sub("", s)
    s = RE_REF_REUSE_LOOSE.sub("", s)
    s = RE_REF_LOOSE.sub("", s)
    s = RE_TAIL_SECTION.split(s, maxsplit=1)[0]
    # Strip balanced File/Image/Category blocks first, then resolve wikilinks BEFORE splitting
    # templates on `|`, so piped links inside infoboxes or cabinet tables never corrupt fields.
    return _strip_media_links(s)


# Match whole links before interpreting pipes, punctuation or braces as row boundaries.
RE_LINK_PART = re.compile(
    r"\[\[([^\[\]|\n]+)(?:\|([^\[\]\n]*))?\]\]"
    r"|\{\{\s*infobox(?=[\s_|}])|\{\{|\}\}|\|[ \t]*(\w[\w .()-]*)="
    r"|^[ \t]*(?:\{\||\|-|\|\})[^\n]*|\n|(?<=[.!?])[ \t]+",
    re.I | re.M,
)
RE_NON_ARTICLE = re.compile(
    r"^(?:file|image|category|wikipedia|wp|help|template|special|talk|user|portal|module|draft|media)\s*:",
    re.I,
)


def extract_wikitext_links(wikitext: str, *, max_links: int = 120) -> list[dict]:
    """Keep article titles and the sentence, infobox field or table row containing each link."""
    return _body_links(_article_body(wikitext), max_links)


def _body_links(body: str, max_links: int = 120) -> list[dict]:
    if max_links <= 0 or "[[" not in body:
        return []
    links: list[dict] = []
    start = first = depth = box = 0
    field = ""
    table = False

    def finish(end: int) -> None:
        nonlocal first
        if first == len(links):
            return
        line = RE_WIKILINK.sub(r"\1", body[start:end]).replace("_", " ")
        line = RE_EXTLINK.sub(lambda m: m[1] or "", line)
        line = RE_HTML_TAG.sub(" ", line).replace("''", "")
        for _ in range(4):
            if "{{" not in line:
                break
            line = RE_INNER_TPL.sub(lambda m: ", ".join(m[1].split("|")[1:]), line)
        if table:
            cells = re.split(r"\n[ \t]*[!|]|\|\||!!", line.strip().lstrip("!|"))
            line = "| " + " | ".join(RE_CELL_ATTRS.sub("", c.strip()) for c in cells) + " |"
        elif box and field:
            line = f"{field}: {line.strip()}"
        context = " ".join(line.split())
        for link in links[first:]:
            link["context"] = context
        first = len(links)

    for m in RE_LINK_PART.finditer(body):
        if m[1] is not None:
            if len(links) < max_links:
                dest = m[1].partition("#")[0].replace("_", " ").strip().lstrip(":").strip()
                if dest and not RE_NON_ARTICLE.match(dest):
                    display = (m[2] or dest).replace("''", "").strip()
                    links.append({"dest": dest, "display": display, "in_infobox": bool(box)})
            continue
        part = m[0].strip()
        if part.startswith("{{"):
            depth += 1
            if part == "{{" or box:
                continue
            finish(m.start())
            box = depth
        elif part == "}}":
            depth = max(0, depth - 1)
            if not box or depth >= box:
                continue
            finish(m.start())
            box, field = 0, ""
        elif m[3]:
            if not box or depth != box:
                continue
            finish(m.start())
            field = m[3].strip().replace("_", " ")
        elif part.startswith(("{|", "|-", "|}")):
            finish(m.start())
            table = not part.startswith("|}")
        elif box or table:
            continue
        else:
            finish(m.start())
        if len(links) >= max_links:
            break
        start = m.end()
    else:
        finish(len(body))
    return links


def clean_wikitext(wt: str) -> str:
    """Fast, lossless-for-facts MediaWiki wikitext -> Markdown converter preserving infoboxes,
    dates, unit conversions, headings, and Markdown tables."""
    return _clean_body(_article_body(wt)) if wt else ""


def _clean_body(s: str) -> str:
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

    infobox_lines: list[tuple[str, str]] = []

    def repl_tpl(m: re.Match) -> str:
        inner = m.group(1)
        parts = [p.strip() for p in inner.split("|")]
        name = parts[0].lower().strip()
        if not name:
            return ""
        if name in ("ordinal", "ord") and len(parts) > 1 and re.fullmatch(r"\d{1,9}", parts[1]):
            n = int(parts[1])
            suffix = "th" if 11 <= n % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
            return f"{n}{suffix}"
        if any(k in name for k in ("date", "birth", "death", "start", "end")):
            nums = [p for p in parts[1:] if re.fullmatch(r"\d{1,4}", p)]
            if len(nums) >= 3:
                return f"{nums[0]}-{nums[1].zfill(2)}-{nums[2].zfill(2)}"
            vals = [p for p in parts[1:] if p and "=" not in p]
            return " ".join(vals[:4])[:60]
        if name in ("convert", "cvt") and len(parts) >= 3:
            if len(parts) >= 5 and parts[2].lower() in ("to", "-", "–", "&ndash;", "and", "by", "x"):
                return " ".join(parts[1:5])
            return f"{parts[1]} {parts[2]}"
        if name.startswith("infobox"):
            for p in parts[1:]:
                if "=" in p:
                    k, v = p.split("=", 1)
                    k, v = k.strip(), v.strip()
                    if v and not k.lower().startswith(SKIP_FIELD_PREFIX):
                        infobox_lines.append((k, v))
            return ""
        if name.startswith(DROP_TPL_PREFIX):
            return ""
        if name in ("hlist", "horizontal list", "ubl", "unbulleted list", "flatlist", "ordered list"):
            # Explicit positions can be out of order. Layout arguments do not consume a slot.
            entries: dict[int, str] = {}
            position = start = 1
            for part in parts[1:]:
                key, sep, value = part.partition("=")
                if not sep:
                    entries[position] = part
                    position += 1
                elif re.fullmatch(r"[1-9]\d?", key.strip()):
                    entries[int(key)] = value.strip()
                elif key.strip() == "start" and re.fullmatch(r"\d{1,9}", value.strip()):
                    start = int(value)
            items = [v for _, v in sorted(entries.items()) if v and not v.startswith(("http://", "https://"))][:24]
            if name == "ordered list":
                return "\n".join(f"{i}. {v}" for i, v in enumerate(items, start))
            return _compact_value(", ".join(items), 1200)
        # Non-infobox structured multi-line templates (Cabinet table, Election box, Track listing,
        # Episode list, etc.): render their key=value facts inline in the body with no line cap.
        if re.search(r"\n\s*\|", inner) and "=" in inner and len(parts) >= 3:
            pairs: list[str] = []
            for p in parts[1:]:
                if "=" in p:
                    k, v = p.split("=", 1)
                    k, v = k.strip(), v.strip()
                    if v and not k.lower().startswith(SKIP_FIELD_PREFIX):
                        pairs.append(f"{k}: {_compact_value(v)}")
                elif p and not p.startswith(("http://", "https://")):
                    pairs.append(p)
            return "\n".join(pairs)
        # Inline value templates (flag, flagcountry, nowrap, ubl, hlist, lang, sortname, etc.):
        # preserve non-empty positional arguments so facts inside templates are never lost.
        vals = [p for p in parts[1:] if p and "=" not in p and not p.startswith(("http://", "https://"))]
        if name in ("lang", "nihongo") and len(vals) >= 2:
            return vals[1]
        if vals:
            return _compact_value(", ".join(vals[:24]), 1200)
        return ""

    for _ in range(16):
        ns = RE_INNER_TPL.sub(repl_tpl, s)
        if ns == s:
            break
        s = ns

    # Drop any leftover unclosed/deeply-nested template fragments.
    s = re.sub(r"\{\{[^}]*$", "", s)
    s = _strip_media_links(s)
    s = RE_WIKILINK.sub(r"\1", s)
    s = RE_EXTLINK.sub(lambda m: m.group(1) or "", s)
    s = RE_HTML_TAG.sub(" ", s)
    s = s.replace("&nbsp;", " ").replace("&ndash;", "–").replace("&mdash;", "—")
    s = s.replace("'''", "").replace("''", "")
    # Attributed cells look like template fields until the table has been rendered.
    s = RE_TABLE.sub(_wiki_table, s)
    s = re.sub(r"(?m)^[ \t]*(?:\{\|[^\n]*|\|\}|\|-.*)$", "", s)
    s = re.sub(r"(?m)^\|[ \t]*[a-z0-9_]+[ \t]*=[^|\n]*$", "", s)
    s = re.sub(r"[ \t]+", " ", s)
    s = RE_NUMBERED_LIST.sub(_numbered_list, s)
    # Headings == H == -> ## H
    s = re.sub(r"^====\s*(.+?)\s*====$", r"#### \1", s, flags=re.M)
    s = re.sub(r"^===\s*(.+?)\s*===$", r"### \1", s, flags=re.M)
    s = re.sub(r"^==\s*(.+?)\s*==$", r"## \1", s, flags=re.M)
    s = re.sub(r"\n{3,}", "\n\n", s).strip()

    # Place compact infobox key-value facts right AFTER the opening lead paragraph so chunk 0
    # is always the clean encyclopedic definition and infoboxes never crowd out lead prose.
    if infobox_lines:
        clean_ib = []
        for key, ln in infobox_lines[:50]:
            ln = RE_WIKILINK.sub(r"\1", RE_EXTLINK.sub(lambda m: m.group(1) or "", RE_HTML_TAG.sub(" ", ln)))
            ln = re.sub(r"\s+", " ", ln.replace("'''", "").replace("''", "")).strip()
            if ln:
                clean_ib.append(f"{key}: {_compact_value(ln)}")
        if clean_ib:
            ib_block = "## Infobox\n" + "\n".join(clean_ib)
            parts_p = s.split("\n\n", 1)
            if len(parts_p) == 2 and len(parts_p[0]) >= 60:
                s = f"{parts_p[0]}\n\n{ib_block}\n\n{parts_p[1]}"
            else:
                s = f"{s}\n\n{ib_block}" if s else ib_block
    return s.strip()


def _title_key(title: str) -> str:
    return " ".join(title.partition("#")[0].replace("_", " ").casefold().split())


def _parse_pages(
    raw_json: bytes, objective: str, excerpt_chars: int, *, objectives: dict[str, str] | None = None,
    revisions: dict | None = None, include_links: bool = True, project: str = "en",
) -> list[dict]:
    try:
        data = json.loads(raw_json)
    except ValueError:
        return []
    if revisions is None:
        revisions = {}
    qdata = data.get("query") or {}
    by_title = {_title_key(k): v for k, v in (objectives or {}).items()}
    # Preserve Wikipedia redirect aliases (e.g. "James Brain" -> "Jimmy Brain",
    # "Anna Yuryevna Netrebko" -> "Anna Netrebko", "Kamaʻehuakanaloa" -> "Kamaʻehuakanaloa Seamount").
    aliases_by_to: dict[str, list[str]] = {}
    for norm in [*(qdata.get("redirects") or []), *(qdata.get("normalized") or [])]:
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
        url = pg.get("fullurl") or (f"https://{project}.wikipedia.org/wiki/{title.replace(' ', '_')}" if title else "")
        if not title or not url or wiki_project(url) != project:
            continue
        revision = (pg.get("revisions") or [{}])[0]
        wt = ((revision.get("slots") or {}).get("main") or {}).get("content") or ""
        if len(wt) < 80:
            continue
        try:
            canon = normalize(url)
        except ValueError:
            canon = url
        # Walk backwards through normalization and redirect chains, preferring the resolved title.
        names = [title]
        for name in names:
            names.extend(a for a in aliases_by_to.get(name, ()) if a not in names)
        focus = next((by_title[k] for k in map(_title_key, names) if k in by_title), objective) if by_title else objective
        # All lanes of one search share this memo. Old fixtures may omit ids.
        key = (pg.get("pageid") or canon, revision.get("revid") or wt, focus)
        if key in revisions:
            if prior := revisions[key]:
                aliases = [n for n in names if n != prior["wiki_title"]]
                prior["wiki_aliases"] = list(dict.fromkeys([*prior["wiki_aliases"], *aliases]))
            continue
        is_disambig = bool(RE_DISAMBIG.search(wt[:1200]))
        body = _article_body(wt)
        cleaned = _clean_body(body)
        if not cleaned:
            revisions[key] = None
            continue
        focused, matched, cov = content.focus_with_coverage(cleaned, focus, excerpt_chars, include_lead=True)
        # Compute predicate coverage: fraction of NON-title content tokens (plus ALL codes/numbers)
        # from the query that appear in the focused excerpt. Prevents false early-commit when a
        # Wikipedia article matches the entity name but lacks the specific asked-for attribute.
        title_toks = set(content.tokens(title))
        obj_toks = [w for w in content.tokens(focus) if w not in CIRRUS_FILLER]
        pred_toks = {w for w in obj_toks if w not in title_toks and (len(w) >= 4 or any(c.isdigit() for c in w))}
        pred_cov = content._salient_coverage(focused, pred_toks) if pred_toks else 0.0
        # A missing year or identifier vetoes otherwise strong predicate coverage.
        codes = [w for w in pred_toks if any(c.isdigit() for c in w)]
        if any(code not in focused.lower() for code in codes):
            pred_cov = 0.0
        tl = title.lower()
        obj_l = focus.lower()
        is_generic_list = (
            (tl.startswith("list of ") and "list" not in obj_l)
            or (tl.endswith("(surname)") and "surname" not in obj_l)
        )
        # Concise snippet from the opening lead paragraph
        paras = [p.strip() for p in cleaned.split("\n\n") if len(p.strip()) >= 40 and not p.startswith("#")]
        snippet = paras[0][:300] if paras else cleaned[:300]
        revisions[key] = {
            "url": url,
            "canonical_url": canon,
            "title": f"{title} - Wikipedia",
            "wiki_title": title,
            "wiki_aliases": names[1:],
            "_wiki_links": _body_links(body) if include_links else [],
            "snippet": snippet,
            "source": f"{project}.wikipedia.org",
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
        }
        out.append(revisions[key])
    return out


async def _wiki_query(fetcher: Fetcher, params: dict, timeout: float = 1.6, *, project="en") -> bytes | None:
    from urllib.parse import urlencode
    params = {
        "action": "query", "prop": "revisions|info", "rvprop": "ids|content", "rvslots": "main",
        "inprop": "url", "redirects": 1, "format": "json", "formatversion": 2, **params,
    }
    url = f"{WIKI_APIS[project]}?{urlencode(params)}"
    # Don't multiply an explicit API refusal across the parallel search lanes.
    if getattr(fetcher, "wiki_retry_at", {}).get(project, 0) > time.monotonic():
        return None
    try:
        r = await fetcher.get(
            url, timeout=timeout, retries=0, paced=False, headers=WIKI_HEADERS, exclusive_host=False,
        )
        if r.status in (429, 503):
            delay = retry_after_seconds(r.headers.get("retry-after"))
            if delay:
                delay = min(delay, 300.0)
                cooldown = getattr(fetcher, "wiki_retry_at", {})
                cooldown[project] = max(cooldown.get(project, 0), time.monotonic() + delay)
                fetcher.wiki_retry_at = cooldown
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


def cirrus_quoted_query(query: str, limit: int = 8, *, names: frozenset[str] = frozenset()) -> str:
    """CirrusSearch query preserving exact quoted phrases alongside high-salience terms."""
    quoted = [m.group(1).strip() for m in re.finditer(r'"([^"]{2,60})"', query) if m.group(1).strip()]
    if not quoted:
        return ""
    rest = re.sub(r'"[^"]*"', " ", query)
    extra = cirrus_query(rest, limit=max(2, limit - len(quoted) * 2), names=names)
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


_GENERIC_LINKS = frozenset((
    "united states", "english language", "history", "world war ii", "human", "earth", "internet",
    "smartphone", "country", "city", "music", "film", "television", "book", "album", "university",
))
_MONTH = r"(?:january|february|march|april|may|june|july|august|september|october|november|december)"
_NON_TARGET = re.compile(
    r"(?:lists? of |index of |outline of |timeline of |disambiguation$|.* \(disambiguation\)$)"
    r"|(?:\d{3,4}|\d+(?:st|nd|rd|th) century(?: bc| bce| ce)?"
    rf"|(?:{_MONTH} \d{{1,2}}|\d{{1,2}} {_MONTH})(?:,? \d{{3,4}})?|{_MONTH} \d{{3,4}}|\d{{4}}-\d{{2}}-\d{{2}})$"
)

# Use the same vocabulary for prose predicates and infobox keys.
_RELATION = {
    word: group.split()[0]
    for group in (
        "founder founders founded", "spouse spouses wife husband married", "director directors directed",
        "author authors writer writers wrote written", "parent parents father mother", "headquarters headquartered",
        "location located", "river rivers", "capital", "birthplace birth born", "alma mater",
        "successor succeeded", "predecessor preceded", "language languages", "country countries",
        "label labels", "club clubs", "team teams", "composer composed", "creator created",
    )
    for word in group.split()
}


def rank_clue_links(
    wiki_rows: list[dict], query: str, *, seen_titles: set[str] | None = None, limit: int = 4,
) -> list[tuple[str, str]]:
    """Rank outgoing articles by local evidence and focus each follow-up on the remaining question."""
    if not wiki_rows or limit <= 0:
        return []
    sources = {
        _title_key(name) for row in wiki_rows
        for name in (row.get("wiki_title"), *(row.get("wiki_aliases") or [])) if name
    }
    seen = sources | {_title_key(t) for t in seen_titles or ()}
    source_words = set(content.tokens(" ".join(sources)))
    terms = [w for w in dict.fromkeys(content.tokens(query)) if w not in source_words and w not in STOP_START_LOWER]
    if not terms:
        return []
    visible = set(content.tokens(" ".join(ex for r in wiki_rows for ex in r.get("excerpts") or ())))
    missing = set(terms) - visible
    proper = {_title_key(t) for t in extract_entity_queries(query, limit=8)} - seen
    anchors = set(content.tokens(" ".join(proper)))
    clues = {_RELATION.get(w, w) for w in terms}
    roles = {_RELATION[w] for w in terms if w in _RELATION}
    strong = (roles - {"birthplace", "country", "location"}) | {
        w for w in terms if w in anchors or w.isdigit()
        or (len(w) >= 6 and w not in CIRRUS_FILLER and w not in RELAXED_GENERIC)
    }
    # Search only for query terms and their relational equivalents in each context.
    needles = clues | {w for w, role in _RELATION.items() if role in roles}
    match_clues = re.compile(r"\b(?:" + "|".join(map(re.escape, needles)) + r")\b")
    weights = {w: 1 if w in RELAXED_GENERIC or w in CIRRUS_FILLER else 2 for w in clues}
    weights.update(dict.fromkeys(strong, 3))

    def evidence(context: str, in_box: bool) -> tuple[int, set[str], bool]:
        lower = context.lower().replace("_", " ")
        hits = {_RELATION.get(w, w) for w in match_clues.findall(lower)}
        field = False
        if roles and (in_box or lower.startswith("|")):
            parts = re.split(r"[:=|]", lower.lstrip("| "), maxsplit=1)
            if len(parts) > 1:
                # Numbered fields such as founder1 and clubs2 carry the same relation.
                keys = parts[0].rstrip("0123456789 ").split()
                matched = roles.intersection(_RELATION.get(k) for k in keys)
                hits.update(matched)
                field = bool(matched)
        # A matching field or one distinctive clue suffices. Common words need support.
        return 5 * field + sum(weights[w] for w in hits), hits, field

    best: dict[str, tuple[int, str, set[str]]] = {}
    supporting: dict[str, set[str]] = {}
    for row in wiki_rows:
        source = _title_key(row.get("wiki_title") or "")
        contexts = {}
        for link in row.get("_wiki_links") or ():
            context = link.get("context") or ""
            in_box = bool(link.get("in_infobox"))
            if (context, in_box) not in contexts:
                contexts[context, in_box] = evidence(context, in_box)
            score, hits, field = contexts[context, in_box]
            if not hits:
                continue
            dest = link.get("dest") or ""
            key = _title_key(dest)
            if not key or key in seen or _NON_TARGET.match(key) or (":" in key and RE_NON_ARTICLE.match(key)):
                continue
            if key in _GENERIC_LINKS and not (field and in_box):
                continue
            display = link.get("display")
            if key in proper or (display and display != dest and _title_key(display) in proper):
                score += 2
            if score < 3:
                continue
            supporting.setdefault(key, set()).add(source)
            if key not in best or score > best[key][0]:
                best[key] = score, dest, hits

    ranked = sorted(best, key=lambda k: best[k][0] + 2 * (len(supporting[k]) - 1), reverse=True)
    result = []
    for key in ranked[:limit]:
        _, dest, hits = best[key]
        remaining = [w for w in terms if _RELATION.get(w, w) not in hits]
        focus = [w for w in remaining if w in missing] or remaining or terms
        result.append((dest, " ".join([dest, *focus])))
    return result


def cirrus_relaxed_query(query: str, limit: int = 4) -> str:
    """Compact high-IDF subset (top 3-4 distinctive terms/entities) so Wikipedia CirrusSearch's
    implicit AND does not drop relevant articles when a multi-clue query mixes clues from
    multiple sources."""
    return " ".join(_ranked_keywords(_cirrus_text(query), limit, CIRRUS_FILLER | RELAXED_GENERIC, relaxed=True))


def _wiki_names(row: dict) -> list[str]:
    return [row.get("wiki_title") or "", *(row.get("wiki_aliases") or [])]


def _entity_terms(entities: list[str]) -> list[tuple[str, set[str]]]:
    return [(e.lower(), set(content.tokens(e))) for e in entities]


def _matches_entity(names: list[str], terms: list[tuple[str, set[str]]], focus_tokens: set[str] | None = None) -> bool:
    """Early acceptance requires a focus hit even when there is no explicit entity to rank."""
    for name in names:
        tokens = set(content.tokens(name))
        if focus_tokens is not None:
            if tokens.isdisjoint(focus_tokens):
                continue
            if not terms:
                return True
        lower = name.lower()
        for entity, words in terms:
            if entity in lower or (words and words <= tokens):
                return True
            if tokens and tokens <= words and (len(tokens) >= 2 or len(name) >= 5):
                return True
    return False


async def search_wikipedia(
    fetcher: Fetcher,
    query: str,
    objective: str,
    excerpt_chars: int,
    *,
    timeout: float = 1.6,
    early_accept=None,
    on_ready=None,
    include_links: bool = False,
) -> list[dict]:
    """Run an exact title batch and one CirrusSearch on Wikipedia's official API,
    returning ranked Wikipedia results with full focused excerpts already attached.

    Publish parsed revisions through on_ready independently of early acceptance.
    An early commit still requires the exact lane to finish and all grounding checks to pass.
    """
    clean_q, is_site_wiki, site_title = strip_wiki_site(query)
    eff_q = clean_q or (site_title or query)
    max_ent = 3 if len(eff_q.split()) >= 14 else 2
    # Only rewrite the API search text, never the grounding objective.
    text = re.sub(
        r"^(?:(?:please|(?:can|could|would) you(?: please)?|tell me|help me find|i (?:want|would like) to know|"
        r"according to|(?:in |on )?(?:what|which) (?:year|date)|how many|"
        r"what (?:is|was) the (?:full |official )?name of)\s+)+", "", eff_q, flags=re.IGNORECASE,
    )
    text = re.sub(r"[, ]+(?:please|thank you|thanks|if possible)[?!. ]*$", "", text, flags=re.IGNORECASE)
    text = text.replace("“", '"').replace("”", '"')
    entities = extract_entity_queries(text, limit=max_ent, article_search=True)
    names = frozenset(w for name in entities for w in name.split() if w[0].isupper())
    # Drop grammatical possessives but leave literal titles intact.
    text = re.sub(r'''"[^"]*"|\b([A-Z][\w.-]+)['’]s\b''', lambda m: m[1] or m[0], text)
    if site_title and site_title.lower() not in {e.lower() for e in entities}:
        entities = [site_title, *entities[: max(1, max_ent - 1)]]
    cq = cirrus_quoted_query(text, names=names) or cirrus_query(text, names=names)
    deadline = time.monotonic() + timeout
    sr_limit = 5 if is_site_wiki else 3

    tasks = []
    exact = None

    def launch(budget=timeout, **params):
        task = asyncio.create_task(_wiki_query(fetcher, params, timeout=budget))
        tasks.append(task)
        return task

    if entities:
        exact = launch(titles="|".join(entities))
    if cq:
        launch(generator="search", gsrsearch=cq, gsrlimit=sr_limit)
    if not tasks:
        return []

    terms = _entity_terms(entities)
    merged: dict[str, dict] = {}
    revisions = {}
    pending = set(tasks)
    fallback = True

    def current_results() -> list[dict]:
        res = list(merged.values())
        res.sort(key=lambda r: (
            1 if (r.get("wiki_disambig") or r.get("wiki_generic")) else 0,
            0 if _matches_entity(_wiki_names(r), terms) else 1,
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
                    rows = await asyncio.to_thread(
                        _parse_pages, body, objective, excerpt_chars, revisions=revisions, include_links=include_links,
                    )
                    for row in rows:
                        prior = merged.setdefault(row["canonical_url"], row)
                        if prior is not row:
                            prior["wiki_aliases"] = list(dict.fromkeys([*prior["wiki_aliases"], *row["wiki_aliases"]]))
                    if on_ready and merged:
                        # Publish even when the lane only added aliases to a known revision.
                        on_ready(list(merged.values()))
                else:
                    # A network failure or API throttle is not a lexical miss.
                    fallback = False
            remaining = deadline - time.monotonic()
            if fallback and not pending and not merged and remaining > 0:
                fallback = False
                relaxed = cirrus_relaxed_query(text)
                if relaxed and relaxed.lower() != cq.lower():
                    pending.add(launch(remaining, generator="search", gsrsearch=relaxed, gsrlimit=3))
                elif entities:
                    pending.add(launch(remaining, generator="prefixsearch", gpssearch=entities[0], gpslimit=2))
            if early_accept is not None and merged and exact not in pending:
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
        hop_map = await fetch_wikipedia_titles(fetcher, hops, objective, excerpt_chars, timeout=min(1.0, timeout),
                                               include_links=include_links)
        for row in hop_map.values():
            c = row.get("canonical_url")
            if c and c not in merged:
                merged[c] = row
        res = current_results()
    return res


async def fetch_wikipedia_titles(
    fetcher: Fetcher,
    titles: list[str],
    objective: str,
    excerpt_chars: int,
    *,
    timeout: float = 1.5,
    objectives: dict[str, str] | None = None,
    include_links: bool = True,
    project: str = "en",
) -> dict[str, dict]:
    """One bounded request to a single language edition."""
    clean_titles = list(dict.fromkeys(t.strip() for t in titles if t and t.strip() and "|" not in t))[:VISIBLE_TITLES]
    if not clean_titles:
        return {}
    body = await _wiki_query(fetcher, {"titles": "|".join(clean_titles)}, timeout=timeout, project=project)
    if not body:
        return {}
    out: dict[str, dict] = {}
    rows = await asyncio.to_thread(
        _parse_pages, body, objective, excerpt_chars, objectives=objectives, include_links=include_links, project=project,
    )
    index_articles(out, rows)
    return out
