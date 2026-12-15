"""Turning bytes into clean text: native Markdown/JSON/text kept as is, Trafilatura (article) and a
whole-page Markdown conversion for HTML, pdfium for PDFs, and a small BM25 ranker that keeps only
the passages relevant to an objective. Functions are synchronous; callers offload unbounded
CPU work to a worker thread, while looks_blocked uses cheap text scans inline."""

import copy
import csv
from html import unescape
from html.parser import HTMLParser
import json
import math
import re
import threading
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field as data_field
from email.message import Message
from urllib.parse import urljoin

import html_to_markdown
import lxml.html
import pypdfium2 as pdfium
import trafilatura
from trafilatura.xpaths import BODY_XPATH

MARKDOWN_TYPES = ("text/markdown", "text/x-markdown")
JSON_TYPES = ("application/json", "application/ld+json")
HTML_TYPES = ("text/html", "application/xhtml+xml")
# Bot-detection scripts under challenge-platform/scripts also run on complete pages.
CHALLENGE = re.compile(
    r"cf-chl-|_cf_chl_opt|challenge-platform/h/[^/\s\"'<>]+/orchestrate|captcha-delivery|px-captcha|sec-if-cpt-container|errors/validatecaptcha",
    re.I,
)
CHALLENGE_TEXT = re.compile(
    r"enable javascript(?: and cookies)?|requires? (?:javascript|js(?: enabled)?)|checking your browser|verify you are human|click the button below to continue shopping", re.I,
)
CHALLENGE_HEADING = re.compile(
    rf"(?:please\s+)?(?:{CHALLENGE_TEXT.pattern})(?:\s+to (?:continue|proceed))?[.!]*",
    re.I,
)
CHALLENGE_TITLE = re.compile(
    r"^(?:just a moment\.{0,3}|access denied|attention required!(?:\s*\|\s*cloudflare)?)[.!\s]*$",
    re.I,
)
# Fast C-speed pre-filter tokens for looks_blocked (all ASCII lowercase):
# strong tokens trigger immediately; pair tokens must appear within 64 chars of each other.
CHALLENGE_STRONG_B = (b"cf-chl-", b"_cf_chl_opt", b"challenge-platform/h/", b"captcha-delivery", b"px-captcha", b"sec-if-cpt-container", b"errors/validatecaptcha")
CHALLENGE_STRONG_S = ("cf-chl-", "_cf_chl_opt", "challenge-platform/h/", "captcha-delivery", "px-captcha", "sec-if-cpt-container", "errors/validatecaptcha")
CHALLENGE_PAIRS_B = (
    (b"enable", b"javascript"), (b"require", b"javascript"), (b"require", b"js"),
    (b"checking", b"browser"), (b"verify", b"human"),
    (b"just", b"moment"), (b"access", b"denied"), (b"attention", b"required"),
    (b"continue", b"shopping"),
)
CHALLENGE_PAIRS_S = (
    ("enable", "javascript"), ("require", "javascript"), ("require", "js"),
    ("checking", "browser"), ("verify", "human"),
    ("just", "moment"), ("access", "denied"), ("attention", "required"),
    ("continue", "shopping"),
)
XML_DECLARATION = re.compile(r"^\ufeff?\s*<\?xml\b[^>]*\?>", re.I)
XML_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
TITLE = re.compile(rb"<title[^>]*>(.*?)</title>", re.I | re.S)
HTML_SPACE = re.compile(r"\s+")
DATE_ISO = re.compile(r"(?<!\d)(\d{4}-\d{2}-\d{2})(?!\d)")
META_DATE_KEYS = (
    "article:published_time", "og:published_time", "datepublished", "publishdate",
    "publish_date", "pubdate", "date", "dc.date", "dc.date.issued", "dcterms.created",
    "sailthru.date", "parsely-pub-date", "citation_publication_date", "citation_date",
)
CHALLENGE_HIDDEN = frozenset(("script", "style", "template", "noscript"))
# Real interstitials are tens of KB; headings past 1 MiB aren't credible, so cap event-loop work.
CHALLENGE_SCAN_BYTES = 1 << 20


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


def kind_of(content_type: str, body: bytes, url: str) -> str:
    """What the bytes are. Magic bytes beat the label: a PDF served as octet-stream is a PDF, and
    an error page or JSON served as application/pdf is not."""
    ct = (content_type or "").partition(";")[0].strip().lower()
    head = body[:1024].lstrip().lower()
    if body[:5] == b"%PDF-":
        return "pdf"
    if ct in HTML_TYPES or head.startswith((b"<!doctype html", b"<html")) or (not ct and b"<html" in head):
        return "html"
    if ct in MARKDOWN_TYPES:
        return "markdown"
    if ct in JSON_TYPES or ct.endswith("+json"):
        return "json"
    if ct == "application/csv":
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
        if head[:1] in (b"{", b"["):
            try:
                json.loads(text)
                return "json"
            except ValueError:
                pass
        return "text"
    return "binary"


def decode(body: bytes) -> str:
    for enc in ("utf-8",):
        try:
            return body.decode(enc)
        except UnicodeDecodeError:
            pass
    return body.decode("latin-1", "replace")


def decode_html(body: bytes | str, content_type: str = "") -> str:
    """Honor the HTTP charset; otherwise detect from the document/bytes."""
    if isinstance(body, str):
        return body
    header = Message()
    header["content-type"] = content_type
    if encoding := header.get_content_charset():
        try:
            return body.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            pass
    return trafilatura.utils.decode_file(body)


def _feed_challenge_prefix(parser: HTMLParser, raw: str) -> None:
    """Parse a one-shot prefix, including text buffered for an unfinished charref."""
    parser.feed(raw)
    # close() would expose unfinished tags/comments as text. Only flush plain
    # text, keeping CDATA buffered for the existing unclosed-script fallback.
    if parser.rawdata and not parser.rawdata.startswith("<") and not parser.cdata_elem:
        parser.handle_data(unescape(parser.rawdata))


class _ChallengeSample(HTMLParser):
    """Weak phrases may occur in noscript, but never inside attributes/comments."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.text = []

    def handle_data(self, data):
        self.text.append(data)


class _ChallengeFound(Exception):
    """Stop parsing as soon as a closed challenge heading settles the result."""


class _ChallengePage(HTMLParser):
    def __init__(self, thin):
        super().__init__(convert_charrefs=True)
        self.thin = thin
        self.hidden = []
        self.heading_tag = None
        self.heading = ""
        self.length = 0
        self.space = False

    def handle_starttag(self, tag, attrs):
        if tag in CHALLENGE_HIDDEN:
            self.hidden.append(tag)
        elif not self.hidden and tag in ("title", "h1"):
            self.heading_tag, self.heading = tag, ""

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
            return
        if tag == self.heading_tag:
            text = self.heading.strip()
            if CHALLENGE_HEADING.fullmatch(text) or (
                tag == "title" and CHALLENGE_TITLE.fullmatch(text)
            ):
                raise _ChallengeFound
            self.heading_tag = None

    def count_text(self, data):
        if self.length >= self.thin:
            return
        for token in re.finditer(r"\s+|\S+", data):
            if token[0].isspace():
                self.space = self.length > 0
            else:
                self.length += token.end() - token.start() + self.space
                self.space = False
                if self.length >= self.thin:
                    return

    def handle_data(self, data):
        if self.hidden:
            return
        self.count_text(data)
        if self.heading_tag and len(self.heading) <= 256:
            self.heading += HTML_SPACE.sub(" ", data)[:257]
            self.heading = HTML_SPACE.sub(" ", self.heading)


def _has_challenge_hint(low: bytes | str, strong: tuple, pairs: tuple) -> bool:
    for tok in strong:
        if tok in low:
            return True
    for a, b in pairs:
        if b not in low:
            continue
        pos = low.find(a)
        while pos != -1:
            if b in low[pos : pos + 64]:
                return True
            pos = low.find(a, pos + 1)
    return False


def looks_blocked(html: bytes | str, thin: int = 200) -> bool:
    """Strong interstitial markers always count; incidental prose/noscript does not.

    A challenge heading still counts on a long boilerplate interstitial. Weak phrases
    elsewhere only count when the visible page is thin, not in a complete article.
    """
    prefix = html[:CHALLENGE_SCAN_BYTES]
    if isinstance(prefix, bytes):
        if not _has_challenge_hint(prefix.lower(), CHALLENGE_STRONG_B, CHALLENGE_PAIRS_B):
            return False
        sample = decode(prefix[:60_000])
    else:
        if not _has_challenge_hint(prefix.lower(), CHALLENGE_STRONG_S, CHALLENGE_PAIRS_S):
            return False
        sample = prefix[:60_000]
    if CHALLENGE.search(sample):
        return True
    sample_parser = _ChallengeSample()
    _feed_challenge_prefix(sample_parser, sample)
    weak = bool(CHALLENGE_TEXT.search("".join(sample_parser.text)))
    truncated = len(html) > CHALLENGE_SCAN_BYTES
    raw = prefix.decode("utf-8", errors="replace") if isinstance(prefix, bytes) else prefix
    parser = _ChallengePage(thin if weak and not truncated else 0)
    try:
        _feed_challenge_prefix(parser, raw)
    except _ChallengeFound:
        return True
    # Preserve the conservative fallback for an unclosed script. Its raw text
    # remains buffered by HTMLParser until a matching closing tag arrives.
    if parser.cdata_elem == "script":
        parser.count_text(parser.rawdata)
    return not truncated and weak and parser.length < thin


META_REFRESH = re.compile(r"<meta\b[^>]*\bhttp-equiv\s*=\s*['\"]?refresh['\"]?[^>]*>", re.I)
META_CONTENT = re.compile(r"""\bcontent\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.I)


def meta_refresh_target(html: str, base_url: str) -> str | None:
    """Target URL of an instant `<meta http-equiv="refresh" content="0..5; url=...">` redirect."""
    if len(html) > 100_000:
        return None
    m = META_REFRESH.search(html)
    if not m:
        return None
    cm = META_CONTENT.search(m.group(0))
    if not cm:
        return None
    val = (cm.group(1) or cm.group(2) or cm.group(3) or "").strip()
    head, sep, rest = re.split(r"([;,])", val, maxsplit=1) if (";" in val or "," in val) else (val, "", "")
    try:
        delay = float(head.strip())
    except ValueError:
        return None
    if delay > 5.0 or not rest:
        return None
    um = re.search(r"\burl\s*=\s*['\"]?([^'\"\s>]+)", rest, re.I)
    if not um:
        return None
    target = urljoin(base_url, um.group(1).strip())
    return None if target == base_url else target


# Page chrome that never carries the evidence: dropped before the whole-page conversion.
# Note: <form> is NOT dropped unconditionally because ASP.NET WebForms wraps the entire <body> in
# one <form>; small sign-up/search forms are stripped separately below.
CHROME = (
    "//script|//style|//noscript|//svg|//template|//iframe|//nav|//footer|//aside"
    "|//*[@role='navigation' or (@role='banner' and not(self::header)) or @role='contentinfo' or @aria-hidden='true' or @hidden]"
    "|//a[contains(concat(' ', @class, ' '), ' headerlink ') or normalize-space()='¶']"  # heading permalinks
)
# Small cookie/consent banners and div-based site chrome (sidebars, nav menus, related posts,
# share bars, comment blocks) stripped from whole-page Markdown unless they wrap real content.
CHROME_IDS = frozenset((
    "onetrust-consent-sdk", "onetrust-banner-sdk", "cybotcookiebotdialog",
    "cookie-law-info-bar", "cookieconsent", "sidenav", "sidebar", "leftmenu",
    "leftmenuinner", "right-sidebar", "left-sidebar", "site-header", "site-footer",
    "topnav", "top-nav", "main-nav", "comments", "respond", "disqus_thread",
))
CHROME_TOKENS = (
    "cookie-banner", "cookie-consent", "consent-banner", "cc-window", "cc-banner",
    "sidebar", "sidenav", "side-nav", "breadcrumb", "related-post", "related-article",
    "related-content", "recirc", "marquee-carousel",
    "share-button", "social-share", "site-footer", "site-header", "footer-links",
    "nav-menu", "navbar", "comment-list", "newsletter",
)
CHROME_TOKEN_RE = re.compile(
    r"(?:^|[\s_-])(?<!has[-_])(?<!with[-_])(?<!no[-_])(?:" + "|".join(re.escape(t) for t in CHROME_TOKENS) + r")(?:$|[\s_-])",
    re.I,
)
FENCE = re.compile(r"^\s*```", re.M)
TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$", re.M)
MONEY = re.compile(r"[$€£¥]\s?\d|\b\d[\d,.]*\s?(?:USD|EUR|GBP)\b")
LINK_TARGET = re.compile(r"\]\([^)]*\)")
BLANKS = re.compile(r"\n{3,}")


# Trafilatura parses with module-level lxml parsers, which are unsafe across threads:
# concurrent calls corrupted the heap and aborted the whole gateway. Trafilatura calls stay
# serialized under LXML_LOCK; our own lxml parses use a fresh per-call HTMLParser() safely.
LXML_LOCK = threading.Lock()


def parse_tree(html: bytes | str) -> lxml.html.HtmlElement | None:
    cleaned = XML_CTRL.sub("", XML_DECLARATION.sub("", decode_html(html), count=1))
    try:
        return lxml.html.fromstring(
            cleaned,
            parser=lxml.html.HTMLParser(remove_comments=True, collect_ids=False, huge_tree=True),
        )
    except (lxml.etree.ParserError, ValueError):
        return None


def extract_meta(tree: lxml.html.HtmlElement, url: str) -> dict:
    """Fast metadata extraction directly from a parsed lxml tree (~0.3ms vs ~28ms for htmldate)."""
    title = author = date = sitename = desc = canonical = None
    metas: dict[str, str] = {}
    for el in tree.xpath(".//head/meta | .//meta[@property or @name or @itemprop]"):
        k = (el.get("property") or el.get("name") or el.get("itemprop") or "").strip().lower()
        v = (el.get("content") or "").strip()
        if k and v and k not in metas:
            metas[k] = v

    t_el = tree.find(".//title")
    if t_el is not None and (t_txt := (t_el.text_content() or "").strip()):
        title = HTML_SPACE.sub(" ", t_txt)
    if not title:
        title = metas.get("og:title") or metas.get("twitter:title")

    author = metas.get("author") or metas.get("article:author") or metas.get("dc.creator") or metas.get("parsely-author")
    sitename = metas.get("og:site_name") or metas.get("application-name")
    desc = metas.get("description") or metas.get("og:description") or metas.get("twitter:description")

    for k in META_DATE_KEYS:
        if k in metas and (m := DATE_ISO.search(metas[k])):
            date = m.group(1)
            break

    if not date or not author:
        for sc in tree.xpath(".//script[@type='application/ld+json']"):
            raw = (sc.text or "").strip()
            if not raw or len(raw) > 200_000:
                continue
            try:
                data = json.loads(raw)
            except (ValueError, RecursionError):
                continue
            stack = data if isinstance(data, list) else [data]
            while stack:
                obj = stack.pop()
                if not isinstance(obj, dict):
                    continue
                if isinstance(obj.get("@graph"), list):
                    stack.extend(obj["@graph"])
                if not date:
                    for dk in ("datePublished", "dateCreated", "uploadDate"):
                        if isinstance(obj.get(dk), str) and (m := DATE_ISO.search(obj[dk])):
                            date = m.group(1)
                            break
                if not author and "author" in obj:
                    a = obj["author"]
                    if isinstance(a, list) and a:
                        a = a[0]
                    if isinstance(a, dict) and isinstance(a.get("name"), str):
                        author = a["name"].strip() or None
                    elif isinstance(a, str):
                        author = a.strip() or None

    if not date:
        # An inline date can describe a historical event rather than publication.
        header_date = None
        for t in tree.xpath(".//time[@datetime] | .//relative-time[@datetime]"):
            if not (m := DATE_ISO.search(t.get("datetime") or "")):
                continue
            key = (t.get("itemprop") or t.get("property") or "").lower()
            if "pubdate" in t.attrib or key in META_DATE_KEYS:
                date = m.group(1)
                break
            if not key and not header_date and t.xpath("ancestor::header"):
                header_date = m.group(1)
        date = date or header_date

    for lnk in tree.xpath(".//head/link[@rel='canonical']"):
        if href := (lnk.get("href") or "").strip():
            canonical = href
            break

    return {
        "title": title,
        "author": author,
        "published_at": date,
        "site_name": sitename,
        "description": desc,
        "canonical_url": canonical or url,
    }


def _trim_edge_nav(root: lxml.html.HtmlElement) -> None:
    """Drop pure link-list navigation bars at the top of a page and copyright/link footers at the
    bottom when they sit wholly outside the main content anchors. Leaves hub/list pages intact."""
    block_tags = frozenset(("ul", "ol", "menu", "nav", "div", "p", "section", "aside", "footer", "table", "dl"))
    # Find document-order span of primary content anchors (prose paragraphs, headings, media, tables).
    prose_anchors = [
        el for el in root.iter()
        if isinstance(el.tag, str) and el.tag.lower() in ("p", "blockquote", "pre", "dd")
    ]
    real_prose = []
    for el in prose_anchors:
        total = len("".join(el.text_content().split()))
        lchars = sum(len("".join(a.text_content().split())) for a in el.xpath(".//a"))
        if total - lchars >= 60:
            real_prose.append((el, total - lchars))
    if len(real_prose) >= 2 and sum(c for _, c in real_prose) >= 500:
        anchor_set = {el for el, _ in real_prose}
    else:
        anchor_set = {
            el for el in root.iter()
            if isinstance(el.tag, str) and el.tag.lower() in ("h1", "h2", "img", "picture", "article", "main", "table")
        }
        if not anchor_set:
            return

    # Map each element to its document order index; locate first and last anchor positions.
    order = {el: i for i, el in enumerate(root.iter())}
    first_anchor = min(order[el] for el in anchor_set if el in order)
    last_anchor = max(order[el] for el in anchor_set if el in order)

    doomed = []
    for el in root.iter():
        if not isinstance(el.tag, str) or el.tag.lower() not in block_tags or el is root:
            continue
        pos = order[el]
        sub_end = max((order.get(d, pos) for d in el.iter()), default=pos)
        at_head = sub_end < first_anchor
        at_tail = pos > last_anchor
        if not (at_head or at_tail):
            continue
        if el.xpath(".//h1|.//h2|.//h3|.//img|.//picture|.//video|.//pre|.//form"):
            continue
        txt = "".join(el.text_content().split())
        if not txt or len(txt) > 600:
            continue
        links = el.xpath(".//a")
        lchars = sum(len("".join(a.text_content().split())) for a in links)
        is_nav = len(links) >= 3 and lchars * 100 >= len(txt) * 80 and (lchars // len(links)) <= 35
        is_copy = at_tail and len(txt) <= 220 and len(links) <= 6 and any(
            k in el.text_content().lower() for k in ("©", "all rights reserved", "(c) 20")
        )
        if is_nav or is_copy:
            doomed.append(el)
    for el in doomed:
        if el.getparent() is not None:
            el.drop_tree()


def _prose_stats(tree: lxml.html.HtmlElement) -> tuple[int, int]:
    """Count genuine non-link prose paragraphs and their total non-link character count."""
    prose_ps = 0
    prose_chars = 0
    for p in tree.xpath("//p"):
        total = len(" ".join(p.text_content().split()))
        if total < 60:
            continue
        link_c = sum(len(" ".join(a.text_content().split())) for a in p.xpath(".//a"))
        non_link = total - link_c
        if non_link >= 60:
            prose_ps += 1
            prose_chars += non_link
    return prose_ps, prose_chars


def _has_article_prose(tree: lxml.html.HtmlElement) -> bool:
    """True when the page has genuine multi-paragraph non-link prose (not a link list/hub)."""
    prose_ps, prose_chars = _prose_stats(tree)
    return prose_ps >= 2 and prose_chars >= 400


STATE_ASSIGNMENT = re.compile(r"^(?:window\.)?__(?:INITIAL_STATE|NUXT)__\s*=\s*")
ARTICLE_ARRAY_FIELDS = ("articleBody", "paragraphs", "body", "content")
ARTICLE_TYPES = frozenset(("Article", "NewsArticle", "BlogPosting", "TechArticle", "ScholarlyArticle"))


def _article_nodes(data):
    """Follow only known page wrappers, never account/config trees or collections of posts."""
    stack = [("", data)]
    while stack:
        key, obj = stack.pop()
        if isinstance(obj, list) and len(obj) == 1:
            obj = obj[0]
        if not isinstance(obj, dict):
            continue
        yield obj, key in ("article", "post")
        for field in ("state", "data", "props", "pageProps", "page", "article", "post"):
            if field in obj:
                stack.append((field, obj[field]))


def _article_text(body: str) -> str:
    if "<" in body and ">" in body:
        fragment = parse_tree(f"<div>{body}</div>")
        if fragment is None:
            return ""
        _strip_chrome(fragment)
        body = " ".join(fragment.itertext())
    return HTML_SPACE.sub(" ", body).strip()


def _article_paragraphs(obj: dict, thin_chars: int, named: bool = False) -> str:
    """Accept one complete bounded array of prose, never a prefix of mixed application data."""
    types = obj.get("@type", [])
    if not isinstance(types, list):
        types = [types]
    typed = any(isinstance(t, str) and t.rsplit("/", 1)[-1] in ARTICLE_TYPES for t in types)
    if types and not typed:
        return ""
    fields = ARTICLE_ARRAY_FIELDS if named or typed else ("articleBody",)
    for field in fields:
        values = obj.get(field)
        if not isinstance(values, list) or not 1 <= len(values) <= 80:
            continue
        if not all(isinstance(v, str) for v in values) or sum(map(len, values)) > 100_000:
            continue
        paragraphs = [_article_text(v) for v in values]
        if any(len(p) < 20 or " " not in p or p.startswith(("{", "[", "/", "http:", "https:"))
               for p in paragraphs):
            continue
        body = "\n\n".join(paragraphs)
        if text_len(body) >= thin_chars:
            return body
    return ""


def _state_article(tree: lxml.html.HtmlElement, thin_chars: int) -> str:
    """Read literal JSON only. Never walk arbitrary application state (accounts,
    configuration, related posts) looking for strings that resemble prose."""
    remaining = 2_000_000
    for script in tree.xpath(".//script[not(@src)]"):
        raw = (script.text or "").strip()
        if not raw or len(raw) > remaining or script.get("id") == "__NEXT_DATA__":
            continue
        if match := STATE_ASSIGNMENT.match(raw):
            raw = raw[match.end():].removesuffix(";")
        elif script.get("type") != "application/json":
            continue
        remaining -= len(raw)
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        for obj, named in _article_nodes(data):
            if paragraphs := _article_paragraphs(obj, thin_chars, named):
                return paragraphs
            body = obj.get("articleBody")
            if not body and named:
                body = obj.get("body") or obj.get("content")
            if isinstance(body, str) and len(body) >= thin_chars:
                body = _article_text(body)
                if text_len(body) >= thin_chars and not body.startswith(("{", "[", "http:", "https:")):
                    return body
    return ""


def _extract_embedded_json(tree: lxml.html.HtmlElement, thin_chars: int = 200) -> str:
    """Recover public page text from structured data when the HTML body is a JS shell."""
    parts: list[str] = []
    seen: set[str] = set()

    def push(val: str, heading: bool = False, minimum: int = 20):
        s = HTML_SPACE.sub(" ", val).strip()
        if len(s) < (5 if heading else minimum) or s in seen:
            return
        # Skip URLs, code/CSS/path tokens, and raw JSON strings.
        if s.startswith(("http://", "https://", "/", "{", "[")) or (" " not in s and not heading):
            return
        seen.add(s)
        parts.append(f"## {s}" if heading else s)

    # 1. JSON-LD articleBody / description / mainEntity
    for sc in tree.xpath(".//script[@type='application/ld+json' and not(@src)]"):
        raw = (sc.text or "").strip()
        if not raw or len(raw) > 500_000:
            continue
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        stack = [data]
        while stack:
            obj = stack.pop()
            if isinstance(obj, list):
                stack.extend(reversed(obj))
                continue
            if not isinstance(obj, dict):
                continue
            for field in ("@graph", "mainEntity", "acceptedAnswer"):
                if field in obj:
                    stack.append(obj[field])
            if ("acceptedAnswer" in obj or obj.get("@type") == "Product") and isinstance(obj.get("name"), str):
                push(obj["name"], heading=True)
            if obj.get("@type") == "Product" and "offers" in obj:
                stack.append(obj["offers"])
            if obj.get("@type") == "Offer":
                price, currency = obj.get("price"), obj.get("priceCurrency")
                if isinstance(price, (int, float, str)) and isinstance(currency, str):
                    availability = obj.get("availability")
                    status = availability.rsplit("/", 1)[-1] if isinstance(availability, str) else ""
                    push(f"{price} {currency} {status}", minimum=3)
            if isinstance(obj.get("headline"), str):
                push(obj["headline"], heading=True)
            for k in ("articleBody", "text", "description"):
                if isinstance(obj.get(k), str):
                    push(obj[k])
            if body := _article_paragraphs(obj, thin_chars):
                # Hydration often repeats this same article. Keep just one bounded body.
                return "\n\n".join([*parts, body])

    # 2. Next.js __NEXT_DATA__ payload
    nd = tree.xpath(".//script[@id='__NEXT_DATA__' and not(@src)]")
    if nd and (raw := (nd[0].text or "").strip()) and len(raw) <= 2_000_000:
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError):
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get("props"), dict):
            page_props = payload["props"].get("pageProps")
            for obj, named in _article_nodes(page_props):
                if body := _article_paragraphs(obj, thin_chars, named):
                    title = obj.get("headline") or obj.get("title")
                    if isinstance(title, str):
                        push(title, heading=True)
                    return "\n\n".join([*parts, body])
            skip_keys = frozenset((
                "cookies", "cookie", "consent", "privacy", "legal", "footer", "header",
                "navigation", "nav", "menu", "menus", "seo", "meta", "locale", "locales",
                "translations", "i18n", "theme", "styles", "css", "gtm", "analytics",
                "globalNav", "leftNav", "breadcrumb", "breadcrumbs",
            ))
            text_keys = frozenset((
                "title", "displayName", "headline", "heading", "name", "subtitle",
                "summary", "description", "body", "content", "text", "markdown",
                "html", "value", "excerpt", "abstract", "overview", "features", "specs",
            ))
            stack = [(page_props, "", 0)]
            while stack and len(parts) < 120:
                cur, key, depth = stack.pop()
                if depth > 14 or cur is None:
                    continue
                if isinstance(cur, str):
                    kl = key.lower()
                    if key in text_keys or any(t in kl for t in ("title", "desc", "body", "content", "summary", "text", "feature", "overview")):
                        txt = cur
                        if "<" in txt and ">" in txt:
                            try:
                                txt = lxml.html.fromstring(txt, parser=lxml.html.HTMLParser()).text_content()
                            except Exception:
                                pass
                        push(txt, heading=kl in ("title", "headline", "heading", "displayname"))
                elif isinstance(cur, dict):
                    for k, v in reversed(list(cur.items())):
                        kl = k.lower()
                        if k in skip_keys or any(sk in kl for sk in ("cookie", "consent", "footer", "nav", "menu", "analytics")):
                            continue
                        stack.append((v, k, depth + 1))
                elif isinstance(cur, list):
                    # The guarded article path above owns these fields. Generic traversal
                    # must not re-admit mixed, oversized or unrelated paragraph arrays.
                    if key in ARTICLE_ARRAY_FIELDS:
                        continue
                    for item in reversed(cur[:80]):
                        stack.append((item, key, depth + 1))

    if text_len("\n\n".join(parts)) < thin_chars:
        if body := _state_article(tree, thin_chars):
            return body

        # Next.js App Router RSC flight chunks (`self.__next_f.push([1,"..."])`)
        for sc in tree.xpath(".//script"):
            raw = sc.text or ""
            if "__next_f.push" not in raw or len(raw) > 500_000:
                continue
            for m in re.finditer(r'__next_f\.push\(\[1,\s*"((?:\\.|[^"\\]){20,})"\]\)', raw):
                try:
                    chunk = json.loads(f'"{m.group(1)}"')
                except ValueError:
                    continue
                for sm in re.finditer(r'"([A-ZÀ-ÖØ-Ý0-9][^"\\]{24,400})"', chunk):
                    s = sm.group(1)
                    if " " in s and not s.startswith(("http", "/", "M0", "M1", "rgba(", "rgb(")) and "{{" not in s:
                        push(s)
                if len(parts) >= 80:
                    break

    return "\n\n".join(parts)


HIDDEN_STYLE = re.compile(r"(?:^|;)\s*display\s*:\s*none\b", re.I)


def _strip_chrome(tree: lxml.html.HtmlElement) -> None:
    # Strip cookie/consent overlays and div-based sidebars/menus/share/related/comment widgets
    # without touching containers that wrap real content.
    doomed = []
    for node in tree.xpath("//*[@id or @class]"):
        nid = (node.get("id") or "").strip().lower()
        ncls = (node.get("class") or "").strip().lower()
        if nid in CHROME_IDS or (nid and CHROME_TOKEN_RE.search(nid)) or (ncls and CHROME_TOKEN_RE.search(ncls)):
            doomed.append(node)
    for el in doomed:
        if el.getparent() is not None and not el.xpath(".//h1|.//article|.//main"):
            # Never strip huge content wrappers, except explicit nav/sidebar/comment containers.
            nid = (el.get("id") or "").lower()
            is_sidebar = "side" in nid or "nav" in nid or "menu" in nid or "comment" in nid
            if is_sidebar or (not el.xpath(".//table|.//pre") and len(el.text_content()) < 3000):
                el.drop_tree()
    for node in tree.xpath(CHROME):
        if node.getparent() is not None:
            node.drop_tree()
    for node in tree.xpath("//*[@style]"):
        if node.getparent() is not None and HIDDEN_STYLE.search(node.get("style")):
            node.drop_tree()


def _drop_hidden_microdata(tree: lxml.html.HtmlElement) -> None:
    # Publishers sometimes repeat the entire article in hidden schema.org
    # scopes. They are metadata, not additional chunks of the article body.
    for node in tree.xpath("//*[@itemscope and (@hidden or @aria-hidden='true' or @style)]"):
        if ("hidden" in node.attrib or node.get("aria-hidden") == "true"
                or HIDDEN_STYLE.search(node.get("style", ""))):
            if node.getparent() is not None:
                node.drop_tree()


def _page_markdown_tree(tree: lxml.html.HtmlElement, url: str) -> str:
    # Preserve content headers (<article><header><h1>...) before dropping page-chrome <header>s.
    for hdr in tree.xpath("//article//header | //main//header | //*[@role='main']//header"):
        if ("hidden" not in hdr.attrib and hdr.get("aria-hidden") != "true"
                and hdr.xpath(".//h1|.//h2|.//h3") and not hdr.xpath(".//nav|.//*[@role='navigation']")):
            hdr.drop_tag()
    # Strip small forms (search/newsletter/login); unwrap whole-page WebForms <form> wrappers so
    # html_to_markdown doesn't drop their contents.
    for form in tree.xpath("//form"):
        if form.getparent() is None:
            continue
        if (len(form.text_content().strip()) < 500
                and not form.xpath(".//h1|.//h2|.//article|.//main|.//table|.//pre")
                and len(form.xpath(".//p")) < 3):
            form.drop_tree()
        else:
            form.drop_tag()
    _strip_chrome(tree)
    # Broken markup can put the entire main region inside a site header. Strip
    # headers inside the sole visible main, not its ancestors: we emit only main.
    mains = tree.xpath("//main|//*[@role='main']")
    scope = mains[0] if len(mains) == 1 else tree
    for hdr in scope.xpath(".//header"):
        hdr.drop_tree()
    if len(mains) > 1:
        mains = tree.xpath("//main|//*[@role='main']")
    tree.make_links_absolute(url, resolve_base_href=True, handle_failures="discard")
    root = mains[0] if len(mains) == 1 else tree.find("body")
    if root is None:
        root = tree
    _trim_edge_nav(root)
    page = lxml.html.tostring(root, encoding="unicode")
    md = html_to_markdown.convert(page).content
    return _trim_leading_link_bars(BLANKS.sub("\n\n", md).strip())


BAR_LINK = re.compile(r"\[([^\]\n]{1,30})\]\([^#)\n]+\)")
BLOCK_MARKER = re.compile(r"^[ \t]*(?:#{1,6}\s|```|~~~|>|\||(?:[-+*]|\d+[.)])\s)", re.M)
COPYRIGHT_LINE = re.compile(r"(?:©|\(c\)|copyright\b|all rights reserved\b)", re.I)


def _trim_leading_link_bars(md: str) -> str:
    """Leave indexes, in-body links and fragment tables of contents intact."""
    if len(md) < 1200 or md.count("](") < 5:
        return md
    blocks = md.split("\n\n")

    def prose(block: str) -> bool:
        return _is_prose_block(block) and ("\n" in block or not COPYRIGHT_LINE.match(block))

    drop = set()
    for i, block in enumerate(blocks):
        if BLOCK_MARKER.search(block) or prose(block):
            break
        if "\n" in block or not block.startswith("[") or BAR_LINK.sub("", block).strip():
            continue
        labels = BAR_LINK.findall(block)
        if len(labels) >= 5 and sum(map(len, labels)) <= 16 * len(labels):
            drop.add(i)
    if drop and sum(prose(b) and not BLOCK_MARKER.search(b) for b in blocks) >= 2:
        return "\n\n".join(b for i, b in enumerate(blocks) if i not in drop)
    return md


def page_markdown(html: bytes | str, url: str) -> str:
    """The whole main region (or body) as Markdown with absolute links and tables. Broader than
    the article extraction: keeps lists, link hubs, READMEs and pricing grids that Trafilatura
    treats as boilerplate."""
    tree = parse_tree(html)
    if tree is None:
        return ""
    return _page_markdown_tree(tree, url)


PAGE_LINK = re.compile(r"(?<!!)\[([^\]]*)\]\((?!#)[^)]*\)")


def link_share(md: str) -> float:
    """Fraction of the readable text that is link text. Articles sit near 0.0-0.2 (Wikipedia
    0.21); front pages, release lists and link hubs at 0.35-0.8, where the links are the content."""
    return sum(len(t) for t in PAGE_LINK.findall(md)) / max(1, text_len(md))


def evidence(md: str) -> dict[str, int]:
    """Countable structure an agent may need verbatim: code blocks, table rows and prices."""
    return {"code blocks": len(FENCE.findall(md)) // 2, "table rows": len(TABLE_ROW.findall(md)), "prices": len(MONEY.findall(md))}


def text_len(md: str) -> int:
    """Characters of readable text, not counting link targets or table pipes."""
    return len(re.sub(r"[|\-\s]+", " ", LINK_TARGET.sub("]", md)))


# Stop at the next tag opener even if '>' is missing. Check attributes independently
# so repeated attributes never multiply the cost of scanning the rest of the tag.
MOUNT = re.compile(
    rb"""<(div|main|section)\b(?=[^<>]{0,1024}\bid\s*+=\s*+["']?(root|app|__next|__nuxt|svelte|main-app)\b)"""
    rb"""[^<>]{0,2048}+>\s*+</\1>|<app-root\b""", re.I,
)
PASS_INPUT = re.compile(rb"""<input\b[^>]{0,1024}\btype\s*=\s*["']?password\b""", re.I)
ACCESS_WALL = re.compile(
    rb"""<input\b[^>]{0,1024}\btype\s*=\s*["']?password\b|"isAccessibleForFree"\s*:\s*"?false\b"""
    rb"|\b(?:log(?:ged)?\s*in|sign(?:ed)?\s*in|subscribe)\b[^<>.]{0,48}?\s+to\s+(?:continue|read|view|access|see)\b"
    rb"|<(?:h1|title)\b[^>]{0,1024}>\s*(?:log\s*in|sign\s*in)\s*</",
    re.I,
)
EMBEDDED_WALL = re.compile(
    # Only try the alternatives at a tag opener or the start of a word/key.
    rb"(?=<|\b\w)(?:" + ACCESS_WALL.pattern
    + rb"""|isAccessibleForFree["']?\s*:\s*["']?false\b"""
    + rb"""|(?:isPremium|paywall|requiresSubscription)["']?\s*:\s*true\b"""
    + rb"""|contentTier["']?\s*:\s*["']locked["']"""
    + rb"""|<meta\b(?=[^<>]{0,2048}\bitemprop\s*+=\s*+["']?isAccessibleForFree\b)"""
    + rb"""[^<>]{0,2048}\bcontent\s*+=\s*+["']?false\b"""
    + rb"""|(?:subscribers?|members?)[ -]only\b)""",
    re.I,
)
ACCESS_WALL_NO_PASS = re.compile(
    rb""""isAccessibleForFree"\s*:\s*"?false\b"""
    rb"|\b(?:log(?:ged)?\s*in|sign(?:ed)?\s*in|subscribe)\b[^<>.]{0,48}?\s+to\s+(?:continue|read|view|access|see)\b"
    rb"|<(?:h1|title)\b[^>]{0,1024}>\s*(?:log\s*in|sign\s*in)\s*</",
    re.I,
)


def _has_body_access_wall(tree, raw: bytes) -> bool:
    """True when a login/paywall sits in page content, ignoring header/nav login bars."""
    if ACCESS_WALL_NO_PASS.search(raw):
        return True
    if not PASS_INPUT.search(raw):
        return False
    if tree is None:
        return True
    return bool(tree.xpath("//input[translate(@type,'PASSWORD','password')='password' and not(ancestor::header or ancestor::nav or ancestor::footer or ancestor::aside)]"))
LOADING = re.compile(
    rb">\s*(?:loading\b|please wait\b|redirecting\b|(?:please )?enable javascript\b"
    rb"|you(?:'re| are| will be) (?:being )?redirected\b)", re.I,
)
NOSCRIPT_JS = re.compile(rb"<noscript[\s\S]{0,400}?javascript", re.I)
INLINE_SCRIPT = re.compile(rb"<script\b[^>]*>([\s\S]*?)</script>", re.I)


def looks_js_shell(html: bytes | str, text_chars: int, thin: int = 200) -> bool:
    """Almost no readable text and the marks of a page that builds itself in the browser: an empty
    app mount point, a noscript plea, or more script than page. A short page with an analytics
    tag (example.com) is just short, and complete."""
    if text_chars >= thin:
        return False
    raw = html.encode() if isinstance(html, str) else html
    if MOUNT.search(raw) or NOSCRIPT_JS.search(raw) or LOADING.search(raw) or ACCESS_WALL_NO_PASS.search(raw):
        return True
    if PASS_INPUT.search(raw):
        if _has_body_access_wall(parse_tree(decode(raw[:2_000_000])), raw):
            return True
    script_count = raw.lower().count(b"<script")
    if script_count < 4 and sum(len(m) for m in INLINE_SCRIPT.findall(raw[:2_000_000])) < 2000:
        return not text_chars and script_count > 0
    # Analytics and inline data are common even on complete, short pages.
    # Require substantial evidence in the body itself, not a 45-char error/redirect stub.
    if text_chars < 40 or looks_blocked(html, thin):
        return True
    tree = parse_tree(decode(raw[:2_000_000]))
    if tree is None:
        return True
    _strip_chrome(tree)
    for node in tree.xpath("//head|//header|//form|//button|//*[@role='dialog' or @role='alert']"):
        if node.getparent() is not None:
            node.drop_tree()
    mains = tree.xpath("//main|//*[@role='main']")
    root = mains[0] if len(mains) == 1 else tree
    labels = set()
    for link in root.xpath(".//a"):
        href = link.get("href", "").strip()
        label = " ".join(link.text_content().split())
        if label and href and not href.lower().startswith(("#", "javascript:")):
            labels.add(label)
        link.drop_tree()
    copy_text = " ".join(" ".join(root.itertext()).split())
    words = len(WORD.findall(copy_text))
    if len(labels) >= 3:
        # A directory has descriptive entries; a contact card may have just
        # a name and job title followed by several short profile links.
        if (len(mains) == 1 and sum(map(len, labels)) >= 40) or (len(copy_text) >= 16 and words >= 3):
            return False
    structured = len(mains) == 1 or root.xpath(".//article|.//p|.//dd")
    return not structured or len(copy_text) < 60 or words < 6


FRONTMATTER = re.compile(r"\A(?:<!--[\s\S]*?-->\s*)*---\r?\n[\s\S]*?\r?\n---\r?\n*")
SCHEMA_JSON_BLOCK = re.compile(
    r"\n*```json\s*\n\s*[\{\[][\s\S]*?(?:schema\.org|\"@context\"|\"@type\")[\s\S]*?\n```\s*",
    re.I,
)
MD_NAV_LINK = re.compile(r"!?\[[^\]]{0,160}\](?:\((?:<[^>]*>|[^)]*)\))?")
MD_COOKIE = re.compile(
    r"(?:\bcookies?\b.*\b(?:accept|reject|essential|optional|consent|policy|preferences)\b"
    r"|\b(?:essential|optional|accept|reject|manage)\b.*\bcookies?\b)",
    re.I | re.S,
)
MD_FEEDBACK = re.compile(r"^(?:was this helpful\??|yes\s*no|comments are closed|skip to (?:main )?content)$", re.I)


def _is_prose_block(block: str) -> bool:
    """True when a Markdown block has substantial non-link prose (>= 100 chars outside links)."""
    s = block.strip()
    if not s or s.startswith("#") or s.startswith("```"):
        return False
    plain_txt = re.sub(r"\s+", " ", MD_NAV_LINK.sub("", s)).strip()
    return len(plain_txt) >= 100


def _is_link_only_block(block: str) -> bool:
    s = block.strip()
    if not s or s.startswith("#") or len(s) > 2500 or "[" not in s:
        return False
    stripped = MD_NAV_LINK.sub("", s)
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
    h1_idx = next((i for i, b in enumerate(blocks) if b.startswith("# ") and not b.startswith("##")), -1)
    if h1_idx <= 0 or h1_idx > 60:
        return blocks
    preamble = blocks[:h1_idx]
    link_blocks = sum(1 for b in preamble if _is_link_only_block(b))
    total_links = sum(len(MD_NAV_LINK.findall(b)) for b in preamble)
    long_prose = sum(
        1 for b in preamble
        if not b.startswith((">", "-", "*", "#"))
        and len(re.sub(r"\s+", " ", MD_NAV_LINK.sub("", b)).strip()) >= 260
    )
    if long_prose == 0 and (link_blocks >= 2 or total_links >= 6):
        return blocks[h1_idx:]
    return blocks


def _trim_md_footer_menu(blocks: list[str]) -> list[str]:
    """Drop multi-column footer link menus (short headings + consecutive link-only blocks +
    address/copyright lines) sitting wholly after the last real prose paragraph."""
    last_prose = -1
    for i, b in enumerate(blocks):
        if _is_prose_block(b):
            last_prose = i
    if last_prose < 0 or last_prose >= len(blocks) - 4:
        return blocks
    tail = blocks[last_prose + 1:]
    # Only drop the tail if it has >= 4 link-only blocks and every non-link block in it is a
    # short heading, CTA, address, or chrome line (no real content paragraphs or code/tables).
    link_blocks = 0
    for b in tail:
        s = b.strip()
        if _is_link_only_block(s) or _is_md_chrome_block(s, edge="tail"):
            if _is_link_only_block(s):
                link_blocks += 1
            continue
        if s.startswith("```") or s.startswith("|") or len(s) > 100:
            return blocks
    if link_blocks >= 4:
        return blocks[: last_prose + 1]
    return blocks


def _clean_native_markdown(text: str) -> str:
    """Trim YAML frontmatter, trailing schema.org JSON-LD dumps, and leading/trailing nav,
    cookie-banner, or multi-column footer link blocks from native `text/markdown` responses."""
    body = FRONTMATTER.sub("", text, count=1).strip()
    body = SCHEMA_JSON_BLOCK.sub("\n\n", body).strip()
    blocks = [b.strip() for b in re.split(r"\n{2,}", body) if b.strip()]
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


def markdown_doc(body: bytes) -> dict:
    raw = decode(body).strip()
    m = re.search(r"^#\s+(.+)$", raw[:5000], re.M) or re.search(r"^title:\s*(.+)$", raw[:2000], re.M)
    title = m.group(1).strip().strip('"\'') if m else None
    return {"title": title, "content": _clean_native_markdown(raw)}


def json_doc(body: bytes) -> dict:
    text = decode(body)
    try:
        text = json.dumps(json.loads(text), indent=1, ensure_ascii=False)
    except ValueError:
        pass
    return {"title": None, "content": f"```json\n{text.strip()}\n```"}


HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$", re.M)


def _heading_matches(text: str):
    """Scan lines once, excluding fences without changing original character offsets."""
    fence = ""
    for line in re.finditer(r"[^\n]+\n?|\n", text):
        # Possessive runs cannot backtrack into the info string on long marker lines.
        marker = re.match(r" {0,3}(`{3,}+|~{3,}+)(.*)", line.group())
        if fence:
            if (marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence)
                    and not marker[2].strip(" \t\r")):
                fence = ""
        elif marker and (marker[1][0] == "~" or "`" not in marker[2]):
            fence = marker[1]
        else:
            heading = HEADING.match(text, line.start(), line.end())
            if heading:
                yield heading


def headings(text: str, limit: int = 80) -> list[dict]:
    """Markdown headings with their character offsets, for picking a section or an offset."""
    return [{"level": len(m.group(1)), "title": plain(m.group(2))[:120], "offset": m.start()} for m in _heading_matches(text)][:limit]


def plain(md: str) -> str:
    """Heading text without link targets or permalink marks: "[Task groups](https://…)¶" -> "Task groups"."""
    return LINK_TARGET.sub("]", md).replace("[", "").replace("]", "").rstrip("¶ ").strip()


def section(text: str, name: str) -> str | None:
    """The text under the first heading containing `name` (case-insensitive), up to the next
    heading of the same or a higher level."""
    want = name.strip().lower().lstrip("#").strip()
    marks = list(_heading_matches(text))
    for i, m in enumerate(marks):
        if want and want in plain(m.group(2)).lower():
            level = len(m.group(1))
            end = next((n.start() for n in marks[i + 1:] if len(n.group(1)) <= level), len(text))
            return text[m.start():end].strip()
    return None


INLINE_HTML_TAG = re.compile(r"</?(?:u|ins|del|mark|small)>", re.I)
ARTICLE_STRIP_HINTS = (
    "print-", "newsletter", "related-", "recirc", "reading-list",
    "social-share", "share-", "cookie-", "promo-box",
)
ARTICLE_STRIP_RE = re.compile(
    r"(?:^|[\s_-])(?:print-header|print-footer|print-only|newsletter|related-post|"
    r"related-article|related-stories|related-content|recirc|reading-list|"
    r"social-share|share-button|share-bar|cookie-banner|cookie-consent|promo-box)(?:$|[\s_-])",
    re.I,
)
BLOCK_TAGS = frozenset((
    "div", "p", "ul", "ol", "table", "blockquote", "pre", "section", "article", "header", "footer", "figure",
))


def _normalize_article_tree(tree: lxml.html.HtmlElement) -> bool:
    """Clean universal article-page chrome and fix split/nested body containers before Trafilatura.

    Returns True when a primary article-body selector matched (strong signal of an article page).
    """
    _drop_hidden_microdata(tree)
    # An inline profile link may have a hover card with a list of unrelated
    # headlines between two more copies of the same profile link.
    for card in tree.xpath("//span/a[@href]/following-sibling::*[1][self::span]"):
        href = card.getprevious().get("href")
        links = card.xpath(".//a")
        if len(links) >= 3 and href and href == links[0].get("href") == links[-1].get("href"):
            card.drop_tree()

    # 1. Drop nested <article> recommendation cards inside a prose-bearing outer <article>.
    for nested in tree.xpath("//article//article"):
        if nested.getparent() is not None:
            outer = next((a for a in nested.iterancestors("article")), None)
            if outer is not None:
                n_len = len(" ".join(nested.text_content().split()))
                o_len = len(" ".join(outer.text_content().split()))
                if o_len - n_len >= 400:
                    nested.drop_tree()

    # 2. Drop small (<1500 chars) print-chrome, newsletter, related-stories, share, and cookie widgets;
    #    promote leaf prose `<div class="...paragraph...">` nodes to `<p>` so strict precision mode
    #    never discards div-wrapped article paragraphs.
    doomed = []
    for el in tree.iter():
        if not isinstance(el.tag, str):
            continue
        nid = el.get("id")
        ncls = el.get("class")
        if not nid and not ncls:
            continue
        blob = f"{nid or ''} {ncls or ''}".lower()
        if any(h in blob for h in ARTICLE_STRIP_HINTS) and ARTICLE_STRIP_RE.search(blob):
            doomed.append(el)
        elif (
            el.tag == "div"
            and ncls
            and "paragraph" in ncls.lower()
            and not any(isinstance(c.tag, str) and c.tag.lower() in BLOCK_TAGS for c in el)
            and len(" ".join(el.text_content().split())) >= 40
        ):
            el.tag = "p"
    for el in doomed:
        if el.getparent() is not None and not el.xpath(".//article|.//main|.//h1"):
            if len(" ".join(el.text_content().split())) < 1500:
                el.drop_tree()

    # 3. Fix Trafilatura's `next(BODY_XPATH)` single-element pick on multi-chunk and nested bodies.
    hits = [h for h in BODY_XPATH[0](tree) if h is not None]
    if len(hits) >= 2:
        hit_set = set(hits)
        top_hits = [h for h in hits if not any(a in hit_set for a in h.iterancestors())]
        prose_hits = [h for h in top_hits if len(" ".join(h.text_content().split())) >= 250]
        if len(prose_hits) >= 2:
            first = prose_hits[0]
            first_anc = set(first.iterancestors())
            shared_container = any(
                a.tag in ("article", "main") or "article" in (a.get("class") or "").lower()
                for a in first_anc
                if all(a in set(h.iterancestors()) for h in prose_hits[1:])
            )
            if shared_container:
                for extra in prose_hits[1:]:
                    for child in list(extra):
                        first.append(child)
                    if extra.getparent() is not None:
                        extra.drop_tree()
        elif len(top_hits) == 1:
            outer = top_hits[0]
            inners = [h for h in hits if h is not outer and outer in set(h.iterancestors())]
            if inners:
                best_inner = max(inners, key=lambda h: len(" ".join(h.text_content().split())))
                in_len = len(" ".join(best_inner.text_content().split()))
                out_len = len(" ".join(outer.text_content().split()))
                if in_len >= 400 and in_len >= out_len * 0.50 and out_len - in_len >= 150:
                    keep_anc = set(best_inner.iterancestors()) | {best_inner}
                    for child in list(outer):
                        if child not in keep_anc:
                            child.drop_tree()
    return bool(hits)


def _trafilatura_text(
    cleaned_html: str | lxml.html.HtmlElement,
    url: str,
    *,
    favor_precision: bool = False,
) -> str:
    # deduplicate stays off: its cache is process-wide, so a page read a third time lost every
    # paragraph seen before.
    with LXML_LOCK:
        out = (trafilatura.extract(
            cleaned_html,
            url=url,
            output_format="markdown",
            include_tables=True,
            include_formatting=True,
            include_links=True,
            include_comments=False,
            favor_precision=favor_precision,
            favor_recall=False,
            deduplicate=False,
        ) or "").strip()
    return INLINE_HTML_TAG.sub("", out) if "<" in out else out


def html_doc(html: bytes | str, url: str) -> dict:
    cleaned = XML_DECLARATION.sub("", decode_html(html), count=1)
    tree = parse_tree(cleaned)
    meta = extract_meta(tree, url) if tree is not None else {
        "title": None, "author": None, "published_at": None,
        "site_name": None, "description": None, "canonical_url": url,
    }
    if not meta["title"]:
        raw = cleaned.encode()
        m = TITLE.search(raw[:200_000])
        meta["title"] = HTML_SPACE.sub(" ", decode(m.group(1))).strip() if m else None
    return {**meta, "content": _trafilatura_text(cleaned, url)}


def extract_html(
    html: bytes | str,
    url: str,
    *,
    article_keep_ratio: float = 0.3,
    hub_link_share: float = 0.3,
    force_article: bool = False,
    thin_chars: int = 200,
) -> tuple[dict, dict]:
    """Single-tree HTML extraction: metadata + Trafilatura for prose articles (computing
    whole-page Markdown lazily only when needed for routing), whole-page Markdown for hub/list
    pages and code/table/pricing docs, and embedded JSON recovery for JS-only shells."""
    cleaned = XML_DECLARATION.sub("", decode_html(html), count=1)
    tree = parse_tree(cleaned)
    embedded = ""
    discussion = False
    links = 0.0
    has_prose = False
    prose_ps = 0
    prose_chars = 0
    has_main = False
    is_article_meta = False
    strict_article_meta = False
    page: str | None = None
    if tree is None:
        meta = {"title": None, "author": None, "published_at": None,
                "site_name": None, "description": None, "canonical_url": url}
        page = ""
    else:
        meta = extract_meta(tree, url)
        prose_ps, prose_chars = _prose_stats(tree)
        has_prose = prose_ps >= 2 and prose_chars >= 400
        mains = tree.xpath("//main|//*[@role='main']")
        has_main = len(mains) == 1
        if has_main:
            discussion = any(
                re.search(r"(?:^|[\s_-])(?:thread|discussion|forum)(?:$|[\s_-])", node.get("class", ""), re.I)
                or node.get("itemtype", "").endswith("/DiscussionForumPosting")
                for node in (mains[0], *mains[0].iterancestors())
            )
        og_type = next(
            ((el.get("content") or "").strip().lower() for el in tree.xpath(".//head/meta[@property='og:type']")),
            "",
        )
        article_els = tree.xpath("//article")
        is_article_meta = og_type.startswith("article") or bool(article_els)
        strict_article_meta = og_type.startswith("article") or (
            len(article_els) == 1 and og_type != "website" and prose_ps >= 3
        )
    if not meta["title"]:
        m = TITLE.search(cleaned[:200_000].encode())
        meta["title"] = HTML_SPACE.sub(" ", decode(m.group(1))).strip() if m else None

    # A link-heavy main can be a narrow index beside a much larger article.
    # Compare the two extractions before treating it as the whole document.
    if tree is not None and not has_prose:
        traf_tree = copy.deepcopy(tree)
        page = _page_markdown_tree(tree, url)
        p = text_len(page)
        if p >= thin_chars and not force_article:
            links = link_share(page)
            hub = (has_main and links >= hub_link_share) or links >= 0.70
            # Keep the fast path only when even the unfiltered document
            # has no more text than the index already captured.
            if hub and sum(len(s) + 1 for t in traf_tree.itertext() if (s := t.strip())) <= p:
                why = f"a list or hub page: {links:.0%} of its text is links"
                doc = {**meta, "variants": {"article": None, "page": page}, "content": page, "backend": "page-markdown"}
                step = {"step": "html", "article_chars": None, "page_chars": len(page), "picked": "page", "why": why}
                return doc, step
        if p < thin_chars and traf_tree.find(".//script") is not None:
            # Trafilatura itself can read JSON-LD on thin pages. Don't let
            # either extractor promote script data behind an access wall.
            if EMBEDDED_WALL.search(cleaned.encode()) or looks_blocked(cleaned, thin_chars):
                for script in traf_tree.xpath(".//script"):
                    script.drop_tree()
            elif not force_article:
                embedded = _extract_embedded_json(traf_tree, thin_chars)
        _normalize_article_tree(traf_tree)
        article = _trafilatura_text(traf_tree, url, favor_precision=False)
    elif tree is not None:
        # Prose pages: run normalized Trafilatura FIRST; only compute whole-page Markdown when
        # the router actually needs to check whether Trafilatura dropped major content/structure.
        # Only copy the tree if we might still need whole-page Markdown.
        need_page_check = not force_article and (
            has_main or len(tree.xpath("//pre")) >= 3
        )
        page_tree = copy.deepcopy(tree) if need_page_check else None
        matched_body = _normalize_article_tree(tree)
        # Use strict precision mode on confirmed single-article pages; fall back to balanced
        # extraction if strict mode drops most of the page's paragraph prose (e.g. non-article docs).
        strict_article = strict_article_meta or (matched_body and prose_ps >= 3 and og_type != "website")
        if strict_article:
            backup_tree = copy.deepcopy(tree)
            article = _trafilatura_text(tree, url, favor_precision=True)
            a = text_len(article)
            if a < max(400, int(prose_chars * 0.35)):
                fallback = _trafilatura_text(backup_tree, url, favor_precision=False)
                if text_len(fallback) > a * 1.5:
                    article = fallback
                    a = text_len(article)
        else:
            article = _trafilatura_text(tree, url, favor_precision=False)
            a = text_len(article)
        if not force_article and page_tree is not None:
            # Fast structural check before paying for full html_to_markdown conversion:
            # convert page_tree only if Trafilatura was short, or the page has >=3 <pre> blocks,
            # or a dedicated <main> has >=6 <tr> rows or far more text than Trafilatura kept.
            should_build_page = a < thin_chars or len(page_tree.xpath("//pre")) >= 3
            if not should_build_page and has_main:
                m_node = page_tree.xpath("//main|//*[@role='main']")[0]
                if len(m_node.xpath(".//tr")) >= 6:
                    should_build_page = True
                else:
                    m_txt = " ".join(m_node.text_content().split())
                    if len(m_txt) > 0:
                        m_links = sum(len(" ".join(lnk.text_content().split())) for lnk in m_node.xpath(".//a"))
                        if (
                            a < article_keep_ratio * len(m_txt)
                            or (not is_article_meta and len(MONEY.findall(m_txt)) >= 10)
                            or (m_links >= hub_link_share * len(m_txt))
                        ):
                            should_build_page = True
            if should_build_page:
                page = _page_markdown_tree(page_tree, url)
        elif not force_article and a < thin_chars:
            # Fallback when no <main> existed but Trafilatura returned thin text
            fresh_tree = parse_tree(cleaned)
            if fresh_tree is not None:
                page = _page_markdown_tree(fresh_tree, url)
    else:
        article = _trafilatura_text(cleaned, url, favor_precision=False)

    a = text_len(article)
    p = text_len(page) if page else 0

    # On shells, Trafilatura may itself return a JSON-LD description. Keep
    # additional structured facts only when the whole description survives.
    if (embedded and text_len(embedded) >= thin_chars
            and (a < thin_chars or (len(embedded) > len(article) and article in embedded))):
        doc = {**meta, "variants": {"article": article, "page": embedded}, "content": embedded, "backend": "embedded-json"}
        step = {"step": "html", "article_chars": len(article), "page_chars": len(embedded), "picked": "embedded-json",
                "why": "recovered content from embedded page JSON"}
        return doc, step

    why = None
    links = link_share(page) if page else 0
    # Prefer article over a link-heavy page ONLY when article is dramatically larger (>2x readable text),
    # protecting healthy link-hub pages (where links are the content) from regression to thin article text.
    keep_article = a >= thin_chars and a > 2.0 * max(p, 1) and (p < thin_chars or links >= hub_link_share)
    # Link-heavy replies still belong to other authors. Explicit page reads keep them.
    if discussion and page and a >= thin_chars and any(
        _is_prose_block(block) and block in page for block in article.split("\n\n")
    ):
        keep_article = True
    # Login instructions and account links are not a recovery, but ignore header/nav login bars.
    if a < thin_chars <= p and _has_body_access_wall(tree, cleaned.encode()):
        keep_article = True
    if page and not force_article and not keep_article:
        ev_a, ev_p = evidence(article), evidence(page)
        # Only fall back to whole-page Markdown for dropped structure when it's real page evidence:
        # code blocks always count; prices only on non-prose pages (pricing/catalog pages, never
        # news articles mentioning dollar figures); table rows require a dedicated <main>.
        lost = None
        if ev_p["code blocks"] >= 3 and ev_a["code blocks"] < 0.9 * ev_p["code blocks"]:
            lost = "code blocks"
        elif has_main:
            if not is_article_meta and p <= 1.6 * max(a, 1) and ev_p["prices"] >= 10 and ev_a["prices"] < 0.85 * ev_p["prices"]:
                lost = "prices"
            elif p <= 2.5 * max(a, 1) and ev_p["table rows"] >= 6 and ev_a["table rows"] < 0.6 * ev_p["table rows"]:
                lost = "table rows"
        if a < thin_chars and (p >= thin_chars or p >= max(40, 1.5 * a)):
            why = f"article extraction kept {a} of {p} text chars"
        elif links >= 0.70 or (has_main and links >= hub_link_share):
            why = f"a list or hub page: {links:.0%} of its text is links"
        elif lost:
            why = f"article extraction kept {ev_a[lost]} of {ev_p[lost]} {lost}"
        elif has_main and a < article_keep_ratio * p:
            why = f"article extraction kept {a} of {p} text chars"
    pick = "page" if why else "article"
    doc = {**meta, "variants": {"article": article, "page": page}, "content": page if pick == "page" else article,
           "backend": "trafilatura" if pick == "article" else "page-markdown"}
    step = {"step": "html", "article_chars": len(article), "page_chars": len(page) if page is not None else None, "picked": pick}
    if why:
        step["why"] = why
    return doc, step


# PDFium is not thread-safe, even for independent documents. Include construction,
# text extraction and native-object teardown in the same process-wide critical section.
PDFIUM_LOCK = threading.Lock()


def pdf_doc(body: bytes, max_pages: int = 300) -> dict:
    with PDFIUM_LOCK:
        return _pdf_doc(body, max_pages)


def _pdf_doc(body: bytes, max_pages: int) -> dict:
    pdf = pdfium.PdfDocument(body)
    try:
        meta = pdf.get_metadata_dict() or {}
        pages = []
        for i in range(min(len(pdf), max_pages)):
            page = pdf[i]
            try:
                textpage = page.get_textpage()
                try:
                    text = textpage.get_text_bounded().replace("\r\n", "\n").replace("\r", "\n").strip()
                finally:
                    textpage.close()
                if text:
                    pages.append(f"[page {i + 1}]\n{text}")
            finally:
                page.close()
        total = len(pdf)
    finally:
        pdf.close()
    content = "\n\n".join(pages)
    if total > max_pages:
        content += f"\n\n[stopped after {max_pages} of {total} pages]"
    return {
        "title": (meta.get("Title") or "").strip() or None,
        "author": (meta.get("Author") or "").strip() or None,
        "published_at": None,
        "content": content,
        "pages": total,
    }


def text_doc(body: bytes) -> dict:
    return {"title": None, "content": decode(body).strip()}


# ---- focus: keep the passages that answer an objective -------------------------------------

STOP = set(
    "a an and are as at be been being but by for from had has have how i if in into is it its "
    "may might more most of on or should that the their there these this those to was were what "
    "when where which who whom whose why will with would you your does do did can could about "
    "than then them they our we us also just only very much many some such".split()
)
WORD = re.compile(r"\w+", re.U)
PROPER_OR_NUM = re.compile(r"\b(?:[A-Z][a-z]{2,}|[A-Z]{2,}|\d{2,})\b")
SENT_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(\[])")
NUMBERED_ITEM = re.compile(r"^\s*\d+[.)]\s+")
DATED_ROW = re.compile(r'^\s*"?\d{4}-\d{2}-\d{2}(?:\b|T)')
NUMERIC_ID = re.compile(r"\b(?:\d+(?:[-./]\d+)+|\d{5,})\b")


def tokens(text: str) -> list[str]:
    return [w for w in WORD.findall(text.lower()) if w not in STOP and len(w) > 1]


def _stem(w: str) -> str:
    return w[:5] if len(w) >= 6 and w.isalpha() else w


def _table_header_end(lines: list[str]) -> int:
    """Index after a pipe header and delimiter, with optional caption and outer pipes."""
    for i in range(min(2, len(lines) - 2)):
        delimiter = lines[i + 1].strip()
        if "|" in lines[i] and "|" in delimiter and all(
            re.fullmatch(r":?-+:?", cell.strip()) for cell in delimiter.strip("|").split("|")
        ):
            return i + 2
    # Some conversions emit rows without a Markdown delimiter.
    if len(lines) >= 3 and all(line.lstrip().startswith("|") for line in lines[:2]):
        return 1
    return 0


def _series_header_end(lines: list[str]) -> int | None:
    """Recognize a plain data block. Zero means dated rows without a header."""
    if len(lines) >= 3 and all(DATED_ROW.match(row) for row in lines[:3]):
        return 0
    if len(lines) < 4 or not any(c.isalpha() for c in lines[0]):
        return None
    if all(DATED_ROW.match(row) for row in lines[1:4]):
        return 1
    return 1 if _delimited_rows(lines[:4]) else None


def _split_long(para: str, target: int) -> list[str]:
    """Split at row or sentence boundaries and repeat column names on every table chunk."""
    if len(para) <= int(target * 1.4):
        return [para]
    lines = para.splitlines()
    series = _series_header_end(lines)
    header_end = _table_header_end(lines) if series is None else series
    table_header = "\n".join(lines[:header_end])
    units = lines[header_end:] if len(lines) > 1 else SENT_SPLIT.split(para)
    out, cur = [], ""
    hdr_prefix = f"{table_header}\n" if table_header else ""
    eff_target = max(250, target - len(hdr_prefix))
    for u in units:
        if series is None:  # Leading and trailing tabs can represent empty cells.
            u = u.strip()
        if not u:
            continue
        sep = "\n" if len(lines) > 1 else " "
        if cur and len(cur) + len(u) + 1 > eff_target:
            out.append(f"{hdr_prefix}{cur}" if hdr_prefix else cur)
            cur = u
        else:
            cur = f"{cur}{sep}{u}" if cur else u
    if cur:
        out.append(f"{hdr_prefix}{cur}" if hdr_prefix else cur)
    return out or [para]


def _is_table(block: str) -> bool:
    lines = block.split("\n", 4)
    return block.startswith("|") or bool(_table_header_end(lines)) or _series_header_end(lines) is not None


def chunks(text: str, target: int = 700) -> list[str]:
    """Paragraph-ish chunks of about `target` chars; a heading stays with the text below it, and
    oversized tables or walls of text split cleanly on line or sentence boundaries."""
    out, cur = [], ""
    for raw_para in re.split(r"\n\s*\n", text):
        raw_para = raw_para.strip(" \r\n") if "\t" in raw_para else raw_para.strip()
        if not raw_para:
            continue
        for para in _split_long(raw_para, target):
            only_heading = cur.startswith("#") and "\n" not in cur
            if cur and not only_heading and (len(cur) + len(para) > target or _is_table(cur) != _is_table(para)):
                out.append(cur)
                cur = para
            else:
                cur = f"{cur}\n\n{para}" if cur else para
    if cur:
        out.append(cur)
    return out


def _series_context(parts: list[str], best: int, header_end: int, budget: int) -> str:
    """Rejoin enough rows on both sides to center a window even at a chunk boundary."""
    prefix = parts[0].partition("\n")[0] + "\n" if header_end else ""

    def edge(step: int) -> int:
        i, available = best, 0
        while available < budget and 0 <= i + step < len(parts):
            i += step
            available += len(parts[i]) - len(prefix)
        return i

    return prefix + "\n".join(p.removeprefix(prefix) for p in parts[edge(-1):edge(1) + 1])


def _focus_window(piece: str, limit: int, score, query: set[str], phrases: list[re.Pattern]) -> str:
    """Keep the best row or sentence whole, then add headers and adjacent context if they fit."""
    lines = piece.splitlines()
    heading = ""
    if len(lines) > 1 and lines[0].startswith("#"):
        heading = lines.pop(0) + "\n"
        if not lines[0]:
            lines.pop(0)
    series = _series_header_end(lines)
    end = _table_header_end(lines) if series is None else series
    header = "\n".join(lines[:end]) + "\n" if end else ""
    # A numbered entry's position is part of the evidence, not a standalone sentence.
    units = lines[end:] if end or series is not None else [
        s for line in lines for s in ([line] if NUMBERED_ITEM.match(line) else SENT_SPLIT.split(line))
    ]
    best, value = max(((i, score(unit)) for i, unit in enumerate(units)), key=lambda pair: pair[1], default=(0, 0))
    if not value and series is None:  # only the heading matched
        return piece[:limit]
    hit = units[best]
    if len(hit) > limit:
        # One very wide cell or run-on sentence: anchor on the actual match.
        low = hit.lower()
        spans = [m.span() for p in phrases if (m := p.search(low))]
        if spans:
            left, right = spans[0]
            for a, z in spans[1:]:
                if max(z, right) - min(a, left) <= limit:
                    left, right = min(a, left), max(z, right)
            pos = (left + right) // 2
        else:
            stems = {_stem(w) for w in query if len(w) >= 6}
            pos = next((m.start() for m in WORD.finditer(low) if m[0] in query or _stem(m[0]) in stems), 0)
        start = min(len(hit) - limit, max(0, pos - limit // 2))
        return hit[start:start + limit]

    if end == 3 and len(header) + len(hit) > limit:
        header = header.split("\n", 1)[1]  # sacrifice the caption before column names
    if len(header) + len(hit) > limit:
        header = ""
    if len(heading) + len(header) + len(hit) > limit:
        heading = ""
    remaining = limit - len(heading) - len(header) - len(hit)
    left = right = best
    while True:
        before = left > 0 and len(units[left - 1]) + 1 <= remaining
        after = right + 1 < len(units) and len(units[right + 1]) + 1 <= remaining
        if not before and not after:
            break
        if before and (not after or best - left < right - best):
            left -= 1
            remaining -= len(units[left]) + 1
        else:
            right += 1
            remaining -= len(units[right]) + 1
    joiner = "\n" if len(lines) > 1 else " "
    window = joiner.join(units[left:right + 1])
    return heading + header + (window if series is not None else window.strip())


def _salient_coverage(out: str, salient: set[str]) -> float:
    out_toks = set(tokens(out))
    out_stems = {_stem(w) for w in out_toks if len(w) >= 6}
    hits = sum(1 for t in salient if t in out_toks or (len(t) >= 6 and _stem(t) in out_stems))
    return hits / len(salient)


# Require an enumeration operator or a plural interrogative. "Which version",
# "how many", "the list of", and "does ... list all" are not requests for rows.
ENUM = re.compile(
    r"\b(?:list|enumerate|name|identify|show|give|return|find)\s+(?:me\s+)?(?:all|every|each|both)\b"
    r"|(?:^|[.?!,:;]\s*)(?:please\s+)?(?:enumerate|list)\s+(?!(?:one|a|the (?:first|last|only)|of)\b)"
    r"|\b(?:names?|roster|set|list)\s+of\s+(?:all|every)\b"
    r"|\b(?:which|what)\s+(?:[a-z-]+\s+){0,2}?(?:[a-z-]{2,}(?<!s)s|people|children)\s+(?:are|were|have|do|did|can|qualify|meet|include|belong)\b",
    re.IGNORECASE,
)
SINGULAR = re.compile(
    r"^(?:how (?:many|much)|does|did|is|was|when|where|why|list (?:price|index|length|size|definition))\b|"
    r"\b(?:which|what)\s+(?:status|process|class|address|business|series|version|year|date|time|method|value|one)\b",
    re.IGNORECASE,
)
URL_REQUEST = re.compile(
    r"\b(?:urls?|uris?|links?|hyperlinks?|hrefs?|web[- ]?(?:sites?|address(?:es)?|pages?)|"
    r"(?:internet|site|online) address(?:es)?|domains?|home[- ]?pages?|permalinks?|hostnames?)\b|https?://",
    re.IGNORECASE,
)
VINTAGE = re.compile(
    r"\b(?:in force|revision date|effective date|vintage|superseded|restated)\b",
    re.IGNORECASE,
)
YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
RELEASE = re.compile(
    r"\b(?:effective|issued|revised|release|preliminary|superseded|binding|restated|version|edition)\b",
    re.IGNORECASE,
)


def set_intent(query: str) -> bool:
    query = query.strip()
    return bool(
        ENUM.search(query) and not (SINGULAR.search(query) or URL_REQUEST.search(query))
    )


# Bounded labels; support parentheses in Wiki targets and quoted titles.
LINK = re.compile(
    r"(!?)\[(\[[\w.-]+\]|[^\[\]\n]{0,500})\]\((?:https?://|#|/|\.\.?/)(?:[^()\n]++|\((?:[^()\n]++|\([^()\n]*+\))*+\))*+\)"
)
ROW = re.compile(r"^(?:\||[-*+] |\d+[.)] )")
SCOPE = re.compile(
    r"^(?:\[truncated|\[omitted|\[\^?[\w.-]+\]:|[†‡]\s*|(?:\*{0,2})(?:notes?|exceptions?|scope|correction|continuation|next(?: page)?|warning)s?\s*:\s*|(?:page|entries|rows)\s+\d+)"
    r"|\b(?:withdrawn|revoked|rescinded|superseded|ineligible|no longer valid)\b",
    re.IGNORECASE,
)
SEP = "\n\n…\n\n"


def _label(m: re.Match) -> str:
    s = m[2]
    if m[1] and not s:
        return ""
    return "[" + s + "]" if s.isdigit() or len(s) == 1 else s


def _strip_targets(text: str) -> str:
    if "](" not in text:
        return text
    # Literal examples, unlike navigation, may need the precise Markdown.
    if "~~~" in text or "\x60\x60\x60" in text:
        if len(re.findall(r"(?m)^\s*(?:\x60{3}|~~~)", text)) % 2:
            return text
        return "".join(
            s if i % 2 else LINK.sub(_label, s)
            for i, s in enumerate(
                re.split(r"(?ms)(^(?:\x60{3}|~~~).*?^(?:\x60{3}|~~~)[^\n]*$)", text)
            )
        )
    out = LINK.sub(_label, text)
    return LINK.sub(_label, out) if "[!" in text else out


def _definition(text: str, limit: int, requested: bool, objective: str) -> str:
    """Only use an automatic lead for infobox articles, not code examples."""
    seen_table = False
    for para in re.split(r"\n\s*\n", text, maxsplit=36)[:36]:
        seen_table |= para.startswith("|")
        if not (requested or seen_table) or para.startswith(
            ("#", "|", "- ", "* ", "!", "[", "\x60")
        ):
            continue
        if not re.search(r"\b(is|are|was|were)\b", para[:180]) or (
            "**" not in para[:160] and not requested
        ):
            continue
        sent = re.split(
            r"(?<=[.!?])(?:\[\[?[^\]\n]+\]\]?)*\s+(?=[A-Z])", para, maxsplit=4
        )
        terms = set(tokens(objective))
        for s in sorted(sent, key=lambda s: -len(terms.intersection(tokens(s)))):
            if ":" in s and s.count(",") >= 2 and len(s) <= limit and terms.intersection(tokens(s)):
                return s
        if len(sent[0]) <= limit:
            out = sent[0]
            for s in sent[1:]:
                if len(out) + len(s) + 1 > limit:
                    break
                out += " " + s
            return out
        return ""
    return ""


def _structure(text: str) -> str:
    # Optional outer pipes: promote only explicitly delimited tables, not
    # incidental pipes in prose or code. Internal escaped pipes are retained.
    if (
        "|" in text
        and not re.search(r"(?m)^\|", text)
        and re.search(r"(?m)^[ :|-]+$", text)
        and not re.search(r"(?m)^(?:~~~|\x60{3})", text)
    ):
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if (
                not i
                or "|" not in lines[i - 1]
                or "|" not in line
                or not re.fullmatch(r"[ :|-]+", line)
            ):
                continue
            if _table_header_end(lines[i - 1 : i + 2]) != 2:
                continue
            for k in range(i - 1, len(lines)):
                if "|" not in lines[k]:
                    break
                lines[k] = "| " + lines[k].strip(" |") + " |"
        text = "\n".join(lines)

    # Width padding and alignment dashes need not consume the row budget.
    def narrow(m):
        s = re.sub(" {2,}", " ", m[0])
        return re.sub("-{4,}", "---", s) if re.fullmatch(r"[-|: ]+", s) else s

    return re.sub(r"(?m)^\|[^\n]*", narrow, text)


def _notes(lines: list[str]) -> list[str]:
    # Explicit note labels and pagination stand on their own. Narrative mentions
    # of a withdrawal matter here only at the boundary of structured data.
    out = []
    prior = ""
    for s in lines:
        if not s.strip():
            continue
        if (
            not ROW.match(s)
            and (m := SCOPE.search(s.strip()))
            and (m.start() == 0 or ROW.match(prior))
        ):
            out.append(s)
        prior = s
    return out


def _pack(
    text: str, primary: str, lead: str, objective: str, budget: int, score: Callable[[str], float],
) -> str | None:
    """Keep the first hit intact. Fill free space with whole ranked records.
    Reserve scope before rows; decline records when scope itself cannot fit.
    No guessed answer column, field removal, projection or positive filter.
    """
    if not re.search(r"(?m)^(?:\||[-*+] |\d+[.)] )", text):
        return None
    notes = _notes(text.splitlines())
    # On list-only pages, attach a trailing qualifying paragraph as a unit.
    # A star inside a list isn't a note unless separated by a blank line.
    has_table = "|" in text
    if not has_table:
        tail = text.rstrip().rsplit("\n\n", 1)
        if len(tail) == 2 and NOTE.match(tail[1].lstrip()):
            notes = [s for s in notes if s not in tail[1].splitlines()] + [tail[1]]
    # Scope is source-wide. Deduplication is unsafe across cohorts.
    blocks = []
    heading = ""
    page = ""
    for block in re.split(r"\n\s*\n", text):
        lines = block.splitlines()
        while lines and lines[0].startswith("#"):
            heading = lines.pop(0)
            page = ""
        if lines and re.match(r"(?i)^page\s+\d+", lines[0]):
            page = lines.pop(0)
        if not lines:
            continue
        end = _table_header_end(lines)
        if end:
            rows = [s for s in lines[end:] if "|" in s]
        elif ROW.match(lines[0]) and not lines[0].startswith("|") and len(lines) > 1:
            if has_table and " — " not in block:
                continue
            rows = [s for s in lines if ROW.match(s)]
        else:
            continue
        if not rows:
            continue
        header = "\n".join([s for s in (heading, page) if s] + lines[:end])
        blocks.append((header, rows))
    if not blocks:
        return None if not notes else ""
    # Constrain a note-heavy article only when its notes can be represented.
    # Long documents often have separate bibliographies. Don't emit orphaned rows.
    prefix = lead + primary
    extra = [s for s in notes if s not in prefix]
    footer = "\n".join(extra)
    if footer and len(footer) + len(prefix) + 1 > budget:
        if not any(ROW.match(s) for s in primary.splitlines()) and not any(
            n.splitlines()[0] in prefix for n in extra
        ):
            return prefix
        return footer if len(footer) <= budget else ""
    size = len(prefix) + (len(footer) + 1 if footer else 0)
    candidates = []
    short = set(re.findall(r"\b(?:[A-Z]|\d+)\b", objective))
    markers = {s.strip()[0] for s in notes if s.strip()[0] in "†‡" and score(s)}
    for j, (header, rows) in enumerate(blocks):
        hs = score(header)
        for i, row in enumerate(rows):
            if row in primary:
                continue
            rs = score(row) + 4 * len(markers.intersection(row))
            if short and short.intersection(re.findall(r"\b(?:[A-Z]|\d+)\b", row)):
                rs += 4
            if rs or hs:
                candidates.append((rs + hs * (0.45 if rs else 0.08), j, i))
    if not candidates and not extra and primary:
        return None
    chosen = {}
    for _, j, i in sorted(candidates, key=lambda t: -t[0]):
        header, rows = blocks[j]
        cost = len(rows[i]) + 1
        if j not in chosen:
            cost += len(header) + len(SEP)
        if size + cost > budget:
            continue
        size += cost
        chosen.setdefault(j, []).append(i)
    if not chosen and not extra and primary:
        return None
    rendered = [prefix] if prefix else []
    for j in sorted(chosen):
        header, rows = blocks[j]
        rendered.append(
            "\n".join([header] + [rows[i] for i in sorted(chosen[j])]).strip()
        )
    out = SEP.join(rendered)
    return out + ("\n" + footer if footer else "")


PAGE = re.compile(
    r"^(?:(?:page|entries|rows)\s+\d+\b|(?:continuation|next(?: page)?)\s*:|\[(?:page\s+\d+\]|stopped after|truncated|omitted|gap))",
    re.IGNORECASE,
)
NOTE = re.compile(
    r"^(?:\\?\*(?:\s|(?=\w[^*\n]*$))|[†‡]\s*|\[\^?[\w.-]+\]:|"
    r"(?:\*{0,2})(?:notes?|exceptions?|scope|corrections?|warnings?|errata)\s*:|"
    r"(?:only|unless|except|effective|as of|through|not valid|excluding|subject to|(?:from|until|after|before) \d{4})\b)",
    re.IGNORECASE,
)
REF = re.compile(r"\[\^[\w.-]+\]")
DATE = re.compile(
    r"\b(?:\d{1,2}\s+[a-zA-Z]{3,9}\s+\d{4}|\d{4}-\d\d-\d\d|[a-zA-Z]{3,9}\s+\d{1,2},\s+\d{4})\b"
)
SENSITIVE = re.compile(
    r"\b(?:withdrawn|revoked|rescinded|superseded|ineligible|expiry|expires?|except|only|unless|invalid|cancelled|provisional|excluded|amended|not|pending|as of|effective|expired|lapsed|correction)\b|[†‡]|\[\^",
    re.IGNORECASE,
)


def _scope_blocks(text: str) -> Iterator[str]:
    """Split at structure, not at physical wraps inside a paragraph."""
    for paragraph in re.split(r"\n[ \t]*\n(?![ \t]{2,}\S)", text):
        lines = []
        for line in paragraph.splitlines():
            s = line.strip()
            if lines and (s.startswith(("#", "|")) or NOTE.match(s) or PAGE.match(s)):
                yield "\n".join(lines)
                lines = []
            if s.startswith(("#", "|")):
                yield s
            else:
                lines.append(line)
        if lines:
            yield "\n".join(lines)


def _cells(line: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<!\\)\|", line.strip().strip("|"))]


def _columns(lines: list[str], query: str, paginated: bool) -> list[str]:
    """Conservative projections only. A caveat in any omitted field vetoes it."""
    if len(lines) < 3 or not re.fullmatch(r"[ |:-]+", lines[1]):
        return lines
    heads = _cells(lines[0])
    if len(heads) < 3:
        return lines
    dates = {s.casefold() for s in DATE.findall(query)}
    if not (paginated or (dates and len(heads) >= 7)):
        return lines
    cells = [_cells(s) for s in lines]
    if any(len(c) != len(heads) for c in cells):
        return lines
    terms = set(tokens(query))
    keep = set()
    for i, head in enumerate(heads):
        col = [r[i] for r in cells[2:]]
        if (
            (
                i == 0
                or terms.intersection(tokens(head))
                or re.search(
                    r"\b(?:ids?|no|name|status|decision|scope|eligible|validity|condition|qualification|exception|effective|expiry|restriction|date|year|unit|version)\b",
                    head,
                    re.IGNORECASE,
                )
                or any(SENSITIVE.search(v) or re.search(r"(?<!\*)\*$", v) for v in col)
            )
            or paginated
            and not re.search(
                r"\b(?:comments?|remarks?|biography|description|notes?)\b",
                head,
                re.IGNORECASE,
            )
            or any(v.casefold() in dates for v in col)
        ):
            keep.add(i)
    if not paginated and not any(v.casefold() in dates for r in cells[2:] for v in r):
        return lines
    if len(keep) == len(heads) or len(keep) < 2:
        return lines
    return ["| " + " | ".join(row[i] for i in sorted(keep)) + " |" for row in cells]


@dataclass
class _ScopedTable:
    path: tuple[str, ...]
    lines: list[str]
    before: list[str] = data_field(default_factory=list)
    after: list[str] = data_field(default_factory=list)
    gaps: dict[int, str] = data_field(default_factory=dict)


def _tables(text: str) -> Iterator[_ScopedTable]:
    """Local ownership: never deduplicate repeated page/cohort labels."""
    path = []
    before = []
    active = None
    adjacent = False
    for block in _scope_blocks(text):
        s = block.strip()
        if not s:
            continue
        if s.startswith("|"):
            if not adjacent:
                if active:
                    yield active
                active = _ScopedTable(tuple(path), [], before)
                before = []
            active.lines.append(s)
            adjacent = True
            continue
        if adjacent and s.startswith(("[truncated", "[omitted", "[gap")):
            active.gaps[len(active.lines)] = block
            continue
        adjacent = False
        if s.startswith("#"):
            if active:
                yield active
            active = None
            n = len(s) - len(s.lstrip("#"))
            path = [h for h in path if len(h) - len(h.lstrip("#")) < n] + [s]
            before = [v for v in before if PAGE.match(v.strip())]
        elif PAGE.match(s) and re.match(
            r"(?:\[?page|entries|rows)\s", s, re.IGNORECASE
        ):
            if active:
                yield active
            active = None
            before.append(block)
        elif NOTE.match(s) or PAGE.match(s) or (active and SCOPE.search(s)):
            (active.after if active else before).append(block)
    if active:
        yield active


def _scoped(text: str, objective: str, budget: int, score: Callable[[str], float]) -> str | None:
    """Source order skeleton first, then complete rows. Distinguish no route
    (None) from a deliberate abstention ("") on an unsafe excerpt."""
    paginated = bool(
        re.search(
            r"(?im)^(?:page \d+|entries \d+[–-]\d+|continuation:|\[(?:truncated|page \d+\]|stopped after))",
            text,
        )
    )
    dates = {v.casefold() for v in DATE.findall(objective)}
    if not (
        paginated
        or dates
        or "[^" in text
        or re.search(
            r"(?im)^[ \t]*(?:\\?\*(?:\s|(?=\w[^*\n]*$))|(?:only|unless|except|effective|as of|through|not valid|excluding|subject to|(?:from|until|after|before) \d{4})\b|(?:\*{0,2})(?:note|exception|scope|warning|correction):)",
            text,
        )
    ):
        return None
    tables = []
    for t in _tables(text):
        if len(t.lines) < 3:
            continue
        lines = _columns(t.lines, objective, paginated)
        projected = lines != t.lines
        if not (
            paginated
            or t.after
            or any(
                re.match(r"(?i)^(?:only|effective|as of|note:)", v.strip())
                for v in t.before
            )
            or projected
            or any("[^" in line for line in lines)
        ):
            continue
        end = _table_header_end(lines)
        if not end:
            continue
        head = "\n".join([*t.path, *t.before, *lines[:end]])
        after = "\n".join(t.after)
        defs = {m[0] for m in re.finditer(r"(?m)^\[\^[\w.-]+\](?=:)", after)}
        rows = []
        for k, line in enumerate(lines[end:], end):
            if k in t.gaps:
                rows.append(t.gaps[k])
            if set(REF.findall(line)) - defs:
                continue
            if re.search(r"(?<!\*)\*(?=\s*\|)", line) and not re.search(
                r"(?m)^\s*\\?\*", after
            ):
                continue
            rows.append(line)
        if len(lines) in t.gaps:
            rows.append(t.gaps[len(lines)])
        tables.append((head, rows, after, len(lines) - end + len(t.gaps)))
    if not tables:
        return None

    # Never label partially displayed pages complete, including when an
    # unresolved reference made a row ineligible.
    def render():
        blocks = []
        for j, (head, rows, after, _) in enumerate(tables):
            blocks.append(
                "\n".join(
                    x for x in [head, *[rows[i] for i in sorted(chosen[j])], after] if x
                )
            )
        return "\n\n".join(blocks)

    chosen = [[] for _ in tables]
    marker = "\n[excerpt: rows omitted; coverage unknown]"
    size = len(render())
    full = sum(len(row) + 1 for _, rows, _, _ in tables for row in rows)
    count = sum(n for *_, n in tables)
    partial = full + size > budget or count != sum(
        len(rows) for _, rows, _, _ in tables
    )
    if partial:
        size += len(marker)
    if size > budget:
        return ""
    candidates = []
    for j, (head, rows, after, _) in enumerate(tables):
        hs = score(head)
        for i, row in enumerate(rows):
            if PAGE.match(row):
                size += len(row) + 1
                if size > budget:
                    return ""
                chosen[j].append(i)
                continue
            exact = any(d in row.casefold() for d in dates)
            candidates.append((exact, score(row) + hs * 0.15, j, i))
    for _, _, j, i in sorted(candidates, key=lambda v: (-v[0], -v[1])):
        cost = len(tables[j][1][i]) + 1
        if cost + size <= budget:
            chosen[j].append(i)
            size += cost
    return render() + (marker if partial else "")


def _vintage(text: str, objective: str, budget: int, primary: str) -> str | None:
    """Add complete release sections, not isolated values or converted units.
    Preserve the original best BM25 chunk in full. No inference about which
    edition is the correct answer or whether a newer edition supersedes it.
    """
    if not primary or len(primary) > budget:
        return None
    sections = re.split(r"(?m)(?=^#{1,6}\s)", text)
    years = set(YEAR.findall(objective))
    terms = set(tokens(objective))
    path = []
    cards = []
    for section in sections:
        heading, _, body = section.strip().partition("\n")
        if not heading.startswith("#"):
            continue
        level = len(heading) - len(heading.lstrip("#"))
        path = [(n, h) for n, h in path if n < level] + [(level, heading)]
        scope = "\n".join(h for _, h in path)
        if not RELEASE.search(scope) or not YEAR.search(scope):
            continue
        if not re.search(r"\d", body) or not set(tokens(body)) & terms:
            continue
        grade = (
            bool(years.intersection(YEAR.findall(scope))),
            not bool(
                re.search(
                    r"\b(?:example|illustration|hypothetical)\b", scope, re.IGNORECASE
                )
            ),
            len(terms.intersection(tokens(heading))),
            len(terms.intersection(tokens(body))),
        )
        cards.append((grade, path, section.strip()))
    if len(cards) < 2:
        return None
    out = primary
    # A passage can end partway through a release, even just after its
    # heading. Complete that section in place before appending other cards.
    seen = set(primary.splitlines())
    for _, path, card in cards:
        heading = path[-1][1]
        if heading in seen:
            start = primary.rfind(heading)
            if card.startswith(primary[start:]) and start + len(card) <= budget:
                out = primary[:start] + card
                break
    for _, path, card in sorted(cards, key=lambda x: x[0], reverse=True):
        if path[-1][1] in seen:
            continue
        parents = [h for _, h in path[:-1] if h not in seen]
        block = SEP + "\n".join([*parents, card])
        if len(out) + len(block) <= budget:
            out += block
            seen.update(h for _, h in path)
    return None if out == primary else out


@dataclass(slots=True)
class _FocusRank:
    parts: list[str]
    chunk_heading: list[str]
    docs: list[Counter]
    scores: list[tuple[float, int]]
    ranked: list[int]
    q: set[str]
    q_salient: set[str]
    salient_eval: set[str]
    q_phrases: list[re.Pattern]
    score_unit: Callable[[str], float]

    def lead_prefix(self, budget: int, include_lead: bool) -> str:
        if include_lead and 0 not in self.ranked[:2] and budget >= 1400 and len(self.parts) > 1:
            lead = self.parts[0][:260].strip()
            if lead:
                return lead + SEP
        return ""

    @property
    def primary(self) -> str:
        first = self.ranked[0]
        piece = self.parts[first]
        heading = self.chunk_heading[first]
        return heading + "\n" + piece if heading and not piece.startswith("#") else piece


def focus_with_coverage(
    text: str,
    objective: str,
    budget: int,
    *,
    include_lead: bool = False,
) -> tuple[str, bool, float]:
    """Rank once, then pack ordinary passages, explicit sets or dated sections."""
    if budget < 0:
        raise ValueError("negative budget")
    raw = text
    enum = set_intent(objective)
    if enum:
        # Compact only the excerpt view, never the export or cached document.
        text = _structure(_strip_targets(text))
    rank = _rank(text, objective)
    if not rank:
        if enum and "|" in text:
            return "", False, 0.0
        if raw != text:
            rank = _rank(raw, objective)
        if not rank:
            return (raw[:budget] if raw.strip() else ""), False, 0.0
        return _stock_focus(raw, rank, budget, include_lead)

    if enum:
        out = _set_excerpt(text, objective, budget, include_lead, rank)
        return out, bool(out), _salient_coverage(out, rank.salient_eval)
    if (
        len(text) > budget
        and VINTAGE.search(objective)
        and YEAR.search(objective)
        and not URL_REQUEST.search(objective)
        and re.search(r"(?m)^##+\s", text)
    ):
        out = _vintage(text, objective, budget, rank.lead_prefix(budget, include_lead) + rank.primary)
        if out is not None:
            return out, True, _salient_coverage(out, rank.salient_eval)
    return _stock_focus(text, rank, budget, include_lead)


def _set_excerpt(text: str, objective: str, budget: int, include_lead: bool, rank: _FocusRank) -> str:
    if len(text) <= budget:
        return text
    if "|" in text:
        scoped = _scoped(text, objective, budget, rank.score_unit)
        if scoped is not None:
            return scoped
    primary = rank.primary
    lead = ""
    if budget >= 600:
        definition = _definition(text, min(420, budget - len(primary) - len(SEP)), include_lead, objective)
        if definition and definition not in primary:
            lead = definition + SEP
    out = _pack(text, primary if len(primary) <= budget else "", lead, objective, budget, rank.score_unit)
    if out is not None:
        return out
    rest = _stock_focus(text, rank, budget - len(lead), include_lead=False)[0]
    return rest if lead.removesuffix(SEP) in rest else lead + rest


def _rank(text: str, objective: str) -> _FocusRank | None:
    """Shared BM25 preselection and scoring for passages and individual records."""
    parts = chunks(text)
    if not parts:
        return None
    q_list = tokens(objective)
    q = set(q_list)
    if not q:
        return None
    q_stems = {_stem(w) for w in q if len(w) >= 6}
    q_bigrams = {f"{q_list[i]} {q_list[i + 1]}" for i in range(len(q_list) - 1)}
    # A date or identifier must match intact, not just its components in different rows.
    literals = [p.lower().strip() for p in re.findall(r'"([^"]{3,80})"', objective) if p.strip()]
    literals.extend(NUMERIC_ID.findall(objective))
    q_phrases = [re.compile(rf"(?<!\w){re.escape(p)}(?!\w)") for p in dict.fromkeys(literals)]
    q_salient = {m.group(0).lower() for m in PROPER_OR_NUM.finditer(objective)} & q
    salient_eval = q_salient | {w for w in q if len(w) >= 6}
    if not salient_eval:
        salient_eval = q

    # Track the nearest preceding Markdown heading for each chunk (for non-contiguous context).
    chunk_heading: list[str] = []
    cur_h = ""
    for p in parts:
        chunk_heading.append(cur_h)
        for ln in p.splitlines():
            ls = ln.strip()
            if ls.startswith("#") and len(ls) <= 120:
                cur_h = ls

    docs = [Counter(tokens(p)) for p in parts]
    doc_stems = [Counter(_stem(w) for w in d for _ in range(d[w])) for d in docs] if q_stems else []
    n = len(docs)
    avg = sum(sum(d.values()) for d in docs) / n or 1
    df = Counter(t for d in docs for t in q if t in d)
    df_s = Counter(s for ds in doc_stems for s in q_stems if s in ds) if q_stems else Counter()
    k1, b = 1.4, 0.75

    def score(passage: str, d: Counter, ds: Counter | None) -> float:
        length = sum(d.values()) or 1
        norm = k1 * (1 - b + b * length / avg)
        s = 0.0
        for t in q:
            tf = d.get(t, 0)
            if tf:
                idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                weight = 1.6 if t in q_salient else 1.0
                s += weight * idf * tf * (k1 + 1) / (tf + norm)
        if ds:
            for st in q_stems:
                if st not in d:  # partial credit only when exact token wasn't already counted
                    tf = ds.get(st, 0)
                    if tf:
                        idf = math.log(1 + (n - df_s[st] + 0.5) / (df_s[st] + 0.5))
                        s += 0.45 * idf * tf * (k1 + 1) / (tf + norm)
        if s > 0 and (q_bigrams or q_phrases):
            low = passage.lower()
            if q_bigrams:
                s += 1.2 * sum(1 for bg in q_bigrams if bg in low)
            if q_phrases:
                exact = [ph for ph in q_phrases if ph.search(low)]
                s += 4.5 * len(exact)
                # A name and ID on different rows are not the same record.
                if len(exact) > 1 and any(all(ph.search(row) for ph in exact) for row in low.splitlines()):
                    s += 4.5
        return s

    def score_unit(unit: str) -> float:
        words = tokens(unit)
        return score(unit, Counter(words), Counter(map(_stem, words)) if q_stems else None)

    scores = [(score(p, docs[i], doc_stems[i] if q_stems else None), i) for i, p in enumerate(parts)]
    ranked = [i for s, i in sorted(scores, reverse=True) if s > 0]
    if not ranked:
        return None
    return _FocusRank(parts, chunk_heading, docs, scores, ranked, q, q_salient, salient_eval, q_phrases, score_unit)


def _stock_focus(text: str, rank: _FocusRank, budget: int, include_lead: bool) -> tuple[str, bool, float]:
    """Original series, lead and coverage-aware passage packing for ordinary queries."""
    parts, chunk_heading, docs = rank.parts, rank.chunk_heading, rank.docs
    scores, ranked, score_unit = rank.scores, rank.ranked, rank.score_unit
    q, q_salient, salient_eval, q_phrases = rank.q, rank.q_salient, rank.salient_eval, rank.q_phrases
    series = _series_header_end(text.split("\n", 4))
    if series is not None and not re.search(r"\n\s*\n", text):
        # A single export needs one continuous run of observations, not scattered excerpts.
        out = _series_context(parts, ranked[0], series, budget)
        if len(out) > budget:
            out = _focus_window(out, budget, score_unit, q, q_phrases)
        return out, True, _salient_coverage(out, salient_eval)
    sep = SEP
    keep: list[int] = []
    keep_set: set[int] = set()
    used = 0

    def try_add(idx: int) -> bool:
        nonlocal used
        if idx in keep_set or idx < 0 or idx >= len(parts):
            return False
        piece = parts[idx]
        # Reserve any heading before packing, even if a later neighboring hit
        # makes it redundant. A final slice could otherwise lop off the best row.
        h = chunk_heading[idx]
        prefix = f"{h}\n" if h and not piece.lstrip().startswith("#") else ""
        need = len(prefix) + len(piece) + (len(sep) if keep else 0)
        if used + need > budget:
            if keep:
                return False
            parts[idx] = _focus_window(prefix + piece, budget - used, score_unit, q, q_phrases)
            chunk_heading[idx] = ""
            need = len(parts[idx])
        keep.append(idx)
        keep_set.add(idx)
        used += need
        return True

    # Reserve compact lead context (first 260 chars of chunk 0) for encyclopedic articles when
    # requested and chunk 0 isn't already the top hit, keeping entity definitions linked to facts.
    lead_prefix = rank.lead_prefix(budget, include_lead)
    used += len(lead_prefix)

    # Submodular coverage-aware selection over top BM25 candidates: after taking the top hit,
    # reward candidate chunks that cover NEW query/salient terms not yet present in selected chunks
    # so redundant paragraphs never crowd out the passage that holds the asked-for attribute.
    score_map = {i: s for s, i in scores}
    pool = list(ranked[:30])
    covered: set[str] = set()
    if pool:
        first = pool.pop(0)
        if try_add(first):
            covered.update(q & set(docs[first]))
    while pool and used < budget - 80:
        uncov_sal = q_salient - covered
        uncov_q = q - covered
        if uncov_q:
            best_pos = max(
                range(len(pool)),
                key=lambda k: score_map[pool[k]] * (
                    1.0
                    + 0.9 * len(uncov_sal & set(docs[pool[k]]))
                    + 0.4 * len(uncov_q & set(docs[pool[k]]))
                ),
            )
        else:
            best_pos = 0
        cand = pool.pop(best_pos)
        if try_add(cand):
            covered.update(q & set(docs[cand]))
    for i in ranked[30:]:
        try_add(i)
    # If budget still has room after top matches, pull immediate neighbors of the best hit
    # (often the heading/lead sentence right before or the answer sentence right after).
    if ranked and used < int(budget * 0.92):
        best = ranked[0]
        # Preserve contiguous Markdown tables and bulleted/numbered lists so multi-item answers
        # (e.g. cabinet lists, spec tables, species lists) are not cut in half.
        best_txt = parts[best].lstrip()
        is_structured = best_txt.startswith(("- ", "* ")) or NUMBERED_ITEM.match(best_txt) or _is_table(best_txt)
        if is_structured:
            try_add(best + 1)
            try_add(best + 2)
            try_add(best - 1)
        else:
            try_add(best + 1)
            try_add(best - 1)

    ordered = sorted(keep)
    # If chunk 0 ended up selected anyway, drop redundant lead_prefix.
    if 0 in keep_set:
        lead_prefix = ""
    rendered: list[str] = []
    prev_idx = -2
    last_heading_emitted = ""
    for idx in ordered:
        piece = parts[idx]
        h = chunk_heading[idx]
        if (
            idx != prev_idx + 1
            and h
            and h != last_heading_emitted
            and not piece.lstrip().startswith("#")
        ):
            piece = f"{h}\n{piece}"
            last_heading_emitted = h
        rendered.append(piece)
        prev_idx = idx
    out = lead_prefix + sep.join(rendered)

    return out, True, _salient_coverage(out, salient_eval)


def focus(text: str, objective: str, budget: int) -> tuple[str, bool]:
    """BM25 + phrase/entity ranker over chunks; returns the best passages in document order within
    `budget` chars, pulling adjacent context chunks when budget allows. Second value says whether
    anything matched."""
    out, matched, _cov = focus_with_coverage(text, objective, budget)
    return out, matched
