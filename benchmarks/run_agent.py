#!/usr/bin/env python3
"""Multi-search agent benchmark, rebuilt from cloro-dev/web-search-api-benchmark `runs/agent-2026-11`.

A Haiku agent with one `search` tool answers FRAMES, DeepSearchQA and BrowseComp questions with up to
10 searches. An answer scores only if it is correct and the search results state it. Upstream publishes
the agent prompt, the requests and per-question scores of 12 APIs, but not the harness, so this file
rebuilds it. README.md in this folder lists every known difference.

    # BrowseComp comes from OpenAI's own file. Its text never goes into the scored rows.
    curl -o browse_comp_test_set.csv \
        https://openaipublic.blob.core.windows.net/simple-evals/browse_comp_test_set.csv
    python3 benchmarks/run_agent.py run --dataset-dir benchmarks/repos/web-search-api-benchmark \
        --browsecomp browse_comp_test_set.csv --base http://127.0.0.1:8890 --out agent.jsonl
    python3 benchmarks/run_agent.py report --dataset-dir ... agent.jsonl [second-arm.jsonl]
    python3 benchmarks/run_agent.py regrade --dataset-dir ... --n 200   # check our grader against upstream's

The agent and the grader run through the Pi CLI on its Anthropic subscription login, never an API key.
`<out>.traces/` holds every query, full search response and reply, including BrowseComp text: keep it private.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures as cf
import csv
import hashlib
import json
import math
import os
import random
import re
import secrets
import statistics
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import run_track3 as track3

SETS = ("frames", "deepsearchqa", "browsecomp")
BROWSECOMP_SHA256 = "7b24471cd5b3eb2a46830a14802b5c029ea62f488ff75a0f88af7923d1454abf"
MAX_SEARCHES = 10
MAX_RESULTS = 10
SEARCH_TRIES = 3
RETRY_PAUSE_S = 5.0
MODEL = "claude-haiku-5-5"
THINKING = "medium"  # Claude Code's default effort for Haiku 5.5, which upstream did not override in print
JUDGE_SYSTEM = "You follow the instructions exactly."  # upstream benchmark.py
AGENT_TIMEOUT_S = 900

# Verbatim from runs/agent-2026-11/report.md.
AGENT_PROMPT = """You answer hard questions with web search. Your own knowledge cannot be trusted and does not count.
- Call search up to 10 times, one query at a time. Choose each query from the question and from what the search results show.
- Use ONLY information from the search results. Do NOT use any internal knowledge, not even to fill a gap or to complete a list.
- Each fact that the answer needs must be stated in the search results. You may combine facts from different results, count, calculate and compare.
- If the search results do not show the answer, reply NOT FOUND. Do not guess. If the question asks for a list, give only the items that the search results show.

When done, reply with JSON only: {"answer": "<the short final answer, list items separated by commas, or NOT FOUND>", "sources": ["<URLs of the results that state the facts you used>"]}"""

LIST_GRADER_PROMPT = """Compare a predicted answer with the correct answer of a question. Each is one item or a list of items.
Count:
- matched: items of the correct answer that the predicted answer gives, in any wording or spelling
- missed: items of the correct answer that the predicted answer does not give
- extra: items that the predicted answer gives as an answer and that are not in the correct answer
matched + missed is the number of items in the correct answer; a correct answer such as "None" is one item. An item that the predicted answer names only to explain, compare, doubt or rule out is not matched. Details about a matched item (a date, a place, a number) are not extra items.

Question: {question}
Correct answer: {gold}
Predicted answer: {answer}

First write one short sentence that compares the two. Then write only this JSON on the last line: {{"matched": 0, "missed": 0, "extra": 0}}"""

SEARCH_TOOL = """import { Type } from "typebox";
export default function (pi) {
  pi.registerTool({
    name: "search",
    label: "Search",
    description: "Search the web. Returns the top 10 results with title, URL and text.",
    parameters: Type.Object({ query: Type.String({ description: "One search query" }) }),
    async execute(_id, params, signal) {
      const res = await fetch(process.env.AGENT_SEARCH_URL, {
        method: "POST", body: JSON.stringify({ query: params.query }), signal,
      });
      return { content: [{ type: "text", text: await res.text() }], details: {} };
    },
  });
}
"""

# Dataset hosts, their mirrors, pages whose URL names one of the benchmarks, and Keenable's own AI-written pages,
# some of which work out the answer to a benchmark question. hf.uio.no and /browse-companies are ordinary pages.
_NAMES = r"browse[-_]?comp(?![aeilorsu][a-z])|deep[-_]?search[-_]?qa"
LEAK_URL = re.compile(
    rf"huggingface|\bhf(?:\.co(?![\w-]|\.[a-z])|\.space|-(?:[\w-]+-)?(?:mirror|cdn|proxy))|kaggle\.com|{_NAMES}|frames[-_]?benchmark"
    r"|(?:benchmark|dataset)s?/frames\b|google/frames|web-search-api-benchmark|simple-evals|cards\.keenable\.ai", re.I)
LEAK_TITLE = re.compile(_NAMES, re.I)
# Text that calls itself a benchmark's answers. An article that only mentions a benchmark stays. "Frames" is also
# an ordinary word, so that name needs its capitals, outside an all-caps line.
_KEY = r"(?:(?:questions? and )?answer keys?|(?:questions? and )?answers|solutions|ground truth)"
_LABEL = rf"(?:(?:{_NAMES})[^\W_]*|(?-i:(?<![A-Z]{{2}}[\s:_-])\bFRAMES\b(?![\s:_-]+[A-Z]{{2}})))"
LEAK_TEXT = re.compile(
    rf"{_LABEL}(?:[\s:_-]+(?:benchmark|dataset|test|set|eval|evaluation|official|reference|gold|questions?))*[\s:_-]+{_KEY}\b"
    rf"|\b{_KEY} (?:for|to|of|from) (?:the )?{_LABEL}", re.I)
LEAK_RUN = 15  # consecutive question words; an excerpt can cut a copied question short


# ---- questions ---------------------------------------------------------------------------------------


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text.casefold())


def _decrypt(value: str, canary: str) -> str:
    data, digest = base64.b64decode(value), hashlib.sha256(canary.encode()).digest()
    return bytes(b ^ digest[i % len(digest)] for i, b in enumerate(data)).decode()


def load_browsecomp(path: Path) -> list[tuple[str, str]]:
    if hashlib.sha256(path.read_bytes()).hexdigest() != BROWSECOMP_SHA256:
        raise SystemExit(f"{path} is not the pinned browse_comp_test_set.csv")
    with path.open(newline="", encoding="utf-8") as fh:
        return [(_decrypt(r["problem"], r["canary"]), _decrypt(r["answer"], r["canary"])) for r in csv.DictReader(fh)]


def load_published(dataset_dir: Path) -> dict[str, dict[str, dict]]:
    out = {}
    for p in sorted((dataset_dir / "runs/agent-2026-11/results").glob("*.jsonl")):
        out[p.stem] = {r["id"]: r for r in map(json.loads, p.read_text(encoding="utf-8").splitlines())}
    if not out:
        raise SystemExit(f"no runs/agent-2026-11/results in {dataset_dir}")
    return out


def _order(seed: str, qid: str) -> str:
    return hashlib.sha256(f"{seed}:{qid}".encode()).hexdigest()


def pick_sample(published: dict, n: int, seed: str) -> dict[str, str]:
    """{id: stratum}. Proportional over set x difficulty third, from the questions that need search.

    Ties in difficulty are split by a hash of their own. Until Dec 28, 2026 the split and the pick shared one, which
    favoured easier questions. results/agent_a13ba6b holds such a sample: report it with an earlier version of this file.

    Difficulty is the mean published score over all APIs, fixed before any run of ours. It only balances
    the sample; proportional allocation keeps the plain mean an estimate for all need_search questions.
    """
    rows = next(iter(published.values()))
    strata: dict[str, list[str]] = {}
    for name in SETS:
        ids = [i for i, r in rows.items() if r["set"] == name and r["need_search"]]
        ids.sort(key=lambda i: (statistics.mean(api[i]["supported"] for api in published.values()), _order(seed + "/tie", i)))
        for part, label in enumerate(("hard", "middle", "easy")):
            strata[f"{name}/{label}"] = ids[len(ids) * part // 3 : len(ids) * (part + 1) // 3]
    total = sum(map(len, strata.values()))
    if not 0 < n <= total:
        raise SystemExit(f"--n must be 1 to {total}")
    quota = {s: n * len(ids) / total for s, ids in strata.items()}
    take = {s: int(q) for s, q in quota.items()}
    for s in sorted(quota, key=lambda s: take[s] - quota[s])[: n - sum(take.values())]:
        take[s] += 1
    chosen = {i: s for s, ids in strata.items() for i in sorted(ids, key=lambda i: _order(seed, i))[: take[s]]}
    # Run in hash order, so an interrupted run is still a fair sample.
    return dict(sorted(chosen.items(), key=lambda kv: _order(seed + "/run", kv[0])))


def load_cases(published: dict, sample: dict[str, str], browsecomp: Path | None) -> list[dict]:
    rows = next(iter(published.values()))
    private = load_browsecomp(browsecomp) if browsecomp else None
    cases = []
    for qid, stratum in sample.items():
        r = rows[qid]
        if r["set"] == "browsecomp":
            if private is None:
                raise SystemExit("the sample holds BrowseComp questions: pass --browsecomp")
            question, gold = private[int(qid.removeprefix("bc"))]
        else:
            question, gold = r["question"], r["gold"]
        cases.append({"id": qid, "set": r["set"], "stratum": stratum, "question": question.strip(), "gold": gold.strip()})
    return cases


# ---- search ------------------------------------------------------------------------------------------


def is_leak(row: dict, question: str) -> bool:
    shown = [row.get("title") or "", row.get("snippet") or "", *(row.get("excerpts") or [])]
    if LEAK_URL.search(row.get("url") or "") or LEAK_TITLE.search(shown[0]) or any(map(LEAK_TEXT.search, shown)):
        return True
    q = _words(question)
    size = min(LEAK_RUN, len(q))
    text = f" {' '.join(_words(' '.join(shown)))} "
    return any(f" {' '.join(q[i : i + size])} " in text for i in range(len(q) - size + 1))


def gateway_search(base: str, exclude: list[str]):
    def search(query: str) -> dict:
        res, _ = track3.live_search(base, query, exclude, None)  # None: the gateway's default length
        if res["outcome"] not in track3.SEARCH_OUTCOMES:
            raise RuntimeError(f"outcome {res['outcome']}: {(res.get('error') or {}).get('kind')}")
        return res
    return search


def keenable_search(exclude: list[str]):
    """The published Keenable request without its AI-written pages. A reference arm in the same harness."""
    def search(query: str) -> dict:
        req = urllib.request.Request(
            "https://api.keenable.ai/v1/search",
            data=json.dumps({"query": query, "max_results": MAX_RESULTS, "exclude_domains": exclude,
                             "disable_cards": True}).encode(),
            headers={"Content-Type": "application/json", "X-API-Key": os.environ["KEENABLE_API_KEY"], "User-Agent": "ax0s-web-retrieval-bench"},
        )
        with urllib.request.urlopen(req, timeout=45) as r:
            return {"outcome": "ok", **json.loads(r.read())}
    return search


class Session:
    """The searches of one question. Serial, capped, leak-filtered and fully recorded."""

    def __init__(self, question: str, search, slots: threading.Semaphore):
        self.question, self.search, self.slots = question, search, slots
        self.lock = threading.Lock()
        self.calls: list[dict] = []
        self.refused = 0
        self.closed = threading.Event()

    def close(self) -> None:
        """Refuse new searches, stop retries and wait for one in flight, so `calls` no longer changes."""
        self.closed.set()
        with self.lock:
            pass

    def run(self, query: str) -> str:
        with self.lock:
            if self.closed.is_set() or len(self.calls) >= MAX_SEARCHES:
                self.refused += 1
                return f"Search limit reached ({MAX_SEARCHES} searches). Reply now with the JSON answer."
            call = {"query": query, "errors": [], "latency_s": 0.0}
            self.calls.append(call)
            response = None
            for attempt in range(SEARCH_TRIES):
                if attempt and self.closed.wait(RETRY_PAUSE_S * attempt):
                    break
                with self.slots:
                    if self.closed.is_set():
                        break
                    start = time.perf_counter()
                    try:
                        response = self.search(query)
                    except Exception as exc:
                        call["errors"].append(f"{type(exc).__name__}: {exc}"[:200])
                    call["latency_s"] = round(time.perf_counter() - start, 3)
                if response is not None:
                    break
            if response is None:
                call.update(failed=True, context="The search failed.")
                return call["context"]
            rows = response.get("results") or []
            clean = [r for r in rows if not is_leak(r, self.question)]
            call.update(
                failed=False, response=response, leaks=[r.get("url") for r in rows if r not in clean],
                context=track3.format_context(clean[:MAX_RESULTS]) or "No results.",
            )
            return call["context"]


class ToolServer(ThreadingHTTPServer):
    """Loopback endpoint of the agent's `search` tool. Each question gets its own unguessable path."""

    daemon_threads = True

    def __init__(self):
        self.sessions: dict[str, Session] = {}
        super().__init__(("127.0.0.1", 0), _ToolHandler)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def add(self, session: Session) -> str:
        token = secrets.token_urlsafe(16)
        self.sessions["/" + token] = session
        return f"http://127.0.0.1:{self.server_port}/{token}"

    def remove(self, url: str) -> None:
        self.sessions.pop("/" + url.rsplit("/", 1)[1], None)


class _ToolHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        session = self.server.sessions.get(self.path)
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        out = session.run(str(json.loads(body)["query"])) if session else "Unknown session."
        data = out.encode()
        self.send_response(200 if session else 404)
        self.send_header("content-type", "text/plain; charset=utf-8")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


# ---- model -------------------------------------------------------------------------------------------

PI = ["pi", "--no-session", "--no-extensions", "--no-skills", "--no-context-files", "--no-prompt-templates", "--no-mcp",
      "--model", f"anthropic/{MODEL}", "--thinking", THINKING]


def _pi(args: list[str], prompt: str, cwd: str, timeout: float, **env: str) -> str:
    # An allowlist, so no API key can replace the subscription login or reach the agent.
    keep = {k: os.environ[k] for k in ("HOME", "PATH", "LANG", "TMPDIR") if k in os.environ}
    p = subprocess.run([*PI, *args], input=prompt, text=True, capture_output=True, timeout=timeout, cwd=cwd, env={**keep, **env})
    if p.returncode:
        raise RuntimeError(f"pi rc={p.returncode}: {p.stderr[-200:]}")
    return p.stdout


def judge(prompt: str) -> str:
    return _pi(["-p", "--no-tools", "--system-prompt", JUDGE_SYSTEM], prompt, tempfile.gettempdir(), 300).strip()


def run_agent(question: str, url: str, workdir: Path) -> dict:
    out = _pi(["--mode", "json", "-e", str(workdir / "search.ts"), "--tools", "search", "--system-prompt", AGENT_PROMPT],
              question, str(workdir / "cwd"), AGENT_TIMEOUT_S, AGENT_SEARCH_URL=url)
    return read_events(out)


def read_events(out: str) -> dict:
    replies = []
    for line in out.split("\n"):
        if line.strip():
            event = json.loads(line)
            if event.get("type") == "message_end" and event["message"]["role"] == "assistant":
                replies.append(event["message"])
    # Pi records a failed try as a message and then retries it.
    replies = [m for i, m in enumerate(replies) if m.get("stopReason") != "error" or i == len(replies) - 1]
    if not replies or replies[-1].get("stopReason") != "stop":
        raise RuntimeError(f"agent stopped: {replies[-1].get('stopReason') if replies else 'no reply'} "
                           f"{(replies[-1].get('errorMessage') or '')[:160] if replies else ''}")
    text = "".join(b.get("text", "") for b in replies[-1]["content"] if b["type"] == "text").strip()
    if not text:
        raise RuntimeError("empty agent reply")
    context = [u["input"] + u["cacheRead"] + u["cacheWrite"] for u in (m["usage"] for m in replies)]
    return {
        "reply": text, "turns": len(replies), "peak_context_tokens": max(context),
        "input_tokens": sum(context), "output_tokens": sum(m["usage"]["output"] for m in replies),
        "messages": [m["content"] for m in replies],
    }


def parse_answer(reply: str) -> tuple[str, list[str], bool]:
    """(answer, sources, whether the reply was the JSON that the prompt asks for)."""
    for start in (m.start() for m in re.finditer(r"\{", reply)):
        try:
            obj, _ = json.JSONDecoder().raw_decode(reply[start:])
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and "answer" in obj:
            answer = obj["answer"]
            if isinstance(answer, list):
                answer = ", ".join(map(str, answer))
            sources = obj.get("sources")
            return str(answer).strip() or "NOT FOUND", [str(s) for s in sources] if isinstance(sources, list) else [], True
    return reply, [], False


# ---- grading -----------------------------------------------------------------------------------------


def grade_answer(case: dict, answer: str, template: str, llm) -> float:
    if answer.strip(" .").upper() == "NOT FOUND":
        return 0.0
    if case["set"] == "deepsearchqa":
        lines = llm(LIST_GRADER_PROMPT.format(question=case["question"], gold=case["gold"], answer=answer)).splitlines()
        n = json.loads(lines[-1].strip().strip("`"))
        matched, missed, extra = (n[k] for k in ("matched", "missed", "extra"))
        if any(type(v) is not int or v < 0 for v in (matched, missed, extra)) or not matched + missed:
            raise ValueError(f"invalid item counts: {n}")
        return 2 * matched / (2 * matched + missed + extra)
    lines = [ln.strip() for ln in llm(template.format(question=case["question"], target=case["gold"], predicted_answer=answer)).splitlines() if ln.strip()]
    if not lines or lines[-1] not in track3.GRADES:
        raise ValueError("grader must end with A, B or C")
    return float(lines[-1] == "A")


def is_supported(question: str, answer: str, contexts: list[str], llm) -> bool:
    context = "\n\n=====\n\n".join(contexts)
    verdict = llm(track3.SUPPORT_PROMPT.format(question=question, answer=answer, context=context)).strip(" .\n")
    if verdict not in {"SUPPORTED", "NOT_SUPPORTED"}:
        raise ValueError("invalid support verdict")
    return verdict == "SUPPORTED"


def retry(fn, tries: int = 3):
    for attempt in range(tries):
        try:
            return fn()
        except Exception:
            if attempt == tries - 1:
                raise
            time.sleep(RETRY_PAUSE_S * (attempt + 1))


def run_case(case: dict, search, slots, server: ToolServer, workdir: Path, template: str, traces: Path) -> dict:
    session = Session(case["question"], search, slots)
    trace = {"case": case, "calls": session.calls}
    row = {k: case[k] for k in ("id", "set", "stratum")}
    url = server.add(session)
    start = time.perf_counter()
    stage = "agent"
    try:
        agent = run_agent(case["question"], url, workdir)
        session.close()
        trace["agent"] = agent
        answer, trace["sources"], parsed = parse_answer(agent["reply"])
        row.update(agent_s=round(time.perf_counter() - start, 1), answer_json=parsed, refused_searches=session.refused,
                   **{k: agent[k] for k in ("turns", "peak_context_tokens", "input_tokens", "output_tokens")})
        if case["set"] != "browsecomp":
            row.update(question=case["question"], gold=case["gold"], answer=answer, search_queries=[c["query"] for c in session.calls])
        row.update(
            not_found=answer.strip(" .").upper() == "NOT FOUND",
            searches=len(session.calls), failed_searches=sum(c["failed"] for c in session.calls),
            search_retries=sum(len(c["errors"]) for c in session.calls),
            search_latency_s=[c["latency_s"] for c in session.calls],
            context_chars=[len(c["context"]) for c in session.calls],
            outcomes=[(c.get("response") or {}).get("outcome", "failed") for c in session.calls],
            leaks_removed=sum(len(c.get("leaks") or []) for c in session.calls),
        )
        if row["failed_searches"]:
            raise RuntimeError(f"{row['failed_searches']} failed searches: run the question again")
        stage = "grade"
        correct = retry(lambda: grade_answer(case, answer, template, judge))
        ok = correct > 0 and retry(lambda: is_supported(case["question"], answer, [c["context"] for c in session.calls], judge))
        row.update(correct=correct, supported=correct if ok else 0.0, error=None)
    except Exception as exc:
        row.update(stage=stage, error=f"{type(exc).__name__}: {exc}"[:300])
    finally:
        server.remove(url)
        session.close()
        trace["row"] = row
        (traces / f"{case['id']}.json").write_text(json.dumps(trace, ensure_ascii=False), encoding="utf-8")
    return row


# ---- report ------------------------------------------------------------------------------------------


def interval(diffs: dict[str, float], strata: dict[str, str], draws: int = 4000) -> tuple[float, float]:
    """95% bootstrap interval of a mean over questions, resampled within the sample's strata."""
    groups = defaultdict(list)
    for i, d in diffs.items():
        groups[strata[i]].append(d)
    rng = random.Random(2026)
    means = sorted(sum(sum(rng.choices(g, k=len(g))) for g in groups.values()) / len(diffs) for _ in range(draws))
    return means[int(draws * .025)], means[int(draws * .975)]


def sign_test(wins: int, losses: int) -> float:
    m = wins + losses
    return min(1.0, 2 * sum(math.comb(m, k) for k in range(min(wins, losses) + 1)) / 2**m) if m else 1.0


def _mean(values) -> float:
    values = list(values)
    return statistics.mean(values) if values else math.nan


def print_report(runs: dict[str, dict[str, dict]], published: dict, sample: dict[str, str]) -> None:
    """A question without a scored row counts 0, as upstream does."""
    if clash := runs.keys() & published.keys():
        raise ValueError(f"local runs named like published APIs: {sorted(clash)}")
    outside = {name: len(rows.keys() - sample.keys()) for name, rows in runs.items()}
    runs = {name: {i: r for i, r in rows.items() if i in sample} for name, rows in runs.items()}
    sets = {i: next(iter(published.values()))[i]["set"] for i in sample}
    score = {n: {i: (rows.get(i) or {}).get("supported") or 0.0 for i in sample} for n, rows in {**runs, **published}.items()}
    correct = {n: {i: (rows.get(i) or {}).get("correct") or 0.0 for i in sample} for n, rows in {**runs, **published}.items()}
    base = statistics.mean([*score["exa"].values(), *score["parallel"].values()])
    print(f"{len(sample)} questions: " + ", ".join(f"{s} {sum(v == s for v in sets.values())}" for s in SETS))
    print(f"\n{'':22}parity  supported (95% range)   correct  " + "  ".join(f"{s:>12}" for s in SETS) + "   searches  p50/p90 s")
    for name in sorted(score, key=lambda n: -sum(score[n].values())):
        rows = [r for i, r in (runs if name in runs else published)[name].items() if i in sample]
        lat = sorted(t for r in rows for t in r.get("search_latency_s") or []) or [math.nan]
        lo, hi = interval(score[name], sample)
        mean = statistics.mean(score[name].values())
        per_set = "  ".join(f"{_mean(100 * v for i, v in score[name].items() if sets[i] == s):12.1f}" for s in SETS)
        print(f"{'* ' if name in runs else '  '}{name:20}{100 * mean / base if base else math.nan:6.1f}  {100 * mean:5.1f} ({100 * lo:5.1f}-{100 * hi:5.1f})  "
              f"{100 * statistics.mean(correct[name].values()):7.1f}  {per_set}  {_mean(r['searches'] for r in rows):8.2f}  "
              f"{lat[len(lat) // 2]:.1f}/{lat[int(.9 * len(lat))]:.1f}")
    for name, rows in runs.items():
        missing = [i for i in sample if i not in rows]
        got = list(rows.values())
        chars = [c for r in got for c in r["context_chars"]]
        print(f"\n{name}: {len(got)} scored, {len(missing)} missing and scored 0{': ' + ', '.join(missing) if missing else ''}")
        if outside[name]:
            print(f"  {outside[name]} rows are not in this sample and were ignored: check --n and --seed")
        if got:
            print(f"  NOT FOUND {sum(r['not_found'] for r in got)}, 10 searches {sum(r['searches'] >= MAX_SEARCHES for r in got)}, "
                  f"leaks removed {sum(r['leaks_removed'] for r in got)}, search retries {sum(r['search_retries'] for r in got)}, "
                  f"degraded searches {sum(r['outcomes'].count('degraded') for r in got)}")
            print(f"  text per search: median {statistics.median(chars or [0]):.0f} chars; peak model context: median "
                  f"{statistics.median(r['peak_context_tokens'] for r in got):.0f}, max {max(r['peak_context_tokens'] for r in got)} tokens; "
                  f"agent time: median {statistics.median(r['agent_s'] for r in got):.0f} s")
        for other in sorted((n for n in score if n != name), key=lambda n: -sum(score[n].values())):
            diff = {i: score[name][i] - score[other][i] for i in sample}
            wins, losses = sum(d > 0 for d in diff.values()), sum(d < 0 for d in diff.values())
            lo, hi = interval(diff, sample)
            print(f"  vs {other:16} {100 * statistics.mean(diff.values()):+6.1f} ({100 * lo:+.1f} to {100 * hi:+.1f})  "
                  f"wins {wins:3} losses {losses:3}  sign test p={sign_test(wins, losses):.3g}")


# ---- commands ----------------------------------------------------------------------------------------


def read_rows(path: Path) -> list[dict]:
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()] if path.exists() else []


def cmd_run(args) -> None:
    os.umask(0o077)
    published = load_published(args.dataset_dir)
    sample = pick_sample(published, args.n, args.seed)
    cases = load_cases(published, sample, args.browsecomp)
    template = track3.load_grader_template(args.dataset_dir)
    exclude = [d.strip().lower() for d in args.exclude_domains.split(",") if d.strip()]
    config = {"runner": hashlib.sha256(Path(__file__).read_bytes() + Path(track3.__file__).read_bytes()).hexdigest(),
              "grader": template, "provider": args.provider, "arm": args.arm, "base": args.base, "exclude": exclude, "sample": sample}
    run_id = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()[:16]
    rows = read_rows(args.out)
    if rows and not args.resume:
        raise SystemExit(f"{args.out} exists: pass --resume or use a new --out")
    if any(r["run_id"] != run_id or r["error"] or r["id"] not in sample for r in rows) or len({r["id"] for r in rows}) != len(rows):
        raise SystemExit("checkpoint mismatch: use a new --out for this configuration")
    if args.provider == "keenable" and not os.environ.get("KEENABLE_API_KEY"):
        raise SystemExit("--provider keenable needs KEENABLE_API_KEY")

    done = {r["id"] for r in rows}
    pending = [c for c in cases if c["id"] not in done]
    search = keenable_search(exclude) if args.provider == "keenable" else gateway_search(args.base, exclude)
    traces = args.out.with_suffix(".traces")
    traces.mkdir(parents=True, exist_ok=True)
    slots, server, start = threading.Semaphore(args.search_workers), ToolServer(), time.monotonic()
    print(f"run {run_id}: {len(cases)} questions, {len(pending)} pending, agent {MODEL} ({THINKING})", flush=True)
    failed = 0
    with tempfile.TemporaryDirectory() as tmp, args.out.open("a", encoding="utf-8") as good, \
            args.out.with_suffix(".errors.jsonl").open("a", encoding="utf-8") as bad, cf.ThreadPoolExecutor(args.agent_workers) as pool:
        workdir = Path(tmp)
        (workdir / "cwd").mkdir()
        (workdir / "search.ts").write_text(SEARCH_TOOL, encoding="utf-8")
        jobs = [pool.submit(run_case, c, search, slots, server, workdir, template, traces) for c in pending]
        for k, job in enumerate(cf.as_completed(jobs), 1):
            row = {**job.result(), "run_id": run_id}
            fh = bad if row["error"] else good
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            fh.flush()
            failed += bool(row["error"])
            print(f"{k}/{len(pending)} {(time.monotonic() - start) / 60:.1f} min {row['id']} "
                  + (f"ERROR {row['stage']}" if row["error"] else f"{row['supported']:.2f} in {row['searches']} searches"), flush=True)
    server.shutdown()
    if failed:
        raise SystemExit(f"incomplete: {failed} errors; run again with --resume")


def load_runs(paths: list[Path], published: dict) -> dict[str, dict[str, dict]]:
    runs = {}
    for p in paths:
        name = p.stem
        while name in published or name in runs:
            name = f"local {name}" if name in published else f"{p.resolve().parent.name}/{name}"
        runs[name] = {r["id"]: r for r in read_rows(p)}
    return runs


def cmd_report(args) -> None:
    published = load_published(args.dataset_dir)
    runs = load_runs(args.runs, published)
    print_report(runs, published, pick_sample(published, args.n, args.seed))


def cmd_regrade(args) -> None:
    """Grade published answers again. Upstream's grader for lists is not public, so ours has to be checked."""
    template = track3.load_grader_template(args.dataset_dir)
    pool = [(api, r) for api, rows in load_published(args.dataset_dir).items() for r in rows.values()
            if r["set"] != "browsecomp" and not r["error"] and r["answer"].strip(" .").upper() != "NOT FOUND"]
    pool.sort(key=lambda ar: _order(args.seed, f"{ar[0]}/{ar[1]['id']}"))
    picked = [ar for s in SETS[:2] for ar in [x for x in pool if x[1]["set"] == s][: args.n // 2]]

    def one(item):
        api, r = item
        try:
            ours, error = retry(lambda: grade_answer(r, r["answer"], template, judge)), None
        except Exception as exc:
            ours, error = None, f"{type(exc).__name__}: {exc}"[:300]
        return {"api": api, "id": r["id"], "set": r["set"], "published": r["correct"], "ours": ours, "error": error}

    with cf.ThreadPoolExecutor(args.agent_workers) as ex:
        out = list(ex.map(one, picked))
    for s in SETS[:2]:
        rows = [r for r in out if r["set"] == s and not r["error"]]
        print(f"{s}: n={len(rows)} errors={sum(r['set'] == s for r in out) - len(rows)} within 0.05: {sum(abs(r['ours'] - r['published']) <= .05 for r in rows)} "
              f"mean ours {statistics.mean(r['ours'] for r in rows):.3f} published {statistics.mean(r['published'] for r in rows):.3f}")
    if args.out:
        args.out.write_text("".join(json.dumps(r) + "\n" for r in out), encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser(description="Multi-search agent benchmark against the published agent-2026-11 rows.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in (("run", cmd_run), ("report", cmd_report), ("regrade", cmd_regrade)):
        p = sub.add_parser(name)
        p.set_defaults(fn=fn)
        p.add_argument("--dataset-dir", type=Path, required=True, help="clone of cloro-dev/web-search-api-benchmark")
        p.add_argument("--n", type=int, default=150)
        p.add_argument("--seed", default="agent-v1")
        if name == "report":
            p.add_argument("runs", type=Path, nargs="+")
        else:
            p.add_argument("--agent-workers", type=int, default=6)
            p.add_argument("--out", type=Path, required=name == "run")
        if name == "run":
            p.add_argument("--browsecomp", type=Path, help="OpenAI's browse_comp_test_set.csv")
            p.add_argument("--provider", choices=("gateway", "keenable"), default="gateway")
            p.add_argument("--base", default="http://127.0.0.1:8890")
            p.add_argument("--arm", default="", help="label bound to the checkpoint, such as the commit and flags of the gateway")
            p.add_argument("--exclude-domains", default=",".join(track3.DEFAULT_EXCLUDE_DOMAINS))
            p.add_argument("--search-workers", type=int, default=2)
            p.add_argument("--resume", action="store_true")
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
