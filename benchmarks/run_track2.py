#!/usr/bin/env python3
"""Reproduce Track 2: WebCrawlerAPI/Firecrawl scraping-benchmark (867 valid live URLs).

Clone the upstream benchmark first:
    git clone https://github.com/WebCrawlerAPI/scraping-benchmark.git benchmarks/repos/scraping-benchmark

Run from the repository root:
    cd app && uv run python ../benchmarks/run_track2.py \
        --dataset-dir ../benchmarks/repos/scraping-benchmark \
        --out ../benchmarks/results/track2_full_robots_on.jsonl
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
import re
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

logging.disable(logging.CRITICAL)

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

from retrieval.config import Settings  # noqa: E402
from retrieval.service import Service  # noqa: E402

LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")


def normalize_text(text: str) -> str:
    s = LINK_RE.sub(r"\1", text or "").lower()
    return re.sub(r"\s+", " ", s).strip()


def tokenize(text: str) -> list[str]:
    return [t for t in re.split(r"[\W_]+", normalize_text(text), flags=re.U) if t]


def token_overlap(haystack: str, needle: str) -> float:
    nt = tokenize(needle)
    if not nt:
        return 0.0
    hs = set(tokenize(haystack))
    return sum(1 for t in nt if t in hs) / len(nt)


def score_row(md: str, truth: str, lie: str) -> dict:
    rec = token_overlap(md, truth)
    cov = rec >= 0.1
    lie_ov = token_overlap(md, lie)
    prec = 1.0 - lie_ov
    f1 = (2 * rec * prec / (rec + prec)) if (rec + prec) > 0 else 0.0
    lie_found = bool(lie) and (normalize_text(lie) in normalize_text(md))
    return {
        "recall": round(rec, 4),
        "covered": cov,
        "lieOverlap": round(lie_ov, 4),
        "precisionProxy": round(prec, 4),
        "f1": round(f1, 4),
        "lieFound": lie_found,
    }


def load_valid_rows(csv_path: Path, offset: int, limit: int) -> list[dict]:
    rows = []
    with csv_path.open("r", encoding="utf-8", errors="replace") as f:
        for r in csv.DictReader(f):
            if r.get("error"):
                continue
            rows.append({
                "id": r["id"],
                "url": r["url"],
                "truth": r.get("truth_text") or "",
                "lie": r.get("lie_text") or "",
            })
    return rows[offset : offset + limit]


def print_competitors(results_dir: Path, row_ids: list[str]) -> None:
    id_set = set(row_ids)
    if not results_dir.exists():
        return
    print("\nCompetitors on exact same URLs:")
    for p in sorted(results_dir.glob("*/results.json")):
        data = json.loads(p.read_text(encoding="utf-8"))
        sub = [r for r in data.get("results", []) if str(r.get("id")) in id_set]
        if len(sub) < len(row_ids) * 0.8:
            continue
        ok = [r for r in sub if r.get("status") == "ok"]
        if not ok:
            continue
        cov_ok = sum(1 for r in ok if r.get("covered")) / len(ok) * 100
        rec = sum(r["recall"] for r in ok) / len(ok) * 100
        prec = sum(r["precisionProxy"] for r in ok) / len(ok) * 100
        f1 = sum(r["f1"] for r in ok) / len(ok)
        na = sum(1 for r in ok if not r.get("lieFound")) / len(ok) * 100
        times = sorted(r["responseTimeMs"] for r in sub if isinstance(r.get("responseTimeMs"), (int, float)))
        p50 = int(times[len(times) // 2]) if times else 0
        print(
            f"  {p.parent.name:34s} ok={len(ok):3d}/{len(sub):3d} cov(ok)={cov_ok:5.1f}% "
            f"rec={rec:5.1f}% prec={prec:5.1f}% F1={f1:.4f} !lie={na:5.1f}% p50={p50:5d}ms"
        )


async def run_benchmark(dataset_dir: Path, offset: int, limit: int, respect_robots: bool, concurrency: int, out_path: Path | None) -> None:
    rows = load_valid_rows(dataset_dir / "dataset-1-0-0.csv", offset, limit)
    print(f"Running Track 2 ({len(rows)} valid URLs, respect_robots={respect_robots})...", flush=True)
    t_start = time.perf_counter()
    with tempfile.TemporaryDirectory() as td:
        s = Settings(
            data_dir=td,
            egress_proxy="",
            respect_robots=respect_robots,
            fetch_timeout=18.0,
            fetch_concurrency=concurrency,
            domain_interval=0.1,
        )
        svc = Service(s)
        try:
            sem = asyncio.Semaphore(concurrency)
            done_n = 0

            async def one(r: dict) -> dict:
                nonlocal done_n
                async with sem:
                    t0 = time.perf_counter()
                    try:
                        out_read = await svc.read(urls=[r["url"]], max_chars=200_000)
                        res = out_read["results"][0]
                        ms = int((time.perf_counter() - t0) * 1000)
                        err = res.get("error")
                        md = res.get("content") or ""
                        if err or res.get("outcome") == "failed" or not md.strip():
                            ecode = err.get("kind") or err.get("code") if isinstance(err, dict) else str(err or res.get("outcome") or "empty")
                            rec = {"id": r["id"], "url": r["url"], "status": "error", "error": ecode, "ms": ms}
                        else:
                            sc = score_row(md, r["truth"], r["lie"])
                            rec = {"id": r["id"], "url": r["url"], "status": "ok", "ms": ms, "backend": res.get("backend"), "len": len(md), **sc}
                    except Exception as e:
                        ms = int((time.perf_counter() - t0) * 1000)
                        rec = {"id": r["id"], "url": r["url"], "status": "error", "error": type(e).__name__, "ms": ms}
                    done_n += 1
                    if done_n % 200 == 0:
                        print(f"  progress: {done_n}/{len(rows)} ({time.perf_counter() - t_start:.0f}s)", flush=True)
                    return rec

            out = await asyncio.gather(*(one(r) for r in rows))
        finally:
            await svc.close()

    if out_path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text("\n".join(json.dumps(x) for x in out) + "\n", encoding="utf-8")

    ok = [r for r in out if r["status"] == "ok"]
    errs = Counter(r["error"] for r in out if r["status"] != "ok")
    backends = Counter(r["backend"] for r in ok)
    cov_ok = sum(1 for r in ok if r["covered"]) / max(1, len(ok)) * 100
    cov_all = sum(1 for r in ok if r["covered"]) / len(out) * 100
    rec_ok = sum(r["recall"] for r in ok) / max(1, len(ok)) * 100
    prec_ok = sum(r["precisionProxy"] for r in ok) / max(1, len(ok)) * 100
    f1_ok = sum(r["f1"] for r in ok) / max(1, len(ok))
    na_ok = sum(1 for r in ok if not r["lieFound"]) / max(1, len(ok)) * 100
    times = sorted(r["ms"] for r in out)
    p50 = times[len(times) // 2]
    p95 = times[int(len(times) * 0.95)]
    print(f"\nTrack 2 result ({len(out)} URLs, robots={respect_robots}, {time.perf_counter() - t_start:.0f}s):")
    print(
        f"  ax0s-web-retrieval: ok={len(ok)}/{len(out)} cov(ok)={cov_ok:.1f}% cov(all)={cov_all:.1f}% "
        f"rec={rec_ok:.1f}% prec={prec_ok:.1f}% F1(ok)={f1_ok:.4f} !lie={na_ok:.1f}% p50={p50}ms p95={p95}ms"
    )
    print(f"  backends={dict(backends)}")
    print(f"  errors={dict(errs)}")
    print_competitors(dataset_dir / "results", [r["id"] for r in rows])


def main() -> None:
    ap = argparse.ArgumentParser(description="Run WebCrawlerAPI/Firecrawl live scraping benchmark.")
    ap.add_argument("--dataset-dir", type=Path, required=True, help="Path to cloned scraping-benchmark repo")
    ap.add_argument("--offset", type=int, default=0)
    ap.add_argument("--limit", type=int, default=2000)
    ap.add_argument("--no-robots", action="store_true", help="Disable robots.txt checks (matches scrapers that ignore robots.txt)")
    ap.add_argument("--concurrency", type=int, default=24)
    ap.add_argument("--out", type=Path, help="Output JSONL path")
    args = ap.parse_args()
    asyncio.run(run_benchmark(args.dataset_dir.resolve(), args.offset, args.limit, not args.no_robots, args.concurrency, args.out))


if __name__ == "__main__":
    main()
