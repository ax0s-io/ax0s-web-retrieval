import asyncio

import pytest

from retrieval import feeds
from retrieval.config import Settings
from retrieval.net import Response
from retrieval.service import Service

URL = "https://example.org/feed.xml"
RSS = b"""<?xml version="1.0"?>
<rss version="2.0"><channel>
<title>Today &amp; tomorrow</title><link>https://example.org/</link>
<description>Daily news</description>
<item><title>Morning</title><pubDate>Fri, 16 Oct 2026 04:08:11 GMT</pubDate>
<link>https://example.org/1</link>
<description><![CDATA[<p>Some <b>news</b></p><script>bad()</script><p>More</p>]]></description>
</item></channel></rss>"""
ATOM = b"""<feed xmlns="http://www.w3.org/2005/Atom" xml:base="https://x.example/">
<title>Comics</title><subtitle>Today's comic</subtitle>
<link rel="self" href="/atom"/><link href="/" rel="alternate"/>
<entry xml:base="posts/"><title>One</title><updated>2026-10-16T00:00:00Z</updated>
<link href="1"/><content type="html">&lt;img src="unused" title="A caption"&gt;</content></entry>
<entry><title>Two</title><published>2026-10-15</published><link href="javascript:bad"/>
<summary type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml">A <b>new</b> story</div></summary>
</entry></feed>"""
RDF = b"""<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
 xmlns="http://purl.org/rss/1.0/" xmlns:dc="http://purl.org/dc/elements/1.1/">
<channel><title>RDF news</title><link>https://example.org/</link></channel>
<item><title>Yesterday</title><link>/yesterday</link><dc:date>2026-10-15</dc:date>
<description>Read &lt;b&gt;this&lt;/b&gt;</description></item></rdf:RDF>"""


def read(tmp_path, body, mime):
    async def run():
        svc = Service(Settings(data_dir=str(tmp_path), egress_proxy="", respect_robots=False))
        calls = []

        async def get(url, **kwargs):
            calls.append(url)
            return Response(url, url, 200, mime, body)

        svc.fetcher.get = get
        try:
            doc = (await svc.read([URL]))["results"][0]
            assert calls == [URL]
            return doc
        finally:
            await svc.close()

    return asyncio.run(run())


def test_rss_route_and_timings(tmp_path):
    doc = read(tmp_path, RSS, "application/rss+xml")
    assert doc["backend"] == "feed"
    assert doc["title"] == "Today & tomorrow"
    assert doc["content"].split("\n\n") == [
        "# Today & tomorrow", "https://example.org/", "Daily news", "## Morning",
        "Fri, 16 Oct 2026 04:08:11 GMT", "https://example.org/1", "Some news More",
    ]
    assert [s["step"] for s in doc["route"]] == ["robots", "http", "feed"]
    assert all(s["ms"] >= 0 for s in doc["route"])


def test_atom_summary_xhtml_and_alternate_links(tmp_path):
    doc = read(tmp_path, ATOM, "text/xml")
    assert doc["backend"] == "feed"
    assert doc["content"].split("\n\n") == [
        "# Comics", "https://x.example/", "Today's comic", "## One", "2026-10-16T00:00:00Z",
        "https://x.example/posts/1", "A caption", "## Two", "2026-10-15", "A new story",
    ]


def test_rdf_items_are_siblings(tmp_path):
    doc = read(tmp_path, RDF, "application/rdf+xml")
    assert doc["backend"] == "feed"
    assert doc["content"].endswith("## Yesterday\n\n2026-10-15\n\nhttps://example.org/yesterday\n\nRead this")


@pytest.mark.parametrize("body", [
    b"<rss><channel>", b"<rss/>", b"<feed><entry/></feed>", b"<root><rss/></root>",
    b"<feed xmlns='http://wrong.example/'/>", b"<urlset><url>hello</url></urlset>",
    b"<rdf:RDF xmlns:rdf='http://www.w3.org/1999/02/22-rdf-syntax-ns#'><channel/></rdf:RDF>",
    b'<?xml version="1.0" encoding="not-a-codec"?><rss/>',
])
def test_malformed_or_non_feed_stays_native(tmp_path, body):
    doc = read(tmp_path, body, "application/xml")
    assert doc["backend"] == "native-text"
    assert doc["content"] == body.decode()
    assert doc["route"][-1]["ms"] >= 0


@pytest.mark.parametrize("declaration", [
    '<!DOCTYPE rss SYSTEM "https://example.org/test.dtd">',
    '<!DOCTYPE rss [<!ENTITY x SYSTEM "file:///etc/hostname">]>',
    '<!DOCTYPE rss [<!ENTITY x "a"><!ENTITY y "&x;&x;&x;&x;&x;">]>',
])
@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_dtd_rejected_even_if_unused(declaration, encoding):
    body = declaration + "<rss><channel><title>News</title></channel></rss>"
    assert feeds.parse(body.encode(encoding), URL) is None
    assert feeds.parse(body.replace("News", "&x;").encode(encoding), URL) is None


@pytest.mark.parametrize("mime", ["application/xhtml+xml", "application/xml"])
def test_xml_declared_xhtml_is_html(tmp_path, mime):
    body = b'<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><body><p>Read this</p></body></html>'
    doc = read(tmp_path, body, mime)
    assert doc["backend"] in ("page-markdown", "trafilatura")
    assert "Read this" in doc["content"] and doc["route"][-1]["ms"] >= 0


def test_limits_and_truncation():
    assert feeds.parse(RSS + b" " * feeds.MAX_BYTES, URL) is None
    body = b"<rss><channel>" + b"<item><title>Item</title></item>" * (feeds.MAX_ITEMS + 1) + b"</channel></rss>"
    doc = feeds.parse(body, URL)
    assert doc["content"].count("## Item") == feeds.MAX_ITEMS and str(feeds.MAX_ITEMS) in doc["cut"]
    deep = RSS.replace(b"Daily news", b"<p>" * 1000 + b"</p>" * 1000)
    assert feeds.parse(deep, URL) is None
    assert feeds.parse(RSS.replace(b"Daily news", b"<p/>" * 50_000), URL) is None
    long = RSS.replace(b"Daily news", b"a" * (feeds.MAX_SUMMARY + 1))
    assert feeds.parse(long, URL)["content"].split("\n\n")[2] == "a" * (feeds.MAX_SUMMARY - 1) + "…"
