"""Turning bytes into clean text: native Markdown/JSON/text kept as is, Trafilatura (article) and a
whole-page Markdown conversion for HTML, and a small BM25 ranker that keeps only
the passages relevant to an objective. Functions are synchronous; callers offload unbounded
CPU work to a worker thread, while looks_blocked uses cheap text scans inline."""

import copy
import re
import threading
from collections import Counter

import lxml.html
import trafilatura
from trafilatura.xpaths import BODY_XPATH

# Re-export the original module API; callers share the same parsers and locks.
from .content_chunks import (
    STOP, WORD, PROPER_OR_NUM, SENT_SPLIT, NUMBERED_ITEM, DATED_ROW, NUMERIC_ID, tokens, _stem,
    _table_header_end, _series_header_end, _split_long, _is_table, chunks, _series_context, _focus_window,
    _salient_coverage,
)
from .content_detection import (
    CHALLENGE, CHALLENGE_TEXT, CHALLENGE_HEADING, CHALLENGE_TITLE, CHALLENGE_STRONG_B, CHALLENGE_STRONG_S,
    CHALLENGE_PAIRS_B, CHALLENGE_PAIRS_S, CHALLENGE_HIDDEN, CHALLENGE_SCAN_BYTES, _feed_challenge_prefix,
    _ChallengeSample, _ChallengeFound, _ChallengePage, _has_challenge_hint, looks_blocked, META_REFRESH,
    meta_refresh_target, MOUNT, PASS_INPUT, ACCESS_WALL, EMBEDDED_WALL, ACCESS_WALL_NO_PASS,
    js_redirect_target, is_challenge, _has_body_access_wall, LOADING, NOSCRIPT_JS, INLINE_SCRIPT, looks_js_shell,
    only_asks_for_js, MARKDOWN_STUB,
)
from .content_embedded import (
    STATE_ASSIGNMENT, ARTICLE_ARRAY_FIELDS, ARTICLE_TYPES, _article_nodes, _article_text,
    _article_paragraphs, _state_article, _extract_embedded_json, _noscript_body,
)
from .content_focus import _FocusRank, focus_with_coverage, _set_excerpt, _rank, _stock_focus, focus
from .content_formats import (
    MARKDOWN_TYPES, JSON_TYPES, HTML_TYPES, _delimited_rows, kind_of, decode, decode_html, decode_text, FENCE,
    TABLE_ROW, MONEY, count_prices, LINK_TARGET, BLANKS, PAGE_LINK, link_share, evidence, text_len, drop_targets, FRONTMATTER,
    SCHEMA_JSON_BLOCK, MD_NAV_LINK, MD_COOKIE, MD_FEEDBACK, _is_prose_block, _is_link_only_block,
    _is_md_chrome_block, _trim_md_head_before_h1, _trim_md_footer_menu, _clean_native_markdown,
    markdown_doc, json_doc, HEADING, _heading_matches, headings, outline_headings, outline_section, pdf_outline, plain, section, text_doc,
)
from .content_page import (
    XML_DECLARATION, XML_CTRL, TITLE, HTML_SPACE, DATE_ISO, META_DATE_KEYS, CHROME, CHROME_IDS,
    CHROME_TOKENS, CHROME_TOKEN_RE, parse_tree, extract_meta, _trim_edge_nav, _prose_stats,
    HIDDEN_STYLE, _strip_chrome, _drop_hidden_microdata, _page_markdown_tree, _page_html, _html_markdown, _collapse_math, _restore_math,
    _unwrap_chrome_wrappers, BAR_LINK, BLOCK_MARKER, COPYRIGHT_LINE, _trim_leading_link_bars,
    page_markdown,
)
from .content_tables import (
    ENUM, SINGULAR, URL_REQUEST, VINTAGE, YEAR, RELEASE, set_intent, LINK, ROW, SCOPE, SEP, _label,
    _strip_targets, _definition, _structure, _notes, _pack, PAGE, NOTE, REF, DATE, SENSITIVE,
    _scope_blocks, _cells, _columns, _ScopedTable, _tables, _scoped, _vintage,
)

# Trafilatura parses with module-level lxml parsers, which are unsafe across threads:
# concurrent calls corrupted the heap and aborted the whole gateway. Trafilatura calls stay
# serialized under LXML_LOCK; our own lxml parses use a fresh per-call HTMLParser() safely.
LXML_LOCK = threading.Lock()


WORD_RUN = re.compile(r"\w+")
INLINE_HTML_TAG = re.compile(r"</?(?:u|ins|del|mark|small)>", re.I)
ARTICLE_STRIP_RE = re.compile(
    r"(?:^|[\s_-])(?:print-header|print-footer|print-only|newsletter|related-post|"
    r"related-article|related-stories|related-content|recirc|reading-list|"
    r"social-share|share-button|share-bar|cookie-banner|cookie-consent|promo-box)(?:$|[\s_-])",
    re.I,
)
BLOCK_TAGS = frozenset((
    "div", "p", "ul", "ol", "table", "blockquote", "pre", "section", "article", "header", "footer", "figure",
))


def _text_lengths(tree: lxml.html.HtmlElement, tag: str) -> dict:
    """len(" ".join(e.text_content().split())) of every `tag` element, in one pass over the tree."""
    lengths, opened, unstarted = {}, {}, []
    chars = gaps = 0
    space = False  # whitespace since the last word

    def add(text):
        nonlocal chars, gaps, space
        if words := (text or "").split():
            gap = space or text[0].isspace()
            for el in unstarted:  # the gap before an element's first word is not part of it
                opened[el][1] += gap
            unstarted.clear()
            gaps += gap + len(words) - 1
            chars += sum(map(len, words))
            space = text[-1].isspace()
        elif text:
            space = True

    for event, el in lxml.etree.iterwalk(tree, events=("start", "end", "comment", "pi")):
        if event == "start":
            if el.tag == tag:
                opened[el] = [chars, gaps]
                unstarted.append(el)
            add(el.text)
            continue
        if event == "end" and el.tag == tag:
            before = opened.pop(el)
            lengths[el] = chars + gaps - sum(before)
            if unstarted and unstarted[-1] is el:
                unstarted.pop()
        add(el.tail)
    return lengths


HEADINGS = ("h1", "h2", "h3", "h4")


def _keep_headings(tree: lxml.html.HtmlElement, url: str, article: str) -> str:
    """Without a container it knows, Trafilatura keeps only <p>, so plain documents (sqlite.org, man pages,
    older manuals) lost their headings, lists and code. Name the block holding them and ask again."""
    if HEADING.search(article):
        return article
    counts = Counter(h.getparent() for h in tree.iter(*HEADINGS) if h.getparent() is not None)
    for block, n in counts.most_common(1):
        if n < 2 or sum(1 for c in block if c.tag in ("p", "pre")) < 3:
            break
        root, wrapped = lxml.html.Element("html"), lxml.html.Element("article")
        block = copy.deepcopy(block)
        wrapped.text = block.text
        wrapped.extend(list(block))
        root.append(wrapped)
        retry = _trafilatura_text(root, url, fast=True)
        # Far more text than before is a link farm or a directory, not the missing lists.
        if HEADING.search(retry) and 1 <= text_len(retry) / max(text_len(article), 1) <= 2.5:
            return retry
    return article


def _normalize_article_tree(tree: lxml.html.HtmlElement) -> lxml.html.HtmlElement | None:
    """Remove article chrome, unify split bodies and return the primary body if matched."""
    _drop_hidden_microdata(tree)
    # An inline profile link may have a hover card with a list of unrelated
    # headlines between two more copies of the same profile link.
    for card in tree.xpath("//span/a[@href]/following-sibling::*[1][self::span]"):
        href = card.getprevious().get("href")
        links = card.xpath(".//a")
        if len(links) >= 3 and href and href == links[0].get("href") == links[-1].get("href"):
            card.drop_tree()

    # 1. Drop nested <article> recommendation cards inside a prose-bearing outer <article>.
    if cards := tree.xpath("//article//article"):
        lengths = _text_lengths(tree, "article")
        for nested in cards:
            outer = next(nested.iterancestors("article"), None)
            if outer is not None and lengths[outer] - lengths[nested] >= 400:
                for ancestor in nested.iterancestors("article"):
                    lengths[ancestor] -= lengths[nested]
                nested.drop_tree()

    # 2. Drop small (<1500 chars) print-chrome, newsletter, related-stories, share, and cookie widgets;
    #    promote leaf prose `<div class="...paragraph...">` nodes to `<p>` so strict precision mode
    #    never discards div-wrapped article paragraphs.
    doomed = []
    for el in tree.xpath("//*[@id or @class]"):
        ncls = el.get("class")
        if ARTICLE_STRIP_RE.search(f"{el.get('id', '')} {ncls or ''}"):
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
    hits = BODY_XPATH[0](tree)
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
    return hits[0] if hits else None


def _prose_article(tree: lxml.html.HtmlElement, url: str, strict: bool,
                   body: lxml.html.HtmlElement | None, prose_chars: int) -> str:
    """Narrow the first pass only if the primary body alone meets the prose floor.

    Trafilatura looks for descendants, not the root itself. Wrap a copy of
    the candidate and keep the full normalized tree for the low-recall retry.
    """
    minimum = max(400, int(prose_chars * 0.35))
    candidate = tree  # Trafilatura copies HtmlElement inputs before pruning.
    if strict and body is None:
        body = tree.find(".//article")
    if strict and body is not None and _prose_stats(body)[1] >= minimum:
        candidate = lxml.html.Element("html")
        candidate.append(copy.deepcopy(body))
        candidate[0].tail = None
    article = _trafilatura_text(candidate, url, favor_precision=strict, fast=True)
    a = text_len(article)
    # Without a narrower body, fast mode can pick a sidebar. Restore
    # Trafilatura's external comparisons before relaxing article precision.
    if a < minimum and strict and candidate is tree:
        precise = _trafilatura_text(tree, url, favor_precision=True)
        if text_len(precise) >= minimum:
            return precise
    if a < minimum:
        fallback = _trafilatura_text(tree, url)
        if text_len(fallback) > a * 1.5:
            return fallback
    return article


def _trafilatura_text(
    cleaned_html: str | lxml.html.HtmlElement,
    url: str,
    *,
    favor_precision: bool = False,
    fast: bool = False,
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
            fast=fast,
            deduplicate=False,
        ) or "").strip()
    out = INLINE_HTML_TAG.sub("", out) if "<" in out else out
    # A link to another part of the same page tells an agent nothing its text doesn't.
    # It writes an address with parentheses as <address>. An escaped "\[" must not start a match, or
    # a line of brackets takes quadratic time.
    base = url.split("#", 1)[0]
    page = re.escape(base)
    angle = re.escape(re.sub(r"[\\<>]", r"\\\g<0>", base))
    same_page = rf"(?<!\\)\[((?:\\.|[^\[\]\\\n])*)\]\((?:{page}#[^()\s]*|<{angle}#(?:\\.|[^<>\\\n])*>)\)"
    return re.sub(same_page, _unlinked, out) if "#" in out else out


def _unlinked(link: re.Match) -> str:
    """The link's text. A footnote mark that touches other text gets brackets, or "$20" with note 1 would read "$201"."""
    before, after = link.string[max(0, link.start() - 1):link.start()], link.string[link.end():link.end() + 1]
    touches = (before and before not in " \t\n>([*_|") or after.isalnum()
    return f"[{link[1]}]" if touches and len(link[1]) <= 3 and link[1].isalnum() else link[1]


def _metadata(tree, cleaned: str, url: str) -> dict:
    meta = extract_meta(tree, url) if tree is not None else {
        "title": None, "author": None, "published_at": None,
        "site_name": None, "description": None, "canonical_url": url,
    }
    if not meta["title"]:
        m = TITLE.search(cleaned[:200_000].encode())
        meta["title"] = HTML_SPACE.sub(" ", decode(m.group(1))).strip() if m else None
    return meta


def html_doc(html: bytes | str, url: str) -> dict:
    cleaned = XML_DECLARATION.sub("", decode_html(html), count=1)
    return {**_metadata(parse_tree(cleaned), cleaned, url), "content": _trafilatura_text(cleaned, url)}


PRODUCT_SCHEMA = re.compile(r'"@type"\s*:\s*"Product(?:Group)?"')


def _is_catalog(tree, main, og_type: str) -> bool:
    # Don't mistake a product gallery or a recommendations carousel for a
    # pricing grid. Some stores use only cards, without Product metadata.
    if og_type.startswith("article"):
        return False
    if og_type.startswith("product") or any(
        PRODUCT_SCHEMA.search(s.text or "") for s in tree.iter("script")
        if s.get("type") == "application/ld+json"
    ):
        return True
    return (main is not None and len(main.xpath(".//a//img")) >= 10
            and count_prices(main.text_content()) >= 10
            and main.find(".//*[@id='comments']//article") is None)


CELL_WRAPPERS = ("ul", "ol", "dl", "li", "dt", "dd", "div", "section", "center", "label", "time")


def _inline_cells(table: lxml.html.HtmlElement) -> None:
    """Trafilatura blanks lists, linked blocks and dates inside cells. Keep their text inline."""
    wrappers = list(table.iter(*CELL_WRAPPERS))
    if not wrappers:
        return
    lxml.etree.strip_elements(table, "style", with_tail=False)
    size = len(" ".join(table.text_content().split()))
    linked = sum(len(" ".join(a.text_content().split())) for a in table.iter("a")) / max(size, 1)
    if (linked > 0.75 or table.xpath(".//pre|.//form|.//blockquote|.//h1|.//h2|.//h3")
            or any(len(cell.text_content()) > 1500 for cell in table.iter("td", "th"))):
        return  # navigation or page layout
    if linked > 0.4:
        # It deletes any table that is mostly links. Prefer the facts to their targets.
        for a in {a for node in wrappers for a in node.iter("a")}:
            a.drop_tag()
    for node in wrappers:
        node.text = " " + (node.text or "")
        node.tail = " " + (node.tail or "")
        node.drop_tag()


def _prepare_article_tables(tree: lxml.html.HtmlElement) -> None:
    # Trafilatura emits a delimiter row per header (including captions),
    # but none at all for td-only grids. Match the page converter's first row.
    for table in tree.iter("table"):
        if table.get("role") == "presentation" or table.find(".//table") is not None:
            continue
        _inline_cells(table)
        row = table.find(".//tr")
        if row is None or len(row) < 2:
            continue
        caption = table.find("caption")
        if caption is not None and table.getparent() is not None:
            caption.tag = "p"
            table.addprevious(caption)
        if row.find("th") is None:
            for cell in row.iterchildren("td"):
                cell.tag = "th"


def _main_structure(main: lxml.html.HtmlElement, article: bool, hub_link_share: float) -> tuple[bool, int]:
    """Whether we already need page Markdown, or how much main text to compare later."""
    if sum(1 for _ in main.iter("tr")) >= 6:
        return True, 0
    text = " ".join(main.text_content().split())
    linked = sum(len(" ".join(a.text_content().split())) for a in main.iter("a"))
    hub = bool(text) and linked >= hub_link_share * len(text)
    return hub or (not article and count_prices(text) >= 10), len(text)


def _too_large_for_article(tree: lxml.html.HtmlElement, chars: int) -> bool:
    if chars > ARTICLE_MAX_CHARS and chars - sum(len(s.text or "") for s in tree.iter("script")) > ARTICLE_MAX_CHARS:
        return True
    # Everything tree.iter() visits, counted without making a Python object of each.
    return (tree.xpath("count(descendant-or-self::node()[not(self::text())])") > ARTICLE_MAX_ELEMENTS
            or any(sum(1 for _ in t.iterancestors("table")) > 50 for t in tree.iter("table")))


def _quick_page_reason(tree, page, p, links, hub_threshold, prose_chars, pricing):
    """Only skip article extraction for substantial structure that survived conversion."""
    if len(FENCE.findall(page)) >= 40:
        return "code-heavy page: preserve fenced examples"
    if pricing and prose_chars < 0.30 * p and count_prices(page) >= 10:
        return "price list: preserve plans with their prices"
    # A link-heavy main can be a narrow index beside a much larger article.
    if links >= hub_threshold and sum(len(s) + 1 for t in tree.itertext() if (s := t.strip())) <= p:
        return f"a list or hub page: {links:.0%} of its text is links"
    return None


PICTURE = re.compile(r"!\[[^\]]*\]\([^)]*\)")


def _blocks(text: str, other: str):
    """(block, its size, whether `other` lacks it). Size is 0 for link lists, pictures and short lines."""
    words = WORD_RUN.findall(drop_targets(other).lower())
    kept = set(zip(words, words[1:], words[2:], words[3:]))
    for block in re.split(r"\n\s*\n|\n(?=\s*(?:[-*|#]|\d+\.)\s)", text):
        words = WORD_RUN.findall(drop_targets(PICTURE.sub("", block)).lower())
        size = sum(map(len, words)) + len(words)
        if size < 60 or len(words) < 4 or link_share(block) > 0.5:
            yield block, 0, False
            continue
        # The two converters differ at the edges of a block and at footnote marks, so look in three places.
        last = len(words) - 4
        yield block, size, not any(tuple(words[i:i + 4]) in kept for i in (last // 4, last // 2, 3 * last // 4))


def left_out(article: str, page: str) -> tuple[int, int]:
    """(characters of the page's prose and table rows missing from the article, all of them), not counting
    link lists or pictures."""
    sizes = [(size, lost) for _, size, lost in _blocks(page, article)]
    return sum(size for size, lost in sizes if lost), sum(size for size, _ in sizes)


def only_in(article: str, page: str) -> str:
    """The article without the prose that the page has too."""
    return "\n\n".join(block for block, size, lost in _blocks(article, page) if lost or not size)


def _lost_structure(article, page, a, p, has_main, is_article_meta):
    ev_a, ev_p = evidence(article), evidence(page)
    lost = None
    if ev_p["code blocks"] >= 3 and ev_a["code blocks"] < 0.9 * ev_p["code blocks"]:
        lost = "code blocks"
    elif has_main:
        if not is_article_meta and p <= 1.6 * max(a, 1) and ev_p["prices"] >= 10 and ev_a["prices"] < 0.85 * ev_p["prices"]:
            lost = "prices"
        elif p <= 2.5 * max(a, 1) and ev_p["table rows"] >= 6 and ev_a["table rows"] < 0.6 * ev_p["table rows"]:
            lost = "table rows"
    if lost:
        return f"article extraction kept {ev_a[lost]} of {ev_p[lost]} {lost}"
    return None


# Trafilatura holds a process-wide lock, and its time grows faster than the page: 1.3 s for 30,000
# elements, 130 s for 300,000 or for a thousand tables inside each other. Past these limits the whole-page view
# has to do. The largest of 2,734 benchmark pages has 28,591 elements, 5.3 million characters.
ARTICLE_MAX_ELEMENTS = 30_000
ARTICLE_MAX_CHARS = 6_000_000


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
    too_large = tree is not None and _too_large_for_article(tree, len(cleaned))
    if tree is not None:
        _collapse_math(tree)
    meta = _metadata(tree, cleaned, url)
    if too_large:
        source = _page_html(tree, url)
        del tree  # hundreds of MB, and the converter needs as much again
        page = _html_markdown(source)
        doc = {**meta, "variants": {"page": page}, "content": page, "backend": "page-markdown"}
        return doc, {"step": "html", "article_chars": None, "page_chars": len(page), "picked": "page",
                     "why": "too large for article extraction"}
    embedded = ""
    discussion = has_prose = structured = has_main = is_article_meta = retail = False
    p = links = main_chars = 0
    page = None
    if tree is None:
        page = ""
    else:
        prose_ps, prose_chars = _prose_stats(tree)
        has_prose = prose_ps >= 2 and prose_chars >= 400
        structured = not force_article and sum(1 for _ in tree.iter("pre")) >= 3
        mains = tree.xpath("//main|//*[@role='main']")
        has_main = len(mains) == 1
        # A missing closing tag can put the entire story inside navigation.
        _unwrap_chrome_wrappers(tree, mains=mains, has_prose=has_prose)
        if has_main:
            discussion = any(
                re.search(r"(?:^|[\s_-])(?:thread|discussion|forum)(?:$|[\s_-])", node.get("class", ""), re.I)
                or node.get("itemtype", "").endswith("/DiscussionForumPosting")
                for node in (mains[0], *mains[0].iterancestors())
            )
        og = tree.find(".//head/meta[@property='og:type']")
        og_type = og.get("content", "").strip().lower() if og is not None else ""
        og_article = og_type.startswith("article")
        articles = list(tree.iter("article"))
        is_article_meta = og_article or bool(articles)
        if not force_article and not structured:
            gallery = mains[0] if has_main and len(articles) != 1 else None
            retail = not discussion and _is_catalog(tree, gallery, og_type)
            if has_main and has_prose and not retail:
                structured, main_chars = _main_structure(mains[0], is_article_meta, hub_link_share)

    # When structure already requires a page comparison, make that view first.
    # Skip the article pass only for substantial, unambiguous page evidence.
    if tree is not None and (not has_prose or structured):
        page = _page_markdown_tree(copy.deepcopy(tree), url)
        p = text_len(page)
        why = None
        links = link_share(page)
        if not force_article and not discussion and not retail and p >= max(thin_chars, prose_chars):
            threshold = min(0.70, hub_link_share) if has_main else 0.70
            why = _quick_page_reason(tree, page, p, links, threshold, prose_chars, has_main and not is_article_meta)
        if why and not _has_body_access_wall(tree, cleaned.encode()):
            doc = {**meta, "variants": {"article": None, "page": page}, "content": page, "backend": "page-markdown"}
            step = {"step": "html", "article_chars": None, "page_chars": len(page), "picked": "page", "why": why}
            return doc, step
    if tree is not None:
        _prepare_article_tables(tree)
        _restore_math(tree, page=False)
    if tree is not None and not has_prose:
        if p < thin_chars and tree.find(".//script") is not None:
            # Trafilatura itself can read JSON-LD on thin pages. Don't let
            # either extractor promote script data behind an access wall.
            if EMBEDDED_WALL.search(cleaned.encode()) or looks_blocked(cleaned, thin_chars):
                for script in tree.xpath(".//script"):
                    script.drop_tree()
            elif not force_article:
                embedded = _noscript_body(tree, url, thin_chars) or _extract_embedded_json(tree, thin_chars)
        _normalize_article_tree(tree)
        article = _trafilatura_text(tree, url)
    elif retail:
        # Compare full candidates, but never promote product scripts into prose.
        lxml.etree.strip_elements(tree, "script", with_tail=False)
        article = _trafilatura_text(tree, url)
    elif tree is not None:
        # Only prune after metadata and page conversion. Shells still need their scripts.
        lxml.etree.strip_elements(tree, "head", "script", "style", "nav", "footer", "aside", "svg",
                                  "noscript", "iframe", "picture", with_tail=False)
        body = _normalize_article_tree(tree)
        strict = og_article or (og_type != "website" and prose_ps >= 3 and (len(articles) == 1 or body is not None))
        article = _prose_article(tree, url, strict, body, prose_chars)
        article = _keep_headings(tree, url, article)
    else:
        article = _trafilatura_text(cleaned, url)

    a = text_len(article)
    if not force_article and page is None and a < max(thin_chars, article_keep_ratio * main_chars):
        page = page_markdown(cleaned, url)
        p = text_len(page)
        links = link_share(page)

    # All the prose counted above can sit in an app's <noscript> copy, which both passes drop.
    if has_prose and not force_article and max(a, p) < thin_chars and not looks_blocked(cleaned, thin_chars):
        embedded = _noscript_body(parse_tree(cleaned), url, thin_chars)

    # On shells, Trafilatura may itself return a JSON-LD description. Keep
    # additional structured facts only when the whole description survives.
    if (embedded and text_len(embedded) >= thin_chars
            and (a < thin_chars or (len(embedded) > len(article) and article in embedded))):
        doc = {**meta, "variants": {"article": article, "page": embedded}, "content": embedded, "backend": "embedded-json"}
        step = {"step": "html", "article_chars": len(article), "page_chars": len(embedded), "picked": "embedded-json",
                "why": "recovered content from embedded page JSON"}
        return doc, step

    why = None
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
    if retail and a >= thin_chars:
        keep_article = True
    if page and not force_article and not keep_article:
        if not a and len(TABLE_ROW.findall(page)) >= 3:
            why = "article extraction dropped a table"
        elif a < thin_chars and (p >= thin_chars or p >= max(40, 1.5 * a)):
            why = f"article extraction kept {a} of {p} text chars"
        elif links >= 0.70 or (has_main and links >= hub_link_share):
            why = f"a list or hub page: {links:.0%} of its text is links"
        elif links < 0.5 and p > 1.5 * a and link_share(article) >= 0.5:
            why = "article extraction picked a menu"
        else:
            why = _lost_structure(article, page, a, p, has_main, is_article_meta)
            if not why and has_main and a < article_keep_ratio * p:
                why = f"article extraction kept {a} of {p} text chars"
    pick = "page" if why else "article"
    doc = {**meta, "variants": {"article": article, "page": page}, "content": page if pick == "page" else article,
           "backend": "trafilatura" if pick == "article" else "page-markdown"}
    step = {"step": "html", "article_chars": len(article), "page_chars": len(page) if page is not None else None, "picked": pick}
    if why:
        step["why"] = why
    return doc, step
