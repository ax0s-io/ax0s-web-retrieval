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
    "User-Agent": "ax0s-web-retrieval/0.2.0 (https://github.com/chrisblaschke/ax0s-web-retrieval)",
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
RE_FILE = re.compile(r"\[\[(?:File|Image|Category):[^\]]*(?:\[\[[^\]]*\]\][^\]]*)*\]\]", re.I)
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
) -> list[dict]:
    try:
        data = json.loads(raw_json)
    except ValueError:
        return []
    qdata = data.get("query") or {}
    by_title = {_title_key(k): v for k, v in (objectives or {}).items()}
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
        body = _article_body(wt)
        links = _body_links(body)
        cleaned = _clean_body(body)
        if not cleaned:
            continue
        focus = objective
        if by_title:
            # MediaWiki may normalize a request before redirecting it. Prefer the
            # resolved title, then walk back through redirect and normalization sources.
            names = [title]
            for name in names:
                key = _title_key(name)
                if key in by_title:
                    focus = by_title[key]
                    break
                names.extend(a for a in aliases_by_to.get(name, ()) if a not in names)
        focused, matched, cov = content.focus_with_coverage(cleaned, focus, excerpt_chars, include_lead=True)
        # Compute predicate coverage: fraction of NON-title content tokens (plus ALL codes/numbers)
        # from the query that appear in the focused excerpt. Prevents false early-commit when a
        # Wikipedia article matches the entity name but lacks the specific asked-for attribute.
        title_toks = set(content.tokens(title))
        obj_toks = [w for w in content.tokens(focus) if w not in CIRRUS_FILLER]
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
        obj_l = focus.lower()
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
            "_wiki_links": links,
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
                    for row in await asyncio.to_thread(_parse_pages, body, objective, excerpt_chars):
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
    objectives: dict[str, str] | None = None,
) -> dict[str, dict]:
    """Batch-fetch up to four articles. Resolved titles or request aliases may override objective."""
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
    for row in await asyncio.to_thread(_parse_pages, body, objective, excerpt_chars, objectives=objectives):
        out[row["canonical_url"]] = row
        if wt := row.get("wiki_title"):
            out[wt.lower().replace(" ", "_")] = row
    return out
