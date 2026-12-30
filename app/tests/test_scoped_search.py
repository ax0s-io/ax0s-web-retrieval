"""Scope is an inclusion rule, not a rank boost or a query hint."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from retrieval import search
from retrieval.config import Settings
from retrieval.search import SiteScope, is_query_echo_spam, merge_rrf, result
from retrieval.service import Service


@pytest.mark.parametrize("target,url,expected", [
    ("linkedin.com/in", "https://linkedin.com/in", True),
    ("linkedin.com/in/", "https://www.linkedin.com/in/satya", True),
    ("WWW.LinkedIn.com./in", "https://ca.linkedin.com./in/satya/?x=1#about", True),
    ("linkedin.com/in", "https://linkedin.com/insights", False),
    ("linkedin.com/in", "https://linkedin.com.evil.org/in/satya", False),
    ("linkedin.com/in", "https://notlinkedin.com/in", False),
    ("linkedin.com/in", "https://linkedin.com/in/%2e%2e/insights", False),
    ("linkedin.com/in", "https://linkedin.com/%69n/./satya", True),
    ("github.com/chrisblaschke", "https://github.com/chrisblaschke/ax0s", True),
    ("github.com/ChrisBlaschke", "https://github.com/chrisblaschke/ax0s", True),
    ("reddit.com/r/Python", "https://reddit.com/r/python/comments", True),
    ("github.com/chrisblaschke", "https://github.com/chrisblaschke-fork", False),
    ("github.com/astral-sh/uv", "https://github.com/astral-sh/uvx", False),
    ("docs.python.org/3/library/", "https://docs.python.org/3//library/asyncio-task.html", True),
    ("docs.python.org/3/library", "https://docs.python.org/3/library.html", False),
    ("docs.python.org/3/library", "https://python.org/3/library/task", False),
    ("docs.python.org/3/library", "https://docs.python.org/3/Library", True),
    ("docs.python.org", "https://docs.python.org/", True),
    ("bücher.example/lesen", "https://xn--bcher-kva.example/lesen", True),
    ("github.com/foo", "https://[invalid", False),
])
def test_scope_boundaries(target, url, expected):
    assert SiteScope.parse(f"one SITE:{target} two").matches(url) is expected


@pytest.mark.parametrize("host", ["xn--bcher-kva.example", "bücher.example", "shop.bücher.example"])
@pytest.mark.parametrize(("site", "spam"), [("bücher.example", False), ("xn--bcher-kva.example", False), ("other.example", True)])
def test_a_search_page_on_the_requested_site_is_not_spam(host, site, spam):
    assert is_query_echo_spam(f"https://{host}/search/roman", "Roman", f"site:{site} roman") is spam


@pytest.mark.parametrize("site", ["bücher.example", "xn--bcher-kva.example"])
def test_international_site_ranks_first_among_several(site):
    rows = [result(f"https://{h}/page", "Roman", "Roman", "searxng", ["yandex"], None) for h in ("other.example", "bücher.example")]
    assert merge_rrf(rows, query=f"site:{site} OR site:third.example roman")[0]["source"] == "xn--bcher-kva.example"


@pytest.mark.parametrize("query", [
    "-site:example.org/news test", "site:a.org/x OR site:b.org/y", '"site:a.org/x" tips',
    "site:example.org/a site:example.org/b", "site:example.org/x OR general",
])
def test_ambiguous_operators_do_not_narrow(query):
    assert SiteScope.parse(query) is None


def row(url, engine="yandex"):
    return result(url, "Useful", "Some text", "searxng", [engine], None)


GOOD = "https://github.com/chrisblaschke/ax0s"
BAD = "https://github.com/another/ax0s"
QUERY = "site:github.com/chrisblaschke Ax0s"


def test_rrf_discards_off_scope_consensus_even_for_one_row():
    assert merge_rrf([row(BAD)], query=QUERY) == []
    rows = merge_rrf([row(BAD), row(BAD, "duckduckgo web"), row(GOOD)], query=QUERY)
    assert [r["url"] for r in rows] == [GOOD]


@pytest.mark.parametrize("backend", ["searxng", "ddgs", "keenable"])
def test_filter_precedes_visible_slice_and_excerpts(tmp_path, backend):
    async def run():
        svc = Service(Settings(data_dir=str(tmp_path), egress_proxy="", keenable_enabled=backend == "keenable",
                               keenable_api_key="test", wikipedia_fast_path=False))
        captured = []

        async def fake(*args, **kwargs):
            rows = [row(f"{BAD}/{i}") for i in range(25)] + [row(GOOD), row(GOOD + "/issues")]
            for r in rows:
                r["backend"] = backend
            return rows if backend == "ddgs" else (rows, [])

        async def attach(query, rows, *args, **kwargs):
            captured.extend(r["url"] for r in rows)
            return rows

        getattr(svc, backend).search = fake
        svc._read_named = AsyncMock(return_value=None)
        svc._attach_excerpts = attach
        try:
            res = await svc.search([QUERY], backend="auto" if backend == "keenable" else backend,
                                   mode="news" if backend == "ddgs" else "general", max_results=1, excerpts=True)
            assert captured == [GOOD]
            assert res["queries"][0]["route"][0]["results"] == 2
        finally:
            await svc.close()

    asyncio.run(run())


def test_no_in_scope_hits_are_empty_even_with_excerpts(tmp_path):
    async def run():
        svc = Service(Settings(data_dir=str(tmp_path), egress_proxy=""))

        async def fake(query, **kwargs):
            return [row(BAD)], []

        async def unmatched(url, *args, **kwargs):
            assert url == "https://" + QUERY.split()[0].removeprefix("site:"), "an unrelated result was fetched"
            return {"outcome": "ok", "content": "the named page, without the terms", "focused": False}

        svc.searxng.search = fake
        svc._read_one = unmatched
        try:
            for fresh in (True, False):
                response = await svc.search([QUERY], excerpts=True, fresh=fresh)
                answer = response["queries"][0]
                assert answer["outcome"] == "empty" and answer["results"] == []
                assert answer["cached"] is not fresh
        finally:
            await svc.close()

    asyncio.run(run())


def test_fusion_filters_each_branch_before_speculative_reads(tmp_path):
    async def run():
        svc = Service(Settings(data_dir=str(tmp_path), egress_proxy=""))
        other = "https://docs.python.org/3/library/task.html"
        reads = []

        async def fake(query, *, on_batch, **kwargs):
            match = GOOD if query == QUERY else other
            batch = [row(BAD), row(match), row(match + "/2")]
            on_batch(batch)
            return batch, []

        async def read(url, view, *args, **kwargs):
            reads.append((url, view["objective"]))
            return {"outcome": "ok", "content": "text", "focused": True}

        svc.searxng.search = fake
        svc._read_one = read
        try:
            res = await svc.search([QUERY, "site:docs.python.org/3/library asyncio tasks"], fuse=True, excerpts=True)
            assert {r["url"] for r in res["queries"][0]["results"]} == {GOOD, other, GOOD + "/2", other + "/2"}
            assert reads and all(url != BAD for url, _ in reads)
            assert {focus for _, focus in reads} == {"Ax0s asyncio tasks"}
        finally:
            await svc.close()

    asyncio.run(run())


async def healthy_pair():
    return {"engines": {"yandex": {"ok": True}, "duckduckgo web": {"ok": True}}}


@pytest.mark.parametrize("query", ["ordinary search", QUERY])
def test_healthy_primary_cancels_straggler_without_benching(tmp_path, monkeypatch, query):
    async def run():
        svc = Service(Settings(data_dir=str(tmp_path), egress_proxy=""))
        engine = svc.searxng
        cancelled = asyncio.Event()
        hits = [row(f"{GOOD}/{i}") for i in range(6)]

        async def engines(q, names, **kwargs):
            if names == ["yandex"]:
                return hits, []
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        monkeypatch.setattr(search, "STRAGGLER_SECONDS", 0.01)
        engine._quality_for_search = healthy_pair
        engine._run_engines = engines
        try:
            rows, errors = await asyncio.wait_for(engine.search(query, news=False, time_range=None, language=None), 1)
            assert rows == hits and not errors and cancelled.is_set()
            assert not engine.soft_errors
        finally:
            await svc.close()

    asyncio.run(run())


def test_single_hit_waits_for_companion(tmp_path, monkeypatch):
    async def run():
        svc = Service(Settings(data_dir=str(tmp_path), egress_proxy=""))
        engine = svc.searxng

        async def engines(q, names, **kwargs):
            if names == ["yandex"]:
                return [row(GOOD)], []
            await asyncio.sleep(0.02)
            return [row(GOOD + "/issues", "duckduckgo web")], []

        monkeypatch.setattr(search, "STRAGGLER_SECONDS", 0)
        engine._quality_for_search = healthy_pair
        engine._run_engines = engines
        try:
            rows, errors = await engine.search(QUERY, news=False, time_range=None, language=None)
            assert {r["url"] for r in rows} == {GOOD, GOOD + "/issues"}
            assert not errors
        finally:
            await svc.close()

    asyncio.run(run())


def test_all_engines_down_reports_backend_failure(tmp_path):
    async def run():
        svc = Service(Settings(data_dir=str(tmp_path), egress_proxy=""))

        attempted = []

        async def engines(q, names, **kwargs):
            attempted.extend(names)
            raise search.SearchError(f"{names[0]} unreachable", "backend_down")

        svc.searxng._quality_for_search = healthy_pair
        svc.searxng._run_engines = engines
        try:
            res = await svc.search(["ordinary search"], backend="searxng")
            answer = res["queries"][0]
            assert attempted == ["yandex", "duckduckgo web"]
            assert answer["outcome"] == "failed"
            assert answer["route"][0]["error"] == "backend_down"
            assert answer["route"][0]["detail"] == "yandex unreachable"
            assert svc.counts["searxng.errors"] == 1 and not svc.counts["searxng.ok"]
        finally:
            await svc.close()

    asyncio.run(run())


def test_out_of_scope_batch_neither_starts_deadline_nor_streams(tmp_path, monkeypatch):
    async def run():
        svc = Service(Settings(data_dir=str(tmp_path), egress_proxy=""))
        engine = svc.searxng
        streamed = []

        async def engines(q, names, **kwargs):
            if names == ["yandex"]:
                await asyncio.sleep(0.02)
                return [row(GOOD)], []
            return [row(BAD, "duckduckgo web")] * 10, []

        monkeypatch.setattr(search, "STRAGGLER_SECONDS", 0)
        engine._quality_for_search = healthy_pair
        engine._run_engines = engines
        try:
            rows, _ = await engine.search(QUERY, news=False, time_range=None, language=None, on_batch=streamed.extend)
            assert rows == streamed == [row(GOOD)]
        finally:
            await svc.close()

    asyncio.run(run())


@pytest.mark.parametrize(("hits", "expected"), [(0, 8000), (6, 0)])
def test_a_named_document_gets_a_long_passage_but_a_section_does_not(tmp_path, hits, expected):
    async def run():
        svc = Service(Settings(data_dir=str(tmp_path), egress_proxy=""))

        async def fake(query, **kwargs):
            return [row(f"https://data.example/Download/10285/{i}") for i in range(hits)], []

        async def read(url, view, *args, **kwargs):
            return {"outcome": "ok", "content": "ABERDEEN 1 " * (view["max_chars"] // 11), "focused": True, "chars_total": 90_000}

        svc.searxng.search = fake
        svc._read_one = read
        try:
            answer = (await svc.search(['site:data.example/Download/10285 "ABERDEEN"'], excerpts=True, excerpt_chars=1600))["queries"][0]
            first = answer["results"][0]
            assert bool(first.get("document")) is bool(expected)
            assert len(first["excerpts"][0]) > 7900 if expected else len(first["excerpts"][0]) <= 1600
            assert [r["rank"] for r in answer["results"]] == list(range(1, len(answer["results"]) + 1))
        finally:
            await svc.close()

    asyncio.run(run())
