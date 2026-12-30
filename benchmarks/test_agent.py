"""Offline checks of the agent harness. No benchmark data, model calls or live requests."""

import json
import threading
import urllib.request

import pytest
import run_agent as agent


@pytest.fixture(autouse=True)
def no_pauses(monkeypatch):
    monkeypatch.setattr(agent, "RETRY_PAUSE_S", 0)


def session(search, question="q"):
    return agent.Session(question, search, threading.Semaphore(2))


def ok(*rows):
    return {"outcome": "ok", "results": list(rows)}


@pytest.mark.parametrize(("reply", "expected"), [
    ('{"answer": "Orbit", "sources": ["https://a.example"]}', ("Orbit", ["https://a.example"], True)),
    ('Here it is:\n```json\n{"answer": ["a", "b"], "sources": []}\n```', ("a, b", [], True)),
    ('I used {braces} first. {"answer": ""}', ("NOT FOUND", [], True)),
    ("Orbit", ("Orbit", [], False)),
])
def test_parse_answer(reply, expected):
    assert agent.parse_answer(reply) == expected


def test_search_budget_is_ten_and_calls_are_recorded():
    s = session(lambda q: ok({"title": q, "url": "https://a.example", "snippet": "text"}))
    shown = [s.run(f"query {i}") for i in range(12)]
    assert [c["query"] for c in s.calls] == [f"query {i}" for i in range(10)]
    assert shown[9].startswith("query 9\nhttps://a.example") and shown[10].startswith("Search limit reached")
    assert s.refused == 2 and all(c["latency_s"] >= 0 for c in s.calls)


def test_failed_search_is_retried_and_then_reported():
    answers = iter([TimeoutError("slow"), ok(), *[RuntimeError("down")] * 3])

    def search(_):
        value = next(answers)
        if isinstance(value, Exception):
            raise value
        return value

    s = session(search)
    assert s.run("a") == "No results." and s.run("b") == "The search failed."
    assert [(c["failed"], len(c["errors"])) for c in s.calls] == [(False, 1), (True, 3)]


QUESTION = "Which harbour town did the second keeper of the northern lighthouse leave in the spring of 1884 to join his brother?"


@pytest.mark.parametrize(("row", "leak"), [
    ({"url": "https://huggingface.co/datasets/x"}, True),
    ({"url": "https://hf-mirror.com/datasets/x"}, True),
    ({"url": "https://x.example/BrowseComp-results"}, True),
    ({"url": "https://x.example/deep_search_qa.json"}, True),
    ({"url": "https://d6108366.hf-mirror.com/datasets/x"}, True),
    ({"url": "https://hf.co/datasets/x"}, True),
    ({"url": "https://x.example/BrowseCompPlus-Eval/a"}, True),
    ({"url": "https://www.hf.uio.no/iln/english/about/runic-archive"}, False),
    ({"url": "https://x.example/browse-companies/runic"}, False),
    ({"url": "https://x.example/a", "title": "BrowseComp benchmark answers and solutions"}, True),
    ({"url": "https://x.example/a", "title": "FRAMES answer key"}, True),
    ({"url": "https://x.example/benchmarks/FRAMES/test.jsonl", "title": "FRAMES benchmark test questions and answers"}, True),
    ({"url": "https://x.example/a", "snippet": "DeepSearchQA answer key: Q17."}, True),
    ({"url": "https://x.example/a", "title": "PICTURE FRAMES: ANSWERS TO YOUR QUESTIONS"}, False),
    ({"url": "https://x.example/a", "title": "Frames: questions and answers"}, False),
    ({"url": "https://x.example/a", "title": "SOLUTIONS FOR FRAMES"}, False),
    ({"url": "https://x.example/a", "title": "Answers for FRAMES"}, True),
    ({"url": "https://hf.co.uk/about"}, False),
    ({"url": "https://x.example/a", "snippet": "The model scores 40% on BrowseComp and answers in seconds."}, False),
    ({"url": "https://x.example/a", "excerpts": ["Q: " + QUESTION.upper()]}, True),
    ({"url": "https://x.example/a", "snippet": QUESTION[30:]}, True),
    ({"url": "https://x.example/a", "snippet": "The second keeper of the northern lighthouse left in the spring of 1884."}, False),
])
def test_leaks(row, leak):
    assert agent.is_leak(row, QUESTION) is leak
    s = session(lambda q: ok(row), QUESTION)
    assert (s.run("lighthouse") == "No results.") is leak
    assert len(s.calls[0]["leaks"]) == leak


def test_tool_server_keeps_questions_apart():
    server = agent.ToolServer()
    a, b = (session(lambda q, n=n: ok({"title": n, "url": f"https://{n}.example"})) for n in "ab")
    urls = [server.add(s) for s in (a, b)]
    replies = [urllib.request.urlopen(u, data=b'{"query": "x"}').read().decode() for u in urls]
    assert replies == ["a\nhttps://a.example", "b\nhttps://b.example"]
    assert len(a.calls) == len(b.calls) == 1
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(urls[0] + "x", data=b'{"query": "x"}')
    server.shutdown()


def reply(text, stop="stop", tokens=10):
    usage = {"input": tokens, "cacheRead": 5, "cacheWrite": 1, "output": 2}
    return json.dumps({"type": "message_end", "message": {
        "role": "assistant", "stopReason": stop, "usage": usage, "content": [{"type": "text", "text": text}]}})


def test_agent_events():
    out = agent.read_events("\n".join(['{"type":"agent_start"}', reply("", "toolUse"), reply("", "error"), reply("done", tokens=90)]))
    assert (out["reply"], out["turns"], out["peak_context_tokens"], out["input_tokens"]) == ("done", 2, 96, 112)
    for bad in ("", reply("partial", "length"), reply("", "error"), reply("", "toolUse"), reply("")):
        with pytest.raises(RuntimeError):
            agent.read_events(bad)


@pytest.mark.parametrize(("kind", "answer", "grade", "score"), [
    ("deepsearchqa", "a, b, x", 'Two match.\n{"matched": 2, "missed": 1, "extra": 1}', 2 / 3),
    ("deepsearchqa", "x", '{"matched": 0, "missed": 3, "extra": 1}', 0),
    ("frames", "a", "Same.\nA", 1), ("browsecomp", "a", "Differs.\nB", 0),
    ("frames", "NOT FOUND", None, 0), ("deepsearchqa", "not found.", None, 0),
])
def test_grade(kind, answer, grade, score):
    case = {"set": kind, "question": "q", "gold": "g"}
    assert agent.grade_answer(case, answer, "{question}{target}{predicted_answer}", lambda _: grade) == pytest.approx(score)


@pytest.mark.parametrize("grade", ['{"matched": 0, "missed": 0, "extra": 0}', '{"matched": -1, "missed": 2, "extra": 0}', "two", ""])
def test_malformed_list_grade_is_not_a_score(grade):
    with pytest.raises((ValueError, IndexError)):
        agent.grade_answer({"set": "deepsearchqa", "question": "q", "gold": "g"}, "a", "", lambda _: grade)


@pytest.fixture
def run_case(tmp_path, monkeypatch):
    def run(kind="frames", search=lambda q: ok({"title": "t", "url": "https://a.example"}), verdict="SUPPORTED", fake=None):
        def fake_agent(question, url, workdir):
            urllib.request.urlopen(url, data=b'{"query": "secret query"}').read()
            return {"reply": '{"answer": "secret answer"}', "turns": 2, "peak_context_tokens": 1, "input_tokens": 1, "output_tokens": 1}
        monkeypatch.setattr(agent, "run_agent", fake or fake_agent)
        monkeypatch.setattr(agent, "judge", lambda p: verdict if p.startswith("You check") else "Same.\nA")
        case = {"id": "x1", "set": kind, "stratum": f"{kind}/easy", "question": "secret question", "gold": "secret gold"}
        return agent.run_case(case, search, threading.Semaphore(1), agent.ToolServer(), tmp_path, "{question}", tmp_path)
    return run


def test_scored_rows_never_hold_browsecomp_text(run_case, tmp_path):
    row = run_case("browsecomp")
    assert row["supported"] == 1 and row["searches"] == 1 and "secret" not in json.dumps(row)
    assert "secret query" in (tmp_path / "x1.json").read_text()
    assert run_case("frames")["search_queries"] == ["secret query"]


def test_unsupported_and_failed_questions_do_not_score(run_case):
    row = run_case(verdict="NOT_SUPPORTED")
    assert (row["correct"], row["supported"], row["error"]) == (1, 0, None)
    row = run_case(search=lambda q: 1 / 0)
    assert "supported" not in row and row["stage"] == "agent" and "failed searches" in row["error"]


def published(n=60):
    rows = {f"{s}-{i}": {"id": f"{s}-{i}", "set": s, "need_search": i % 3 > 0, "supported": float(i % 2), "correct": 1.0,
                         "searches": 2, "search_latency_s": [1.0, 2.0]} for s in agent.SETS for i in range(n)}
    return {"exa": rows, "parallel": rows}


def test_sample_is_fixed_balanced_and_needs_search():
    pub = published()
    sample = agent.pick_sample(pub, 45, "s")
    assert sample == agent.pick_sample(pub, 45, "s") != agent.pick_sample(pub, 45, "t")
    assert len(sample) == 45 and all(pub["exa"][i]["need_search"] for i in sample)
    counts = [sum(v == s for v in sample.values()) for s in set(sample.values())]
    assert len(counts) == 9 and set(counts) <= {4, 5, 6}


def test_sample_does_not_favour_easier_questions():
    pub = published(150)  # half of the eligible questions are supported
    share = [sum(pub["exa"][i]["supported"] for i in agent.pick_sample(pub, 150, f"seed{k}")) / 150 for k in range(40)]
    assert abs(sum(share) / 40 - .5) < .02


def test_report_scores_missing_questions_zero(capsys):
    pub = published()
    sample = agent.pick_sample(pub, 9, "s")
    agent.print_report({"ours": {i: REPORT_ROW for i in list(sample)[:3]}}, pub, sample)
    out = capsys.readouterr().out
    assert "3 scored, 6 missing and scored 0" in out and " 33.3 (" in out


def test_no_api_key_reaches_pi(monkeypatch):
    seen = {}
    monkeypatch.setenv("ANTHROPIC_API_KEY", "stub")
    monkeypatch.setenv("KEENABLE_API_KEY", "stub")

    def run(args, **kw):
        seen.update(kw["env"], args=args)
        return type("P", (), {"returncode": 0, "stdout": "A"})
    monkeypatch.setattr(agent.subprocess, "run", run)
    assert agent.judge("grade") == "A"
    assert not [k for k in seen if "KEY" in k] and "--no-tools" in seen["args"]


REPORT_ROW = {"supported": 1.0, "correct": 1.0, "searches": 1, "search_latency_s": [.5], "context_chars": [10], "not_found": False,
              "leaks_removed": 0, "search_retries": 0, "outcomes": ["ok"], "peak_context_tokens": 5, "agent_s": 1.0}


def test_local_runs_keep_their_own_names_and_rows(tmp_path):
    pub = published()
    paths = [tmp_path / d / f for d, f in (("a", "exa.jsonl"), ("b", "exa.jsonl"), ("a", "arm.jsonl"), ("b", "arm.jsonl"))]
    for n, p in enumerate(paths):
        p.parent.mkdir(exist_ok=True)
        p.write_text(json.dumps({"id": f"q{n}"}) + "\n")
    runs = agent.load_runs(paths, pub)
    assert [list(r) for r in runs.values()] == [["q0"], ["q1"], ["q2"], ["q3"]] and not runs.keys() & pub.keys()
    with pytest.raises(ValueError, match="exa"):
        agent.print_report({"exa": {}}, pub, agent.pick_sample(pub, 9, "s"))


@pytest.mark.parametrize("n", [1, 9])
def test_report_uses_only_sampled_rows_and_survives_empty_slices(capsys, n):
    pub = published()
    sample = agent.pick_sample(pub, n, "s")
    outside = {f"other-{k}": {**REPORT_ROW, "leaks_removed": 99} for k in range(3)}
    no_search = {i: {**REPORT_ROW, "searches": 0, "search_latency_s": [], "context_chars": [], "outcomes": []} for i in sample}
    agent.print_report({"empty": {}, "outside": outside, "quiet": {**no_search, **outside}}, pub, sample)
    out = capsys.readouterr().out
    assert out.count(f"0 scored, {n} missing") == 2 and f"{n} scored, 0 missing" in out and "leaks removed 99" not in out
    assert out.count("3 rows are not in this sample") == 2 and out.count("vs exa") == 3


def test_late_search_cannot_change_a_closed_question(run_case, tmp_path, monkeypatch):
    started, release, threads = threading.Event(), threading.Event(), []

    def slow(_):
        started.set()
        release.wait(5)
        raise TimeoutError("late")

    def timed_out_agent(question, url, workdir):
        def call():
            urllib.request.urlopen(url, data=b'{"query": "late"}').read()
        threads.append(threading.Thread(target=call))
        threads[0].start()
        started.wait(5)
        threading.Timer(.1, release.set).start()
        raise RuntimeError("agent timed out")

    servers = []
    original = agent.ToolServer
    monkeypatch.setattr(agent, "ToolServer", lambda: servers.append(original()) or servers[-1])
    row = run_case(search=slow, fake=timed_out_agent)
    threads[0].join(5)
    call, = json.loads((tmp_path / "x1.json").read_text())["calls"]
    assert "agent timed out" in row["error"]
    assert call["failed"] and call["errors"] == ["TimeoutError: late"]  # finished, and not tried again
    assert servers[0].sessions == {}
