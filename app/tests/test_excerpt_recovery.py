"""Offline exercise of the search-only excerpt scheduler, wiki lanes and egress policy."""

import asyncio
import json
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from retrieval import excerpts, service, service_excerpts, ssrf, wiki
from retrieval.config import Settings
from retrieval.net import Fetcher, FetchError, restrict_destinations
from retrieval.service_excerpts import ExcerptMixin, Speculation


class Reader(ExcerptMixin):
    s = Settings()
    cache = SimpleNamespace(present=lambda *_: set())

    def __init__(self):
        self.calls = []
        self.fetcher = SimpleNamespace(host_next={})

    async def _read_excerpt(self, url, focus, chars, fresh, timeout):
        self.calls.append((url, timeout))
        return doc(url)


def doc(url):
    return {"outcome": "ok", "focused": True, "content": "Archive record " + url}


def rows(urls):
    return [{"url": u, "canonical_url": u, "snippet": "Original"} for u in urls]


URLS = [f"https://source{i}.example/report" for i in range(12)]


@pytest.mark.parametrize("finished", [True, False])
def test_failed_speculation_replaced_once_including_exceptions_and_cancellation(finished):
    async def run():
        reader = Reader()
        route = []

        async def fail(i):
            if i == 0:
                raise TimeoutError
            if i == 1:
                raise asyncio.CancelledError
            if i == 2:
                return {"outcome": "ok", "content": "   "}
            return {"outcome": "failed", "error": {"kind": ["robots", "challenge", "not_found"][i - 3]}}

        tasks = {url: asyncio.create_task(fail(i)) for i, url in enumerate(URLS[:6])}
        if finished:
            await asyncio.gather(*tasks.values(), return_exceptions=True)
        result = await reader._attach_excerpts("Archive", rows(URLS[:10]), 900, route, True, prefetched_tasks=tasks)
        assert [url for url, _ in reader.calls] == URLS[6:10]
        assert {r["url"] for r in result if r.get("excerpts")} == set(URLS[6:10])
        assert route[0]["attempted"] == (4 if finished else 10)
        assert route[0]["speculative_ok"] == 0
        assert route[0]["refills"] == (0 if finished else 1)

    asyncio.run(run())


def test_live_refill_does_not_wait_for_slow_peers_or_raise_quorum():
    async def run():
        reader = Reader()
        released = asyncio.Event()
        cancelled = asyncio.Event()

        async def read(url, *args):
            reader.calls.append((url, args[-1]))
            if url == URLS[0]:
                return {"outcome": "failed"}
            if url == URLS[1]:
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            if url == URLS[9]:
                released.set()
            await released.wait()
            return doc(url)

        reader._read_excerpt = read
        async with asyncio.timeout(.25):
            out = await reader._attach_excerpts("Archive", rows(URLS), 900, [], True)
        assert [u for u, _ in reader.calls] == URLS[:10]
        assert 0 < reader.calls[-1][1] < service.EXCERPT_FETCH_TIMEOUT
        assert cancelled.is_set() and sum(bool(r.get("excerpts")) for r in out) == 8

    asyncio.run(run())


def test_refill_never_exceeds_twelve_starts_or_restarts_deadline(monkeypatch):
    async def run():
        reader = Reader()
        cancelled = []

        async def read(url, *args):
            reader.calls.append(url)
            if url in URLS[:6]:
                return {}
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(url)

        reader._read_excerpt = read
        async with asyncio.timeout(.3):
            await reader._attach_excerpts("Archive", rows([*URLS, "https://extra.example/doc"]), 900, [], True)
        assert reader.calls == URLS
        assert set(cancelled) == set(URLS[6:])

    monkeypatch.setattr(service_excerpts, "EXCERPT_FETCH_TIMEOUT", .09)
    asyncio.run(run())


def test_distinct_ready_hosts_before_duplicates_and_paced_hosts():
    async def run():
        reader = Reader()
        reader.fetcher.host_next["busy.example"] = time.monotonic() + 1
        links = ["https://www.scribd.com/doc", "https://busy.example/x", URLS[0], URLS[0] + "/other",
                 "https://m.facebook.com/p", "https://researchgate.net/p", "https://nytimes.com/p",
                 "https://www.academia.edu/p", *URLS[1:6]]
        spec = Speculation(reader, "Archive", "Archive", 900, True, (), 10)
        spec.offer(rows(links))
        await asyncio.gather(*spec.tasks.values())
        first = [links[0], links[2], *links[5:8]]
        assert list(spec.tasks) == first
        reader.calls.clear()
        out = await reader._attach_excerpts("Archive", rows(links), 900, [], True)
        assert [url for url, _ in reader.calls] == first + URLS[1:5]
        assert len(out) == len(links) and all(r["snippet"] == "Original" for r in out)

    asyncio.run(run())


def test_speculation_reserves_hosts_for_second_engine_and_harvests_all_ready():
    async def run():
        reader = Reader()
        spec = Speculation(reader, "Archive", "Archive", 900, True, (), 12)

        def batch(engine, urls):
            spec.offer([{**row, "engines": [engine]} for row in rows(urls)])

        batch("first", [URLS[0], URLS[0], URLS[0] + "/other", *URLS[1:]])
        batch("first", URLS[5:])
        assert list(spec.tasks) == URLS[:5]
        batch("second", [URLS[0], URLS[0] + "/other", *URLS[8:]])
        assert list(spec.tasks) == URLS[:5] + URLS[8:]
        await asyncio.gather(*spec.tasks.values())
        route = []
        await reader._attach_excerpts("Archive", rows(URLS), 900, route, True, prefetched_tasks=spec.tasks)
        assert len(reader.calls) == 9
        assert route[0]["matched"] == route[0]["speculative_ok"] == 9 and route[0]["attempted"] == 0

    asyncio.run(run())


def test_exhausted_speculation_and_refills_share_one_ceiling():
    async def run():
        reader = Reader()

        async def fail(url, *_):
            reader.calls.append(url)
            return {}

        reader._read_excerpt = fail
        links = [*URLS, *(f"https://tail{i}.example/" for i in range(8))]
        spec = Speculation(reader, "Archive", "Archive", 900, True, (), 20)
        spec.offer(rows(links))
        spec.offer(rows(links[5:]))
        await asyncio.gather(*spec.tasks.values())
        await reader._attach_excerpts("Archive", rows(links), 900, [], True, prefetched_tasks=spec.tasks)
        assert reader.calls == URLS

    asyncio.run(run())


def test_residual_api_and_html_fallback_charge_the_same_start_ceiling(monkeypatch):
    async def run():
        reader = Reader()
        route = []
        calls = []

        async def batch(*args, **kwargs):
            calls.append("batch")
            return {}

        async def fail(url, *_):
            calls.append(url)
            return {}

        monkeypatch.setattr(wiki, "fetch_wikipedia_titles", batch)
        reader._read_excerpt = fail
        article = "https://en.wikipedia.org/wiki/Archive"
        await reader._attach_excerpts("Archive", rows([article, *URLS]), 900, route, True)
        assert route[0]["fetch_starts"] == len(calls) == 12
        assert calls.count("batch") == calls.count(article) == 1
        assert route[0]["refills"] == 1

    asyncio.run(run())


def test_fast_failure_does_not_cut_off_final_fifty_ms(monkeypatch):
    async def run():
        reader = Reader()
        release = asyncio.Event()

        async def read(url, *_):
            if url == URLS[0]:
                asyncio.get_running_loop().call_later(.005, release.set)
                return {}
            await release.wait()
            return doc(url)

        reader._read_excerpt = read
        out = await reader._attach_excerpts("Archive", rows(URLS[:2]), 900, [], True)
        assert out[0]["url"] == URLS[1] and out[0]["excerpt_matched"]

    monkeypatch.setattr(service_excerpts, "EXCERPT_FETCH_TIMEOUT", .045)
    asyncio.run(run())


@pytest.mark.parametrize("elapsed,matched", [(0, 6), (.7, 5)])
def test_grace_only_on_fast_sparse_requests(elapsed, matched):
    async def run():
        reader = Reader()

        async def read(url, *_):
            if url == URLS[5]:
                await asyncio.sleep(.005)
            return doc(url)

        reader._read_excerpt = read
        route = []
        await reader._attach_excerpts("Archive", rows(URLS[:6]), 900, route, True,
                                      request_start=time.monotonic() - elapsed)
        assert route[0]["matched"] == matched

    asyncio.run(run())


@pytest.mark.parametrize("elapsed,initial", [(0, 5), (.8, 3)])
def test_sparse_stream_harvests_distinct_pages_then_cancels_tail(monkeypatch, elapsed, initial):
    async def run():
        reader = Reader()
        cancelled = []

        async def read(url, *_):
            if url in URLS[6:]:
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.append(url)
            if url not in URLS[:initial]:
                await asyncio.sleep(.05)
            return doc(url)

        reader._read_excerpt = read
        route = []
        async with asyncio.timeout(.25):
            await reader._attach_excerpts("Archive", rows(URLS[:8]), 900, route, True,
                                          request_start=time.monotonic() - elapsed)
        assert route[0]["matched"] == 6 and set(cancelled) == set(URLS[6:8])

    monkeypatch.setattr(service_excerpts, "EXCERPT_EARLY_TIMEOUT", .02)
    asyncio.run(run())


@pytest.mark.parametrize("ready,matches,deadline", [(0, 2, 1.10), (3, 2, .65), (0, 5, .10)])
def test_harvest_cannot_extend_attach_deadline(monkeypatch, ready, matches, deadline):
    if matches == 5:  # Force fast grace to overlap the deadline.
        monkeypatch.setattr(service_excerpts, "EXCERPT_FETCH_TIMEOUT", deadline)

    async def run():
        reader = Reader()
        data = rows(URLS[:7])
        for row in data[:ready]:
            row.update(excerpts=[row["url"]], excerpt_matched=True)
        now = 0.0
        monkeypatch.setattr(service_excerpts, "time", SimpleNamespace(monotonic=lambda: now))

        async def wait(tasks, *, timeout, return_when):
            nonlocal now
            await asyncio.sleep(0)
            done = {task for task in tasks if task.done()}
            now += deadline - .01 if done else timeout
            assert now <= deadline
            return done, tasks - done

        async def read(url, *_):
            if url not in URLS[ready:ready + matches]:
                await asyncio.Event().wait()
            return doc(url)

        monkeypatch.setattr(asyncio, "wait", wait)
        reader._read_excerpt = read
        await reader._attach_excerpts("Archive", data, 900, [], True, request_start=0.)
        assert now == pytest.approx(deadline)

    asyncio.run(run())


def test_weak_speculation_tops_up_two_distinct_hosts_through_rank_six():
    async def run():
        reader = Reader()
        tasks = {url: asyncio.create_task(asyncio.sleep(0, result={**doc(url), "focused": False}))
                 for url in URLS[:5]}
        await asyncio.gather(*tasks.values())
        links = [*URLS[:3], URLS[5], URLS[5] + "/other", URLS[6], URLS[7], *URLS[3:5]]
        tasks[URLS[7]] = asyncio.create_task(asyncio.sleep(0, result=doc(URLS[7])))
        await reader._attach_excerpts("Archive", rows(links), 900, [], True, prefetched_tasks=tasks)
        assert [url for url, _ in reader.calls] == URLS[5:7]

    asyncio.run(run())


def test_template_pages_and_explicit_social_sites_get_ordinary_reads():
    links = ["https://en.wikipedia.org/wiki/Template:Results", "https://www.facebook.com/report"]
    reader = Reader()
    asyncio.run(reader._attach_excerpts("site:facebook.com Archive", rows(links), 900, [], True))
    assert [url for url, _ in reader.calls] == links


def wiki_body(titles, edition="en", **extra):
    pages = [{"title": t, "revisions": [{"slots": {"main": {"content": f"{edition} archive record of {t}. " * 12}}}]}
             for t in titles]
    return json.dumps({"query": {"pages": pages, **extra}}).encode()


def test_batch_six_distinct_titles_including_mobile_alias_and_separate_simple_project():
    reader = Reader()
    calls = []

    async def get(url, **kw):
        p = urlsplit(url)
        titles = parse_qs(p.query)["titles"][0].split("|")
        calls.append((p.hostname, titles))
        return SimpleNamespace(status=200, body=wiki_body(titles, p.hostname.split(".")[0]))

    reader.fetcher.get = get
    links = ["https://en.m.wikipedia.org/wiki/Record_A", "https://en.wikipedia.org/wiki/Record%20A#Events",
             "https://simple.wikipedia.org/wiki/Record_A", *[f"https://en.wikipedia.org/wiki/Record_{c}" for c in "BC"]]
    out = asyncio.run(reader._attach_excerpts("Archive", rows(links), 900, [], True))
    assert sorted(calls) == [("en.wikipedia.org", [f"Record_{c}" for c in "ABC"]), ("simple.wikipedia.org", ["Record_A"])]
    assert not reader.calls and len(out) == 5
    for r in out:
        assert r["excerpts"][0].startswith(urlsplit(r["url"]).hostname.split(".")[0] + " archive")
    calls.clear()
    links = [f"https://en.wikipedia.org/wiki/{c}" for c in "ABCDEF"]
    out = asyncio.run(reader._attach_excerpts("Archive", rows(links), 900, [], True))
    assert all(r.get("excerpts") for r in out)
    assert calls == [("en.wikipedia.org", list("ABCDEF"))]


def test_wiki_ready_before_exact_reuses_redirect_chain_and_keeps_full_text_private(tmp_path, monkeypatch):
    async def run():
        svc = service.Service(Settings(data_dir=str(tmp_path), egress_proxy=""))
        published = asyncio.Event()
        original = wiki.index_articles
        alias = "https://en.m.wikipedia.org/wiki/old__name#Biography"
        calls = []

        def index(out, articles):
            original(out, articles)
            if articles:
                published.set()

        async def lane(fetcher, params, **kw):
            calls.append(params)
            if "titles" in params:
                await asyncio.Event().wait()
            return wiki_body(["New name"], normalized=[{"from": "old_name", "to": "Old name"}],
                             redirects=[{"from": "Old name", "to": "New name"}])

        async def web(*args, **kwargs):
            await published.wait()
            return rows([alias]), []

        original_attach = svc._attach_excerpts

        async def attach(*args, **kw):
            assert kw["ready_wiki"][wiki.article_key("en", "old name")]["full_text"]
            return await original_attach(*args, **kw)

        monkeypatch.setattr(wiki, "index_articles", index)
        monkeypatch.setattr(wiki, "_wiki_query", lane)
        monkeypatch.setattr(wiki, "extract_entity_queries", lambda *a, **kw: ["Old name"])
        svc.searxng.search = web
        svc._attach_excerpts = attach
        try:
            async with asyncio.timeout(.6):
                result = await svc.search(["Old name archive records from the library"], excerpts=True, fresh=True)
            hits = result["queries"][0]["results"]
            assert any(r["url"] == alias and "New name" in r["excerpts"][0] for r in hits)
            assert all("full_text" not in r and "wiki_aliases" not in r for r in hits)
            assert len([p for p in calls if "titles" in p]) == 1
        finally:
            await svc.close()

    asyncio.run(run())


def test_empty_wiki_batch_gets_one_normal_read_and_api_honors_retry_after():
    reader = Reader()
    calls = []

    async def get(url, **kw):
        calls.append(url)
        return SimpleNamespace(status=429, headers={"retry-after": "30"})

    reader.fetcher.get = get
    links = ["https://en.wikipedia.org/wiki/Us", "https://en.wikipedia.org/wiki/Others"]
    ready = {}
    wiki.index_articles(ready, wiki._parse_pages(wiki_body(["US"]), "Archive", 900))
    for _ in range(2):
        route = []
        result = asyncio.run(reader._attach_excerpts("Archive", rows(links), 900, route, True, ready_wiki=ready))
        assert route[0]["wiki_batch"] == {"rows": 2, "hits": 0, "cancelled": 0, "html_starts": 1}
        assert result[0]["excerpts"] == [doc(links[0])["content"]]
    assert len(calls) == 1 and [u for u, _ in reader.calls] == [links[0]] * 2
    assert not wiki.wikipedia_title_from_url(links[0] + "?oldid=42")
    assert not wiki.wikipedia_title_from_url(links[0] + "%7COther")


def test_unsent_wiki_batch_is_not_counted_as_attempted():
    async def run():
        reader = Reader()
        spent = {url: asyncio.create_task(asyncio.sleep(0, result=doc(url))) for url in URLS}
        await asyncio.gather(*spent.values())
        route = []
        wikis = rows([f"https://en.wikipedia.org/wiki/Topic_{i}" for i in range(3)])
        await reader._attach_excerpts("Archive", wikis, 900, route, True, prefetched_tasks=spent)
        assert not reader.calls and route[0]["fetch_starts"] == 12
        assert route[0]["attempted"] == 0

    asyncio.run(run())


@pytest.mark.parametrize("site", [False, True])
def test_wiki_only_filters_excluded_redirect_before_slicing(tmp_path, monkeypatch, site):
    async def run():
        svc = service.Service(Settings(data_dir=str(tmp_path), egress_proxy=""))
        articles = wiki._parse_pages(wiki_body(["Hidden", "Archive"]), "Archive", 900)
        articles[0]["canonical_url"] = "https://blocked.example/activity"
        articles[0]["url"] = "https://en.wikipedia.org/wiki/Hidden"

        async def lookup(*a, **kw):
            return articles

        async def web(*a, **kw):
            await asyncio.Event().wait()

        svc.searxng.search = web
        svc._wiki_can_early_commit = lambda *args: True
        monkeypatch.setattr(wiki, "search_wikipedia", lookup)
        try:
            query = "site:en.wikipedia.org Archive" if site else "Archive"
            async with asyncio.timeout(.3):
                answer = await svc.search([query], excerpts=True, max_results=1, exclude_domains=["blocked.example"])
            assert [r["url"] for r in answer["queries"][0]["results"]] == ["https://en.wikipedia.org/wiki/Archive"]
        finally:
            await svc.close()

    asyncio.run(run())


def test_excluded_candidates_redirects_and_cache_cannot_supply_passages():
    async def run():
        reader = Reader()
        blocked = "https://banned.example/record"
        links = [*URLS[:8], blocked, "https://r.jina.ai/" + blocked]
        reader.cache = SimpleNamespace(present=lambda *a: {URLS[1]})
        reader._cached_doc = lambda *a: {**doc(blocked), "route": [{"step": "meta_refresh", "to": blocked}]}
        ready = asyncio.create_task(asyncio.sleep(0, result={**doc(blocked), "final_url": blocked}))
        await ready

        async def read(url, *args):
            reader.calls.append(url)
            return {**doc(url), "final_url": blocked if url in URLS[:3] else url}

        reader._read_excerpt = read
        out = await reader._attach_excerpts("Archive", rows(links), 900, [], False, prefetched_tasks={URLS[0]: ready},
                                            excluded=("banned.example",))
        assert set(reader.calls) == set(URLS[1:8])
        assert len(out) == 8 and {r["url"] for r in out if r.get("excerpts")} == set(URLS[3:8])

    asyncio.run(run())


@pytest.mark.parametrize("search_first", [True, False])
def test_robots_policy_isolated_from_concurrent_read(search_first):
    writes = []
    cache = SimpleNamespace(get=lambda *_: None, set=lambda *args: writes.append(args))
    fetcher = Fetcher(Settings(egress_proxy="", respect_robots=True), cache)
    origin = "https://source0.example"
    rules = "User-agent: *\nDisallow: /private"

    async def once(url, *args, **kwargs):
        assert url == origin + "/robots.txt"
        await asyncio.sleep(0)
        return SimpleNamespace(status=200, body=rules.encode())

    fetcher._once = once

    async def search():
        with (
            restrict_destinations(lambda url: url.endswith("/robots.txt")),
            pytest.raises(FetchError, match="excluded destination") as exc,
        ):
            await fetcher.robots_allows(URLS[0])
        assert exc.value.kind == "blocked"
        assert origin not in fetcher.robots_mem and not writes

    async def run():
        read = fetcher.robots_allows(URLS[0])
        tasks = (search(), read) if search_first else (read, search())
        results = await asyncio.gather(*tasks)
        assert results[1 if search_first else 0] is True
        assert not await fetcher.robots_allows(origin + "/private")
        assert writes == [("robots", origin, rules, fetcher.s.robots_ttl)]

    asyncio.run(run())


@pytest.mark.parametrize("direct", [True, False])
@pytest.mark.parametrize(("location", "error"), [
    ("//blocked.example/article", "excluded destination"),
    ("http://[::1", "malformed redirect"),
])
def test_unsafe_http_redirect_rejected_before_next_connection(monkeypatch, direct, location, error):
    calls = []

    class Session:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, **kw):
            calls.append(url)
            if not direct:
                assert kw["allow_redirects"] is False
            self.headers = {"location": location}
            self.status_code = 302
            self.quit_now = asyncio.Event()
            return self

        async def aclose(self):
            assert self.quit_now.is_set()

    async def pin(url):
        assert "blocked.example" not in url
        return {}

    monkeypatch.setattr(ssrf, "AsyncSession", Session)
    monkeypatch.setattr(ssrf, "_pin", pin)
    fetcher = Fetcher(Settings(egress_proxy=""), None)
    if not direct:
        fetcher.session = Session()
    with (
        restrict_destinations(lambda u: service._domain_excluded(u, ("blocked.example",))),
        pytest.raises(FetchError, match=error) as exc,
    ):
        asyncio.run(fetcher.get(URLS[0]))
    assert exc.value.kind == "blocked"
    assert calls == [URLS[0]]


def test_search_scopes_redirect_policy_to_excerpt_tasks_only(tmp_path):
    async def run():
        svc = service.Service(Settings(data_dir=str(tmp_path), egress_proxy="", respect_robots=False,
                                       domain_interval=0, wikipedia_fast_path=False))
        calls = []

        class Session:
            async def get(self, url, **kwargs):
                calls.append((url, kwargs.get("allow_redirects")))
                self.headers = {"location": "//blocked.example/report"}
                self.status_code = 302
                return self

            async def aclose(self):
                pass

            async def close(self):
                pass

        svc.fetcher.session = Session()

        async def web(*a, **kw):
            return rows(URLS[:1]), []

        svc.searxng.search = web
        try:
            result = await svc.search(["Archive"], excerpts=True, exclude_domains=["blocked.example"])
            assert not result["queries"][0]["results"][0].get("excerpts")
            assert calls == [(URLS[0], False)]
            async with svc.fetcher._stream(URLS[0], timeout=1):
                pass
            assert calls[-1] == (URLS[0], None)
        finally:
            await svc.close()

    asyncio.run(run())


def test_oversize_live_text_bounded_before_top_two_are_protected():
    async def run():
        reader = Reader()

        async def oversized(url, *_):
            return {**doc(url), "content": "Archive. " * 400 + url}

        reader._read_excerpt = oversized
        out = await reader._attach_excerpts("Archive", rows(URLS[:9]), 2200, [], True)
        assert all(0 < len("\n".join(r["excerpts"])) <= 2200 for r in out[:2])

    asyncio.run(run())


def test_short_passages_do_not_exceed_nine_even_with_spare_characters():
    data = [{"url": u, "excerpt_matched": True, "excerpts": ["Archive " + u]} for u in URLS]
    out = asyncio.run(Reader()._attach_excerpts("Archive", data, 2200, [], True))
    assert len(out) == 12 and sum(bool(r.get("excerpts")) for r in out) == 9


@pytest.mark.parametrize("width", (8, 9))
def test_in_hand_matched_pages_use_extra_allowances_without_changing_explicit_budgets(width):
    data = [{"url": url, "excerpt_matched": True, "excerpts": [f"Archive {i} " + "x" * 2188]}
            for i, url in enumerate(URLS[:width])]
    out = asyncio.run(Reader()._attach_excerpts("Archive", data, 2200, [], True))
    assert all(2100 < len(excerpts.body(r)) <= 2200 for r in out)
    excerpts.cap_service(out, 2200, objective="Archive", total_budget=5000, focused_pages=width)
    assert sum(len(excerpts.body(r)) for r in out) <= 5000
    data[0]["excerpts"] = ["Archive. " * 500]
    excerpts.cap_service(data, 2200, objective="Archive")
    assert data[0]["excerpts"] == ["Archive. " * 500]
    assert sum(len(excerpts.body(r)) for r in data) <= 6 * 2200
