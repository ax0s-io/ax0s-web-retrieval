import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from retrieval import keenable, scholar
from retrieval.config import Settings


def _item(rank, snippet=None, **fields):
    if snippet is None:
        snippet = f"Archive {rank} records event {rank} at venue {rank} in district {rank} of the city."
    return {"url": f"https://archive.example/{rank}", "title": str(rank), "snippet": snippet, **fields}


def _client():
    return keenable.KeenableSearch(Settings(egress_proxy="", keenable_api_key="test-key", keenable_mode="pro"))


def _search(query, primary, rescue=(), **kwargs):
    requests = []

    async def post(url, payload, headers, **options):
        requests.append(payload)
        items = primary if len(requests) == 1 else rescue
        return httpx.Response(200, json={"results": items}), []

    async def run():
        engine = _client()
        engine._post_once = post
        try:
            rows, errors = await engine.search(query, max_results=20, excerpts=True, **kwargs)
            assert not errors
            return rows, requests
        finally:
            await engine.close()

    return asyncio.run(run())


@pytest.mark.parametrize("window", [10, 9, None])
def test_rescue_and_stub_demotion_use_visible_window(window):
    items = [_item(i) for i in range(1, 16)]
    items[1]["snippet"] = ""
    rescue = [
        _item(i, f"Report {i} describes a major coastal flood and documents the effect on the port and its residents.")
        for i in range(16, 19)
    ]
    rows, calls = _search('history of the “great flood” at sea', items, rescue, visible_results=window)
    assert calls[0]["max_results"] == 15
    assert [(c["query"], c["mode"]) for c in calls[1:]] == [("history of the great flood at sea", "realtime")]
    take = (window or 10) - 7
    assert [int(r["title"]) for r in rows] == [1, *range(3, 9), *range(16, 16 + take), *range(9, 16), 2]


def test_sparse_primary_stubs_stay_behind_rescue_hits():
    rows, _ = _search(
        "history of the ‘great flood’ at sea", [_item(1, ""), _item(2)], [_item(3, "Flood accounts " * 10)],
    )
    assert [row["title"] for row in rows] == ["2", "3", "1"]


def test_phrase_only_in_hidden_copy_does_not_suppress_rescue():
    items = [_item(i) for i in range(1, 16)]
    items[-1] = _item(15, items[0]["snippet"], title="Great Flood")
    rows, calls = _search('history of the "great flood" at sea', items, [_item(16, "Flood accounts " * 10)])
    assert len(calls) == 2
    assert rows[7]["title"] == "16"
    assert rows[-1]["title"] == "Great Flood"


def test_punctuation_and_spacing_do_not_trigger_unneeded_rescue():
    items = [_item(i) for i in range(1, 16)]
    items[0]["title"] = "The King’s   Landing—harbour"
    _, calls = _search('history of “King\'s Landing harbour” in winter', items)
    assert len(calls) == 1


def test_syndication_demotes_only_the_copy_even_with_strong_tail_clues():
    items = [_item(i) for i in range(1, 16)]
    report = "The theater reopened its doors after years of repairs and the actors returned to the stage on Friday evening."
    items[0] = _item(1, report)
    items[8] = _item(9, "Local news: " + report)
    items[10] = _item(11, "Jack Nicholson accepted an award at the annual ceremony.")
    items[11] = _item(12, "A profile of Jack Nicholson includes a list of film credits and other work.")
    items[12] = _item(13, "The organizers published the complete roster for 1997.")
    rows, calls = _search("Which actors joined Jack Nicholson in 1997?", items, visible_results=10)
    assert len(calls) == 1
    assert [int(r["title"]) for r in rows] == [*range(1, 9), *range(10, 16), 9]


def test_syndicated_copy_inside_head_yields_to_an_independent_source():
    items = [_item(i) for i in range(1, 16)]
    items[3]["snippet"] = items[0]["snippet"].upper()
    rows, _ = _search("archive records", items)
    assert [int(r["title"]) for r in rows] == [1, 2, 3, *range(5, 16), 4]


def test_canonical_duplicates_are_removed_and_copies_and_empty_rows_demoted():
    items = [_item(i) for i in range(1, 10)]
    items[1]["url"] = "http://www.archive.example/1/#section"
    items[2]["snippet"] = items[0]["snippet"]
    items[3]["snippet"] = ""
    items[5]["snippet"] = items[4]["snippet"].upper()
    items[6]["snippet"] = "   "
    rows, _ = _search("archive records", items)
    assert [int(r["title"]) for r in rows] == [1, 5, 8, 9, 3, 6, 4, 7]


@pytest.mark.parametrize("window", [10, 9, 6, 3])
def test_hidden_joint_quote_match_does_not_move_up_or_trigger_rescue(window):
    items = [_item(i) for i in range(1, 16)]
    items[0] = _item(1, "Albion won the cup.", title="Red Harbour")
    items[7] = _item(8, "Red Harbour also hosts rallies.")
    items[14] = _item(15, "The Albion club met at Red Harbour in 1992.")
    rows, calls = _search('"Albion" "Red Harbour" 1992', items, visible_results=window)
    assert len(calls) == 1
    assert [r["url"] for r in rows] == [i["url"] for i in items]


def test_joint_rare_terms_identifier_and_year_preserve_neural_order():
    items = [_item(i) for i in range(1, 16)]
    for i, clue in enumerate(("isotope", "heliostat", "PX7", "1972")):
        items[i]["snippet"] = f"Index entry for {clue}."
    items[10]["snippet"] = "The PX7 model shipped in 1972."
    items[14]["snippet"] = "The 1972 PX7 heliostat used a rare isotope."
    rows, calls = _search("isotope heliostat PX7 1972", items)
    assert len(calls) == 1
    assert [int(r["title"]) for r in rows] == list(range(1, 16))


@pytest.mark.parametrize("host", ["en.wikipedia.org", "commons.wikimedia.org"])
def test_short_wiki_articles_with_shared_boilerplate_remain_in_place(host):
    items = [
        dict(_item(i), url=f"https://{host}/wiki/{i}", snippet=_item(1)["snippet"])
        for i in (1, 2)
    ]
    rows, _ = _search("archive records", [*items, _item(3)])
    assert [r["title"] for r in rows] == ["1", "2", "3"]


@pytest.mark.parametrize("query", [
    '“Albion” "Milan" "ALBION!"',
    "'Albion' 'Milan' cup final report",
    '"Albion" "Milan" cup final report',
    '"Red Harbour" "RED-HARBOUR" cup final report',
])
@pytest.mark.parametrize("count", [0, 1, 5])
def test_multi_quote_misses_never_issue_an_unquoted_request(query, count):
    items = [_item(i) for i in range(count)]
    rows, calls = _search(query, items, [_item(16, "Albion played Milan in the cup final. " * 4)])
    assert [(c["query"], c["mode"]) for c in calls] == [(query, "pro")]
    assert len(rows) == count


@pytest.mark.parametrize("query", ['"Milan" "Albion"', '"Milan" "Albion" "Madrid"'])
def test_sparse_joint_match_prevents_rescue(query):
    rows, calls = _search(query, [_item(1, "Albion defeated Milan in the cup final.")])
    assert len(rows) == len(calls) == 1


@pytest.mark.parametrize(("query", "count", "allowed", "expect_rescue"), [
    ('"Red Harbour" cup results', 1, True, False),
    ('"Red Harbour" cup final results', 4, True, True),
    ('"Red Harbour" cup final results', 5, True, False),
    ('"Red Harbour" cup final results', 4, False, False),
])
def test_single_quote_rescue_with_a_visible_match(query, count, allowed, expect_rescue):
    items = [_item(i) for i in range(count)]
    items[0]["snippet"] = "Red Harbour is on the coast."
    _, calls = _search(query, items, allow_rescue=allowed)
    assert [c["mode"] for c in calls] == (["pro", "realtime"] if expect_rescue else ["pro"])


def test_escalation_appends_first_two_independent_realtime_rows_after_all_independent_pro_rows():
    pro = [_item(i) for i in range(1, 16)]
    pro[0]["snippet"] = "Cypress Harbour open days attract crowds."
    pro[2]["snippet"] = pro[1]["snippet"]
    pro[4]["snippet"] = ""
    realtime = [
        _item(20, "A weak result."),
        _item(21, ""),
        _item(22, pro[1]["snippet"]),
        _item(23, "Cypress Harbour was open to the public.", url="https://www.archive.example/1/"),
        _item(24, "Cypress weather forecast."),
        _item(27, "The district gazette."),
        _item(25, "Cypress Harbour held its open house in 1982."),
        _item(26, "The original Cypress Harbour pier opened on Friday."),
    ]
    rows, calls = _search("When did Cypress Harbour open?", realtime, pro, mode="auto")
    assert [c["mode"] for c in calls] == ["realtime", "pro"]
    assert [int(r["title"]) for r in rows] == [1, 2, 4, *range(6, 16), 20, 24, 3, 5]


def test_escalation_keeps_pro_order_when_realtime_has_no_better_evidence():
    realtime = [_item(20, "Cypress forecast."), _item(21, ""), _item(22, "Cypress Harbour open days in district 8.")]
    pro = [_item(i, f"Cypress Harbour open days in district {i}.") for i in range(1, 16)]
    rows, calls = _search("When did Cypress Harbour open?", realtime, pro, mode="auto")
    assert [c["mode"] for c in calls] == ["realtime", "pro"]
    assert [r["title"] for r in rows] == [*map(str, range(1, 16)), "20"]


def test_auto_disables_escalation_along_with_rescue():
    rows, calls = _search("When did Cypress Harbour open?", [_item(1)], [_item(2)], mode="auto", allow_rescue=False)
    assert [c["mode"] for c in calls] == ["realtime"]
    assert [r["title"] for r in rows] == ["1"]


def test_retain_distinct_facts_from_either_field_without_repeating_sentences():
    lead = "The ferry opened a new route to the islands and resumed daily sailings."
    snippet = lead + " Passenger numbers grew throughout the summer." * 10
    fact = "The first captain was Alice Liu in 1987."
    rows, _ = _search("ferry", [
        _item(1, snippet, description=lead + " " + fact),
        _item(2, "Traffic fell after midnight.", description=lead),
        _item(3, lead, description=lead.upper()),
    ])
    first, second, third = sorted(rows, key=lambda r: r["title"])
    for text in (first["snippet"], first["excerpts"][0]):
        assert text.count(lead) == 1 and text.endswith(fact)
    assert len(first["snippet"]) <= 400
    assert second["snippet"].startswith(lead) and second["snippet"].endswith("Traffic fell after midnight.")
    assert third["snippet"] == lead


def test_slow_multi_quote_pro_still_hedges_with_the_original_query(monkeypatch):
    monkeypatch.setattr(keenable, "HEDGE_PRO_AFTER_S", 0)
    query = '"Red Harbour" "Milan" cup final report'
    calls = []

    async def post(url, payload, headers, **kwargs):
        calls.append((payload["mode"], payload["query"]))
        if payload["mode"] == "pro":
            await asyncio.Future()
        return httpx.Response(200, json={"results": [_item(1)]}), []

    async def run():
        engine = _client()
        engine._post_once = post
        try:
            return await asyncio.wait_for(engine.search(query), 1)
        finally:
            await engine.close()

    rows, errors = asyncio.run(run())
    assert not errors and [r["title"] for r in rows] == ["1"]
    assert calls == [("pro", query), ("realtime", query)]


def test_cancellation_during_initial_wait_joins_pro(monkeypatch):
    monkeypatch.setattr(keenable, "HEDGE_PRO_AFTER_S", 60.0)

    async def run():
        started = asyncio.Event()
        cleaned_up = asyncio.Event()

        async def post(url, payload, headers, **kwargs):
            assert payload["mode"] == "pro"
            started.set()
            try:
                await asyncio.Future()
            finally:
                await asyncio.sleep(0)
                cleaned_up.set()

        engine = _client()
        engine._post_once = post
        try:
            search = asyncio.create_task(engine.search("archive", mode="pro"))
            await asyncio.wait_for(started.wait(), 1)
            search.cancel()
            with pytest.raises(asyncio.CancelledError):
                await search
            assert cleaned_up.is_set()
        finally:
            await engine.close()

    asyncio.run(run())


def test_pmc_search_id_is_not_query_evidence():
    response = SimpleNamespace(status=200, body=b'{"esearchresult":{"idlist":["12345"]}}')
    fetcher = SimpleNamespace(get=AsyncMock(return_value=response))
    rows = asyncio.run(scholar.search_scholarly(fetcher, "pediatric cardiology outcomes", ""))
    assert rows == []


def test_pmc_summaries_are_batched_filtered_and_scored_on_real_evidence():
    async def get(url, **kwargs):
        if url.startswith(scholar.PMC_ESEARCH_API):
            data = {"esearchresult": {"idlist": ["PMC123", "124", "125"]}}
        elif url.startswith(scholar.PMC_ESUMMARY_API):
            data = {"result": {
                "123": {"title": "Pediatric cardiology", "authors": [{"name": "Lee M"}],
                        "fulljournalname": "Heart Medicine", "pubdate": "2022"},
                "124": {"title": "Pediatric cardiology", "abstract": "Outcomes improved in follow-up."},
                "125": {"title": "Pediatric cardiology outcomes", "summary": "   "},
            }}
        elif url.startswith(scholar.OPENALEX_API):
            data = {"results": [{"title": "Pediatric cardiology", "id": "https://example.org/oa"}]}
        else:
            data = {"message": {"items": [{"title": ["Pediatric cardiology"], "DOI": "10.1000/blank"}]}}
        return SimpleNamespace(status=200, body=json.dumps(data).encode())

    fetcher = SimpleNamespace(get=AsyncMock(side_effect=get))
    q = "pediatric cardiology outcomes"
    rows = asyncio.run(scholar.search_scholarly(fetcher, q, ""))
    assert fetcher.get.await_count == 4
    assert [r["snippet"] for r in rows] == ["Outcomes improved in follow-up.", "Lee M | Heart Medicine | 2022"]
    assert rows[0]["excerpts"] == [rows[0]["snippet"]]
    assert rows[1]["url"].endswith("/PMC123/") and rows[1]["_cov"] == 0.6667
    assert all(q not in r["snippet"].casefold() for r in rows)
