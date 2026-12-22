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
