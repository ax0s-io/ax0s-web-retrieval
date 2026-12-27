"""Content sniffing, native formats, Markdown structure and serialized PDF parsing."""

import codecs
import csv
import json
import re
from email.message import Message
from itertools import islice

import trafilatura

from .content_documents import is_notebook, zip_kind


MARKDOWN_TYPES = ("text/markdown", "text/x-markdown")
JSON_TYPES = ("application/json", "application/ld+json")
HTML_TYPES = ("text/html", "application/xhtml+xml")


def _delimited_rows(lines: list[str]) -> bool:
    """Compare field counts, including quoted commas, on a small sample of rows."""
    if len(lines) < 2:
        return False
    for delim in ("\t", ","):
        if delim not in lines[0]:
            continue
        try:
            widths = [len(row) for row in csv.reader(lines, delimiter=delim, strict=True)]
        except csv.Error:
            continue
        if len(widths) == len(lines) and widths[0] > 1 and len(set(widths)) == 1:
            return True
    return False


# Plain text formats whose registered type doesn't start with text/.
PLAIN_TYPES = frozenset(f"application/{t}" for t in (
    "csv", "x-bibtex", "x-research-info-systems", "n-triples", "yaml", "x-yaml", "toml", "x-tex", "sql",
))


def kind_of(content_type: str, body: bytes, url: str) -> str:
    """What the bytes are. Magic bytes beat the label: a PDF served as octet-stream is a PDF, and
    an error page or JSON served as application/pdf is not."""
    ct = (content_type or "").partition(";")[0].strip().lower()
    head = body[:1024].lstrip().lower()
    if body[:5] == b"%PDF-":
        return "pdf"
    if body[:4] == b"PK\x03\x04":
        return zip_kind(body) or "binary"
    # XHTML can arrive as generic XML with a declaration before its root tag.
    if head.startswith(b"<?xml "):
        head = head.partition(b"?>")[2].lstrip()
    if ct in HTML_TYPES or head.startswith((b"<!doctype html", b"<html")) or (not ct and b"<html" in head):
        return "html"
    if ct in MARKDOWN_TYPES:
        return "markdown"
    if is_notebook(body):
        return "notebook"
    if ct in JSON_TYPES or ct.endswith("+json"):
        return "json"
    if ct in PLAIN_TYPES:
        return "binary" if b"\0" in body[:8192] else "text"
    if ct == "application/vnd.ms-excel":
        # Excel labels both text exports and binary workbooks with the same MIME type.
        sample = body[:8192]
        if b"\0" in sample or not (b"," in sample or b"\t" in sample):
            return "binary"
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError:
            return "binary"
        return "text" if _delimited_rows(text[:8192].splitlines()[:2]) else "binary"
    if ct.startswith("text/") or ct.endswith("+xml") or ct == "application/xml":
        return "text"
    if ct == "application/pdf":
        return "malformed"
    if ct in ("", "application/octet-stream", "binary/octet-stream") and b"\0" not in body[:8192]:
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError:
            return "binary"
        if head[:1] in (b"{", b"[") and len(text) <= JSON_MAX:
            try:
                json.loads(text)
                return "json"
            except ValueError:
                pass
        return "text"
    return "binary"


def decode(body: bytes) -> str:
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        return body.decode("latin-1")


# The Python codec for each encoding the web uses. As in browsers, Latin-1 and ASCII labels mean
# windows-1252, and labels for anything else (punycode, base64, undefined) are ignored: Python's
# other codecs can be quadratic or raise their own errors.
WEB_CODECS = {
    "utf-8": "utf-8", "utf-16": "utf-16", "utf-16-le": "utf-16-le", "utf-16-be": "utf-16-be",
    "ascii": "cp1252", "iso8859-1": "cp1252", "iso8859-9": "cp1254", "iso8859-11": "cp874", "tis-620": "cp874",
    "gb2312": "gb18030", "gbk": "gb18030", "gb18030": "gb18030", "hz": "hz", "big5": "big5hkscs", "big5hkscs": "big5hkscs",
    "shift_jis": "cp932", "cp932": "cp932", "euc_jp": "euc_jp", "iso2022_jp": "iso2022_jp", "euc_kr": "cp949", "cp949": "cp949",
    "koi8-r": "koi8-r", "koi8-u": "koi8-u", "cp866": "cp866", "cp874": "cp874", "mac-roman": "mac-roman", "mac-cyrillic": "mac-cyrillic",
    **{f"iso8859-{n}": f"iso8859-{n}" for n in (2, 3, 4, 5, 6, 7, 8, 10, 13, 14, 15, 16)},
    **{f"cp125{n}": f"cp125{n}" for n in range(9)},
}


def web_codec(label: str) -> str | None:
    try:
        return WEB_CODECS.get(codecs.lookup(label).name)
    except (LookupError, UnicodeError, ValueError):
        return None


def decode_text(body: bytes, content_type: str = "") -> str:
    """Plain text has no <meta charset>: a byte-order mark, then valid UTF-8, then the HTTP label, then detection."""
    if body[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return body.decode("utf-16", "replace")
    try:
        return body.decode("utf-8-sig")
    except UnicodeDecodeError:
        return decode_html(body, content_type or "text/plain")


def decode_html(body: bytes | str, content_type: str = "") -> str:
    """Honor the HTTP charset; otherwise detect from the document/bytes."""
    if isinstance(body, str):
        return body
    if not content_type:
        return trafilatura.utils.decode_file(body)
    header = Message()
    header["content-type"] = content_type
    if codec := web_codec(header.get_content_charset() or ""):
        try:
            return body.decode(codec)
        except UnicodeError:
            pass
    return trafilatura.utils.decode_file(body)


FENCE = re.compile(r"^[^\S\n]*```", re.M)
TABLE_ROW = re.compile(r"^[^\S\n]*\|.*\|[^\S\n]*$", re.M)
# Takes a whole run of digits even when no currency follows: "1,2,3,…" is quadratic if each digit retries.
MONEY = re.compile(r"([$€£¥]\s?\d)|\b\d[\d,.]*+(\s?(?:USD|EUR|GBP)\b)?")
LINK_TARGET = re.compile(r"\]\([^)]*\)")
BLANKS = re.compile(r"\n{3,}")


# Consumes a bracket pair even when no link follows, so the next `[` never rescans the same text.
PAGE_LINK = re.compile(r"(?<!!)\[([^\]]*+)(?:\](\((?!#)[^)]*+\))?)?")


def link_share(md: str) -> float:
    """Fraction of the readable text that is link text. Articles sit near 0.0-0.2 (Wikipedia
    0.21); front pages, release lists and link hubs at 0.35-0.8, where the links are the content."""
    if "](" not in md:
        return 0.0
    return sum(len(m[1]) for m in PAGE_LINK.finditer(_closed(md)) if m[2]) / max(1, text_len(md))


def evidence(md: str) -> dict[str, int]:
    """Countable structure an agent may need verbatim: code blocks, table rows and prices."""
    return {"code blocks": len(FENCE.findall(md)) // 2, "table rows": len(TABLE_ROW.findall(md)), "prices": count_prices(md)}


def count_prices(text: str) -> int:
    return sum(1 for m in MONEY.finditer(text) if m.lastindex)


def text_len(md: str) -> int:
    """Characters of readable text, not counting link targets or table pipes."""
    return len(re.sub(r"[|\-\s]+", " ", drop_targets(md)))


def _closed(md: str) -> str:
    """`md` up to the first `](` that no `)` follows. Looking for that `)` from every later one is quadratic."""
    unclosed = md.find("](", md.rfind(")") + 1)
    return md if unclosed < 0 else md[:unclosed + 1]


def drop_targets(md: str) -> str:
    if "](" not in md:
        return md
    head = _closed(md)
    return LINK_TARGET.sub("]", head) + md[len(head):]


def _drop_nav_links(md: str) -> tuple[str, int]:
    """`md` without its links, and how many there were."""
    head = _closed(md)
    (kept, links), (tail, labels) = MD_NAV_LINK.subn("", head), MD_NAV_LABEL.subn("", md[len(head):])
    return kept + tail, links + labels


FRONTMATTER = re.compile(r"\A(?>(?:<!--[\s\S]*?-->\s*+)*+)---\r?\n[\s\S]*?\r?\n---\r?\n*")
# A site's own metadata, added after the end of the page.
SCHEMA_JSON_BLOCK = re.compile(r"```json\s[\s\S]*(?:schema\.org|\"@context\")", re.I)
MD_NAV_LINK = re.compile(r"!?\[[^\]]{0,160}\](?:\((?:<[^<>\n]*>|[^)]*)\))?")
MD_NAV_LABEL = re.compile(r"!?\[[^\]]{0,160}\]")
MD_COOKIE = re.compile(
    r"(?:\bcookies?\b.*\b(?:accept|reject|essential|optional|consent|policy|preferences)\b"
    r"|\b(?:essential|optional|accept|reject|manage)\b.*\bcookies?\b)",
    re.I | re.S,
)
MD_FEEDBACK = re.compile(r"^(?:was this helpful\??|yes\s*no|comments are closed|skip to (?:main )?content)$", re.I)


def _is_prose_block(block: str) -> bool:
    """True when a Markdown block has substantial non-link prose (>= 100 chars outside links)."""
    s = block.strip()
    if len(s) < 100 or s.startswith(("#", "```")):
        return False
    plain_txt = re.sub(r"\s+", " ", _drop_nav_links(s)[0]).strip()
    return len(plain_txt) >= 100


def _is_link_only_block(block: str) -> bool:
    s = block.strip()
    if not s or s.startswith("#") or len(s) > 2500 or "[" not in s:
        return False
    stripped = _drop_nav_links(s)[0]
    non_link = re.sub(r"[\s|•·\-*>:/#.,‹›«»()\\]+", "", stripped)
    if len(non_link) <= 12:
        return True
    # Multi-line nav/menu bullet lists where most lines contain a link (e.g. dropdown menus with
    # short category labels like "- Platform [Platform](url)Platform" or "- Aaron Kirman Group").
    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    if len(lines) >= 2:
        link_lines = sum(1 for ln in lines if "](" in ln)
        non_link_lines = [ln for ln in lines if "](" not in ln]
        if link_lines >= len(lines) * 0.6 and all(len(ln) <= 45 for ln in non_link_lines):
            # Ensure remaining non-link text on link lines is short (menu labels, not prose).
            if len(non_link) <= len(s) * 0.35:
                return True
    return False


def _is_md_chrome_block(block: str, *, edge: str) -> bool:
    s = block.strip()
    if not s:
        return True
    low = s.lower()
    if MD_FEEDBACK.match(s) or "skip to content" in low or "skip to main content" in low:
        return True
    if len(s) <= 400 and MD_COOKIE.search(s):
        return True
    if edge == "tail" and len(s) <= 260 and any(k in low for k in ("©", "all rights reserved", "(c) 20")):
        return True
    return _is_link_only_block(s)


def _trim_md_head_before_h1(blocks: list[str]) -> list[str]:
    """Drop leading navigation mega-menus / logo / login chrome sitting before the first H1 (`# `),
    only when the preamble clearly looks like site navigation (multiple nav-link blocks and no
    long standalone prose paragraph)."""
    h1_idx = next((i for i, b in enumerate(blocks[:61]) if b.startswith("# ")), -1)
    if h1_idx <= 0:
        return blocks
    preamble = blocks[:h1_idx]
    link_blocks = sum(1 for b in preamble if _is_link_only_block(b))
    dropped = [_drop_nav_links(b) for b in preamble]
    total_links = sum(links for _, links in dropped)
    long_prose = sum(
        1 for b, (text, _) in zip(preamble, dropped)
        if not b.startswith((">", "-", "*", "#"))
        and len(re.sub(r"\s+", " ", text).strip()) >= 260
    )
    if long_prose == 0 and (link_blocks >= 2 or total_links >= 6):
        return blocks[h1_idx:]
    return blocks


def _trim_md_footer_menu(blocks: list[str]) -> list[str]:
    """Drop multi-column footer link menus (short headings + consecutive link-only blocks +
    address/copyright lines) sitting wholly after the last real prose paragraph."""
    last_prose = next((i for i in reversed(range(len(blocks))) if _is_prose_block(blocks[i])), -1)
    if last_prose < 0 or last_prose >= len(blocks) - 4:
        return blocks
    tail = blocks[last_prose + 1:]
    # Only drop the tail if it has >= 4 link-only blocks and every non-link block in it is a
    # short heading, CTA, address, or chrome line (no real content paragraphs or code/tables).
    link_blocks = 0
    for b in tail:
        s = b.strip()
        if _is_link_only_block(s):
            link_blocks += 1
            continue
        if _is_md_chrome_block(s, edge="tail"):
            continue
        if s.startswith("```") or s.startswith("|") or len(s) > 100:
            return blocks
    if link_blocks >= 4:
        return blocks[: last_prose + 1]
    return blocks


def _md_blocks(text: str) -> list[str]:
    """Split at blank lines, but keep each code fence in one piece, with its indentation."""
    blocks, start, fence = [], 0, ""
    for m in re.finditer(r"^ {0,3}(`{3,}+|~{3,}+)(.*)|\n{2,}", text, re.M):
        if marker := m[1]:
            if not fence:
                fence = marker if marker[0] == "~" or "`" not in m[2] else ""
            elif marker[0] == fence[0] and len(marker) >= len(fence) and not m[2].strip():
                fence = ""
        elif not fence:
            blocks.append(text[start:m.start()])
            start = m.end()
    blocks.append(text[start:])
    return [b.rstrip() for b in blocks if b.strip()]


def _clean_native_markdown(text: str) -> str:
    """Trim YAML frontmatter, trailing schema.org JSON-LD dumps, and leading/trailing nav,
    cookie-banner, or multi-column footer link blocks from native `text/markdown` responses."""
    body = FRONTMATTER.sub("", text, count=1).strip()
    blocks = _md_blocks(body)
    while len(blocks) > 1 and SCHEMA_JSON_BLOCK.match(blocks[-1]):
        body = body[:body.rindex(blocks.pop())].rstrip()
    if len(blocks) < 3:
        return body
    blocks = _trim_md_head_before_h1(blocks)
    start = 0
    while start < len(blocks) - 1 and _is_md_chrome_block(blocks[start], edge="head"):
        start += 1
    trimmed = _trim_md_footer_menu(blocks[start:])
    end = len(trimmed)
    while end > 1 and _is_md_chrome_block(trimmed[end - 1], edge="tail"):
        end -= 1
    cleaned = "\n\n".join(trimmed[:end]).strip()
    # Safety guard: never wipe out a document that was mostly links (e.g. an index page).
    return cleaned if len(cleaned) >= max(100, int(len(body) * 0.20)) else body


def markdown_doc(body: bytes, content_type: str = "") -> dict:
    raw = decode_text(body, content_type).strip()
    m = re.search(r"^#\s+(.+)$", raw[:5000], re.M) or re.search(r"^title:\s*(.+)$", raw[:2000], re.M)
    title = m.group(1).strip().strip('"\'') if m else None
    return {"title": title, "content": _clean_native_markdown(raw)}


# Indenting can multiply a deeply nested file's size by 26, and parsing it costs as much again. Past
# either limit, in characters, the JSON is shown as it came.
JSON_MAX = 1_000_000
INDENTED_MAX = 4_000_000
JSON_LINE = 400  # an object or list this short stays on one line, so a focused passage keeps whole records
INDENT = ["\n" + " " * depth for depth in range(51)]
JSON_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*+"|[{}\[\],:]|[^\s{}\[\],:"]++')


def _indent_json(text: str) -> str:
    """Indent valid JSON without re-serializing it, which would drop duplicate keys and turn 1.10 into 1.1."""
    if len(text) > JSON_MAX:
        raise ValueError("too long to indent")
    json.loads(text)
    out, depth, last, size = [], 0, "", 0
    opened = []  # where each open container starts in `out`
    for m in JSON_TOKEN.finditer(text):
        token = m[0]
        if token in "}]":
            depth -= 1
            if last not in "{[":
                out.append(INDENT[min(depth, 50)])
                size += len(out[-1])
        elif last and last in "{[,":
            out.append(INDENT[min(depth, 50)])
            size += len(out[-1])
        if token in "{[":
            depth += 1
            opened.append(len(out))
        elif token == ":":
            token = ": "
        elif "\\u" in token:
            readable = json.dumps(json.loads(token), ensure_ascii=False)
            token = token if re.search("[\ud800-\udfff]", readable) else readable
        out.append(token)
        last = token
        size += len(token)
        # A collapsed container is one part, so a long one is never joined again.
        if token in "}]" and len(out) - (start := opened.pop()) <= JSON_LINE:
            parts = out[start:]
            line = "".join(" " if p[0] == "\n" and parts[i - 1] == "," else "" if p[0] == "\n" else p for i, p in enumerate(parts))
            if len(line) <= JSON_LINE:
                out[start:] = [line]
        if size > INDENTED_MAX:
            raise ValueError("too long when indented")
    return "".join(out)


def json_doc(body: bytes, content_type: str = "") -> dict:
    text = decode_text(body, content_type)
    try:
        text = _indent_json(text)
    except (ValueError, RecursionError):  # not JSON, too long, or nested too deeply: show it as it came
        pass
    return {"title": None, "content": f"```json\n{text.strip()}\n```"}


HEADING = re.compile(r"^(#{1,6})[^\S\n]++(\S(?:.*?\S)??)(?:[^\S\n]++#++)?[^\S\n]*+$", re.M)


def _heading_matches(text: str):
    """Scan lines once, excluding fences without changing original character offsets."""
    fence = ""
    # Skip ordinary lines in the regex engine. Match the whole fence run before its info string.
    for line in re.finditer(r"^(?: {0,3}(`{3,}+|~{3,}+)(.*)|#.*)\n?", text, re.MULTILINE):
        marker = line[1]
        if fence:
            if marker and marker[0] == fence[0] and len(marker) >= len(fence) and not line[2].strip(" \t\r"):
                fence = ""
        elif marker and (marker[0] == "~" or "`" not in line[2]):
            fence = marker
        else:
            heading = HEADING.match(text, line.start(), line.end())
            if heading:
                yield heading


def headings(text: str, limit: int = 80) -> list[dict]:
    """Markdown headings with their character offsets, for picking a section or an offset."""
    marks = _heading_matches(text)
    visible = islice(marks, limit) if limit >= 0 else list(marks)[:limit]
    return [{"level": len(m.group(1)), "title": plain(m.group(2))[:120], "offset": m.start()} for m in visible]


def plain(md: str) -> str:
    """Heading text without link targets or permalink marks: "[Task groups](https://…)¶" -> "Task groups"."""
    return drop_targets(md).replace("[", "").replace("]", "").rstrip("¶ ").strip()


def pdf_outline(text: str, marks: list) -> list[dict]:
    """A PDF's bookmarks as headings with offsets into its text: the title's own line when its page has
    one, else the top of the page. Bookmarks to pages that weren't read are left out."""
    pages, starts = {}, [(int(m[1]), m.start()) for m in re.finditer(r"^\[page (\d+)\]$", text, re.M)]
    for (n, start), (_, end) in zip(starts, starts[1:] + [(0, len(text))]):
        pages.setdefault(n, (start, end))
    out, last = [], 0
    for level, title, page in marks:
        if page not in pages:
            continue
        start, end = pages[page]
        words = re.findall(r"\w+", title)
        # Numbering is often in the text and not in the bookmark, or the other way round.
        line = words and re.compile(r"^(?:[\dA-Z.]{1,8}[^\S\n]+)?" + r"\W+".join(map(re.escape, words)), re.M | re.I).search(
            text, max(start, last) if last < end else start, end)
        offset = line.start() if line else start
        last = max(last, offset)
        out.append({"level": level, "title": title, "offset": offset})
    return out


def outline_headings(outline: list[dict], limit: int) -> list[dict]:
    """The most levels of a table of contents that fit, so that it covers the whole document."""
    depth = max((n for n in range(1, 7) if sum(h["level"] <= n for h in outline) <= limit), default=0)
    return [h for h in outline if h["level"] <= depth] if depth else outline[:limit]


def outline_section(text: str, outline: list[dict], name: str) -> str | None:
    want = name.strip().lower()
    for i, h in enumerate(outline):
        if want and want in h["title"].lower():
            end = next((n["offset"] for n in outline[i + 1:] if n["level"] <= h["level"] and n["offset"] > h["offset"]), len(text))
            return re.sub(r"\s+\[page \d+\]\s*$", "", text[h["offset"]:end]).strip()
    return None


def section(text: str, name: str) -> str | None:
    """The text under the first heading containing `name` (case-insensitive), up to the next
    heading of the same or a higher level."""
    want = name.strip().lower().lstrip("#").strip()
    if not want:
        return None
    marks = _heading_matches(text)
    for m in marks:
        if want in plain(m.group(2)).lower():
            level = len(m.group(1))
            end = next((n.start() for n in marks if len(n.group(1)) <= level), len(text))
            return text[m.start():end].strip()
    return None


def text_doc(body: bytes, content_type: str = "") -> dict:
    # Keep indentation and empty leading cells: only blank lines go.
    return {"title": None, "content": re.sub(r"\A(?:[^\S\n]*+\n)++", "", decode_text(body, content_type).rstrip())}
