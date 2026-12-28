"""HTML tree parsing, metadata and whole-page Markdown conversion."""

import json
import re
from contextlib import suppress
from datetime import datetime, timezone

import html_to_markdown
import lxml.html

from .content_formats import BLANKS, _is_prose_block, decode_html

XML_DECLARATION = re.compile(r"^\ufeff?\s*<\?xml\b[^>]*\?>", re.I)
_CONTROLS = tuple(chr(i) for i in range(32) if i not in (9, 10, 13))
XML_CTRL = re.compile(f"[{''.join(_CONTROLS)}]")
NOT_XML = re.compile(f"[{''.join(_CONTROLS)}\ud800-\udfff\ufffe\uffff]")
TITLE = re.compile(rb"<title[^>]*>(.*?)</title>", re.I | re.S)
HTML_SPACE = re.compile(r"\s+")
DATE_ISO = re.compile(r"(?<!\d)(\d{4}-\d{2}-\d{2})(?!\d)")
DATE_TIME = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}(?::?\d{2})?)", re.I)
META_DATE_KEYS = (
    "article:published_time", "og:published_time", "datepublished", "publishdate",
    "publish_date", "pubdate", "date", "dc.date", "dc.date.issued", "dcterms.created",
    "sailthru.date", "parsely-pub-date", "citation_publication_date", "citation_date",
)


# Page chrome that never carries the evidence: dropped before the whole-page conversion.
# Note: <form> is NOT dropped unconditionally because ASP.NET WebForms wraps the entire <body> in
# one <form>; small sign-up/search forms are stripped separately below.
CHROME_TAGS = ("script", "style", "noscript", "svg", "template", "iframe", "nav", "footer", "aside")
CHROME = (
    "//*[@role='navigation' or (@role='banner' and not(self::header)) or @role='contentinfo' or @aria-hidden='true' or @hidden]"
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


def _drop_forbidden(tree: lxml.html.HtmlElement) -> None:
    """lxml refuses to write some characters back, so one "&#1;" in a link would fail the whole page.
    Works on the parsed tree: editing the source instead can join its neighbors into new markup."""
    for el in tree.iter():
        if el.text and NOT_XML.search(el.text):
            el.text = NOT_XML.sub("", el.text)
        if el.tail and NOT_XML.search(el.tail):
            el.tail = NOT_XML.sub("", el.tail)
        if len(el.attrib) > 1000:  # only hostile markup has this many, and items() takes quadratic time
            el.attrib.clear()
        for name, value in el.items():
            if NOT_XML.search(value):
                with suppress(ValueError):  # a name lxml can't write is never one we rewrite
                    el.set(name, NOT_XML.sub("", value))


def parse_tree(html: bytes | str) -> lxml.html.HtmlElement | None:
    cleaned = XML_DECLARATION.sub("", decode_html(html), count=1)
    # str membership uses native character searches, faster than a regex scan on clean HTML.
    if any(ch in cleaned for ch in _CONTROLS):
        cleaned = XML_CTRL.sub("", cleaned)
    try:
        tree = lxml.html.fromstring(
            cleaned,
            parser=lxml.html.HTMLParser(remove_comments=True, collect_ids=False, huge_tree=True),
        )
    except (lxml.etree.ParserError, ValueError):
        return None
    if "&#" in cleaned or "\ufffe" in cleaned or "\uffff" in cleaned:
        _drop_forbidden(tree)
    return tree


def _script_json(raw: str):
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        return None


ARTICLE_TYPE = re.compile(r"Article\b|BlogPosting\b|Report\b")


def _page_date(text: str | None) -> str | None:
    """The day a page gives. When that's another day in UTC, which date filters use, keep its time and offset."""
    if not (m := DATE_ISO.search(text or "")):
        return None
    if stamp := DATE_TIME.match(text, m.start()):
        try:
            at = datetime.fromisoformat(stamp[0].upper())
            if at.astimezone(timezone.utc).date() != at.date():
                return at.isoformat()
        except (ValueError, OverflowError):
            pass
    return m[1]


def extract_meta(tree: lxml.html.HtmlElement, url: str) -> dict:
    """Fast metadata extraction directly from a parsed lxml tree (~0.3ms vs ~28ms for htmldate)."""
    title = author = date = sitename = desc = canonical = None
    metas: dict[str, str] = {}
    for el in tree.iterdescendants("meta"):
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
        if date := _page_date(metas.get(k)):
            break

    if not date or not author:
        nodes = []
        for sc in tree.xpath(".//script[@type='application/ld+json']"):
            raw = (sc.text or "").strip()
            if not raw or len(raw) > 200_000:
                continue
            data = _script_json(raw)
            for obj in data if isinstance(data, list) else [data]:
                if isinstance(obj, dict):
                    nodes += [obj, *(obj["@graph"] if isinstance(obj.get("@graph"), list) else ())]
        # The page's own article first, then document order: a related video has dates and authors too.
        for obj in sorted((n for n in nodes if isinstance(n, dict)), key=lambda n: not ARTICLE_TYPE.search(str(n.get("@type")))):
            if not date:
                for dk in ("datePublished", "dateCreated", "uploadDate"):
                    if isinstance(obj.get(dk), str) and (date := _page_date(obj[dk])):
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
            if not (day := _page_date(t.get("datetime"))):
                continue
            key = (t.get("itemprop") or t.get("property") or "").lower()
            if "pubdate" in t.attrib or key in META_DATE_KEYS:
                date = day
                break
            if not key and not header_date and t.xpath("ancestor::header[ancestor::article or ancestor::main]"):
                header_date = day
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


def _trim_edge_nav(root: lxml.html.HtmlElement, scripted: bool = True) -> None:
    """Drop pure link-list navigation bars at the top of a page and copyright/link footers at the
    bottom when they sit wholly outside the main content anchors. Leaves hub/list pages intact."""
    block_tags = frozenset(("ul", "ol", "menu", "nav", "div", "p", "section", "aside", "footer", "table", "dl"))
    # Find document-order span of primary content anchors (prose paragraphs, headings, media, tables).
    prose_anchors = root.iter("p", "blockquote", "pre", "dd")
    real_prose = []
    for el in prose_anchors:
        total = len("".join(el.text_content().split()))
        lchars = sum(len("".join(a.text_content().split())) for a in el.iter("a"))
        if total - lchars >= 60:
            real_prose.append((el, total - lchars))
    if len(real_prose) >= 2 and sum(c for _, c in real_prose) >= 500:
        first, last = real_prose[0][0], real_prose[-1][0]
    else:
        anchors = list(root.iter("h1", "h2", "img", "picture", "article", "main", "table"))
        if not anchors:
            return
        first, last = anchors[0], anchors[-1]

    # A block starting before the first anchor overlaps it iff it is an ancestor.
    # Avoid indexing every node and rescanning every block's descendants.
    parents = set(first.iterancestors())
    at_head, at_tail = True, False
    doomed = []
    for el in root.iter(*block_tags, first.tag, last.tag):
        if el is first:
            at_head = False
        if el is last:
            at_tail = True
            continue
        if el is root or el.tag not in block_tags or not (at_tail or (at_head and el not in parents)):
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
    # Without scripts, links around almost nothing else are the page: a short directory. A scripted page
    # has to come out thin instead, so that its content is recovered from its data or a browser.
    if doomed and not scripted:
        page = root.getroottree().find("body")  # an article can sit outside the chosen region
        page = root if page is None else page
        gone, left = set(doomed), len("".join(page.text_content().split()))
        walk = lxml.etree.iterwalk(page, events=("start",))
        for _, el in walk:
            if el in gone:
                left -= len("".join(el.text_content().split()))
                walk.skip_subtree()
        if left < 200:
            return
    for el in doomed:
        if el.getparent() is not None:
            el.drop_tree()


def _prose_stats(tree: lxml.html.HtmlElement) -> tuple[int, int]:
    """Count genuine non-link prose paragraphs and their total non-link character count."""
    prose_ps = 0
    prose_chars = 0
    for p in tree.iter("p"):
        if len(p):
            total = len(" ".join(p.text_content().split()))
            if total < 60:
                continue
            non_link = total - sum(len(" ".join(a.text_content().split())) for a in p.iter("a"))
        else:
            non_link = len(" ".join((p.text or "").split()))
        if non_link >= 60:
            prose_ps += 1
            prose_chars += non_link
    return prose_ps, prose_chars


HIDDEN_STYLE = re.compile(r"(?:^|;)\s*display\s*:\s*none\b", re.I)


def _strip_chrome(tree: lxml.html.HtmlElement) -> None:
    lxml.etree.strip_elements(tree, *CHROME_TAGS, with_tail=False)
    # Strip cookie/consent overlays and div-based sidebars/menus/share/related/comment widgets
    # without touching containers that wrap real content.
    doomed = []
    for node in tree.xpath("//*[@id or @class]"):
        nid = (node.get("id") or "").strip().lower()
        ncls = (node.get("class") or "").strip().lower()
        if nid in CHROME_IDS or (nid and CHROME_TOKEN_RE.search(nid)) or (ncls and CHROME_TOKEN_RE.search(ncls)):
            doomed.append(node)
    for el in doomed:
        nid = (el.get("id") or "").lower()
        # On posts each reply can be an article. In forums they may be the
        # entire page, so require an explicit comment list before dropping them.
        replies = nid == "comments" and el.find(".//*[@class='comment-list']") is not None
        protected = ".//h1|.//main" if replies else ".//h1|.//article|.//main"
        if el.getparent() is not None and not el.xpath(protected):
            # Never strip huge content wrappers, except explicit nav/sidebar/comment containers.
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


def _math_source(node: lxml.html.HtmlElement) -> str:
    return next((a.text for a in node.iter("annotation") if a.text and a.text.strip() and
                 a.get("encoding", "").lower() in ("application/x-tex", "application/x-latex")),
                node.get("alttext", ""))


def _collapse_math(tree: lxml.html.HtmlElement) -> None:
    """Formulas are most of a paper's elements, and only their TeX is kept. Reduce each to that and one
    text node with the same text, so that every later pass has far less to walk and still counts the same."""
    for node in list(tree.iter("math")):
        if len(node) and (tex := _math_source(node)).strip():
            text = node.text_content()
            del node[:]
            node.text = text
            node.set("alttext", tex)


def _restore_math(tree: lxml.html.HtmlElement, *, page: bool) -> None:
    """Keep one TeX source, not the rendered glyphs plus a second accessible copy."""
    for node in list(tree.iter("math", "script")):
        if node.tag == "script":
            mime, _, options = node.get("type", "").lower().partition(";")
            if mime.strip() != "math/tex":
                continue
            tex = node.text or ""
            block = "mode=display" in options.replace(" ", "")
            prev = node.getprevious()
            if tex.strip() and prev is not None and "MathJax_Preview" in prev.get("class", "").split():
                prev.drop_tree()
        else:
            tex = _math_source(node)
            block = node.get("display") == "block"
            for parent in node.iterancestors("span"):
                if "katex" in parent.get("class", "").split():
                    node = parent
                    outer = parent.getparent()
                    if outer is not None and "katex-display" in outer.get("class", "").split():
                        block = True
                    break
        if not tex.strip():
            continue
        # Trafilatura rewrites these delimiters and skips escaping TeX inside.
        # The page converter instead passes dollar delimiters through unchanged.
        left, right = (r"\[", r"\]") if block else (r"\(", r"\)")
        if page:
            left = right = "$$" if block else "$"
        del node[:]
        node.attrib.clear()
        node.tag = "span"
        node.text = left + tex.strip() + right


def _unwrap_chrome_wrappers(
    tree: lxml.html.HtmlElement, *, mains: list | None = None, has_prose: bool | None = None
) -> None:
    """Rewrite unclosed nav/aside/footer tags that swallowed <main> or prose-bearing <h1>."""
    if mains is None:
        mains = tree.xpath("//main|//*[@role='main']")
    has_main = len(mains) == 1
    anchor = mains[0] if has_main else tree.find(".//h1")
    if anchor is None:
        return
    if not has_main:
        if has_prose is None:
            prose_ps, prose_chars = _prose_stats(tree)
            has_prose = prose_ps >= 2 and prose_chars >= 400
        if not has_prose:
            return
    for wrapper in anchor.iterancestors("nav", "aside", "footer"):
        if has_main or _prose_stats(wrapper)[1] >= 400:
            wrapper.tag = "div"
            wrapper.attrib.pop("role", None)  # a landmark role would still get it stripped


def _page_markdown_tree(tree: lxml.html.HtmlElement, url: str) -> str:
    return _html_markdown(_page_html(tree, url))


def html_markdown(page: str) -> str:
    # The gateway reads titles itself.
    return html_to_markdown.convert(page, html_to_markdown.ConversionOptions(extract_metadata=False)).content


def _html_markdown(page: str) -> str:
    return _trim_leading_link_bars(BLANKS.sub("\n\n", html_markdown(page)).strip())


IMAGE_ADDRESSES = ("src", "data-src", "data-lazy-src", "data-original", "data-srcset", "srcset")
SRCSET_SIZE = re.compile(r"^[\d.]+[wxh](?:,+|$)")


def _settle_images(tree: lxml.html.HtmlElement) -> None:
    """Give each image one address in src, so it resolves like any link, or leave only its description."""
    for img in tree.xpath("//img"):
        for name in IMAGE_ADDRESSES:
            value = img.get(name) or ""
            # A srcset lists addresses with sizes, usually the largest last.
            found = [SRCSET_SIZE.sub("", part).strip(",") for part in value.split()] if "srcset" in name else [value.strip()]
            found = [address for address in found if address and address[:5].lower() != "data:" and "<!--" not in address]
            if found:
                break
        alt, title = img.get("alt"), img.get("title")
        img.attrib.clear()
        if found:
            img.set("src", found[-1])
            for name, text in (("alt", alt), ("title", title)):
                if text:
                    img.set(name, text)
        else:  # renaming is linear, while drop_tree() copies the growing text of its neighbors
            img.tag, img.text = "span", alt or ""


def _page_html(tree: lxml.html.HtmlElement, url: str) -> str:
    """The page's content region as HTML, without navigation and other chrome. Changes `tree`."""
    scripted = tree.find(".//script") is not None
    _restore_math(tree, page=True)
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
    _unwrap_chrome_wrappers(tree)
    _strip_chrome(tree)
    # Broken markup can put the entire main region inside a site header. Strip
    # headers inside the sole visible main, not its ancestors: we emit only main.
    mains = tree.xpath("//main|//*[@role='main']")
    scope = mains[0] if len(mains) == 1 else tree
    for hdr in scope.xpath(".//header"):
        hdr.drop_tree()
    if len(mains) > 1:
        mains = tree.xpath("//main|//*[@role='main']")
    root = mains[0] if len(mains) == 1 else tree.find("body")
    if root is None:
        root = tree
    _trim_edge_nav(root, scripted)
    _settle_images(tree)  # after the trim, which spares blocks that hold images
    tree.make_links_absolute(url, resolve_base_href=True, handle_failures="discard")
    for a in tree.xpath("//a[contains(@href, '#') and substring-after(@href, '#') = '']"):
        a.set("href", a.get("href")[:-1])
    # libxml2 looks for "-->" again after every "<!--" in an attribute, which is quadratic. A file
    # written into an address as data: is only thousands of characters of base64.
    for value in root.xpath(".//@*[contains(., '<!--') or starts-with(normalize-space(.), 'data:')]"):
        del value.getparent().attrib[value.attrname]
    return lxml.html.tostring(root, encoding="unicode")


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
