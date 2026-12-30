"""Offline checks of the end-to-end harness. No benchmark data, model calls or live requests."""

import json
from types import SimpleNamespace

import e2e_tools as tools
import pytest
import run_e2e as e2e

PROBLEM = "Which harbour town did the second keeper of the northern lighthouse leave in the spring of 1884 to join his brother?"
Q = {"id": "q1", "set": "s", "problem": PROBLEM, "answer": "Port Example", "type": "single"}
ARM = {**e2e.ARM, "url": "http://gateway.example", "hook": None}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    monkeypatch.setattr(tools, "RETRY_PAUSE_S", 0)
    monkeypatch.setattr(tools, "get_json", lambda *a, **k: pytest.fail("live request"))


def session(tmp_path, monkeypatch=None, reply=None, replay=False, budget=20, **arm):
    guard = tools.Guard([], 300, 0, 100)
    if reply:
        monkeypatch.setattr(tools, "get_json", reply)
    return tools.Session(Q, 0, {**ARM, **arm}, budget, tools.Tape(tmp_path / "tape.jsonl", replay), guard)


def found(*rows):
    return lambda url, body, **k: {"queries": [{"query": q, "outcome": "ok", "results": list(rows)} for q in body["queries"]]}


@pytest.mark.parametrize(("url", "text", "leak"), [
    ("https://a.example/x", "A page that links to https://huggingface.co/some/model", False),
    ("https://proxy.example/?u=https%253A%252F%252Fhuggingface.co%252Fdatasets", "", True),
    ("https://a.example/x", "Scores on BrowseComp and DeepSearchQA", True),
    ("https://a.example/x", "We browse companies by sector", False),
    ("https://a.example/browsecompanies", "", False),
    ("https://www.hf.uio.no/iln/english", "", False),
    ("https://hf-mirror.com/datasets/x", "", True),
    ("https://a.example/x", "Quiz: which harbour town did the second keeper of the northern lighthouse leave in the spring of 1884?", True),
    ("https://a.example/x", "The second keeper of the northern lighthouse left Port Example.", False),
])
def test_leaks(url, text, leak):
    assert tools.leaks(PROBLEM, url, text) is leak


def test_a_replay_serves_recordings_refilters_and_never_goes_live(tmp_path, monkeypatch):
    rows = {"url": "https://a.example/", "title": "A", "excerpts": ["Port Example"]}, {"url": "https://a.example/browsecomp", "title": "B"}
    live = session(tmp_path, monkeypatch, found(*rows))
    shown = live.run("web_search", {"query": "keeper"})["text"]
    assert "Port Example" in shown and "browsecomp" not in shown and live.calls[0]["leaks"] == ["https://a.example/browsecomp"]
    assert live.run("web_search", {"query": "keeper"})["text"] == shown and live.guard.sent == 1  # shared within a question

    monkeypatch.setattr(tools, "get_json", lambda *a, **k: pytest.fail("live request"))
    again = session(tmp_path, replay=True, format="json")
    assert json.loads(again.run("web_search", {"query": "keeper"})["text"])[0]["results"][0]["url"] == "https://a.example/"
    again.run("web_search", {"query": "other"})
    assert "REPLAY MISS" in str(again.error) and again.guard.sent == 0


def test_the_budget_ends_the_tools(tmp_path, monkeypatch):
    s = session(tmp_path, monkeypatch, found(), budget=2)
    assert [s.run("web_search", {"query": str(i)})["done"] for i in range(3)] == [False, True, True]
    assert len(s.calls) == 2


def test_guard_uses_the_lowest_count_that_has_not_reset_and_stops_at_the_limit(monkeypatch):
    stats = {"http://hub/v1/stats": (900, "2999-01-01T00:00:00+00:00"), "http://mine/v1/stats": (310, "2999-01-01T00:00:00+00:00"),
             "http://old/v1/stats": (5, "2020-01-01T00:00:00+00:00")}
    monkeypatch.setattr(tools, "get_json", lambda url, **k: {"keenable_requests": dict(zip(("quota_remaining", "quota_reset_at"), stats[url]))})
    guard = tools.Guard(["http://hub", "http://mine", "http://old"], 300, 0, 10)
    assert guard.remaining() == 310
    guard.acquire(10)
    with pytest.raises(tools.Stop):
        guard.acquire(1)
    waits = []
    low = tools.Guard(["http://mine"], 309, 0, 10)
    monkeypatch.setattr(low.stop, "wait", lambda s: waits.append(s) or low.stop.set())
    with pytest.raises(tools.Stop):
        low.acquire(3)
    assert waits == [30] and low.sent == 0


def verdict(monkeypatch, *replies):
    left = list(replies)
    monkeypatch.setattr(e2e, "judge", lambda run, prompt: (left.pop(0), "judge"))
    return SimpleNamespace(items={})


def test_scores_and_labels(monkeypatch):
    one = {"items": [{"item": "Port Example", "given": True}], "extra": []}
    assert e2e.grade(verdict(monkeypatch, one), Q, "...\n**Final answer:** Port Example")["score"] == 1
    assert e2e.grade(verdict(monkeypatch, {**one, "extra": ["Other"]}), Q, "x")["score"] == 0
    many = {**Q, "answer": ["Ann Lee", "42", "Bo"], "type": "set"}
    run = verdict(monkeypatch, {"items": [{"item": "a", "given": True}, {"item": "b", "given": False}, {"item": "c", "given": False}], "extra": ["Cy"]})
    g = e2e.grade(run, many, "x")
    assert g["score"] == 0.4 and g["missing"] == ["42", "Bo"]

    ok, calls = {"fault": None}, [{"tool": "web_search", "ok": True, "shown": "Ann Lee, aged 42, met Bo"}]
    quoted, invented = {"shown": True, "quote": "aged 42"}, {"shown": True, "quote": "never on the page"}
    settle = lambda *items, c=calls, missing=("42", "Bo"): e2e.label(verdict(monkeypatch, {"items": list(items)}), many, ok, c, {**g, "missing": list(missing)})
    assert settle(quoted, quoted) == {"label": "shown_missed", "how": "model", "never_shown": 0, "shown_missed": 2}
    assert settle(quoted, invented)["label"] == "never_shown"
    assert settle(missing=["Ann Lee"])["how"] == "text"
    assert settle(invented, invented, c=[{**calls[0], "ok": False}])["label"] == "tool_error"
    assert e2e.label(None, many, ok, [], g)["label"] == "no_search"
    assert e2e.label(None, many, {"fault": "timeout"}, calls, g)["label"] == "run_failed"
