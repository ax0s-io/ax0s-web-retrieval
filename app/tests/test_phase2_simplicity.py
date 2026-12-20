"""Boundary cases where superficially similar retrieval paths intentionally differ."""

import asyncio

import pytest

from retrieval import search, wiki
from retrieval.config import Settings
from retrieval.net import Fetcher, FetchError, Response
from retrieval.service_excerpts import ExcerptMixin


def test_keyword_lanes_preserve_distinct_budgets_and_year_ranges():
    assert search._keywords('"Cobalt" "cobalt" 1818-1880 Zinc', limit=1) == '"Cobalt" 1818-1880'
    assert wiki.cirrus_query("1818-1880 Zinc Nickel", limit=3) == "1818 1880 Zinc"
    assert wiki.cirrus_relaxed_query("Cobalt cobalt", limit=1) == ""
    assert wiki.cirrus_relaxed_query("cobalt Zinc Iron", limit=1) == "Zinc"


def test_early_commit_requires_focus_even_when_the_query_has_no_named_entity():
    rows = [{
        "wiki_title": "Quicksilver", "wiki_aliases": ["Mercury"], "wiki_pred_count": 1,
        "wiki_pred_coverage": 1.0, "wiki_coverage": 0.90, "excerpt_matched": True,
        "excerpts": ["Mercury has a density of 13.5 grams per cubic centimetre."],
    }]
    accept = ExcerptMixin._wiki_can_early_commit
    assert accept("mercury density", "mercury density", rows)
    assert not accept("mercury density", "density", rows)
    assert not accept("Mercury density", "density", rows)


@pytest.mark.parametrize("batching", [False, True])
def test_ready_wiki_miss_uses_batch_or_normal_read_without_mutating_cached_passages(monkeypatch, batching):
    class Reader(ExcerptMixin):
        s = Settings(wikipedia_fast_path=batching)
        fetcher = None

        async def _reuse_excerpts(self, *args):
            return set()

        async def _read_excerpt(self, *args):
            return {"outcome": "ok", "content": "Normal read", "focused": True}

    async def batch(*args, **kwargs):
        return {"live": {"excerpts": ["Batch read"], "excerpt_matched": True}}

    monkeypatch.setattr(wiki, "fetch_wikipedia_titles", batch)
    rows = [{"url": f"https://en.wikipedia.org/wiki/{title}", "backend": "keenable"} for title in ("Ready", "Live")]
    ready = {"ready": {"excerpts": ["Available, not matched"]}}
    route = []
    out = asyncio.run(Reader()._attach_excerpts("Records", rows, 900, route, fresh=True, ready_wiki=ready))
    assert out[0]["excerpts"] == ready["ready"]["excerpts"]
    assert out[0]["excerpts"] is not ready["ready"]["excerpts"]
    assert out[1]["excerpts"] == ["Batch read" if batching else "Normal read"]
    assert route[0]["attempted"] == (1 if batching else 2)
    assert (route[0]["ok"], route[0]["matched"]) == (2, 1)


@pytest.mark.parametrize("exclusive", [False, True])
def test_retry_pacing_and_optional_headers_follow_host_policy(exclusive):
    async def exercise():
        fetcher = Fetcher(Settings(egress_proxy="", host_concurrency=1), None)
        url = "https://example.org/"
        calls = []

        async def once(url, timeout, max_bytes, **kwargs):
            calls.append((fetcher.host_slots["example.org"].locked(), kwargs))
            status = 503 if len(calls) == 1 else 200
            return Response(url, url, status, "text/plain", b"", {"retry-after": "0"})

        fetcher._once = once
        await fetcher.get(url, exclusive_host=exclusive, paced=False, retries=1, headers={})
        assert calls == [(exclusive, {"headers": {}})] * 2
        assert ("example.org" in fetcher.host_next) == exclusive
        await fetcher.get(url, exclusive_host=False)
        assert calls[-1] == (False, {})
        with pytest.raises(FetchError, match="^fetch failed$"):
            await fetcher.get(url, retries=-1)
        assert fetcher.pending == 0

    asyncio.run(exercise())
