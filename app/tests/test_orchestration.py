"""Offline regressions for shared fetches, visible evidence, and window-specific search caching."""

import asyncio
import gzip
import json
from collections import OrderedDict
from pathlib import Path
from unittest.mock import Mock

import pytest

from retrieval import content, excerpts, multihop, scholar, service_read, wiki
from retrieval.config import Settings
from retrieval.net import Response
from retrieval.search import SearchError, merge_rrf, result
from retrieval.service import Service


async def no_wiki(*args, **kwargs):
    return []


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    svc = Service(Settings(data_dir=str(tmp_path), egress_proxy="", respect_robots=False, keenable_enabled=False))
    monkeypatch.setattr(service_read, "_FOCUS_VIEWS", OrderedDict())
    monkeypatch.setattr(wiki, "search_wikipedia", no_wiki)
    monkeypatch.setattr(scholar, "is_scholarly_query", lambda q: False)
    yield svc
    asyncio.run(svc.close())


def hit(i, source="searxng", text="Flight log."):
    row = result(f"https://d{i}.example/log", f"Flight {i}", "", source, [source], None)
    if text:
        row.update(excerpts=[text], excerpt_matched=True)
    return row


@pytest.mark.parametrize("excerpts", [True, False])
def test_all_results_excluded_is_empty(gateway, excerpts):
    async def search(query, **kwargs):
        return [hit(1)], []

    gateway.searxng.search = search
    response = asyncio.run(gateway.search(["Flight log"], excerpts=excerpts, exclude_domains=["d1.example"]))
    row = response["queries"][0]
    assert row["results"] == [] and row["outcome"] == "empty"


def test_sparse_recovery_retains_fast_sibling(gateway):
    search = gateway.searxng
    cancelled = asyncio.Event()
    recovered = hit(9, "yandex")

    async def request(query, engines, **kwargs):
        if engines == ["yandex"]:
            return [recovered], []
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    async def run():
        for engine in search.engines:
            search._judge(engine, {"ok": True})
        spam = [{**hit(i, "duckduckgo web"), "url": f"https://spam.example/search/{i}"} for i in range(6)]
        batches = []
        await search._recover_sparse('"Flight log"', search.engines, spam, [], None, None, None, 1,
                                     asyncio.get_running_loop().time() + .05, batches.append)
        assert cancelled.is_set()
        assert batches == [[recovered]] and spam[-1] == recovered

    search._run_engines = request
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["backend_down", "untrusted_engine"])
def test_sparse_recovery_preserves_search_error(gateway, kind):
    search = gateway.searxng
    failure = SearchError("recovery failed", kind)

    async def request(*args, **kwargs):
        raise failure

    search._run_engines = request
    search.verdicts["yandex"] = {"ok": True}
    errors = []
    recovery = search._recover_sparse('"Flight log"', ["yandex"], [], errors, None, None, None, 1, None, None)
    if kind == "backend_down":
        asyncio.run(recovery)
        assert errors == ["searxng: recovery failed"]
    else:
        with pytest.raises(SearchError) as raised:
            asyncio.run(recovery)
        assert raised.value is failure


def test_warm_stream_preserves_enrichment_and_reads_cache_once(gateway, monkeypatch):
    calls = []

    async def search(query, **kwargs):
        calls.append(query)
        return [hit(1)], ["other: timeout"]

    async def article(*args, **kw):
        return [dict(hit(2, "wikipedia"), wiki_title="Mercury", wiki_coverage=.75, full_text="Internal")]

    async def paper(*args, **kw):
        return [hit(3, "scholar")]

    gateway.searxng.search = search
    monkeypatch.setattr(wiki, "search_wikipedia", article)
    monkeypatch.setattr(scholar, "is_scholarly_query", lambda q: True)
    monkeypatch.setattr(scholar, "search_scholarly", paper)
    store = Mock(wraps=gateway.cache.set)
    monkeypatch.setattr(gateway.cache, "set", store)

    async def ask(**kwargs):
        return (await gateway.search(["Mercury mission research"], excerpts=True, **kwargs))["queries"][0]

    async def run():
        first = await ask()
        assert first["outcome"] == "degraded" and store.call_args.args[-1] == gateway.s.degraded_ttl
        assert {r["backend"] for r in first["results"]} == {"wikipedia", "scholar", "searxng"}
        assert "full_text" not in str(first)
        before = gateway.cache.hits["search"]
        assert await ask() == {**first, "cached": True}
        assert gateway.cache.hits["search"] == before + 1 and len(calls) == 1
        assert len((await ask(max_results=1))["results"]) == 1
        assert not (await ask(fresh=True))["cached"]
        assert len(calls) == 3
        excluded = await ask(exclude_domains=["d3.example"])
        assert all(r["backend"] != "scholar" for r in excluded["results"])

    asyncio.run(run())


@pytest.mark.parametrize("name", ["python-asyncio-task", "effective-go", "vercel-pricing"])
def test_article_read_cannot_overwrite_auto_selection(gateway, name):
    root = Path(__file__).parent / "fixtures" / "html"
    url = json.loads((root / "urls.json").read_text())[name]
    html = gzip.decompress((root / f"{name}.html.gz").read_bytes())

    async def get(url, **kw):
        return Response(url, url, 200, "text/html", html)

    async def read(**kw):
        return (await gateway.read([url], render="never", **kw))["results"][0]

    async def run():
        auto = await read()
        assert auto["backend"] == "page-markdown"
        assert (await read(format="article", fresh=True))["backend"] == "trafilatura"
        # The fresh read retired the older automatic document; the next one is still chosen automatically.
        assert (await read())["content_sha256"] == auto["content_sha256"]

    gateway.fetcher.get = get
    asyncio.run(run())


def test_focused_refresh_decodes_each_html_once_and_replaces_stale_text(gateway, monkeypatch):
    url = "https://d1.example/log"
    decode = Mock(wraps=content.decode_html)
    focus = Mock(wraps=content.focus_with_coverage)
    monkeypatch.setattr(content, "decode_html", decode)
    monkeypatch.setattr(content, "focus_with_coverage", focus)
    version = 1

    async def get(target, **kwargs):
        if target == url:
            body = b'<meta http-equiv="refresh" content="0; url=/report">'
        else:
            assert target == "https://d1.example/report"
            filler = "<p>The harbour ledger lists cargo by berth and by tide.</p>" * 12
            body = f"<html><body><p>Satellite café revision {version}.</p>{filler}</body></html>".encode("latin-1")
        return Response(target, target, 200, "text/html", body, {"content-type": "text/html; charset=iso-8859-1"})

    async def read(**kwargs):
        return (await gateway.read([url], objective="Satellite café", max_chars=500, render="never", **kwargs))["results"][0]

    async def run():
        nonlocal version
        first = await read()
        assert "café revision 1" in first["content"]
        assert (await read())["cached"] and focus.call_count == 1
        assert not (await read(fresh=True))["cached"] and focus.call_count == 2
        version = 2
        current = await read(fresh=True)
        assert current["content_sha256"] != first["content_sha256"]
        assert "café revision 2" in (await read())["content"]
        # extract_html also accepts already-decoded strings, a no-op in decode_html.
        bodies = [call.args[0] for call in decode.call_args_list if isinstance(call.args[0], bytes)]
        assert len(bodies) == 6  # Three fetches, each with one meta refresh.

    gateway.fetcher.get = get
    asyncio.run(run())


def test_no_store_skips_focus_cache(gateway):
    async def get(url, **kwargs):
        return Response(url, url, 200, "text/plain", b"Mercury telemetry", {"cache-control": "no-store"})

    gateway.fetcher.get = get
    doc = asyncio.run(gateway.read(["https://d1.example/log"], objective="telemetry"))["results"][0]
    assert doc["content"] == "Mercury telemetry" and "_no_store" not in doc
    assert not service_read._FOCUS_VIEWS


def test_hidden_answer_cannot_stop_followup_until_promoted():
    query = "What year was the university that gave Alice Fields an honorary doctorate founded?"
    rows = [hit(0, text="Alice Fields received an honorary doctorate from Lakeview University.")]
    rows.extend(hit(i) for i in range(1, 8))
    rows.append(hit(8, text="Lakeview University was established in 1884."))
    plan = multihop.plan_followup(query, rows, max_results=8)
    assert plan.coverage < .67 and plan.realtime_query and plan.tail_promotions == [8]
    visible = multihop.plan_followup(query, rows, max_results=9)
    assert visible.coverage == 1 and not visible.realtime_query
    wide = rows[:-1] + [hit(i) for i in range(9, 17)] + rows[-1:]
    assert multihop.plan_followup(query, wide, max_results=17).coverage == 1


def test_visible_witnesses_do_not_use_tail_promotion_slots():
    query = "Who is older, Ivy Grey or the director of Red Lantern?"
    rows = [hit(i) for i in range(8)] + [
        hit(8, text="Ivy Grey was born in 1968."),
        hit(9, text="Red Lantern was directed by Jane Hill."),
        hit(10, text="Jane Hill was born in 1977."),
    ]
    plan = multihop.plan_followup(query, rows, max_results=10)
    assert plan.tail_promotions == [10]
    assert plan.realtime_query == '"Jane Hill" date of birth'
    assert not multihop.plan_followup(query, rows, max_results=11).tail_promotions


def test_stream_replans_after_failed_tail_promotion_and_caches_visible_answer(tmp_path, monkeypatch):
    query = "What year was the university that gave Alice Fields an honorary doctorate founded?"
    answer = "Lakeview University was established in 1884."
    calls = []

    async def search(q, **kw):
        calls.append(q)
        rows = [hit(0, "keenable", "Alice Fields received an honorary doctorate from Lakeview University.")]
        rows.extend(hit(i, "keenable") for i in range(1, 8))
        return [*rows, hit(8, "keenable", answer)], []

    async def batch(fetcher, titles, objective, chars, **kw):
        calls.append(titles)
        assert kw["timeout"] == .35 and chars == 1400
        assert "Lakeview University" in kw["objectives"]
        return {"lakeview_university": dict(hit(9, "wikipedia", answer), wiki_title="Lakeview University")}

    async def run():
        svc = Service(Settings(data_dir=str(tmp_path), egress_proxy="", keenable_enabled=True, keenable_api_key="mock"))
        svc.keenable.search = search
        try:
            first = (await svc.search([query], excerpts=True))["queries"][0]
            assert len(first["results"]) == 8 and answer in first["results"][-1]["excerpts"]
            assert first["results"][-1]["backend"] == "wikipedia"
            assert (await svc.search([query], excerpts=True))["queries"][0] == {**first, "cached": True}
            assert calls == [query, ["Lakeview University"]]
        finally:
            await svc.close()

    monkeypatch.setattr(wiki, "search_wikipedia", no_wiki)
    monkeypatch.setattr(wiki, "fetch_wikipedia_titles", batch)
    asyncio.run(run())


def test_trim_refocuses_prose_but_leaves_qualified_blocks_atomic():
    rows = [hit(i, text="Observatory log. " * (58 if i in (3, 4) else 5) + f"\n\nMercury expedition marker {i}.")
            for i in range(6)]
    excerpts.cap_service(rows, 1400, objective="Mercury expedition marker")
    assert all(f"marker {i}" in excerpts.body(row) for i, row in enumerate(rows))
    assert sum(len(excerpts.body(r)) for r in rows) <= 1400 * 2 + 1092 + 812 + 630
    protected = hit(1, text="Mercury expedition. " * 50 + "\n\nNote: one exception.")
    excerpts.cap_service([protected], 500, objective="Mercury", total_budget=500)
    assert "excerpts" not in protected


def test_rrf_one_vote_per_engine_and_distinct_passages_per_url():
    a, b = hit(1), hit(2, text="Launch date.")
    dup = dict(b, engines=["searxng", "searxng"])
    assert [r["url"] for r in merge_rrf([a, dup, b, b])] == [a["url"], b["url"]]
    other = dict(b, engines=["q2:searxng"], excerpts=["Crew members.", "Launch date."])
    best = merge_rrf([a, b, other])[0]
    assert best["excerpts"] == ["Launch date.", "Crew members."]
    assert b["excerpts"] == ["Launch date."]


@pytest.mark.parametrize("fuse", [False, True])
@pytest.mark.parametrize("limit", [1, 6])
def test_finished_speculation_reuses_focused_docs_within_window(gateway, monkeypatch, fuse, limit):
    rows = [hit(i, text=None) for i in range(6)]
    for i, row in enumerate(rows):
        gateway.cache.set("doc", row["url"], {"content": f"Mercury log {i}.", "backend": "page-markdown"}, 60)
    focus = Mock(wraps=content.focus_with_coverage)
    monkeypatch.setattr(content, "focus_with_coverage", focus)

    async def batch(query, on_batch, **kw):
        on_batch(rows)
        await asyncio.sleep(0)  # let all speculative cache reads finish before rank fusion
        return rows, []

    gateway.searxng.search = batch
    queries = ["Mercury", "Mercury log"] if fuse else ["Mercury"]
    out = asyncio.run(gateway.search(queries, fuse=fuse, excerpts=True, max_results=limit))["queries"][0]
    assert focus.call_count == limit
    assert [r["excerpts"] for r in out["results"]] == [[f"Mercury log {i}."] for i in range(limit)]


def test_fused_without_excerpts_starts_no_auxiliary_work(gateway, monkeypatch):
    async def search(q, **kw):
        return [hit(1, text=None)], []

    async def unexpected(*args, **kwargs):
        pytest.fail("auxiliary provider ran without excerpts")

    gateway.searxng.search = search
    monkeypatch.setattr(scholar, "is_scholarly_query", lambda q: True)
    monkeypatch.setattr(wiki, "search_wikipedia", unexpected)
    monkeypatch.setattr(scholar, "search_scholarly", unexpected)
    asyncio.run(gateway.search(["Mercury", "Apollo"], fuse=True))


def test_search_leader_does_not_truncate_follower_ranking_input(gateway, monkeypatch):
    rank = Mock(wraps=merge_rrf)
    monkeypatch.setattr("retrieval.service.merge_rrf", rank)
    hits = [hit(i) for i in range(3)]

    async def search(q, **kwargs):
        return hits, []

    async def ask():
        out = await gateway.search(["Mercury"], excerpts=False, objective="Flight log", max_results=2)
        return out["queries"][0]

    async def run():
        leader, follower = await asyncio.gather(ask(), ask())
        assert leader == follower and len(leader["results"]) == 2
        assert [call.args[0] for call in rank.call_args_list] == [hits, hits]
        leader["results"][0]["excerpts"].clear()
        assert follower["results"][0]["excerpts"] == hits[0]["excerpts"] == ["Flight log."]

    gateway.searxng.search = search
    asyncio.run(run())


def test_fused_search_leader_cannot_mutate_pending_follower(gateway):
    calls = []

    async def search(q, **kwargs):
        calls.append(q)
        return [hit(1)], []

    async def ask(leader):
        out = await gateway.search(["Mercury", "Apollo"], fuse=True, excerpts=True)
        excerpts = out["queries"][0]["results"][0]["excerpts"]
        if leader:
            excerpts.clear()
        return excerpts

    async def run():
        leader, follower = await asyncio.gather(ask(True), ask(False))
        assert len(calls) == 2
        assert leader == [] and follower == ["Flight log."]
        assert gateway.counts["singleflight.shared"] == 1

    gateway.searxng.search = search
    asyncio.run(run())


@pytest.mark.parametrize("fuse", [False, True])
def test_identical_search_flights_survive_caller_cancellation_and_isolate_options(gateway, fuse):
    calls = []
    started, release = asyncio.Event(), asyncio.Event()
    queries = ["Mercury", "Apollo"] if fuse else ["Mercury"]

    async def search(q, **kw):
        calls.append(q)
        started.set()
        await release.wait()
        return [hit(1), hit(2)], []

    async def ask(**kw):
        return (await gateway.search(queries, fuse=fuse, excerpts=True, **kw))["queries"][0]

    async def run():
        tasks = [asyncio.create_task(ask()) for _ in range(4)]
        await asyncio.wait_for(started.wait(), 1)
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]
        release.set()
        first, second, third = await asyncio.gather(*tasks[1:])
        assert len(calls) == len(queries) and first == second == third
        first["results"][0]["excerpts"].clear()
        assert second["results"][0]["excerpts"] == ["Flight log."]
        full, short, filtered, other = await asyncio.gather(
            ask(fresh=True), ask(max_results=1, fresh=True), ask(exclude_domains=["d1.example"], fresh=True),
            ask(objective="First launch", fresh=True),
        )
        assert len(calls) == 5 * len(queries)
        assert len(full["results"]) == len(other["results"]) == 2 and len(short["results"]) == 1
        assert [r["url"] for r in filtered["results"]] == [hit(2)["url"]]

    gateway.searxng.search = search
    asyncio.run(run())


def test_extract_shares_cold_fetch_not_selectors_or_fresh_policy(gateway):
    calls = []
    started, release = asyncio.Event(), asyncio.Event()
    url = "https://example.org/mission"

    async def fetch(url, **kwargs):
        calls.append(url)
        started.set()
        await release.wait()
        return Response(url, url, 200, "text/html", b"<html><h1>Mercury</h1><p>Apollo</p></html>")

    async def run():
        jobs = [asyncio.create_task(gateway.extract(url, fields={"text": tag + "::text"}, fresh=fresh))
                for tag, fresh in [("p", False), ("p", False), ("h1", False), ("p", True)]]
        await asyncio.wait_for(started.wait(), 1)
        jobs[0].cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await jobs[0]
        outputs = await asyncio.gather(*jobs[1:])
        assert calls == [url, url]
        assert [o["fields"]["text"] for o in outputs] == [["Apollo"], ["Mercury"], ["Apollo"]]
        assert all([s["step"] for s in o["route"]] == ["http", "scrapling"] for o in outputs)

    gateway.fetcher.get = fetch
    asyncio.run(run())


def wiki_body(alias, revision):
    text = "The [[Mercury]] crew landed near the island. " * 30
    return json.dumps({"query": {"redirects": [{"from": alias, "to": "Flight"}], "pages": [{
        "pageid": 9, "title": "Flight", "revisions": [{"revid": revision, "slots": {"main": {"content": text}}}],
    }]}}).encode()


@pytest.mark.parametrize("graph", [False, True])
def test_wiki_lanes_share_revision_but_keep_aliases_and_optional_links(monkeypatch, graph):
    aliases = []

    async def lane(*a, **kw):
        alias = f"Alias {len(aliases)}"
        aliases.append(alias)
        return wiki_body(alias, 42)

    monkeypatch.setattr(wiki, "_wiki_query", lane)
    monkeypatch.setattr(wiki, "extract_entity_queries", lambda *a, **kw: ["Flight"])
    monkeypatch.setattr(wiki, "cirrus_query", lambda *a, **kw: "compact")
    monkeypatch.setattr(wiki, "cirrus_quoted_query", lambda *a, **kw: "quoted")
    monkeypatch.setattr(wiki, "cirrus_relaxed_query", lambda *a, **kw: "relaxed")
    clean, links = Mock(wraps=wiki._clean_body), Mock(wraps=wiki._body_links)
    focus = Mock(wraps=content.focus_with_coverage)
    monkeypatch.setattr(wiki, "_clean_body", clean)
    monkeypatch.setattr(wiki, "_body_links", links)
    monkeypatch.setattr(content, "focus_with_coverage", focus)
    rows = asyncio.run(wiki.search_wikipedia(None, "Mercury expedition first landing site", "Mercury", 500, include_links=graph))
    assert len(rows) == 1 and len(aliases) == 2 and set(rows[0]["wiki_aliases"]) == set(aliases)
    assert clean.call_count == focus.call_count == 1 and links.call_count == int(graph)
    assert bool(rows[0]["_wiki_links"]) == graph


def test_wiki_does_not_conflate_distinct_revisions_or_focus():
    memo = {}
    for rev, focus in [(123, "crew"), (124, "crew"), (124, "island")]:
        rows = wiki._parse_pages(wiki_body("Alias", rev), "shared", 500, objectives={"Alias": focus}, revisions=memo)
        assert len(rows) == 1 and focus in rows[0]["excerpts"][0]
