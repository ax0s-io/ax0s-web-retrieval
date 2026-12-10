#!/usr/bin/env python3
"""Reproduce Track 1: Scrapinghub article-extraction-benchmark (181 pages, offline HTML).

Clone the upstream benchmark first:
    git clone https://github.com/scrapinghub/article-extraction-benchmark.git benchmarks/repos/article-extraction-benchmark

Run from the repository root:
    cd app && uv run python ../benchmarks/run_track1.py \
        --dataset-dir ../benchmarks/repos/article-extraction-benchmark \
        --out ../benchmarks/results/track1_scrapinghub_181.json
"""

from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

from retrieval.content import extract_html  # noqa: E402

LINK_RE = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")


def main() -> None:
    ap = argparse.ArgumentParser(description="Run Scrapinghub 181-page extraction benchmark.")
    ap.add_argument("--dataset-dir", type=Path, required=True, help="Path to cloned article-extraction-benchmark repo")
    ap.add_argument("--out", type=Path, help="Optional JSON path for summary metrics")
    ap.add_argument("--bootstrap", type=int, default=200, help="Bootstrap resamples for standard deviation")
    args = ap.parse_args()

    dataset_dir = args.dataset_dir.resolve()
    sys.path.insert(0, str(dataset_dir))
    import evaluate as sh_eval  # type: ignore

    gt = json.loads((dataset_dir / "ground-truth.json").read_text(encoding="utf-8"))
    html_dir = dataset_dir / "html"

    plain_preds: dict[str, dict[str, str]] = {}
    raw_preds: dict[str, dict[str, str]] = {}
    backends: Counter[str] = Counter()

    t0 = time.perf_counter()
    for doc_id, meta in gt.items():
        raw = gzip.decompress((html_dir / f"{doc_id}.html.gz").read_bytes())
        doc, _step = extract_html(raw, meta.get("url") or f"https://example.invalid/{doc_id}")
        md = doc.get("content") or ""
        backends[doc.get("backend") or "unknown"] += 1
        raw_preds[doc_id] = {"articleBody": md}
        plain_preds[doc_id] = {"articleBody": LINK_RE.sub(r"\1", md)}
    elapsed_s = time.perf_counter() - t0

    plain_m = sh_eval.evaluate(gt, plain_preds, args.bootstrap)
    raw_m = sh_eval.evaluate(gt, raw_preds, args.bootstrap)
    ms_per_page = elapsed_s / max(1, len(gt)) * 1000.0

    print(
        f"Track 1 Scrapinghub ({len(gt)}/{len(gt)} pages, {elapsed_s:.2f}s, {ms_per_page:.1f} ms/page):\n"
        f"  Plain text (Markdown links unwrapped to match plain-text ground truth):\n"
        f"    F1        = {plain_m['f1']:.4f} +/- {plain_m['f1_std']:.4f}\n"
        f"    Precision = {plain_m['precision']:.4f} +/- {plain_m['precision_std']:.4f}\n"
        f"    Recall    = {plain_m['recall']:.4f} +/- {plain_m['recall_std']:.4f}\n"
        f"    Accuracy  = {plain_m['accuracy']:.4f} +/- {plain_m['accuracy_std']:.4f}\n"
        f"  Raw Markdown (links left intact):\n"
        f"    F1        = {raw_m['f1']:.4f} +/- {raw_m['f1_std']:.4f} "
        f"(P={raw_m['precision']:.4f}, R={raw_m['recall']:.4f})\n"
        f"  Backends    = {dict(backends)}"
    )

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        summary = {
            "dataset": "scrapinghub/article-extraction-benchmark",
            "pages": len(gt),
            "elapsed_s": round(elapsed_s, 3),
            "ms_per_page": round(ms_per_page, 2),
            "backends": dict(backends),
            "plain_text": {
                "f1": round(plain_m["f1"], 4),
                "f1_std": round(plain_m["f1_std"], 4),
                "precision": round(plain_m["precision"], 4),
                "precision_std": round(plain_m["precision_std"], 4),
                "recall": round(plain_m["recall"], 4),
                "recall_std": round(plain_m["recall_std"], 4),
                "accuracy": round(plain_m["accuracy"], 4),
                "accuracy_std": round(plain_m["accuracy_std"], 4),
            },
            "raw_markdown": {
                "f1": round(raw_m["f1"], 4),
                "f1_std": round(raw_m["f1_std"], 4),
                "precision": round(raw_m["precision"], 4),
                "recall": round(raw_m["recall"], 4),
            },
        }
        args.out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        print(f"Saved summary to {args.out}")


if __name__ == "__main__":
    main()
