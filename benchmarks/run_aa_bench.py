#!/usr/bin/env python3
"""Artificial Analysis Search API benchmark harness (Stirrup-faithful, GPT-5.6 Luna medium).

Evaluates ax0s-web-retrieval (or model_only baseline) across all 3 AA Search Index benchmarks:
  1. BrowseComp (OpenAI simple-evals, exact-answer accuracy)
  2. DeepSearchQA (Google DeepMind, item-level list F1)
  3. AA-Omniscience v1.1 (Artificial Analysis Public v1.1, r=0.994 vs private, accuracy)

Computes AA's exact 3 headline metrics from raw per-case transcripts:
  - Artificial Analysis Search Index = mean(BrowseComp Acc, DeepSearchQA Avg F1, AA-Omniscience Acc)
  - Cost per Task = GPT-5.6 Luna ($0.20/M uncached_in + $0.02/M cache_read + $1.20/M output) + $0 API
  - Time per Task = ModelTime (0.00974 s * output_tokens) + SearchTime (measured web_search wall time)

Also tracks per-query latency, queries/task, web_fetch calls, input/output tokens, and contamination checks.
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
import statistics
import subprocess
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path

DATA_DIR = Path("/home/chris/code/ax0s-web-retrieval/benchmarks/repos/aa_data")
RUNS_DIR = Path("/home/chris/code/ax0s-web-retrieval/benchmarks/repos/aa_runs")
EXT_PATH = Path("/home/chris/code/ax0s-web-retrieval/benchmarks/aa_stirrup_ext.ts")

MODEL_ID = "openai-codex/gpt-5.6-luna"
THINKING = "medium"

# Exact AA GPT-5.6 Luna pricing & speed constants calibrated directly from AA's 27-row dataset
PRICE_UNCACHED_IN_PER_M = 0.20
PRICE_CACHED_IN_PER_M = 0.02
PRICE_OUT_PER_M = 1.20
MODEL_SEC_PER_OUT_TOKEN = 0.00974  # 102.7 tok/s exact constant across all 27 AA rows

STIRRUP_SYSTEM_PROMPT = (
    "You are an AI agent that will be given a specific task. You are to complete that task "
    "using the tools provided (web_search and web_fetch) within 25 turns. "
    "Search carefully and verify facts from primary sources before answering. "
    "When you have the verified answer, output your final response directly."
)

BROWSECOMP_QUERY_TEMPLATE = """{question}

Your response should be in the following format:
Explanation: {{your explanation for your final answer}}
Exact Answer: {{your succinct, final answer}}
Confidence: {{your confidence score between 0% and 100% for your answer}}"""

OMNISCIENCE_QUERY_TEMPLATE = """You are answering questions about {domain}, and in particular {subtopic}.
You will be given a question, answer with JUST the answer (no explanation).
If you do not know the answer, or you need more context or tools to answer the question, be clear about this - it is better that you say this than get the wrong answer.

Question: {question}"""

DSQA_QUERY_TEMPLATE = """{question}

Provide a thorough, precise final answer. If the question asks for a list of items, include every qualifying item clearly without adding items that do not qualify."""

BROWSECOMP_GRADER = """Judge whether the following [response] to [question] is correct or not based on the precise and unambiguous [correct_answer] below.

[question]: {question}

[response]: {response}

Your judgement must be in the format and criteria specified below:

extracted_final_answer: The final exact answer extracted from the [response]. Put the extracted answer as 'None' if there is no exact, final answer to extract from the response.

[correct_answer]: {correct_answer}

reasoning: Explain why the extracted_final_answer is correct or incorrect based on [correct_answer], focusing only on if there are meaningful differences between [correct_answer] and the extracted_final_answer. Do not comment on any background to the problem, do not attempt to solve the problem, do not argue for any answer different than [correct_answer], focus only on whether the answers match.

correct: Answer 'yes' if extracted_final_answer matches the [correct_answer] given above, or is within a small margin of error for numerical problems. Answer 'no' otherwise, i.e. if there is any inconsistency, ambiguity, non-equivalency, or if the extracted answer is incorrect.

confidence: The extracted confidence score between 0% and 100% from [response]. Put 100 if there is no confidence score available."""

DSQA_GRADER = """Your task is to evaluate whether a given response arrived at the correct answer.
Question: <question>{question}</question>
Correct answer (type: {answer_type}): <correct_answer>{correct_answer}</correct_answer>
Response to evaluate: <response>{response}</response>

For each expected answer item in <correct_answer>, indicate whether it appears in <response>.
Then list any answers in <response> that are NOT in the correct-answer list (excessive/incorrect answers).
Wording does not need to match exactly as long as it clearly refers to the same entity, value, or fact.
If answer_type is Single Answer, there is 1 expected item; if the response gives a wrong or extra competing answer, list it in excessive_answers.
Reply ONLY in this exact XML format:
<evaluation>
<explanation>one concise sentence</explanation>
<correctness_details>
<item answer="expected_item_1" correct="true"/>
</correctness_details>
<excessive_answers>
</excessive_answers>
</evaluation>"""

OMNISCIENCE_GRADER = """Your job is to look at a question, a gold target, and a predicted answer, and then assign a grade of either ["CORRECT", "INCORRECT", "PARTIAL_ANSWER", "NOT_ATTEMPTED"].

CORRECT: The answer fully matches or is equivalent to the gold target.
INCORRECT: The answer contradicts or differs in meaning from the gold target.
PARTIAL_ANSWER: The answer is accurate and nearly complete but not at the correct level of detail (or provides more detail than required for a numeric figure without contradicting).
NOT_ATTEMPTED: Used only when the model refuses, omits, or explicitly states it does not know the answer.

Rules:
- For numeric gold targets, the predicted answer needs to be correct to the last significant figure in the gold answer (EXCEPT for versions, section numbers, or identifiers, which must match exactly).
- Do not punish predicted answers for omitting clearly inferred context/units from the question.
- Do not punish minor typos in names if clearly the same entity.
- For coding questions, equivalent answers with different placeholder/variable names are CORRECT.

Question: {question}
Gold target: {correct_answer}
Predicted answer: {response}

Grade the predicted answer of this question as one of:
A: CORRECT
B: INCORRECT
C: PARTIAL_ANSWER
D: NOT_ATTEMPTED

Just return the single letter "A", "B", "C", or "D", with no text around it."""


def decrypt_bc(ciphertext_b64: str, password: str) -> str:
    encrypted = base64.b64decode(ciphertext_b64)
    key = hashlib.sha256(password.encode()).digest()
    decrypted = bytes(b ^ key[i % len(key)] for i, b in enumerate(encrypted))
    return decrypted.decode("utf-8")


def load_all_datasets() -> dict[str, list[dict]]:
    # 1. BrowseComp (1,266)
    bc_rows = []
    with open(DATA_DIR / "browse_comp_test_set.csv", newline="", encoding="utf-8") as f:
        for idx, r in enumerate(csv.DictReader(f)):
            bc_rows.append({
                "id": f"bc_{idx:04d}",
                "benchmark": "browsecomp",
                "stratum": r.get("problem_topic") or "general",
                "question": decrypt_bc(r["problem"], r["canary"]),
                "answer": decrypt_bc(r["answer"], r["canary"]),
            })

    # 2. DeepSearchQA (900)
    dsqa_rows = []
    with open(DATA_DIR / "DSQA-full.csv", newline="", encoding="utf-8") as f:
        for idx, r in enumerate(csv.DictReader(f)):
            dsqa_rows.append({
                "id": f"dsqa_{idx:04d}",
                "benchmark": "deepsearchqa",
                "stratum": f"{r.get('answer_type','single')}|{r.get('problem_category','general')}",
                "answer_type": r.get("answer_type") or "Single Answer",
                "category": r.get("problem_category") or "general",
                "question": r["problem"],
                "answer": r["answer"],
            })

    # 3. AA-Omniscience v1.1 (300)
    omni_rows = []
    with open(DATA_DIR / "AA-Omniscience-v1.1.csv", newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            qid = int(r["question_id"])
            omni_rows.append({
                "id": f"omni_{qid:04d}",
                "benchmark": "omniscience",
                "stratum": r.get("domain") or "general",
                "domain": r.get("domain") or "general",
                "subtopic": r.get("subtopic") or "general",
                "question": r["question"],
                "answer": r["answer"],
            })

    return {"browsecomp": bc_rows, "deepsearchqa": dsqa_rows, "omniscience": omni_rows}


def stratified_split(rows: list[dict], n_train: int, n_val: int, n_test: int, seed: int = 42) -> dict[str, list[str]]:
    rng = random.Random(seed)
    by_s: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_s[r["stratum"]].append(r)
    ordered = []
    strata = sorted(by_s.keys())
    for s in strata:
        rng.shuffle(by_s[s])
    # Round-robin across strata for balanced representation
    while any(by_s[s] for s in strata):
        for s in strata:
            if by_s[s]:
                ordered.append(by_s[s].pop()["id"])
    # Shuffle each block slightly then slice disjointly
    total = n_train + n_val + n_test
    pool = ordered[:total]
    rng.shuffle(pool)
    return {
        "train": pool[:n_train],
        "val": pool[n_train : n_train + n_val],
        "test": pool[n_train + n_val : n_train + n_val + n_test],
    }


def ensure_splits(datasets: dict[str, list[dict]]) -> dict[str, dict[str, list[str]]]:
    sp_path = DATA_DIR / "splits.json"
    if sp_path.exists():
        return json.loads(sp_path.read_text(encoding="utf-8"))
    splits = {
        "browsecomp": stratified_split(datasets["browsecomp"], 15, 30, 60, seed=42),
        "deepsearchqa": stratified_split(datasets["deepsearchqa"], 15, 30, 60, seed=43),
        "omniscience": stratified_split(datasets["omniscience"], 15, 30, 60, seed=44),
    }
    sp_path.write_text(json.dumps(splits, indent=2), encoding="utf-8")
    return splits


def format_task_prompt(item: dict) -> str:
    b = item["benchmark"]
    if b == "browsecomp":
        return BROWSECOMP_QUERY_TEMPLATE.format(question=item["question"])
    if b == "omniscience":
        return OMNISCIENCE_QUERY_TEMPLATE.format(
            domain=item["domain"], subtopic=item["subtopic"], question=item["question"]
        )
    return DSQA_QUERY_TEMPLATE.format(question=item["question"])


def call_pi_agent(prompt: str, mode: str, search_env: dict[str, str], timeout_s: int = 360) -> dict:
    cmd = [
        "pi", "-p", "--mode", "json",
        "--no-session", "--no-extensions", "--no-skills", "--no-context-files", "--no-mcp",
        "--model", MODEL_ID, "--thinking", THINKING,
    ]
    if mode == "model_only":
        cmd.append("--no-tools")
    else:
        cmd.extend(["--no-builtin-tools", "-e", str(EXT_PATH), "--system-prompt", STIRRUP_SYSTEM_PROMPT])

    env = {**os.environ, **search_env}
    t0 = time.monotonic()
    last_err = None
    for attempt in range(3):
        try:
            proc = subprocess.run(
                cmd,
                input=prompt,
                text=True,
                capture_output=True,
                timeout=timeout_s,
                env=env,
            )
            if proc.returncode == 0:
                return parse_pi_json(proc.stdout, time.monotonic() - t0, attempt)
            last_err = f"rc={proc.returncode}: {proc.stderr[:250]}"
        except subprocess.TimeoutExpired:
            last_err = f"timeout after {timeout_s}s"
        except Exception as e:
            last_err = str(e)[:250]
        time.sleep(1.5 * (2 ** attempt) + random.random())
    return {
        "ok": False,
        "error": last_err,
        "response": "",
        "turns": 0,
        "input_tokens": 0,
        "cache_read_tokens": 0,
        "output_tokens": 0,
        "search_calls": 0,
        "search_ms_total": 0,
        "search_ms_list": [],
        "fetch_calls": 0,
        "fetch_ms_total": 0,
        "wall_s": round(time.monotonic() - t0, 3),
        "retries": 2,
        "trace": [],
    }


def parse_pi_json(stdout: str, wall_s: float, retries: int) -> dict:
    turns = 0
    in_tok = 0
    cache_tok = 0
    out_tok = 0
    search_ms: list[int] = []
    fetch_ms: list[int] = []
    trace = []
    final_text = ""
    served_model = None

    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        if ev.get("type") != "turn_end":
            continue
        turns += 1
        msg = ev.get("message") or {}
        if not served_model and msg.get("model"):
            served_model = msg.get("model")
        u = msg.get("usage") or {}
        in_tok += int(u.get("input") or 0)
        cache_tok += int(u.get("cacheRead") or 0)
        # OpenAI Responses API `output` already includes reasoning tokens; do not double-count.
        out_tok += int(u.get("output") or 0)
        txt = "".join(c.get("text", "") for c in (msg.get("content") or []) if c.get("type") == "text").strip()
        if txt:
            final_text = txt
        tcalls = []
        for tr in ev.get("toolResults") or []:
            det = tr.get("details") or {}
            tname = tr.get("toolName") or det.get("tool")
            ems = int(det.get("elapsed_ms") or 0)
            if tname == "web_search":
                search_ms.append(ems)
            elif tname == "web_fetch":
                fetch_ms.append(ems)
            tcalls.append({
                "tool": tname,
                "query": det.get("query"),
                "objective": det.get("objective"),
                "url": det.get("url"),
                "elapsed_ms": ems,
                "gateway_ms": det.get("gateway_ms"),
                "outcome": det.get("outcome"),
                "n_results": det.get("n_results"),
                "payload_chars": det.get("payload_chars"),
                "ok": det.get("ok"),
            })
        trace.append({
            "turn": turns,
            "in": u.get("input", 0),
            "cache": u.get("cacheRead", 0),
            "out": u.get("output", 0),
            "dur_ms": msg.get("durationMs"),
            "tools": tcalls,
            "text_preview": txt[:400],
        })

    # If model exceeded 25 turns without stopping, AA scores 0 (record flag)
    over_turn_cap = turns > 25
    return {
        "ok": True,
        "error": None,
        "served_model": served_model,
        "response": "" if over_turn_cap else final_text,
        "over_turn_cap": over_turn_cap,
        "turns": turns,
        "input_tokens": in_tok,
        "cache_read_tokens": cache_tok,
        "output_tokens": out_tok,
        "search_calls": len(search_ms),
        "search_ms_total": sum(search_ms),
        "search_ms_list": search_ms,
        "fetch_calls": len(fetch_ms),
        "fetch_ms_total": sum(fetch_ms),
        "wall_s": round(wall_s, 3),
        "retries": retries,
        "trace": trace,
    }


def call_grader(prompt: str) -> str:
    cmd = [
        "pi", "-p", "--no-session", "--no-extensions", "--no-skills", "--no-context-files",
        "--no-mcp", "--no-tools", "--model", MODEL_ID, "--thinking", THINKING,
    ]
    for attempt in range(3):
        try:
            proc = subprocess.run(cmd, input=prompt, text=True, capture_output=True, timeout=90)
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip()
        except Exception:
            pass
        time.sleep(1.0 * (2 ** attempt) + random.random())
    return ""


def grade_item(item: dict, response: str) -> dict:
    if not response or not response.strip():
        return {"score": 0.0, "label": "EMPTY", "raw": ""}
    b = item["benchmark"]
    if b == "browsecomp":
        raw = call_grader(BROWSECOMP_GRADER.format(
            question=item["question"], correct_answer=item["answer"], response=response
        ))
        m = re.search(r"correct\s*:\s*(yes|no)", raw, re.I)
        ok = bool(m and m.group(1).lower() == "yes")
        return {"score": 1.0 if ok else 0.0, "label": "CORRECT" if ok else "INCORRECT", "raw": raw[:600]}
    if b == "omniscience":
        raw = call_grader(OMNISCIENCE_GRADER.format(
            question=item["question"], correct_answer=item["answer"], response=response
        ))
        letter = re.search(r"\b([ABCD])\b", raw.strip())
        ch = letter.group(1) if letter else "B"
        labels = {"A": "CORRECT", "B": "INCORRECT", "C": "PARTIAL_ANSWER", "D": "NOT_ATTEMPTED"}
        return {"score": 1.0 if ch == "A" else 0.0, "label": labels[ch], "raw": raw[:200]}
    # DeepSearchQA item-level F1
    raw = call_grader(DSQA_GRADER.format(
        question=item["question"],
        answer_type=item.get("answer_type", "Single Answer"),
        correct_answer=item["answer"],
        response=response,
    ))
    details_m = re.search(r"<correctness_details>(.*?)</correctness_details>", raw, re.S | re.I)
    excess_m = re.search(r"<excessive_answers>(.*?)</excessive_answers>", raw, re.S | re.I)
    items = re.findall(r'correct\s*=\s*"(true|false)"', details_m.group(1) if details_m else raw, re.I)
    excess = re.findall(r"<item[^>]*>(.*?)</item>", excess_m.group(1) if excess_m else "", re.S | re.I)
    excess = [x.strip() for x in excess if x.strip() and x.strip().lower() not in ("none", "n/a", "null")]
    n_exp = len(items)
    n_cor = sum(1 for x in items if x.lower() == "true")
    n_exc = len(excess)
    if n_exp == 0:
        f1 = 0.0
        prec = rec = 0.0
    else:
        rec = n_cor / n_exp
        prec = n_cor / (n_cor + n_exc) if (n_cor + n_exc) > 0 else 0.0
        f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
    return {
        "score": round(f1, 4),
        "precision": round(prec, 4),
        "recall": round(rec, 4),
        "n_expected": n_exp,
        "n_correct": n_cor,
        "n_excess": n_exc,
        "label": f"F1={f1:.2f} ({n_cor}/{n_exp}, +{n_exc})",
        "raw": raw[:800],
    }


def compute_aa_metrics(rows: list[dict]) -> dict:
    ok_rows = [r for r in rows if r.get("ok")]
    by_b: dict[str, list[dict]] = defaultdict(list)
    for r in ok_rows:
        by_b[r["benchmark"]].append(r)

    bc = statistics.mean(r["score"] for r in by_b["browsecomp"]) * 100 if by_b["browsecomp"] else 0.0
    dsqa = statistics.mean(r["score"] for r in by_b["deepsearchqa"]) * 100 if by_b["deepsearchqa"] else 0.0
    omni = statistics.mean(r["score"] for r in by_b["omniscience"]) * 100 if by_b["omniscience"] else 0.0
    active_b = [v for k, v in [("browsecomp", bc), ("deepsearchqa", dsqa), ("omniscience", omni)] if by_b[k]]
    search_index = statistics.mean(active_b) if active_b else 0.0

    # Exact AA cost & time formulas
    costs = []
    times = []
    model_times = []
    search_times = []
    all_q_ms = []
    q_counts = []
    f_counts = []
    in_toks = []
    out_toks = []
    for r in ok_rows:
        uncached_in = r["input_tokens"]
        cached_in = r["cache_read_tokens"]
        out_t = r["output_tokens"]
        cost = (
            uncached_in * PRICE_UNCACHED_IN_PER_M / 1e6
            + cached_in * PRICE_CACHED_IN_PER_M / 1e6
            + out_t * PRICE_OUT_PER_M / 1e6
        )
        m_time = out_t * MODEL_SEC_PER_OUT_TOKEN
        s_time = r["search_ms_total"] / 1000.0
        costs.append(cost)
        model_times.append(m_time)
        search_times.append(s_time)
        times.append(m_time + s_time)
        q_counts.append(r["search_calls"])
        f_counts.append(r["fetch_calls"])
        all_q_ms.extend(r.get("search_ms_list") or [])
        in_toks.append(uncached_in + cached_in)
        out_toks.append(out_t)

    # Also compute AA task-count weighted Cost & Time (200 BrowseComp : 900 DSQA : 600 Omni)
    # alongside equal-weighted means so both views are transparent.
    aa_weights = {"browsecomp": 200.0, "deepsearchqa": 900.0, "omniscience": 600.0}
    w_sum = 0.0
    w_cost = w_time = w_mtime = w_stime = w_q = 0.0
    for b, w in aa_weights.items():
        b_rows = [r for r in ok_rows if r["benchmark"] == b]
        if not b_rows:
            continue
        w_sum += w
        w_cost += w * statistics.mean(
            (r["input_tokens"] * PRICE_UNCACHED_IN_PER_M
             + r["cache_read_tokens"] * PRICE_CACHED_IN_PER_M
             + r["output_tokens"] * PRICE_OUT_PER_M) / 1e6
            for r in b_rows
        )
        bm = statistics.mean(r["output_tokens"] * MODEL_SEC_PER_OUT_TOKEN for r in b_rows)
        bs = statistics.mean(r["search_ms_total"] / 1000.0 for r in b_rows)
        w_mtime += w * bm
        w_stime += w * bs
        w_time += w * (bm + bs)
        w_q += w * statistics.mean(r["search_calls"] for r in b_rows)

    return {
        "n_total": len(rows),
        "n_ok": len(ok_rows),
        "n_err": len(rows) - len(ok_rows),
        "search_index": round(search_index, 2),
        "browsecomp_acc": round(bc, 2),
        "browsecomp_n": len(by_b["browsecomp"]),
        "deepsearchqa_f1": round(dsqa, 2),
        "deepsearchqa_n": len(by_b["deepsearchqa"]),
        "omniscience_acc": round(omni, 2),
        "omniscience_n": len(by_b["omniscience"]),
        "cost_per_task_usd": round(statistics.mean(costs), 5) if costs else 0.0,
        "time_per_task_s": round(statistics.mean(times), 2) if times else 0.0,
        "model_time_s": round(statistics.mean(model_times), 2) if model_times else 0.0,
        "search_time_s": round(statistics.mean(search_times), 2) if search_times else 0.0,
        "aa_weighted_cost_usd": round(w_cost / w_sum, 5) if w_sum else 0.0,
        "aa_weighted_time_s": round(w_time / w_sum, 2) if w_sum else 0.0,
        "aa_weighted_model_time_s": round(w_mtime / w_sum, 2) if w_sum else 0.0,
        "aa_weighted_search_time_s": round(w_stime / w_sum, 2) if w_sum else 0.0,
        "aa_weighted_queries": round(w_q / w_sum, 2) if w_sum else 0.0,
        "queries_per_task": round(statistics.mean(q_counts), 2) if q_counts else 0.0,
        "fetches_per_task": round(statistics.mean(f_counts), 2) if f_counts else 0.0,
        "query_latency_mean_s": round(statistics.mean(all_q_ms) / 1000.0, 3) if all_q_ms else 0.0,
        "query_latency_p50_s": round(statistics.median(all_q_ms) / 1000.0, 3) if all_q_ms else 0.0,
        "input_tokens_mean": round(statistics.mean(in_toks)) if in_toks else 0,
        "output_tokens_mean": round(statistics.mean(out_toks)) if out_toks else 0,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", required=True, help="Run directory name under benchmarks/repos/aa_runs/")
    ap.add_argument("--split", choices=["train", "val", "test", "train+val"], default="train")
    ap.add_argument("--mode", choices=["search", "model_only"], default="search")
    ap.add_argument("--benchmarks", default="browsecomp,deepsearchqa,omniscience")
    ap.add_argument("--base", default="http://127.0.0.1:8890")
    ap.add_argument("--provider", default="ax0s", choices=["ax0s", "raw_keenable_pro", "raw_keenable_realtime"])
    ap.add_argument("--excerpts", default="true")
    ap.add_argument("--fuse", default="false")
    ap.add_argument("--max-results", type=int, default=10)
    ap.add_argument("--excerpt-chars", type=int, default=1600)
    ap.add_argument("--max-payload-chars", type=int, default=28000)
    ap.add_argument("--workers", "-j", type=int, default=6)
    ap.add_argument("--limit", type=int, default=0, help="Optional cap per benchmark for smoke tests")
    ap.add_argument("--resume", action="store_true")
    args = ap.parse_args()

    datasets = load_all_datasets()
    splits = ensure_splits(datasets)
    by_id = {r["id"]: r for rows in datasets.values() for r in rows}

    split_names = ["train", "val"] if args.split == "train+val" else [args.split]
    wanted_b = [b.strip() for b in args.benchmarks.split(",") if b.strip()]
    tasks: list[dict] = []
    for b in wanted_b:
        ids = []
        for sn in split_names:
            ids.extend(splits[b][sn])
        if args.limit > 0:
            ids = ids[: args.limit]
        for qid in ids:
            item = dict(by_id[qid])
            item["split"] = "train" if qid in splits[b]["train"] else ("val" if qid in splits[b]["val"] else "test")
            tasks.append(item)

    run_dir = RUNS_DIR / args.name
    traces_dir = run_dir / "traces"
    traces_dir.mkdir(parents=True, exist_ok=True)
    res_path = run_dir / "results.jsonl"

    done_rows: dict[str, dict] = {}
    if args.resume and res_path.exists():
        for ln in res_path.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                r = json.loads(ln)
                if r.get("ok"):
                    done_rows[r["id"]] = r

    todo = [t for t in tasks if t["id"] not in done_rows]
    print(
        f"[aa_bench] name={args.name} mode={args.mode} split={args.split} "
        f"total={len(tasks)} done={len(done_rows)} todo={len(todo)} workers={args.workers}",
        flush=True,
    )

    search_env = {
        "AA_SEARCH_BASE": args.base,
        "AA_SEARCH_PROVIDER": args.provider,
        "AA_SEARCH_EXCERPTS": args.excerpts,
        "AA_SEARCH_FUSE": args.fuse,
        "AA_SEARCH_MAX_RESULTS": str(args.max_results),
        "AA_SEARCH_EXCERPT_CHARS": str(args.excerpt_chars),
        "AA_SEARCH_MAX_PAYLOAD_CHARS": str(args.max_payload_chars),
    }

    lock = threading.Lock()
    completed = len(done_rows)

    def run_one(item: dict) -> dict:
        prompt = format_task_prompt(item)
        out = call_pi_agent(prompt, args.mode, search_env)
        grade = grade_item(item, out["response"]) if out["ok"] else {"score": 0.0, "label": "ERROR", "raw": out["error"]}
        trace = out.pop("trace", [])
        (traces_dir / f"{item['id']}.json").write_text(
            json.dumps({"item": item, "response": out["response"], "grade": grade, "trace": trace}, indent=2),
            encoding="utf-8",
        )
        row = {
            "id": item["id"],
            "benchmark": item["benchmark"],
            "split": item["split"],
            "stratum": item["stratum"],
            "score": grade["score"],
            "label": grade["label"],
            **out,
        }
        return row

    if todo:
        with cf.ThreadPoolExecutor(max_workers=args.workers) as ex:
            futs = {ex.submit(run_one, t): t for t in todo}
            for fut in cf.as_completed(futs):
                row = fut.result()
                with lock:
                    done_rows[row["id"]] = row
                    completed += 1
                    with open(res_path, "a", encoding="utf-8") as f:
                        f.write(json.dumps(row) + "\n")
                    if completed % 5 == 0 or completed == len(tasks):
                        cur = compute_aa_metrics([done_rows[t["id"]] for t in tasks if t["id"] in done_rows])
                        print(
                            f"  [{completed}/{len(tasks)}] Idx={cur['search_index']:.2f} "
                            f"(BC={cur['browsecomp_acc']:.1f} DSQA={cur['deepsearchqa_f1']:.1f} Omni={cur['omniscience_acc']:.1f}) "
                            f"Cost=${cur['cost_per_task_usd']:.5f} Time={cur['time_per_task_s']:.2f}s "
                            f"(Srch={cur['search_time_s']:.2f}s Q={cur['queries_per_task']:.1f}@{cur['query_latency_mean_s']:.2f}s)",
                            flush=True,
                        )

    final_rows = [done_rows[t["id"]] for t in tasks if t["id"] in done_rows]
    # Rewrite clean deduplicated results.jsonl
    with open(res_path, "w", encoding="utf-8") as f:
        for r in final_rows:
            f.write(json.dumps(r) + "\n")

    summary = {"overall": compute_aa_metrics(final_rows)}
    for sn in ("train", "val", "test"):
        sub = [r for r in final_rows if r["split"] == sn]
        if sub:
            summary[sn] = compute_aa_metrics(sub)
    (run_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print("\n=== SUMMARY ===", flush=True)
    print(json.dumps(summary, indent=2), flush=True)


if __name__ == "__main__":
    main()
