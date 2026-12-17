"""Turning bytes into clean text: native Markdown/JSON/text kept as is, Trafilatura (article) and a
whole-page Markdown conversion for HTML, pdfium for PDFs, and a small BM25 ranker that keeps only
the passages relevant to an objective. Functions are synchronous; callers offload unbounded
CPU work to a worker thread, while looks_blocked uses cheap text scans inline."""

import copy
import re
import threading

import lxml.html
import pypdfium2 as pdfium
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
    META_CONTENT, meta_refresh_target, MOUNT, PASS_INPUT, ACCESS_WALL, EMBEDDED_WALL, ACCESS_WALL_NO_PASS,
    _has_body_access_wall, LOADING, NOSCRIPT_JS, INLINE_SCRIPT, looks_js_shell,
)
from .content_embedded import (
    STATE_ASSIGNMENT, ARTICLE_ARRAY_FIELDS, ARTICLE_TYPES, _article_nodes, _article_text,
    _article_paragraphs, _state_article, _extract_embedded_json,
)
from .content_focus import _FocusRank, focus_with_coverage, _set_excerpt, _rank, _stock_focus, focus
from .content_formats import (
    MARKDOWN_TYPES, JSON_TYPES, HTML_TYPES, _delimited_rows, kind_of, decode, decode_html, FENCE,
    TABLE_ROW, MONEY, LINK_TARGET, BLANKS, PAGE_LINK, link_share, evidence, text_len, FRONTMATTER,
    SCHEMA_JSON_BLOCK, MD_NAV_LINK, MD_COOKIE, MD_FEEDBACK, _is_prose_block, _is_link_only_block,
    _is_md_chrome_block, _trim_md_head_before_h1, _trim_md_footer_menu, _clean_native_markdown,
    markdown_doc, json_doc, HEADING, _heading_matches, headings, plain, section, PDFIUM_LOCK, pdf_doc,
    _pdf_doc, text_doc,
)
from .content_page import (
    XML_DECLARATION, XML_CTRL, TITLE, HTML_SPACE, DATE_ISO, META_DATE_KEYS, CHROME, CHROME_IDS,
    CHROME_TOKENS, CHROME_TOKEN_RE, parse_tree, extract_meta, _trim_edge_nav, _prose_stats,
    _has_article_prose, HIDDEN_STYLE, _strip_chrome, _drop_hidden_microdata, _page_markdown_tree,
    BAR_LINK, BLOCK_MARKER, COPYRIGHT_LINE, _trim_leading_link_bars, page_markdown,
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
