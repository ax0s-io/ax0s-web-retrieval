"""Offline harness checks. No benchmark data, API keys or live requests required."""

import io
import json
import sys
from unittest.mock import Mock

import pytest
import run_track3 as track


@pytest.mark.parametrize(("letter", "support", "expected"), [
    ("Answers agree.\nA", "SUPPORTED", ("CORRECT", True)),
    ("A", "NOT_SUPPORTED", ("CORRECT", False)),
    ("B", None, ("INCORRECT", False)),
    ("C", None, ("NOT_ATTEMPTED", False)),
])
def test_grade(letter, support, expected):
    llm = Mock(side_effect=["orbit", letter, support])
    assert track.grade_one("simpleqa", "q", "g", "text", "grade", llm)[1:] == expected
    assert llm.call_count == (3 if support else 2)


@pytest.mark.parametrize("answers", [
    ["", "B"], ["orbit", ""], ["orbit", "A comparison"], ["orbit", "B\nA"],
    ["orbit", "A", ""], ["orbit", "A", "NOT SUPPORTED"], ["orbit", "A", "SUPPORTED?"],
])
def test_malformed_output_is_not_a_grade(answers):
    with pytest.raises(ValueError):
        track.grade_one("simpleqa", "q", "g", "text", "grade", Mock(side_effect=answers))


def test_haiku_request_omits_sampling_parameters(monkeypatch):
    response = {"stop_reason": "end_turn", "content": [{"type": "text", "text": "A"}]}
    post = Mock(return_value=io.BytesIO(json.dumps(response).encode()))
    monkeypatch.setattr(track.urllib.request, "urlopen", post)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "stub")
    assert track.make_llm_caller("anthropic", "claude-haiku-5-5")("grade") == "A"
    assert not {"temperature", "top_p", "top_k"}.intersection(json.loads(post.call_args.args[0].data))


@pytest.fixture
def checkpoint(tmp_path, monkeypatch):
    out = tmp_path / "run.jsonl"
    args = ["run_track3", "--out", str(out), "--dataset-dir", str(tmp_path), "--datasets", "simpleqa",
            "--search-workers", "1", "--grade-workers", "1", "--resume"]
    monkeypatch.setattr(sys, "argv", args)
    questions = [{"id": i, "problem": str(i), "gold": "g"} for i in range(4)]
    monkeypatch.setattr(track, "load_questions", lambda *a: questions)
    monkeypatch.setattr(track, "load_grader_template", lambda *a: "grade")
    report = Mock()
    monkeypatch.setattr(track, "print_report", report)
    return out, args, report


def test_failures_do_not_score_or_block_resume(checkpoint, monkeypatch):
    out, args, report = checkpoint
    ok = ({"outcome": "ok", "results": [{"title": "Evidence"}]}, .25)
    search = Mock(side_effect=[TimeoutError(), ({"outcome": "failed", "results": []}, 1.5), ok, ok])
    monkeypatch.setattr(track, "live_search", search)
    llm = Mock(side_effect=["orbit", "A", "unclear", "orbit", "B"])
    monkeypatch.setattr(track, "make_llm_caller", lambda *a: llm)
    with pytest.raises(SystemExit, match="incomplete"):
        track.main()
    report.assert_not_called()
    assert json.loads(out.read_text())["id"] == 3
    errors = [json.loads(line) for line in out.with_suffix(".errors.jsonl").read_text().splitlines()]
    errors.sort(key=lambda r: r["id"])  # Futures can finish in the same batch.
    assert [r["stage"] for r in errors] == ["search", "search", "grade"]
    assert errors[0]["search_s"] > 0 and errors[1]["search_s"] == 1.5
    assert llm.call_count == 5

    # Even an error sidecar has the right run ID and question IDs.
    output_index = args.index("--out") + 1
    args[output_index] = str(out.with_suffix(".errors.jsonl"))
    with pytest.raises(SystemExit, match="invalid checkpoint"):
        track.main()
    args[output_index] = str(out)
    report.assert_not_called()
    assert search.call_count == 4

    search.side_effect = [ok] * 3
    llm.side_effect = ["orbit", "C"] * 3
    track.main()
    assert search.call_count == 7
    assert len(report.call_args.args[1]) == 4
    args.extend(["--excerpt-chars", "999"])
    with pytest.raises(SystemExit, match="mismatch"):
        track.main()
    assert search.call_count == 7


@pytest.mark.parametrize(("field", "invalid"), [
    ("grade", None), ("grade", "unknown"), ("supported", None),
    ("supported", "False"), ("supported", True), ("error", "TimeoutError"),
    ("search_s", True),
])
def test_resume_rejects_incomplete_or_invalid_grade(checkpoint, monkeypatch, field, invalid):
    out, _, report = checkpoint
    search = Mock(return_value=({"outcome": "empty", "results": []}, .25))
    monkeypatch.setattr(track, "live_search", search)
    monkeypatch.setattr(track, "make_llm_caller", lambda *a: Mock(side_effect=["NOT FOUND", "C"] * 4))
    track.main()
    row = json.loads(out.read_text().splitlines()[0])
    if invalid is None:
        del row[field]
    else:
        row[field] = invalid
    out.write_text(json.dumps(row) + "\n")
    with pytest.raises(SystemExit, match="invalid checkpoint"):
        track.main()
    assert search.call_count == 4
    report.assert_called_once()


def test_resume_rejects_truncated_json(checkpoint, monkeypatch):
    out, _, report = checkpoint
    search = Mock(return_value=({"outcome": "empty", "results": []}, .25))
    monkeypatch.setattr(track, "live_search", search)
    monkeypatch.setattr(track, "make_llm_caller", lambda *a: Mock(side_effect=["NOT FOUND", "C"] * 4))
    track.main()
    out.write_text(out.read_text() + '{"dataset": "freshqa"\n')
    with pytest.raises(SystemExit, match="invalid checkpoint"):
        track.main()
    assert search.call_count == 4
    report.assert_called_once()
