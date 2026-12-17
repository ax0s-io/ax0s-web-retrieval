"""Bounded RSS/Atom to Markdown. Entry links are data, never fetch targets."""

from itertools import islice
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree as ET

import lxml.html

MAX_BYTES = 2 * 1024 * 1024
MAX_ITEMS = 100
MAX_SUMMARY = 4000
ATOM = "{http://www.w3.org/2005/Atom}"
RDF = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}"
RSS = "{http://purl.org/rss/1.0/}"
DC_DATE = "{http://purl.org/dc/elements/1.1/}date"
ENCODED = "{http://purl.org/rss/1.0/modules/content/}encoded"
BASE = "{http://www.w3.org/XML/1998/namespace}base"


class _FeedTree(ET.TreeBuilder):
    depth = 0
    nodes = 0

    def start(self, tag, attrs):
        self.depth += 1
        self.nodes += 1
        if self.depth > 64 or self.nodes > 50_000:
            raise ValueError("feed tree limit")
        return super().start(tag, attrs)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag)

    # Expat calls this before processing the internal subset. ElementTree does not
    # install an external entity resolver or load remote resources.
    def doctype(self, name, pubid, system):
        raise ValueError("DTDs are not supported")


def _clean(element: ET.Element | None, limit: int = MAX_SUMMARY) -> str:
    if element is None:
        return ""
    if len(element):
        # XHTML content or inline markup. Keep only visible text and image captions.
        text = " ".join(_visible(element))
    else:
        text = element.text or ""
        if "<" in text or "&" in text:
            try:
                fragment = lxml.html.fragment_fromstring(text, create_parent=True)
                text = " ".join(_visible(fragment))
            except (ValueError, lxml.etree.ParserError):
                pass
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _visible(node):
    tag = node.tag.rsplit("}", 1)[-1] if isinstance(node.tag, str) else ""
    if not tag or tag in ("script", "style", "template"):
        return
    if tag == "img":
        yield node.get("title") or node.get("alt") or ""
    if node.text:
        yield node.text
    for child in node:
        yield from _visible(child)
        if child.tail:
            yield child.tail


def _base(url, element):
    value = element.get(BASE)
    if value and len(value) <= 4096:
        try:
            return urljoin(url, value)
        except ValueError:
            pass
    return url


def _link(node, ns, base):
    for link in node.iterfind(ns + "link"):
        if ns == ATOM and link.get("rel", "alternate") != "alternate":
            continue
        raw = (link.get("href") if ns == ATOM else link.text) or ""
        if not raw.strip() or len(raw) > 4096:
            continue
        try:
            url = urljoin(_base(base, link), raw.strip())
            parts = urlsplit(url)
            if parts.scheme in ("http", "https") and parts.hostname and len(url) <= 4096:
                return url
        except ValueError:
            continue
    return ""


def parse(body: bytes, url: str) -> dict | None:
    """Return None for malformed, oversized or non-feed XML (keep the native representation)."""
    if len(body) > MAX_BYTES:
        return None
    try:
        root = ET.fromstring(body, parser=ET.XMLParser(target=_FeedTree()))
    except (ET.ParseError, ValueError, LookupError):
        return None
    if root.tag == ATOM + "feed":
        ns, channel, items = ATOM, root, root.iterfind(ATOM + "entry")
    elif root.tag == "rss" and (channel := root.find("channel")) is not None:
        ns, items = "", channel.iterfind("item")
    elif root.tag == RDF + "RDF" and (channel := root.find(RSS + "channel")) is not None:
        ns, items = RSS, root.iterfind(RSS + "item")
    else:
        return None

    title = _clean(channel.find(ns + "title"), 512) or "Feed"
    subtitle = _clean(channel.find(ATOM + "subtitle" if ns == ATOM else ns + "description"))
    base = _base(url, root)
    blocks = [f"# {title}", _link(channel, ns, base), subtitle]
    doc = {"title": title}
    for index, item in enumerate(islice(items, MAX_ITEMS + 1)):
        if index == MAX_ITEMS:
            doc["warning"] = f"Showing the first {MAX_ITEMS} feed entries."
            break
        heading = _clean(item.find(ns + "title"), 512) or "Untitled"
        link = _link(item, ns, _base(base, item))
        if ns == ATOM:
            date = _clean(item.find(ATOM + "published"), 100) or _clean(item.find(ATOM + "updated"), 100)
            summary = _clean(item.find(ATOM + "summary")) or _clean(item.find(ATOM + "content"))
        else:
            date = _clean(item.find("pubDate"), 100) or _clean(item.find(DC_DATE), 100)
            summary = _clean(item.find(ns + "description")) or _clean(item.find(ENCODED))
        blocks.extend([f"## {heading}", date, link, summary])
    doc["content"] = "\n\n".join(filter(None, blocks))
    return doc
