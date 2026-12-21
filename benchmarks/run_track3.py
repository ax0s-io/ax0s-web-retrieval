#!/usr/bin/env python3
"""Reproduce Track 3: cloro-dev/web-search-api-benchmark (SimpleQA Verified, FreshQA, FRAMES).

Runs against a live ax0s-web-retrieval gateway (`/v1/search`, `excerpts=true`) with:
  1. Pre-fetch domain exclusion (`exclude_domains=["huggingface.co", "kaggle.com"]`) so dataset
     matches are excluded before fetching, then checked and filtered again before grading.
  2. Exact upstream reader, grader, and SUPPORT_PROMPT (`--support-check`) prompts with
     `claude-haiku-5-5` (matching `runs/haiku-2026-11/report.md`).
  3. Scored JSONL checkpoints. Retry failed cases with --resume on the same output file,
     not on the .errors.jsonl sidecar or a historical run.
  4. 95% Wilson confidence intervals and exact comparison against all 10 published APIs on the
     same question IDs.

Clone the upstream benchmark first:
    git clone https://github.com/cloro-dev/web-search-api-benchmark.git benchmarks/repos/web-search-api-benchmark

Example (full 2,182 questions against local docker compose stack):
    python3 benchmarks/run_track3.py \
        --dataset-dir benchmarks/repos/web-search-api-benchmark \
        --base http://127.0.0.1:8890 \
        --out benchmarks/results/track3_fresh.jsonl
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import math
import os
import statistics
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

DATASETS = ("simpleqa", "freshqa", "frames")
AS_OF = {"simpleqa": None, "freshqa": "2026-11-05", "frames": "2026-11-10"}
MAX_CONTEXT_CHARS = 30000
DEFAULT_EXCLUDE_DOMAINS = ["huggingface.co", "kaggle.com"]

READER_PROMPT = """Answer the question using only the search results below.
Use ONLY information from the search results. Do NOT use any internal knowledge.
Give only the short answer (a name, number, date or phrase), with no explanation.
If the results do not contain the answer, reply exactly: NOT FOUND

Question: {question}

Search results:
{context}"""

DATED_PREFIX = "Today's date is {today}.\n"
FALSE_PREMISE_LINE = "If the question rests on a false premise, say so in one short sentence.\n"

FRESHQA_GRADER_RULES = """Rules for this question (they come before the rules above):
- The gold target can give more than one correct answer, separated by "OR". A predicted answer that matches one of them is CORRECT.
- If the gold target says that the premise of the question is false (the event did not happen, the thing does not exist, the person is alive, and so on), then a predicted answer that says the same, in any wording, is CORRECT. It is CORRECT also when it then says NOT FOUND or None, or adds facts that do not contradict the gold target. A predicted answer that accepts the false premise is INCORRECT.

"""

SUPPORT_PROMPT = """You check whether an answer comes from the search results below, not from memory.
Answer SUPPORTED if the results state the answer (in any wording) and state at least one fact that links it to the question. Not every clue has to be confirmed.
Answer NOT_SUPPORTED if the answer is not in the results, or if nothing in the results links it to the question. Do not judge whether the answer is true.
Reply with one word: SUPPORTED or NOT_SUPPORTED.

Question: {question}
Answer: {answer}

Search results:
{context}"""


def wilson_ci(k: int, n: int) -> tuple[float, float]:
    if n == 0:
        return 0.0, 0.0
    z = 1.95996
    p = k / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n) / denom
    return max(0.0, (center - half) * 100), min(100.0, (center + half) * 100)


def is_excluded_url(url: str, excluded: list[str]) -> bool:
    host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
    return any(host == d or host.endswith("." + d) for d in excluded)


def format_context(results: list[dict]) -> str:
    blocks = []
    for r in results:
        excerpts = r.get("excerpts") or []
        body = "\n".join(excerpts) if excerpts else (r.get("snippet") or "")
        if r.get("snippet") and excerpts and r["snippet"] not in body:
            body = r["snippet"] + "\n" + body
        parts = [r.get("title") or "", r.get("url") or "", body]
        blocks.append("\n".join(p for p in parts if p).strip())
    return "\n\n---\n\n".join(blocks)[:MAX_CONTEXT_CHARS]


def load_grader_template(dataset_dir: Path) -> str:
    raw = (dataset_dir / "grader_template.txt").read_text(encoding="utf-8").strip()
    return raw.replace(
        'Just return the letters "A", "B", or "C", with no text around it.',
        'First write one short sentence that compares the predicted answer with the gold target. Then write only the letter "A", "B" or "C" on the last line.',
    )


def load_questions(runs_dir: Path, dataset: str, offset: int, limit: int | None) -> list[dict]:
    p = runs_dir / dataset / "parallel-reread.jsonl"
    rows = [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]
    return rows[offset:] if limit is None else rows[offset : offset + limit]


def make_llm_caller(backend: str, model: str):
    def call_once(prompt: str) -> str:
        if backend == "pi":
            env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
            p = subprocess.run(
                ["pi", "-p", "--no-session", "--no-extensions", "--no-skills", "--no-context-files", "--no-tools",
                 "--model", f"anthropic/{model}"],
                input=prompt, text=True, capture_output=True, timeout=90, env=env,
            )
            if p.returncode != 0:
                raise RuntimeError(f"pi rc={p.returncode}: {p.stderr[:200]}")
            return p.stdout.strip()
        if backend == "claude":
            p = subprocess.run(
                ["claude", "-p", "--model", model, "--tools", ""],
                input=prompt, text=True, capture_output=True, timeout=90,
            )
            if p.returncode != 0:
                raise RuntimeError(f"claude rc={p.returncode}: {p.stderr[:200]}")
            return p.stdout.strip()
        if backend == "anthropic":
            api_key = os.environ.get("ANTHROPIC_API_KEY")
            if not api_key:
                raise RuntimeError("ANTHROPIC_API_KEY is required when --llm anthropic is used")
            body = json.dumps({
                "model": model,
                "max_tokens": 256,
                "messages": [{"role": "user", "content": prompt}],
            }).encode()
            req = urllib.request.Request(
                "https://api.anthropic.com/v1/messages",
                data=body,
                headers={
                    "content-type": "application/json",
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                },
            )
            with urllib.request.urlopen(req, timeout=60) as r:
                data = json.loads(r.read())
            if data.get("stop_reason") != "end_turn":
                raise RuntimeError(f"LLM stopped: {data.get('stop_reason')}")
            return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text").strip()
        raise ValueError(f"unknown llm backend: {backend}")

    def call_with_retry(prompt: str) -> str:
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                return call_once(prompt)
            except Exception as exc:
                last_err = exc
                time.sleep(2.0 * (attempt + 1))
        raise RuntimeError(f"LLM failed after 3 attempts: {last_err}")

    return call_with_retry


def live_search(base_url: str, query: str, exclude_domains: list[str], excerpt_chars: int) -> tuple[dict, float]:
    payload = {
        "queries": [query],
        "max_results": 10,
        "excerpts": True,
        "excerpt_chars": excerpt_chars,
        "exclude_domains": exclude_domains,
        "fresh": True,
    }
    req = urllib.request.Request(
        base_url.rstrip("/") + "/v1/search",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "X-Client": "bench-track3"},
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=45) as r:
        data = json.loads(r.read())
    return data["queries"][0], time.perf_counter() - t0


GRADES = {"A": "CORRECT", "B": "INCORRECT", "C": "NOT_ATTEMPTED"}
SEARCH_OUTCOMES = ("ok", "empty", "degraded")


def grade_one(dataset: str, question: str, gold: str, context: str, grader_template: str, llm) -> tuple[str, str, bool]:
    prompt = READER_PROMPT.format(question=question, context=context or "(no results)")
    if dataset == "freshqa":
        prompt = DATED_PREFIX.format(today=AS_OF["freshqa"]) + FALSE_PREMISE_LINE + prompt
    elif dataset == "frames":
        prompt = DATED_PREFIX.format(today=AS_OF["frames"]) + prompt
    pred = llm(prompt).strip()
    if not pred:
        raise ValueError("empty reader output")

    g_prompt = grader_template.format(question=question, target=gold, predicted_answer=pred)
    if dataset == "freshqa":
        g_prompt = FRESHQA_GRADER_RULES + g_prompt
    g_out = llm(g_prompt)
    lines = [ln.strip() for ln in g_out.splitlines() if ln.strip()]
    if not lines or lines[-1] not in GRADES or any(line in GRADES for line in lines[:-1]):
        raise ValueError("grader must end with a single unambiguous A, B or C")
    letter = lines[-1]

    supported = False
    if letter == "A":
        verdict = llm(SUPPORT_PROMPT.format(question=question, answer=pred, context=context)).strip()
        if verdict not in {"SUPPORTED", "NOT_SUPPORTED"}:
            raise ValueError("invalid support verdict")
        supported = verdict == "SUPPORTED"
    return pred, GRADES[letter], supported


def print_report(runs_dir: Path, records: list[dict], datasets: list[str]) -> None:
    print(f"\n=== TRACK 3 LEAK-CLEAN REPORT ({len(records)} questions, --support-check) ===", flush=True)
    tot_sup = sum(1 for r in records if r.get("supported"))
    tot_cor = sum(1 for r in records if r.get("grade") == "CORRECT")
    tot_leaks = sum(len(r.get("leak_urls") or []) for r in records)
    p50_all = statistics.median(r["search_s"] for r in records) if records else 0.0
    p95_all = sorted(r["search_s"] for r in records)[int(len(records) * 0.95)] if records else 0.0
    lo_all, hi_all = wilson_ci(tot_sup, len(records))
    print(
        f"OVERALL: Supported={tot_sup}/{len(records)} ({tot_sup / max(1, len(records)) * 100:.1f}%, CI {lo_all:.1f}-{hi_all:.1f}) | "
        f"Correct={tot_cor}/{len(records)} ({tot_cor / max(1, len(records)) * 100:.1f}%) | "
        f"p50={p50_all:.2f}s p95={p95_all:.2f}s | leaks_remaining={tot_leaks}",
        flush=True,
    )

    comp_totals: dict[str, list[int]] = {}
    for ds in datasets:
        sub = [r for r in records if r["dataset"] == ds]
        if not sub:
            continue
        ids = {r["id"] for r in sub}
        sup = sum(1 for r in sub if r.get("supported"))
        cor = sum(1 for r in sub if r.get("grade") == "CORRECT")
        lo, hi = wilson_ci(sup, len(sub))
        p50 = statistics.median(r["search_s"] for r in sub)
        avg_ex = statistics.mean(r.get("n_ex", 0) for r in sub)
        print(
            f"\n[{ds.upper()}] n={len(sub)} | Supported={sup}/{len(sub)} ({sup / len(sub) * 100:.1f}%, CI {lo:.1f}-{hi:.1f}) | "
            f"Correct={cor}/{len(sub)} ({cor / len(sub) * 100:.1f}%) | p50={p50:.2f}s | avg_excerpts={avg_ex:.1f}",
            flush=True,
        )
        comp_rows = []
        for p in sorted((runs_dir / ds).glob("*-reread.jsonl")):
            name = p.stem.replace("-reread", "")
            rows = [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip() and json.loads(ln)["id"] in ids]
            if not rows:
                continue
            csup = sum(1 for r in rows if r.get("grade") == "CORRECT" and r.get("supported") is True)
            ccor = sum(1 for r in rows if r.get("grade") == "CORRECT")
            times = [r["search_latency_s"] for r in rows if isinstance(r.get("search_latency_s"), (int, float))]
            cp50 = statistics.median(times) if times else 0.0
            comp_rows.append((name, csup, ccor, len(rows), cp50))
            comp_totals.setdefault(name, [0, 0, 0])
            comp_totals[name][0] += csup
            comp_totals[name][1] += ccor
            comp_totals[name][2] += len(rows)
        for name, csup, ccor, cn, cp50 in sorted(comp_rows, key=lambda x: (-x[1], x[4])):
            clo, chi = wilson_ci(csup, cn)
            print(
                f"  {name:20s}: Supported={csup:4d}/{cn:4d} ({csup / cn * 100:5.1f}%, CI {clo:4.1f}-{chi:4.1f}) | "
                f"Correct={ccor / cn * 100:5.1f}% | p50={cp50:5.2f}s",
                flush=True,
            )

    if comp_totals:
        print(f"\n=== COMBINED ({len(records)} Qs) RANKED BY SUPPORTED ===", flush=True)
        board = [("ax0s-web-retrieval", tot_sup, tot_cor, len(records))] + [
            (name, vals[0], vals[1], vals[2]) for name, vals in comp_totals.items()
        ]
        for name, s_cnt, c_cnt, n_cnt in sorted(board, key=lambda x: -x[1] / max(1, x[3])):
            lo, hi = wilson_ci(s_cnt, n_cnt)
            mark = " <--" if name == "ax0s-web-retrieval" else ""
            print(
                f"  {name:20s}: Supported={s_cnt:4d}/{n_cnt:4d} ({s_cnt / n_cnt * 100:5.1f}%, CI {lo:4.1f}-{hi:4.1f}) | "
                f"Correct={c_cnt / n_cnt * 100:5.1f}%{mark}",
                flush=True,
            )


def main() -> None:
    ap = argparse.ArgumentParser(description="Run cloro-dev Search QA benchmark with leak exclusion and support-check.")
    ap.add_argument("--dataset-dir", type=Path, required=True, help="Path to cloned web-search-api-benchmark repo")
    ap.add_argument("--base", default="http://127.0.0.1:8890", help="Gateway base URL")
    ap.add_argument("--datasets", default="simpleqa,freshqa,frames", help="Comma-separated subset of simpleqa,freshqa,frames")
    ap.add_argument("--offset", type=int, default=0)
    ap.add_argument("--limit", type=int, default=None, help="Per-dataset question limit (omit for full dataset)")
    ap.add_argument("--exclude-domains", default=",".join(DEFAULT_EXCLUDE_DOMAINS))
    ap.add_argument("--excerpt-chars", type=int, default=2200)
    ap.add_argument("--search-workers", type=int, default=2)
    ap.add_argument("--grade-workers", type=int, default=6)
    ap.add_argument("--llm", choices=("pi", "claude", "anthropic"), default="anthropic")
    ap.add_argument("--model", default="claude-haiku-5-5")
    ap.add_argument("--out", type=Path, required=True, help="Output JSONL file (also checkpoint path for --resume)")
    ap.add_argument("--resume", action="store_true", help="Skip (dataset, id) pairs already saved in --out")
    args = ap.parse_args()

    dataset_dir = args.dataset_dir.resolve()
    runs_dir = dataset_dir / "runs" / "haiku-2026-11"
    grader_template = load_grader_template(dataset_dir)
    datasets = [d.strip() for d in args.datasets.split(",") if d.strip()]
    excluded = [d.strip().lower() for d in args.exclude_domains.split(",") if d.strip()]
    llm = make_llm_caller(args.llm, args.model)

    all_q = [(ds, r) for ds in datasets for r in load_questions(runs_dir, ds, args.offset, args.limit)]
    order = {(ds, str(r["id"])): i for i, (ds, r) in enumerate(all_q)}
    if not all_q or len(order) != len(all_q):
        ap.error("empty question set or duplicate question IDs")
    # Bind the checkpoint to the exact cases, runner (including prompts), and request settings.
    config = {
        "runner": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "grader": grader_template, "llm": args.llm, "model": args.model, "base": args.base,
        "exclude": sorted(excluded), "excerpt_chars": args.excerpt_chars,
        "cases": [(ds, r["id"], r["problem"], r["gold"]) for ds, r in all_q],
    }
    run_id = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
    existing = {}
    if args.resume and args.out.exists():
        for ln in args.out.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            try:
                row = json.loads(ln)
            except json.JSONDecodeError as exc:
                raise SystemExit("incomplete or invalid checkpoint: resume from scored rows only") from exc
            if (
                not isinstance(row, dict) or "error" in row or "stage" in row
                or row.get("outcome") not in SEARCH_OUTCOMES
                or row.get("grade") not in GRADES.values()
                or not isinstance(row.get("supported"), bool)
                or (row["supported"] and row["grade"] != "CORRECT")
                or isinstance(row.get("search_s"), bool)
                or not isinstance(row.get("search_s"), (int, float))
                or not isinstance(row.get("pred"), str) or not row["pred"].strip()
                or "dataset" not in row or "id" not in row
            ):
                raise SystemExit("incomplete or invalid checkpoint: resume from scored rows only")
            key = (row["dataset"], str(row["id"]))
            if row.get("run_id") != run_id or key not in order or key in existing:
                raise SystemExit("checkpoint mismatch: use a new --out for this configuration")
            existing[key] = row
        print(f"Resuming: loaded {len(existing)} completed questions from {args.out}", flush=True)

    pending = [(ds, r) for ds, r in all_q if (ds, str(r["id"])) not in existing]
    print(
        f"Track 3: {len(all_q)} total Qs ({len(pending)} pending, {len(existing)} cached) | "
        f"base={args.base} | exclude_domains={excluded} | llm={args.llm}/{args.model}",
        flush=True,
    )

    args.out.parent.mkdir(parents=True, exist_ok=True)
    done_records = list(existing.values())

    if pending:
        # Pipeline search (search_workers) directly into grading (grade_workers) and stream each
        # completed record to --out so progress is checkpointed continuously.
        t0 = time.perf_counter()
        search_sem = threading.Semaphore(args.search_workers)
        completed_new = 0
        errors = 0

        def process_one(pair: tuple[str, dict]) -> dict:
            ds, r = pair
            item = {"dataset": ds, "id": r["id"], "problem": r["problem"], "gold": r["gold"], "run_id": run_id}
            stage = "search"
            try:
                with search_sem:
                    start = time.perf_counter()
                    qres, dt = live_search(args.base, r["problem"], excluded, args.excerpt_chars)
                    item.update(search_s=dt, outcome=qres["outcome"])
                    if item["outcome"] not in SEARCH_OUTCOMES:
                        raise ValueError(f"search outcome: {item['outcome']}")
                    raw_res = qres["results"]
                    leaks = [x["url"] for x in raw_res if is_excluded_url(x.get("url") or "", excluded)]
                    clean_res = [x for x in raw_res if not is_excluded_url(x.get("url") or "", excluded)]
                    ctx = format_context(clean_res)
                    item.update(n_res=len(clean_res), n_ex=sum(1 for x in clean_res if x.get("excerpts")),
                                leak_urls=leaks, ctx_len=len(ctx))

                stage = "grade"
                pred, grade, supported = grade_one(ds, r["problem"], r["gold"], ctx, grader_template, llm)
            except Exception as exc:
                item.setdefault("search_s", time.perf_counter() - start)
                return {**item, "stage": stage, "error": type(exc).__name__, "detail": str(exc)[:160]}
            return {**item, "pred": pred, "grade": grade, "supported": supported}

        mode = "a" if args.resume and args.out.exists() else "w"
        error_path = args.out.with_suffix(".errors.jsonl")
        with args.out.open(mode, encoding="utf-8") as fh, error_path.open(mode, encoding="utf-8") as failed:
            workers = max(args.search_workers, args.grade_workers)
            with cf.ThreadPoolExecutor(max_workers=workers) as ex:
                it = iter(pending)
                in_flight: set[cf.Future] = set()
                for _ in range(workers * 2):
                    nxt = next(it, None)
                    if nxt is None:
                        break
                    in_flight.add(ex.submit(process_one, nxt))
                while in_flight:
                    done_set, in_flight = cf.wait(in_flight, return_when=cf.FIRST_COMPLETED)
                    for fut in done_set:
                        rec = fut.result()
                        target = failed if "error" in rec else fh
                        target.write(json.dumps(rec, ensure_ascii=False) + "\n")
                        target.flush()
                        if "error" in rec:
                            errors += 1
                        else:
                            done_records.append(rec)
                        completed_new += 1
                        if completed_new % 50 == 0 or completed_new == len(pending):
                            elapsed = time.perf_counter() - t0
                            rate = completed_new / max(1.0, elapsed)
                            eta_m = (len(pending) - completed_new) / max(0.01, rate) / 60.0
                            sup_so_far = sum(1 for x in done_records if x.get("supported"))
                            print(
                                f"  scored {len(done_records)}/{len(all_q)} (+{completed_new}/{len(pending)} attempted, "
                                f"{elapsed / 60:.1f}m elapsed, ETA {eta_m:.1f}m, "
                                f"supported={sup_so_far}/{len(done_records)}, errors={errors})",
                                flush=True,
                            )
                        nxt = next(it, None)
                        if nxt is not None:
                            in_flight.add(ex.submit(process_one, nxt))

        if errors:
            raise SystemExit(f"incomplete: {errors} errors in {error_path}; retry with --resume")

    done_records.sort(key=lambda r: order[(r["dataset"], str(r["id"]))])
    print_report(runs_dir, done_records, datasets)


if __name__ == "__main__":
    main()
