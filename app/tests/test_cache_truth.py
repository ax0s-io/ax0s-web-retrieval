"""Cache, freshness and batch-isolation behaviour."""

import itertools
import sqlite3

import pytest

from conftest import SITE, page
from retrieval.service import Service


def versioned(n):
    """A page that extracts as an article and says which fetch it came from."""
    text = "".join(f"<p>Paragraph {i} of version {n}, with enough words to look like real prose in an article.</p>" for i in range(30))
    return f"<html><head><title>T</title></head><body><nav>Home</nav><article><h1>T</h1>{text}</article></body></html>".encode()


def test_article_reads_are_cached_and_paginate_one_snapshot(web, svc):
    url, s = web.add("/a", versioned), svc()
    first = s.get(url, format="article", max_chars=500)
    second = s.get(url, format="article", max_chars=500, offset=first["next_offset"])
    assert web.hits["/a"] == 1 and first["content_sha256"] == second["content_sha256"]


def test_page_view_belongs_to_the_same_snapshot_as_its_metadata(web, svc, monkeypatch):
    clock = itertools.count()
    monkeypatch.setattr("retrieval.service_read.now_iso", lambda: f"time {next(clock)}")
    url, s = web.add("/v", versioned), svc()
    auto = s.get(url)
    assert auto["backend"] == "trafilatura"  # so the page view is built later, from the raw entry
    s.run(s.extract(url, fields={"t": "h1"}, fresh=True))  # refreshes only the raw entry
    view = s.get(url, format="page")
    assert ("version 1" in view["content"]) == (view["retrieved_at"] == auto["retrieved_at"])


@pytest.mark.parametrize("first, second", [("article", "auto"), ("auto", "article")])
def test_a_fresh_read_replaces_every_view_of_the_page(web, svc, first, second):
    url, s = web.add("/v", versioned), svc()
    s.get(url, format=first)
    s.get(url, format=second, fresh=True)
    assert "version 2" in s.get(url, format=second)["content"] and "version 1" not in s.get(url, format=first)["content"]


def test_a_rendered_article_is_not_mixed_up_with_the_http_one(web, svc, monkeypatch):
    url, s, renders = web.add("/v", page()), svc(), []

    class Browser:
        async def render(self, url, admit):
            renders.append(url)
            return {"html": page("<p>From the browser.</p>").decode(), "final_url": url, "status": 200, "title": "T"}

        async def close(self):
            pass
    s.renderer = Browser()
    s.get(url, format="article")
    s.get(url, format="page")
    for _ in range(3):
        assert "From the browser" in s.get(url, format="article", render="always")["content"]
    assert len(renders) == 1
    assert "From the browser" in s.get(url, render="always")["content"]
    web.routes.clear()
    assert "From the browser" in s.get(url, format="article")["content"]


def test_extract_reports_when_the_page_was_really_fetched(web, svc, monkeypatch):
    url, s = web.add("/a", page()), svc()
    monkeypatch.setattr("retrieval.service_read.now_iso", lambda: "2026-01-01T00:00:00+00:00")
    s.run(s.extract(url, fields={"t": "h1"}))
    monkeypatch.setattr("retrieval.service_read.now_iso", lambda: "2026-01-01T00:14:00+00:00")
    again = s.run(s.extract(url, fields={"t": "h1"}))
    assert again["cached"] and again["retrieved_at"] == "2026-01-01T00:00:00+00:00"


@pytest.mark.parametrize("stamp", [1728000000000, 1e20])
def test_out_of_range_dates_are_dropped(stamp):
    from retrieval.search import iso_date
    assert iso_date(stamp) is None or iso_date(stamp).startswith("2024")


def test_no_store_pages_are_never_cached(web, svc):
    url, s = web.add("/ns", page(), Cache_Control="no-store"), svc()
    s.get(url), s.get(url)
    assert web.hits["/ns"] == 2


def test_fresh_bypasses_and_then_refreshes_the_cache(web, svc):
    url, s = web.add("/c", lambda n: f"version {n}".encode(), "text/plain"), svc()
    seen = [s.get(url)["content"], s.get(url)["content"], s.get(url, fresh=True)["content"], s.get(url)["content"]]
    assert seen == ["version 1", "version 1", "version 2", "version 2"]


def test_cache_keys_separate_url_fragments_paths_and_case(svc):
    s = svc()
    keys = [s._canon(SITE + p) for p in ("/A", "/a", "/a/", "/a?x=1", "/a?x=2", "/a%2Fb", "/a/b")]
    assert len(set(keys)) == len(keys)


def test_one_crashing_query_does_not_fail_the_batch(web, svc, hits, monkeypatch):
    s, good = svc(), hits(SITE + "/a")

    async def search(query, **kw):
        if "bad" in query:
            raise ValueError("year 56728 is out of range")  # what iso_date raises for a millisecond timestamp
        return await good(query)
    monkeypatch.setattr(s.searxng, "search", search)
    assert [q["outcome"] for q in s.run(s.search(["good query", "bad query"]))["queries"]] == ["ok", "failed"]


def test_a_fused_search_whose_branches_crash_is_failed_not_empty(web, svc, hits, monkeypatch):
    s = svc()
    monkeypatch.setattr(s.searxng, "search", hits(exc=ValueError("boom")))
    assert s.run(s.search(["first query", "second query"], fuse=True))["queries"][0]["outcome"] == "failed"


@pytest.mark.parametrize("found,outcome", [(True, "degraded"), (False, "failed")])
def test_a_fused_search_names_the_query_that_failed(web, svc, hits, monkeypatch, found, outcome):
    s = svc()
    good = hits(*([SITE + "/a"] if found else []))

    async def search(query, **kw):
        if "bad" in query:
            raise ValueError("boom")
        return await good(query)
    monkeypatch.setattr(s.searxng, "search", search)
    out = s.run(s.search(["good query", "bad query"], fuse=True))["queries"][0]
    assert out["outcome"] == outcome and bool(out["results"]) is found
    assert [f["query"] for f in out["failed_queries"]] == ["bad query"]
    assert found or out["error"]["query"] == "bad query"


def test_extra_queries_are_an_error_like_extra_urls(svc, hits, monkeypatch):
    from retrieval.service import BadRequest
    s = svc()
    monkeypatch.setattr(s.searxng, "search", hits(SITE + "/a"))
    with pytest.raises(BadRequest):
        s.run(s.search([f"query number {i}" for i in range(9)]))


def test_offset_is_honoured_or_refused_when_an_objective_is_given(web, svc):
    text = "\n\n".join(f"gardening tomatoes paragraph {i} " + "filler words " * 40 for i in range(60))
    url, s = web.add("/o", text.encode(), "text/plain"), svc()
    a = s.get(url, objective="gardening tomatoes", max_chars=1000)
    b = s.get(url, objective="gardening tomatoes", max_chars=1000, offset=20000)
    assert a["content"] != b["content"] or "warning" in b


def test_a_disk_that_cannot_be_written_costs_only_the_cache(web, svc, hits, monkeypatch):
    s = svc()
    monkeypatch.setattr(s.searxng, "search", hits(SITE + "/a"))
    s.cache.db.execute("pragma query_only=on")
    assert s.get(web.add("/a", page()))["outcome"] == "ok"
    assert s.run(s.search(["gardening"]))["queries"][0]["outcome"] == "ok"
    s.cache.db.execute("pragma query_only=off")


@pytest.mark.parametrize("fuse", [False, True])
def test_a_cached_search_says_when_it_was_really_made(svc, hits, monkeypatch, fuse):
    s = svc()
    monkeypatch.setattr(s.searxng, "search", hits(SITE + "/a"))
    monkeypatch.setattr("retrieval.service.now_iso", lambda: "2026-01-01T00:00:00+00:00")
    s.run(s.search(["gardening", "tomatoes"], fuse=fuse))
    monkeypatch.setattr("retrieval.service.now_iso", lambda: "2026-01-01T00:14:00+00:00")
    again = s.run(s.search(["gardening", "tomatoes"], fuse=fuse))
    fresh = s.run(s.search(["gardening", "tomatoes"], fuse=fuse, fresh=True))
    assert again["searched_at"] == "2026-01-01T00:00:00+00:00" and fresh["searched_at"] == "2026-01-01T00:14:00+00:00"
    assert "searched_at" not in again["queries"][0]
