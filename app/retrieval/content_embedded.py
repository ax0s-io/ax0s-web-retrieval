"""Recover public article text from embedded JSON and page state."""

import copy
import json
import re

import lxml.html

from .content_formats import text_len
from .content_page import HTML_SPACE, _page_markdown_tree, _script_json, _strip_chrome, parse_tree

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
        for obj, named in _article_nodes(_script_json(raw)):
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


def _noscript_body(tree: lxml.html.HtmlElement, url: str, thin_chars: int) -> str:
    """The page an app such as Discourse ships whole inside <noscript> for readers without JavaScript."""
    best = max(tree.xpath("//body//noscript"), key=lambda n: len(n.text_content()), default=None)
    if best is None or len(best.text_content()) < thin_chars:
        return ""
    root = lxml.html.Element("div")
    for child in best:
        root.append(copy.deepcopy(child))
    text = _page_markdown_tree(root, url)
    plea = len(text) < 800 and re.search(r"java\s?script", text, re.I)
    return "" if plea or text_len(text) < thin_chars else text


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
        stack = [_script_json(raw)]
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
        payload = _script_json(raw)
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
