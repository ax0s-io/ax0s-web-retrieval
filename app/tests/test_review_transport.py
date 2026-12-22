"""One regression test for each transport, cache and parser-limit finding of the October 2026 review."""

import asyncio
import io
import time
import zipfile
from types import SimpleNamespace

import pytest

from conftest import SITE, page
from retrieval import content
from retrieval.content_formats import INDENTED_MAX
from retrieval.render import Chrome
from retrieval.service_common import _excluded_source

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def test_a_transfer_ends_at_its_deadline_and_a_cancelled_one_disconnects_at_once(web, svc):
    gone = {}

    def drip(h):
        h.send_response(200)
        h.send_header("content-type", "text/plain")
        h.end_headers()
        try:
            for _ in range(60):
                h.wfile.write(b"x")
                time.sleep(0.05)
            h.close_connection = True
        except OSError:
            gone["/drip"] = time.monotonic()

    def silent(h):  # never sends a byte
        h.connection.settimeout(4)
        gone["/silent"] = time.monotonic() if h.connection.recv(1) == b"" else None
        h.close_connection = True

    web.routes.update({"/drip": drip, "/silent": silent})
    assert len(svc(fetch_timeout=0.4).get(SITE + "/drip")["content"]) == 60  # slow, but still arriving
    s = svc(fetch_timeout=0.4, slow_fetch_timeout=0.8)
    start = time.monotonic()
    assert s.get(SITE + "/drip", fresh=True)["error"]["kind"] == "timeout"
    assert s.get(SITE + "/silent")["error"]["kind"] == "timeout"
    assert time.monotonic() - start < 1.6
    web.hits.clear()

    async def cancel():
        task = asyncio.create_task(s.fetcher.get(SITE + "/silent", timeout=30))
        while "/silent" not in web.hits:
            await asyncio.sleep(0.01)
        task.cancel()
        at = time.monotonic()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.2)
        return at
    at = s.run(cancel())
    assert gone["/drip"] < at + 0.2
    assert gone["/silent"] - at < 0.15
    assert s.fetcher.held.used == 0


def test_json_that_indenting_would_blow_up_is_shown_as_it_came():
    nested = b"[" * 50 + b",".join([b"1"] * 400_000) + b"]" * 50
    for body in (nested, b"[" + b"[]," * 2_000_000 + b"1]"):
        doc = content.json_doc(body)["content"]
        assert doc == f"```json\n{body.decode()}\n```" and len(doc) < 2 * INDENTED_MAX
    assert '\n "a": 1.10' in content.json_doc(b'{"a":1.10}')["content"]


def test_downloads_waiting_for_a_parser_are_bounded_by_bytes(web, svc, monkeypatch):
    urls = [web.add(f"/{i}", page(n=4000)) for i in range(4)]  # about 340 KB each
    s = svc(max_held_bytes=800_000)
    parse = content.extract_html
    monkeypatch.setattr(content, "extract_html", lambda *a, **kw: (time.sleep(0.5), parse(*a, **kw))[1])
    docs = s.run(s.read(urls))["results"]
    assert sorted((d.get("error") or {}).get("kind", "ok") for d in docs) == ["busy", "busy", "ok", "ok"]
    assert s.fetcher.held.used == 0
    assert all(s.get(u)["outcome"] == "ok" for u in urls)


def test_each_redirect_is_checked_before_it_is_requested(web, svc):
    other = "http://other.example"
    web.add("/robots.txt", b"User-agent: *\nDisallow: /private", "text/plain")
    web.add("/hidden", page())
    web.routes[other + "/private/a"] = (302, {"location": SITE + "/hidden"}, b"")
    web.add("/out", b"", status=302, location=other + "/private/a")
    s = svc()
    refused = s.get(SITE + "/out")
    assert refused["error"]["kind"] == "robots_disallowed"
    assert "/private/a" not in web.hits and "/hidden" not in web.hits

    def shows_cookie(h):
        body = h.headers.get("cookie", "none").encode()
        h.send_response(200)
        h.send_header("content-type", "text/plain")
        h.send_header("content-length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)
    web.routes["/end?sig=a%2Bb%7E"] = shows_cookie
    web.add("/in", b"", status=302, location="/end?sig=a%2Bb%7E", set_cookie="session=1; Path=/")
    before = web.hits["/robots.txt"]
    assert s.get(SITE + "/in")["content"] == "session=1"
    assert web.hits["/robots.txt"] == before


def test_a_shortfall_from_a_search_excerpt_does_not_answer_a_direct_read(web, svc, monkeypatch):
    import pypdfium2 as pdfium
    pdf, out = pdfium.PdfDocument.new(), io.BytesIO()
    pdf.new_page(200, 200)
    pdf.save(out)
    url = web.add("/scan", out.getvalue(), "application/pdf")
    s = svc()

    async def ocr(doc, body, route):
        return {**doc, "content": "read by OCR", "incomplete": True}
    monkeypatch.setattr(s, "_ocr", ocr)
    assert not s.run(s._read_excerpt(url, "words", 900, False, 1.0)).get("content")
    assert s.get(url)["content"] == "read by OCR"
    assert s.get(url)["cached"] and web.hits["/scan"] == 2


def test_a_page_that_is_gone_or_no_store_leaves_no_older_copy(web, svc):
    url, s = web.add("/p", page("<p>first</p>")), svc()

    def cached():
        return [s.get(url).get("cached"), s.get(url, format="article").get("cached")]
    s.get(url)
    s.get(url, format="article")
    web.add("/p", b"later", status=503)
    assert s.get(url, fresh=True)["error"]["kind"] == "http_error"
    challenge = b"<html><head><title>Just a moment...</title></head><body><script src='/cdn-cgi/challenge-platform/x.js'></script></body></html>"
    web.add("/p", challenge, cache_control="no-store")
    assert s.get(url, fresh=True)["outcome"] == "incomplete"
    assert cached() == [True, True]
    web.add("/p", b"gone", status=410)
    assert s.get(url, fresh=True)["error"]["kind"] == "not_found"
    with pytest.raises(Exception):
        s.run(s.extract(url, fields={"t": "p"}))["fields"]["t"][0]
    assert s.get(url, format="article")["outcome"] == "failed"
    web.add("/p", page("<p>second</p>"))
    s.get(url, fresh=True)
    web.add("/p", page("<p>third</p>"), cache_control="no-store")
    assert "third" in s.get(url, fresh=True)["content"]
    assert "third" in s.get(url)["content"] and "third" in str(s.run(s.extract(url, fields={"t": "p::text"})))


def test_a_document_cut_by_a_parser_limit_is_incomplete_and_names_it(web, svc):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("word/document.xml", '<w:document xmlns:w="w"><w:body><w:p><w:r><w:t>' + "word " * 400_001
                   + "</w:t></w:r></w:p></w:body></w:document>")
    url, s = web.add("/long.docx", out.getvalue(), DOCX), svc()
    for _ in range(2):  # read, then cached
        doc = s.get(url)
        assert doc["outcome"] == "incomplete" and "2,000,000 characters" in doc["warning"]
        assert doc["chars_total"] == 2_000_000


def test_offset_pages_on_when_an_objective_matches_nothing(web, svc):
    url, s = web.add("/log", "".join(f"line {i}\n" for i in range(2000)).encode(), "text/plain"), svc()
    first = s.get(url, objective="zebra migration", max_chars=1000)
    assert first["focused"] is False and first["next_offset"]
    second = s.get(url, objective="zebra migration", max_chars=1000, offset=first["next_offset"])
    assert second["content"] and second["content"] != first["content"] and "warning" not in second


# ---- the recheck of those fixes --------------------------------------------------------------------


def test_only_a_redirect_status_makes_location_a_redirect(web, svc):
    web.add("/else", page("<p>elsewhere</p>"))
    web.add("/robots.txt", b"User-agent: *\nDisallow: /private", "text/plain", location="/else")
    web.add("/private", page())
    s = svc()
    assert s.get(SITE + "/private")["error"]["kind"] == "robots_disallowed"
    for status, outcome in ((200, "ok"), (300, "ok"), (403, "access_denied"), (404, "not_found"), (410, "not_found"), (429, "rate_limited")):
        doc = s.get(web.add(f"/{status}", page("<p>its own</p>"), status=status, location="/else"))
        assert (doc.get("error") or {}).get("kind", doc["outcome"]) == outcome
        assert outcome != "ok" or "its own" in doc["content"]
    assert "/else" not in web.hits
    for status in (301, 302, 303, 307, 308):
        assert "elsewhere" in s.get(web.add(f"/{status}", b"", status=status, location="/else"), fresh=True)["content"]


def test_redirect_to_an_absolute_address_with_a_space(web, svc):
    web.add("/a%20b", page("<p>moved here</p>"))
    assert "moved here" in svc().get(web.add("/old", b"", status=301, location=SITE + "/a b"))["content"]


@pytest.mark.parametrize("tool", ["read", "extract"])
def test_rendered_pages_waiting_for_the_parser_keep_their_browser_place(web, svc, monkeypatch, tool):
    s, rendered = svc(), []

    class Socket:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def __aiter__(self):
            return
            yield

    async def load(page_, url):
        rendered.append(url)
        return {"html": "<html><body><h1>T</h1><!--" + "x" * 3_000_000 + "-->" + page().decode(), "final_url": url,
                "status": 200, "cache_control": "", "title": "T"}
    monkeypatch.setattr("retrieval.render.connect", lambda *a, **kw: Socket())
    s.renderer = Chrome(s.s, None, s.fetcher)
    monkeypatch.setattr(s.renderer, "endpoint", lambda: asyncio.sleep(0, "ws://x"))
    monkeypatch.setattr(s.renderer, "_load", load)

    async def run():
        urls = [f"{SITE}/{i}" for i in range(6)]
        async with s.large:
            work = [asyncio.create_task(s.read([u], render="always") if tool == "read"
                                        else s.extract(u, fields={"t": "h1"}, render="always")) for u in urls]
            await asyncio.sleep(0.4)
            waiting = len(rendered)
        return waiting, await asyncio.gather(*work)
    waiting, done = s.run(run())
    assert waiting == s.s.render_concurrency
    assert all((d["results"][0] if tool == "read" else d)["outcome"] == "ok" for d in done)
    assert s.renderer.sem._value == s.s.render_concurrency and not s.large.locked()


def test_extract_evicts_as_a_read_does(web, svc):
    answer = {}

    async def render(url, admit):
        return {"html": page("<p>rendered</p>").decode(), "final_url": url, "status": 200, "title": "T", **answer}
    s = svc()
    s.renderer = SimpleNamespace(render=render)

    def extract(url, **kw):
        return s.run(s.extract(url, fields={"t": kw.pop("select", "h1")}, **kw))
    for status in (404, 410):  # gone, according to the browser
        url = SITE + f"/r{status}"
        answer.clear()
        assert s.get(url, render="always")["outcome"] == "ok"
        answer["status"] = status
        assert extract(url, fresh=True, render="always")["error"]["kind"] == "not_found"
        assert s.get(url, render="always")["outcome"] == extract(url, render="always")["outcome"] == "failed"
    answer.clear()
    url = web.add("/p", page("<p>first</p>"))
    s.get(url)
    web.add("/p", b"now text", "text/plain", cache_control="no-store")
    assert extract(url, fresh=True)["error"]["kind"] == "unsupported_content"
    assert s.get(url)["content"].strip() == "now text"
    # HTTP says no-store, and the browser's answer for the same page doesn't.
    web.add("/p", page(), cache_control="no-store")
    assert extract(url, select=".absent")["backend"] == "browser+scrapling"
    assert not extract(url, render="always")["cached"]


def test_a_cached_route_through_an_excluded_host_is_excluded(web, svc):
    web.add("/start", b"", status=302, location="http://middle.example/hop")
    web.add("/hop", b"", status=302, location=SITE + "/end")
    web.add("/end", page())
    s = svc()
    s.get(SITE + "/start")
    doc = s.get(SITE + "/start")
    assert doc["cached"] and _excluded_source(doc, ("middle.example",)) and not _excluded_source(doc, ("else.example",))


def test_nothing_asks_robots_when_the_check_is_off(web, svc, monkeypatch):
    s = svc(respect_robots=False)
    monkeypatch.setattr(s.cache, "get", lambda ns, key, get=s.cache.get: get(ns, key) if ns != "robots" else pytest.fail("looked up"))
    web.add("/go", b"", status=302, location="http://other.example/end")
    web.add("/end", page())
    doc = s.get(SITE + "/go")
    s.run(Chrome(s.s, None, s.fetcher).check(SITE + "/end"))
    assert doc["outcome"] == "ok" and "/robots.txt" not in web.hits and "robots" not in {r["step"] for r in doc["route"]}
