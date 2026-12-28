"""Boundary cases where superficially similar retrieval paths intentionally differ."""

import asyncio

import pytest

from retrieval import excerpts, search, wiki
from retrieval.config import Settings
from retrieval.net import Fetcher, FetchError, Response
from retrieval.service_excerpts import ExcerptMixin, _rerank


def test_standby_only_fills_parallel_vacancy_and_original_gets_first_lane():
    async def exercise():
        client = search.SearXNG(Settings(search_interval=0), None)
        for engine in client.engines:
            client._judge(engine, {"ok": True})
        calls = []

        async def empty(query, *, engines, **kwargs):
            calls.append((engines[0], query))
            if len(calls) == 1:
                await asyncio.sleep(0)
                assert len(calls) >= 2  # both dispatched before the empty reply
            return [], []

        client._search = empty
        opts = {"news": False, "time_range": None, "language": None}
        query = 'Which engineer designed the "Lake Bridge" in 1978 before the opening of River Valley Station in 1981?'
        boundary = (query + " river" * 50)[:400]
        for q in (query, boundary, "short question", "Traceback " + query):
            calls.clear()
            await client.search(q, **opts)
            assert set(calls[:2]) == {
                ("duckduckgo web", search.sanitize_query_for_engine(q, "duckduckgo web")),
                ("yandex", q),
            }
            assert ("yahoo", q) in calls  # free, so it joins

        client.standby = asyncio.get_running_loop().create_future()  # busy, so nobody waits for it
        calls.clear()
        await client.search("short question", **opts)
        assert "yahoo" not in {e for e, _ in calls}

        scoped = "site:example.org " + query
        calls.clear()
        await client.search(scoped, **opts)
        assert {e for e, _ in calls} == {"yandex", "duckduckgo web"}
        client.standby = None
        calls.clear()
        await client.search(scoped, **opts)
        assert set(calls[:2]) == {("yandex", scoped), ("yahoo", scoped)}

        calls.clear()
        client._judge("yandex", {"ok": False, "errors": ["timeout"]})
        _, errors = await client.search("forest trails", **opts)
        assert set(calls[:2]) == {("duckduckgo web", "forest trails"), ("yahoo", "forest trails")}
        assert any("yandex: quarantined" in err for err in errors)

        # Benched standby Yahoo must not degrade healthy ordinary searches,
        # while still surfacing on site: queries that need Yahoo.
        client._judge("yandex", {"ok": True})
        client._judge("yahoo", {"ok": False, "errors": ["captcha"]})
        calls.clear()
        _, errors = await client.search("forest trails", **opts)
        assert set(calls[:2]) == {("duckduckgo web", "forest trails"), ("yandex", "forest trails")}
        assert errors == []
        calls.clear()
        _, errors = await client.search("site:example.org forest trails", **opts)
        assert any("yahoo: quarantined" in err for err in errors)

        # Two engines from the same family do not displace Yahoo.
        same_family = search.SearXNG(
            Settings(search_interval=0, searxng_text_engines="duckduckgo,duckduckgo web,yahoo"),
            None,
        )
        for engine in same_family.engines:
            same_family._judge(engine, {"ok": True})
        same_family._search = empty
        calls.clear()
        await same_family.search("forest trails", **opts)
        assert "yahoo" in {e for e, _ in calls[:2]}

    asyncio.run(exercise())


def test_reranking_keeps_the_search_order_and_lifts_matches():
    def order(marks, query="Dale hall"):  # m: matched text, -: a page that could not be read, q: matched with the quoted phrase
        rows = [{"n": i, **({"excerpts": ["opened in Dale hall" if m == "q" else "Dale"], "excerpt_matched": True} if m != "-" else {})}
                for i, m in enumerate(marks)]
        _rerank(rows, query)
        return [r["n"] for r in rows]

    assert order("mmmm") == [0, 1, 2, 3]  # more matching words is not a better page
    assert order("-mm--") == [1, 2, 0, 3, 4]
    assert order("-----m") == [0, 1, 5, 2, 3, 4]  # an official page that was slow to load stays near the top
    assert order("mmmmq", 'which "Dale hall"')[:3] == [0, 4, 1]


def test_focused_budget_keeps_late_fields():
    rows = [
        {"excerpt_matched": True, "excerpts": ["x" * 2100 + f"\n\n## Infobox\nopening: April {i}"]}
        for i in range(1, 8)
    ]
    excerpts.cap_service(rows, 2200, objective="opening date")
    assert all(f"opening: April {i}" in excerpts.body(row) for i, row in enumerate(rows[:6], 1))
    assert sum(len(excerpts.body(row)) for row in rows) <= 6 * 2200


@pytest.mark.parametrize(("query", "passage", "accept"), [
    ("Can visitors enter Arden?", "Visitors can enter Arden.", False),
    ("Who founded Arden?", "Arden was founded in 1980.", False),
    ("Who founded Arden?", "Arden was founded by Mary Jones.", True),
    ("How many countries border Arden?", "The border of Arden changed in 1950.", False),
    ("How many countries border Arden?", "Four countries border Arden.", True),
    ("When did Arden debut?", "Arden premiered. Avalon made its debut in 1981.", False),
    ("When did Arden debut?", "debut: 1981", True),
    ("When did Arden debut?", "In 1991, Maya performed with Arden, celebrating her debut album.", False),
    ("When did Arden debut?", "In 1991, Arden made its debut.", True),
    ("When did Arden debut?", "In 1981: Avalon made its debut.", False),
    ("Who founded Arden and when?", "Arden was founded by Mary Jones.", False),
    ("Who founded Arden and when?", "Arden was founded by Mary Jones in 1980.", True),
])
def test_short_relation_evidence(query, passage, accept):
    row = {"wiki_title": "Arden", "wiki_pred_count": 1, "wiki_pred_coverage": 1.0,
           "wiki_coverage": 1.0, "excerpt_matched": True, "excerpts": [passage]}
    assert ExcerptMixin._wiki_can_early_commit(query, query, [row]) is accept


def test_light_verb_is_not_a_dated_event():
    q = "When did Arden make its debut?"
    local = ExcerptMixin._local_answer
    assert not local({"excerpts": ["Arden helped make a record in 1991."]}, ["Arden"], q, q.lower())
    assert local({"excerpts": ["In 1991, Arden made its debut."]}, ["Arden"], q, q.lower())


def test_speculative_matches_fill_quorum_but_wiki_alone_does_not_throttle():
    class Reader(ExcerptMixin):
        s = Settings()

        class cache:
            @staticmethod
            def present(*args):
                return set()

        async def _read_excerpt(self, url, *args):
            if "slow" in url:
                await asyncio.Event().wait()
            return {"outcome": "ok", "content": "Archive page", "focused": True}

    async def exercise():
        reader = Reader()
        urls = [f"https://host{i}.example/" for i in range(5)] + ["https://slow.example/"]
        rows = [{"url": url} for url in urls]
        tasks = {url: asyncio.create_task(reader._read_excerpt(url)) for url in urls[:3]}
        await asyncio.gather(*tasks.values())
        route = []
        async with asyncio.timeout(0.2):
            await reader._attach_excerpts("Archive", rows, 900, route, True, prefetched_tasks=tasks)
        assert route[0]["speculative_ok"] == 3
        assert route[0]["ok"] == 5 and route[0]["attempted"] == 3
        wiki_rows = [{"url": f"https://en.wikipedia.org/wiki/Page{i}", "excerpts": ["Archive"]} for i in range(3)]
        route.clear()
        await reader._attach_excerpts("Archive", wiki_rows + rows[:2], 900, route, True)
        assert route[0]["attempted"] == 2 and route[0]["ok"] == 5

        # 5 speculative reads with only 1 matched must still fetch an unfetched top-5 pick.
        fetched = []

        class UnmatchedReader(Reader):
            async def _read_excerpt(self, url, *args):
                fetched.append(url)
                return {"outcome": "ok", "content": "Archive match", "focused": True}

        unmatched_reader = UnmatchedReader()
        unmatched_rows = [{"url": url} for url in (urls[0], urls[5], urls[1], urls[2], urls[3], urls[4])]
        unmatched_tasks = {
            urls[0]: asyncio.create_task(asyncio.sleep(0, result={"outcome": "ok", "content": "Archive match", "focused": True})),
            **{
                u: asyncio.create_task(asyncio.sleep(0, result={"outcome": "ok", "content": "Other text", "focused": False}))
                for u in urls[1:5]
            },
        }
        await asyncio.gather(*unmatched_tasks.values())
        route.clear()
        out = await unmatched_reader._attach_excerpts("Archive", unmatched_rows, 900, route, True, prefetched_tasks=unmatched_tasks)
        assert fetched == [urls[5]]
        assert any(r["url"] == urls[5] and r.get("excerpts") for r in out)

        # 5 matched speculative reads satisfy quorum without spawning extra live tasks.
        fetched.clear()
        full_tasks = {u: asyncio.create_task(asyncio.sleep(0, result={"outcome": "ok", "content": "Archive match", "focused": True})) for u in urls[:5]}
        await asyncio.gather(*full_tasks.values())
        route.clear()
        await unmatched_reader._attach_excerpts("Archive", unmatched_rows, 900, route, True, prefetched_tasks=full_tasks)
        assert fetched == []
        assert route[0]["attempted"] == 0 and route[0]["speculative_ok"] == 5

    asyncio.run(exercise())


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
    # Every word is in the article, but a how-to belongs to the product's own manual.
    howto = [{**rows[0], "wiki_title": "React (software)", "wiki_aliases": [], "wiki_coverage": 1.0,
              "excerpts": ["In React, a useEffect function may return a cleanup function."]}]
    assert not accept("react useEffect cleanup function", "react useEffect cleanup function", howto)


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
    assert route[0]["attempted"] == 1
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
        assert calls == [(exclusive, {"headers": {}, "arriving": 60.0})] * 2
        assert ("example.org" in fetcher.host_next) == exclusive
        await fetcher.get(url, exclusive_host=False)
        assert calls[-1] == (False, {"arriving": 60.0})
        with pytest.raises(FetchError, match="^fetch failed$"):
            await fetcher.get(url, retries=-1)
        assert fetcher.pending == 0

    asyncio.run(exercise())


@pytest.mark.parametrize("ready", [True, False])
def test_free_yahoo_replaces_an_engine_that_fails_mid_search(ready):
    async def exercise():
        client = search.SearXNG(Settings(search_interval=0, searxng_text_engines="duckduckgo web,yandex,yahoo"), None)
        for engine in client.engines:
            client._judge(engine, {"ok": True})
        started = asyncio.Event()
        if not ready:
            client.engine_next["yahoo"] = asyncio.get_running_loop().time() + 2
        calls = []

        async def reply(query, *, engines, **kwargs):
            engine = engines[0]
            calls.append(engine)
            if engine == "duckduckgo web":
                return [], ["duckduckgo web: parsing error"]
            if engine == "yahoo":
                started.set()
            elif ready:
                await asyncio.wait_for(started.wait(), 1)  # alongside Yandex, not after it
            return [search.result(f"https://{engine}.example/{i}", "Forest trails", "forest trails", "searxng", [engine], None)
                    for i in range(8)], []

        client._search = reply
        rows, errors = await client.search("forest trails", news=False, time_range=None, language=None)
        assert calls.count("yahoo") == ready
        assert {e for r in rows for e in r["engines"]} == ({"yandex", "yahoo"} if ready else {"yandex"})
        assert "duckduckgo web: parsing error" in errors

    asyncio.run(exercise())


def test_searches_that_fail_together_do_not_queue_for_yahoo():
    async def exercise():
        client = search.SearXNG(Settings(search_interval=0, searxng_text_engines="duckduckgo web,yandex,yahoo"), None)
        for engine in client.engines:
            client._judge(engine, {"ok": True})
        release = asyncio.Event()
        calls = []

        async def reply(query, *, engines, **kwargs):
            engine = engines[0]
            calls.append(engine)
            if engine == "duckduckgo web":
                return [], ["duckduckgo web: parsing error"]
            if engine == "yahoo":
                await release.wait()
            return [search.result(f"https://{engine}.example/{i}", "Forest trails", "forest trails", "searxng", [engine], None)
                    for i in range(3)], []  # too few to start the straggler cutoff

        client._search = reply
        opts = {"news": False, "time_range": None, "language": None}
        tasks = [asyncio.create_task(client.search(f"forest trails {i}", **opts)) for i in range(4)]
        done, waiting = await asyncio.wait(tasks, timeout=0.3)
        assert len(done) == 3 and calls.count("yahoo") == 1
        # Still in flight after its pacing interval: later searches don't wait for it either.
        client._judge("duckduckgo web", {"ok": True})
        await asyncio.wait_for(client.search("forest trails again", **opts), 0.3)
        release.set()
        await asyncio.gather(*waiting)

    asyncio.run(exercise())


def test_a_burst_shares_the_engines_and_drops_what_it_did_not_send():
    async def exercise():
        client = search.SearXNG(Settings(search_interval=0.001, searxng_text_engines="duckduckgo web,yandex"), None)
        for engine in client.engines:
            client._judge(engine, {"ok": True})
        client._run_engines = lambda q, engines, **kw: asyncio.sleep(0, (
            [search.result(f"https://{engines[0].replace(' ', '-')}.example/{i}", q, "", "searxng", engines, None) for i in range(8)], []))
        opts = {"news": False, "time_range": None, "language": None}

        def engines(found):
            return [{e for r in rows for e in r["engines"]} for rows, _ in found]

        batch = await asyncio.gather(*(client.search(f"q{i}", **opts) for i in range(16)))
        assert all(len(e) == 2 for e in engines(batch))
        client.engine_next = dict.fromkeys(client.engines, asyncio.get_running_loop().time() + 5)
        queued = engines(await asyncio.gather(*(client.search(f"r{i}", **opts) for i in range(4))))
        assert sorted(map(sorted, queued)) == [["duckduckgo web"]] * 2 + [["yandex"]] * 2
        client.engine_next = dict.fromkeys(client.engines, asyncio.get_running_loop().time() + 60)
        rows, errors = await client.search("s", **opts)
        assert not rows and "already queued" in errors[0]

        # A search given up while it waits gives its start back.
        del client._run_engines
        before = client.engine_next["yandex"]
        waiting = asyncio.create_task(client._run_engines("t", ["yandex"], time_range=None, language=None, page=1))
        await asyncio.sleep(0)
        assert client.engine_next["yandex"] > before
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        assert client.engine_next["yandex"] == pytest.approx(before)

    asyncio.run(exercise())


def test_failed_standby_does_not_hide_an_untried_engine():
    async def exercise():
        client = search.SearXNG(Settings(search_interval=0, searxng_text_engines="duckduckgo web,yandex,brave,yahoo"), None)
        for engine in client.engines:
            client._judge(engine, {"ok": True})
        calls = []

        async def reply(query, *, engines, **kwargs):
            calls.append(engines[0])
            return [], [f"{engines[0]}: parsing error"]

        client._search = reply
        await client.search("forest trails", news=False, time_range=None, language=None)
        assert set(calls) == {"duckduckgo web", "yandex", "brave", "yahoo"}

    asyncio.run(exercise())
