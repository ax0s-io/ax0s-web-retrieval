"""A few big pages at once must not exhaust a 2 GB container, or hold small pages up."""

import asyncio
import threading
import time

from conftest import PROSE, SITE, page
from retrieval import content
from retrieval.service_read import LARGE_BODY

BIG = page("<!--" + "x" * LARGE_BODY + "-->")


def watch(monkeypatch, delay=0.05):
    """Record how many large pages are being decoded or parsed at the same moment."""
    seen, lock, busy = {"large": 0, "small during large": 0}, threading.Lock(), set()

    def wrap(name):
        real = getattr(content, name)

        def run(body, *args, **kwargs):
            large, me = len(body) > LARGE_BODY, threading.get_ident()
            nested = me in busy  # extract_html decodes too
            with lock:
                if large:
                    busy.add(me)
                seen["large"] = max(seen["large"], len(busy))
                seen["small during large"] += bool(busy) and not large
            try:
                time.sleep(delay if large else 0)
                return real(body, *args, **kwargs)
            finally:
                if not nested:
                    busy.discard(me)
        monkeypatch.setattr(content, name, run)
    wrap("decode_html")
    wrap("extract_html")
    return seen


def test_large_pages_are_worked_on_one_at_a_time_and_small_ones_do_not_wait(web, svc, monkeypatch):
    seen = watch(monkeypatch)
    large = [web.add(f"/big{i}", BIG).replace("fixture", f"h{i}") for i in range(6)]
    small = [web.add(f"/s{i}", page()).replace("fixture", f"s{i}") for i in range(6)]
    s = svc()
    out = s.run(s.read([*large, *small]))
    assert [r["outcome"] for r in out["results"]] == ["ok"] * 12
    assert seen["large"] == 1 and seen["small during large"]
    assert not s.large.locked()


def test_failed_reads_and_extracts_give_the_slot_back(web, svc, monkeypatch):
    s = svc()
    ok, gone = web.add("/ok", BIG), web.add("/gone", BIG, status=404)
    monkeypatch.setattr(content, "extract_html", lambda *a, **k: 1 / 0)
    assert s.get(ok)["error"]["kind"] == "internal_error"
    assert s.get(gone)["error"]["kind"] == "not_found"
    assert s.run(s.extract(ok, fields={"t": "h1"}))["fields"]["t"] == ["T"]
    assert not s.large.locked()


def test_a_huge_page_skips_the_article_pass_and_says_so(web, svc):
    body = "<html><body><article><h1>T</h1>" + "".join(f"<p>Row {i}</p>" for i in range(100_000)) + "</article></body></html>"
    url, s = web.add("/huge", body.encode()), svc()
    start = time.monotonic()
    auto = s.get(url)
    assert auto["backend"] == "page-markdown" and "warning" not in auto and time.monotonic() - start < 4
    forced = s.get(url, format="article", max_chars=500)
    assert "too large" in forced["warning"] and forced["content"] == auto["content"][:500]
    ordinary = s.get(web.add("/o", ("<html><body><article><h1>T</h1>" + PROSE * 50 + "</article></body></html>").encode()), format="article")
    assert ordinary["backend"] == "trafilatura" and "warning" not in ordinary


def test_a_cancelled_read_keeps_the_slot_until_its_thread_ends(web, svc, monkeypatch):
    s, url, parsing, go = svc(), web.add("/big", BIG), threading.Event(), threading.Event()

    def slow(*a, **k):
        parsing.set()
        go.wait(5)
        return 1 / 0
    monkeypatch.setattr(content, "extract_html", slow)

    async def run():
        read = asyncio.create_task(s._read_uncached(url, "never"))
        await asyncio.to_thread(parsing.wait, 5)
        read.cancel()
        await asyncio.wait([read], timeout=1)
        held = read.cancelled(), s.large.locked()
        go.set()
        await asyncio.sleep(0.2)
        return *held, s.large.locked()
    assert s.run(run()) == (True, True, False)


def test_the_slot_is_free_while_a_read_goes_back_to_the_network(web, svc, monkeypatch):
    # A large arXiv page with too little text falls back to the abstract page.
    s, held = svc(), []
    monkeypatch.setattr("retrieval.sources.arxiv_html_url", lambda url: SITE + "/paper")
    web.add("/paper", b"<html><body><p>x</p><!--" + b"x" * LARGE_BODY + b"--></body></html>")
    web.add("/abs", page())
    real = s.fetcher.robots_allows

    async def robots(url, **kw):
        held.append(s.large.locked())
        return await real(url, **kw)
    monkeypatch.setattr(s.fetcher, "robots_allows", robots)
    assert s.get(SITE + "/abs")["outcome"] == "ok" and held == [False, False]
