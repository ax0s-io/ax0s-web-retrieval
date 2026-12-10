"""Turning bytes into clean text: native Markdown/JSON/text kept as is, Trafilatura (article) and a
whole-page Markdown conversion for HTML, pdfium for PDFs, and a small BM25 ranker that keeps only
the passages relevant to an objective. Functions are synchronous; callers offload unbounded
CPU work to a worker thread, while looks_blocked uses cheap text scans inline."""

import copy
from html import unescape
from html.parser import HTMLParser
import json
import math
import re
import threading
from collections import Counter
from email.message import Message
from urllib.parse import urljoin

import html_to_markdown
import lxml.html
import pypdfium2 as pdfium
import trafilatura

MARKDOWN_TYPES = ("text/markdown", "text/x-markdown")
JSON_TYPES = ("application/json", "application/ld+json")
HTML_TYPES = ("text/html", "application/xhtml+xml")
# Bot-detection scripts under challenge-platform/scripts also run on complete pages.
CHALLENGE = re.compile(
    r"cf-chl-|_cf_chl_opt|challenge-platform/h/[^/\s\"'<>]+/orchestrate|captcha-delivery|px-captcha",
    re.I,
)
CHALLENGE_TEXT = re.compile(
    r"enable javascript(?: and cookies)?|checking your browser|verify you are human", re.I,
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
CHALLENGE_STRONG_B = (b"cf-chl-", b"_cf_chl_opt", b"challenge-platform/h/", b"captcha-delivery", b"px-captcha")
CHALLENGE_STRONG_S = ("cf-chl-", "_cf_chl_opt", "challenge-platform/h/", "captcha-delivery", "px-captcha")
CHALLENGE_PAIRS_B = (
    (b"enable", b"javascript"), (b"checking", b"browser"), (b"verify", b"human"),
    (b"just", b"moment"), (b"access", b"denied"), (b"attention", b"required"),
)
CHALLENGE_PAIRS_S = (
    ("enable", "javascript"), ("checking", "browser"), ("verify", "human"),
    ("just", "moment"), ("access", "denied"), ("attention", "required"),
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


def kind_of(content_type: str, body: bytes, url: str) -> str:
    """What the bytes are. Magic bytes beat the label: a PDF served as octet-stream is a PDF, and
    an error page or JSON served as application/pdf is not."""
    ct = content_type or ""
    head = body[:1024].lstrip().lower()
    if body[:5] == b"%PDF-":
        return "pdf"
    if ct in HTML_TYPES or head.startswith((b"<!doctype html", b"<html")) or (not ct and b"<html" in head):
        return "html"
    if ct in MARKDOWN_TYPES:
        return "markdown"
    if ct in JSON_TYPES or ct.endswith("+json"):
        return "json"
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
    "//script|//style|//noscript|//svg|//template|//iframe|//nav|//header|//footer|//aside"
    "|//*[@role='navigation' or @role='banner' or @role='contentinfo' or @aria-hidden='true' or @hidden]"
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
        return lxml.html.fromstring(cleaned, parser=lxml.html.HTMLParser())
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
            except ValueError:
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
        for t in tree.xpath(".//time[@datetime] | .//relative-time[@datetime]"):
            if m := DATE_ISO.search(t.get("datetime") or ""):
                date = m.group(1)
                break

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


def _has_article_prose(tree: lxml.html.HtmlElement) -> bool:
    """True when the page has genuine multi-paragraph non-link prose (not a link list/hub)."""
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
            if prose_ps >= 2 and prose_chars >= 400:
                return True
    return False


def _extract_embedded_json(tree: lxml.html.HtmlElement) -> str:
    """Recover readable page text from __NEXT_DATA__ or JSON-LD when the HTML body is an empty
    JS shell (e.g. Next.js SSR data blobs). Returns empty string unless substantial prose exists."""
    parts: list[str] = []
    seen: set[str] = set()

    def push(val: str, heading: bool = False):
        s = HTML_SPACE.sub(" ", val).strip()
        if len(s) < 20 or s in seen:
            return
        # Skip URLs, code/CSS/path tokens, and raw JSON strings.
        if s.startswith(("http://", "https://", "/", "{", "[")) or " " not in s:
            return
        seen.add(s)
        parts.append(f"## {s}" if heading else s)

    # 1. JSON-LD articleBody / description / mainEntity
    for sc in tree.xpath(".//script[@type='application/ld+json']"):
        raw = (sc.text or "").strip()
        if not raw or len(raw) > 500_000:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            obj = stack.pop()
            if not isinstance(obj, dict):
                continue
            if isinstance(obj.get("@graph"), list):
                stack.extend(obj["@graph"])
            if isinstance(obj.get("headline"), str):
                push(obj["headline"], heading=True)
            for k in ("articleBody", "text", "description"):
                if isinstance(obj.get(k), str):
                    push(obj[k])

    # 2. Next.js __NEXT_DATA__ payload
    nd = tree.xpath(".//script[@id='__NEXT_DATA__']")
    if nd and (raw := (nd[0].text or "").strip()) and len(raw) <= 2_000_000:
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            page_props = (payload.get("props") or {}).get("pageProps")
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
                    for item in reversed(cur[:80]):
                        stack.append((item, key, depth + 1))

    # 3. Next.js App Router RSC flight chunks (`self.__next_f.push([1,"..."])`)
    if not parts:
        for sc in tree.xpath(".//script"):
            raw = sc.text or ""
            if "__next_f.push" not in raw or len(raw) > 500_000:
                continue
            for m in re.finditer(r'__next_f\.push\(\[1,"((?:\\.|[^"\\]){20,})"\]\)', raw):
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


def _page_markdown_tree(tree: lxml.html.HtmlElement, url: str) -> str:
    # Preserve content headers (<article><header><h1>...) before dropping page-chrome <header>s.
    for hdr in tree.xpath("//article//header | //main//header | //*[@role='main']//header"):
        if hdr.xpath(".//h1|.//h2|.//h3") and not hdr.xpath(".//nav|.//*[@role='navigation']"):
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
    tree.make_links_absolute(url, resolve_base_href=True, handle_failures="discard")
    mains = tree.xpath("//main|//*[@role='main']")
    root = mains[0] if len(mains) == 1 else tree.find("body")
    if root is None:
        root = tree
    _trim_edge_nav(root)
    page = lxml.html.tostring(root, encoding="unicode")
    md = html_to_markdown.convert(page).content
    return BLANKS.sub("\n\n", md).strip()


def page_markdown(html: bytes | str, url: str) -> str:
    """The whole main region (or body) as Markdown with absolute links and tables. Broader than
    the article extraction: keeps lists, link hubs, READMEs and pricing grids that Trafilatura
    treats as boilerplate."""
    tree = parse_tree(html)
    if tree is None:
        return ""
    return _page_markdown_tree(tree, url)


PAGE_LINK = re.compile(r"\[([^\]]*)\]\((?!#)[^)]*\)")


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


MOUNT = re.compile(rb"""<(div|main|section)\b[^>]*\bid=["']?(root|app|__next|__nuxt|svelte|main-app)\b[^>]*>\s*</\1>|<app-root""", re.I)
NOSCRIPT_JS = re.compile(rb"<noscript[\s\S]{0,400}?javascript", re.I)
INLINE_SCRIPT = re.compile(rb"<script\b[^>]*>([\s\S]*?)</script>", re.I)


def looks_js_shell(html: bytes | str, text_chars: int, thin: int = 200) -> bool:
    """Almost no readable text and the marks of a page that builds itself in the browser: an empty
    app mount point, a noscript plea, or more script than page. A short page with an analytics
    tag (example.com) is just short, and complete."""
    if text_chars >= thin:
        return False
    raw = html.encode() if isinstance(html, str) else html
    inline = sum(len(m) for m in INLINE_SCRIPT.findall(raw[:2_000_000]))
    return bool(MOUNT.search(raw) or NOSCRIPT_JS.search(raw) or inline >= 2000 or raw.lower().count(b"<script") >= 4)


FRONTMATTER = re.compile(r"\A(?:<!--[\s\S]*?-->\s*)*---\r?\n[\s\S]*?\r?\n---\r?\n*")
SCHEMA_JSON_BLOCK = re.compile(r"\n*```json\s*\n\s*\{[\s\S]*?schema\.org[\s\S]*?\n```\s*", re.I)
MD_NAV_LINK = re.compile(r"\[[^\]]{1,120}\](?:\([^)]*\))?")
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
    if not s or s.startswith("#") or len(s) > 1500 or "[" not in s:
        return False
    stripped = MD_NAV_LINK.sub("", s)
    non_link = re.sub(r"[\s|•·\-*>:/#.,‹›«»()]+", "", stripped)
    return len(non_link) <= 8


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
    # Only drop the tail if it has >= 5 link-only blocks and every non-link block in it is a
    # short heading, CTA, address, or chrome line (no real content paragraphs or code/tables).
    link_blocks = 0
    for b in tail:
        s = b.strip()
        if _is_link_only_block(s) or _is_md_chrome_block(s, edge="tail"):
            if _is_link_only_block(s):
                link_blocks += 1
            continue
        if s.startswith("```") or s.startswith("|") or len(s) > 90:
            return blocks
    if link_blocks >= 5:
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
    start = 0
    while start < len(blocks) - 1 and _is_md_chrome_block(blocks[start], edge="head"):
        start += 1
    trimmed = _trim_md_footer_menu(blocks[start:])
    end = len(trimmed)
    while end > 1 and _is_md_chrome_block(trimmed[end - 1], edge="tail"):
        end -= 1
    cleaned = "\n\n".join(trimmed[:end]).strip()
    # Safety guard: never wipe out a document that was mostly links (e.g. an index page).
    return cleaned if len(cleaned) >= max(100, int(len(body) * 0.25)) else body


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


def _trafilatura_text(cleaned_html: str | lxml.html.HtmlElement, url: str) -> str:
    # deduplicate stays off: its cache is process-wide, so a page read a third time lost every
    # paragraph seen before. Balanced mode (favor_recall=False) improves precision on articles
    # while preserving recall (~0.965 F1 on Scrapinghub).
    with LXML_LOCK:
        out = (trafilatura.extract(
            cleaned_html,
            url=url,
            output_format="markdown",
            include_tables=True,
            include_formatting=True,
            include_links=True,
            include_comments=False,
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
    """Single-tree HTML extraction: metadata + cleaned whole-page Markdown first, Trafilatura
    for pages with article prose (or when article format was requested), and embedded JSON
    hydration recovery when the HTML body is an empty JS shell."""
    cleaned = XML_DECLARATION.sub("", decode_html(html), count=1)
    tree = parse_tree(cleaned)
    traf_src: str | lxml.html.HtmlElement = cleaned
    embedded = ""
    has_prose = False
    has_main = False
    if tree is None:
        meta = {"title": None, "author": None, "published_at": None,
                "site_name": None, "description": None, "canonical_url": url}
        page = ""
    else:
        meta = extract_meta(tree, url)
        has_prose = _has_article_prose(tree)
        has_main = len(tree.xpath("//main|//*[@role='main']")) == 1
        # Extract embedded hydration JSON before CHROME drops <script> tags, only if page may be thin.
        if not has_prose:
            embedded = _extract_embedded_json(tree)
        # Keep an untouched tree copy for Trafilatura so we avoid re-parsing the HTML string.
        traf_src = copy.deepcopy(tree)
        page = _page_markdown_tree(tree, url)
    if not meta["title"]:
        m = TITLE.search(cleaned[:200_000].encode())
        meta["title"] = HTML_SPACE.sub(" ", decode(m.group(1))).strip() if m else None

    p = text_len(page)
    links = link_share(page)
    # Hub/list pages without article prose always pick whole-page Markdown: skip Trafilatura
    # when either a dedicated <main> is link-heavy or the whole page is overwhelmingly links.
    if p and not has_prose and not force_article and (
        (has_main and links >= hub_link_share) or links >= 0.70
    ):
        why = f"a list or hub page: {links:.0%} of its text is links"
        doc = {**meta, "variants": {"article": None, "page": page}, "content": page, "backend": "page-markdown"}
        step = {"step": "html", "article_chars": None, "page_chars": len(page), "picked": "page", "why": why}
        return doc, step

    article = _trafilatura_text(traf_src, url)
    a = text_len(article)
    # If the DOM rendered almost nothing (JS/Next.js shell) but embedded JSON carried real content, use it.
    if max(a, p) < thin_chars and text_len(embedded) >= thin_chars and not force_article:
        doc = {**meta, "variants": {"article": article, "page": embedded}, "content": embedded, "backend": "embedded-json"}
        step = {"step": "html", "article_chars": len(article), "page_chars": len(embedded), "picked": "embedded-json",
                "why": "recovered content from embedded page JSON"}
        return doc, step

    why = None
    ev_a, ev_p = evidence(article), evidence(page)
    # Only fall back to whole-page Markdown for dropped structure when it's real page evidence:
    # code blocks always count; prices and table rows require a dedicated <main> (not sidebar
    # widgets or legacy layout tables) and a compact page ratio.
    lost = None
    if ev_p["code blocks"] >= 3 and ev_a["code blocks"] < 0.9 * ev_p["code blocks"]:
        lost = "code blocks"
    elif has_main:
        if p <= 1.6 * max(a, 1) and ev_p["prices"] >= 10 and ev_a["prices"] < 0.85 * ev_p["prices"]:
            lost = "prices"
        elif p <= 2.5 * max(a, 1) and ev_p["table rows"] >= 6 and ev_a["table rows"] < 0.6 * ev_p["table rows"]:
            lost = "table rows"
    if p and a < thin_chars and p >= 3 * thin_chars:
        why = f"article extraction kept {a} of {p} text chars"
    elif p and has_main and links >= hub_link_share and (not has_prose or a <= article_keep_ratio * p):
        why = f"a list or hub page: {links:.0%} of its text is links"
    elif p and has_main and a < article_keep_ratio * p:
        why = f"article extraction kept {a} of {p} text chars"
    elif lost:
        why = f"article extraction kept {ev_a[lost]} of {ev_p[lost]} {lost}"
    pick = "page" if why else "article"
    doc = {**meta, "variants": {"article": article, "page": page}, "content": page if pick == "page" else article,
           "backend": "trafilatura" if pick == "article" else "page-markdown"}
    step = {"step": "html", "article_chars": len(article), "page_chars": len(page), "picked": pick}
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


def tokens(text: str) -> list[str]:
    return [w for w in WORD.findall(text.lower()) if w not in STOP and len(w) > 1]


def _stem(w: str) -> str:
    return w[:5] if len(w) >= 6 else w


def _split_long(para: str, target: int) -> list[str]:
    """Break oversized paragraphs or Markdown tables into target-sized pieces without mid-line cuts."""
    if len(para) <= int(target * 1.4):
        return [para]
    lines = para.splitlines()
    units = lines if len(lines) > 1 else SENT_SPLIT.split(para)
    out, cur = [], ""
    for u in units:
        u = u.strip()
        if not u:
            continue
        sep = "\n" if len(lines) > 1 else " "
        if cur and len(cur) + len(u) + 1 > target:
            out.append(cur)
            cur = u
        else:
            cur = f"{cur}{sep}{u}" if cur else u
    if cur:
        out.append(cur)
    return out or [para]


def chunks(text: str, target: int = 700) -> list[str]:
    """Paragraph-ish chunks of about `target` chars; a heading stays with the text below it, and
    oversized tables or walls of text split cleanly on line or sentence boundaries."""
    out, cur = [], ""
    for raw_para in re.split(r"\n\s*\n", text):
        raw_para = raw_para.strip()
        if not raw_para:
            continue
        for para in _split_long(raw_para, target):
            only_heading = cur.startswith("#") and "\n" not in cur
            if cur and len(cur) + len(para) > target and not only_heading:
                out.append(cur)
                cur = para
            else:
                cur = f"{cur}\n\n{para}" if cur else para
    if cur:
        out.append(cur)
    return out


def focus(text: str, objective: str, budget: int) -> tuple[str, bool]:
    """BM25 + phrase/entity ranker over chunks; returns the best passages in document order within
    `budget` chars, pulling adjacent context chunks when budget allows. Second value says whether
    anything matched."""
    parts = chunks(text)
    if not parts:
        return "", False
    q_list = tokens(objective)
    q = set(q_list)
    if not q:
        return text[:budget], False
    q_stems = {_stem(w) for w in q if len(w) >= 6}
    q_bigrams = {f"{q_list[i]} {q_list[i + 1]}" for i in range(len(q_list) - 1)}
    q_salient = {m.group(0).lower() for m in PROPER_OR_NUM.finditer(objective)} & q

    docs = [Counter(tokens(p)) for p in parts]
    doc_stems = [Counter(_stem(w) for w in d for _ in range(d[w])) for d in docs] if q_stems else []
    n = len(docs)
    avg = sum(sum(d.values()) for d in docs) / n or 1
    df = Counter(t for d in docs for t in q if t in d)
    df_s = Counter(s for ds in doc_stems for s in q_stems if s in ds) if q_stems else Counter()
    k1, b = 1.4, 0.75
    scores: list[tuple[float, int]] = []
    for i, d in enumerate(docs):
        length = sum(d.values()) or 1
        norm = k1 * (1 - b + b * length / avg)
        s = 0.0
        for t in q:
            tf = d.get(t, 0)
            if tf:
                idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                weight = 1.5 if t in q_salient else 1.0
                s += weight * idf * tf * (k1 + 1) / (tf + norm)
        if q_stems:
            ds = doc_stems[i]
            for st in q_stems:
                if st not in d:  # partial credit only when exact token wasn't already counted
                    tf = ds.get(st, 0)
                    if tf:
                        idf = math.log(1 + (n - df_s[st] + 0.5) / (df_s[st] + 0.5))
                        s += 0.45 * idf * tf * (k1 + 1) / (tf + norm)
        if s > 0 and q_bigrams:
            low = parts[i].lower()
            s += 1.2 * sum(1 for bg in q_bigrams if bg in low)
        scores.append((s, i))

    ranked = [i for s, i in sorted(scores, reverse=True) if s > 0]
    if not ranked:
        return text[:budget], False
    sep = "\n\n…\n\n"
    keep: list[int] = []
    keep_set: set[int] = set()
    used = 0

    def try_add(idx: int) -> bool:
        nonlocal used
        if idx in keep_set or idx < 0 or idx >= len(parts):
            return False
        piece = parts[idx]
        need = len(piece) + (len(sep) if keep else 0)
        if used + need > budget:
            if not keep:
                keep.append(idx)
                keep_set.add(idx)
                parts[idx] = piece[:budget]
                used = len(parts[idx])
                return True
            return False
        keep.append(idx)
        keep_set.add(idx)
        used += need
        return True

    for i in ranked:
        try_add(i)
    # If budget still has room after top matches, pull immediate neighbors of the best hit
    # (often the heading/lead sentence right before or the answer sentence right after).
    if ranked and used < int(budget * 0.85):
        best = ranked[0]
        try_add(best + 1)
        try_add(best - 1)
    return sep.join(parts[i] for i in sorted(keep))[:budget], True
