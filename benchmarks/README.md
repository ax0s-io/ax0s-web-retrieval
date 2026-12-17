# Benchmarks

This folder contains reproducible scripts and raw result files for three public benchmarks run against the self-hosted `ax0s-web-retrieval` stack ($0 API fees, no LLM inside the gateway, no headless browser).

## Upstream benchmark repositories

| Track | Repository | Pinned commit | What it measures |
|---|---|---|---|
| Track 1 | `https://github.com/scrapinghub/article-extraction-benchmark` | `4a3bc979f76c0df73cb95fe272e2fc1b96f9f010` | Offline HTML main-text extraction on 181 articles |
| Track 2 | `https://github.com/WebCrawlerAPI/scraping-benchmark` | `944293a88f4ce5350a19be3287cd88447a48800f` | Live web scraping to Markdown on 867 valid URLs |
| Track 3 | `https://github.com/cloro-dev/web-search-api-benchmark` | `8d4d62a8c45c48c87170882c45f7d87e94b0fc5d` | End-to-end Search QA on SimpleQA Verified (1,000), FreshQA (358), and FRAMES (824) |

## Track 1: article extraction (Scrapinghub, 181/181 pages)

Saved summary: [`results/track1_scrapinghub_181.json`](results/track1_scrapinghub_181.json) (measured on `v0.2.0`).

Scrapinghub ground truth stores plain text (`articleBody`). Because `ax0s-web-retrieval` outputs Markdown with inline links, `run_track1.py` reports both scores: with Markdown links unwrapped (`[text](url)` to `text`) for apples-to-apples comparison against plain-text extractors, and raw Markdown with URLs left in.

| Scoring mode | F1 | Precision | Recall | Speed |
|---|---|---|---|---|
| Plain text (links unwrapped) | **0.9713** (+/- 0.0039) | 0.9607 | 0.9821 | 12.1 ms/page |
| Raw Markdown (links intact) | 0.9174 (+/- 0.0061) | 0.8737 | 0.9656 | 12.1 ms/page |

Backends selected on the 181 pages: `trafilatura` (180) and `page-markdown` (1), total elapsed `2.194 s` (82 pages/sec on one CPU core). Ranks **#1 of 36** extractors on F1 and **#2 among extractors with F1 >= 0.90** on Recall (behind `rs_trafilatura` at `0.990`), ahead of AutoExtract (0.9700), `rs_trafilatura` (0.9700), `go_trafilatura` (0.9597), upstream `trafilatura` (0.9575), Diffbot (0.9509), `newspaper4k` (0.9487), and `Readability.js` (0.9467).

Reproduce:

```sh
git clone https://github.com/scrapinghub/article-extraction-benchmark.git benchmarks/repos/article-extraction-benchmark
cd app && uv run --frozen python ../benchmarks/run_track1.py \
  --dataset-dir ../benchmarks/repos/article-extraction-benchmark \
  --out ../benchmarks/results/track1_scrapinghub_181.json
```

## Track 2: live scraping to Markdown (WebCrawlerAPI, 867/867 valid URLs)

Saved raw JSONLs (measured at commit `61cfccd`, Dec 10, 2026, before `v0.2.0`): [`results/track2_full_robots_off.jsonl`](results/track2_full_robots_off.jsonl) and [`results/track2_full_robots_on.jsonl`](results/track2_full_robots_on.jsonl).

Competitor numbers below come directly from the upstream `results/*/results.json` files filtered to the same 867 valid rows in `dataset-1-0-0.csv`. `ax0s-web-retrieval` runs without a headless browser and respects `robots.txt` by default, so its `ok` count is lower on JS-only and robots-disallowed URLs than cloud scrapers that run headless Chrome and ignore `robots.txt`.

### Extraction quality and size (OK pages)

| Scraper | OK / 867 | F1 (OK) | Coverage (OK) | Recall (OK) | Precision proxy (OK) | No-lie rate (OK) | Median chars (OK) |
|---|---|---|---|---|---|---|---|
| **ax0s-web-retrieval (robots off)** | 651 | **0.6290** | **94.3%** | 71.2% | 70.1% | 99.1% | **3,020** |
| **ax0s-web-retrieval (robots on)** | 628 | **0.6282** | **94.1%** | 71.3% | 70.0% | 99.0% | **3,060** |
| WebCrawlerAPI (headless Chrome) | 770 | 0.6218 | 92.6% | 72.6% | 70.1% | 99.1% | 3,959 |
| Context.dev | 786 | 0.5669 | 92.6% | 78.8% | 60.2% | 98.0% | 5,989 |
| Crawl4AI | 775 | 0.5605 | 92.3% | 75.7% | 60.5% | 98.2% | 4,954 |
| Spider | 770 | 0.5202 | 88.7% | 73.0% | 60.6% | 98.8% | 6,229 |
| Firecrawl | 839 | 0.5150 | 89.0% | 74.9% | 58.4% | 98.5% | 7,821 |
| Crawlbase | 768 | 0.4646 | 74.9% | 46.6% | 83.1% | 99.7% | 717 |
| Jina | 835 | 0.1783 | 87.4% | 73.5% | 28.3% | 96.4% | 16,399 |

Note on `robots on` median chars: with an even OK count (`628`), the exact midpoint median is `(3,045 + 3,074) / 2 = 3,059.5` (rounded to `3,060`).

### Latency breakdown (all 867 URLs vs OK pages only)

Because failed fetches can either return quickly (robots disallow, DNS error, 403) or hit the fetch timeout, all-867 and OK-only latency distributions are reported separately.

| Run | Scope | p50 | Mean | p95 | p99 |
|---|---|---|---|---|---|
| ax0s-web-retrieval (robots off) | All 867 URLs | 467 ms | 912 ms | 2.47 s | 9.58 s |
| ax0s-web-retrieval (robots off) | OK pages only (651) | 501 ms | 816 ms | 2.40 s | 5.07 s |
| ax0s-web-retrieval (robots on) | All 867 URLs | 727 ms | 1.11 s | 3.13 s | 6.39 s |
| ax0s-web-retrieval (robots on) | OK pages only (628) | 770 ms | 1.15 s | 3.11 s | 6.89 s |

Upstream competitor latencies on the same 867 URLs (p50 all-867 / p95 OK / p99 OK): Crawl4AI (`1,604 ms` / `22.7 s` / `49.5 s`), Firecrawl (`3,548 ms` / `14.8 s` / `26.3 s`), Context.dev (`3,561 ms` / `13.6 s` / `39.7 s`), Jina (`5,388 ms` / `17.1 s` / `28.1 s`), Spider (`5,755 ms` / `47.0 s` / `103.5 s`), WebCrawlerAPI (`8,295 ms` / `34.1 s` / `57.1 s`), and Crawlbase (`9,841 ms` / `67.5 s` / `132.7 s`).

Paired head-to-head on exact shared OK URLs (`robots off`), `ax0s-web-retrieval` beats 6 of 7 competitors on F1: Jina (`+0.4439`, 548W/53L), Crawlbase (`+0.1050`, 354W/146L), Spider (`+0.0757`, 325W/238L), Firecrawl (`+0.0682`, 330W/233L), Crawl4AI (`+0.0524`, 330W/220L), and Context.dev (`+0.0446`, 283W/264L). On the 637 URLs both it and WebCrawlerAPI succeed on, headless-Chrome WebCrawlerAPI edges F1 by `+0.0170` while running `16.6x` slower on OK p50 (`8,311 ms` vs `501 ms`) and `14.2x` slower on OK p95 (`34.1 s` vs `2.40 s`).

Reproduce:

```sh
git clone https://github.com/WebCrawlerAPI/scraping-benchmark.git benchmarks/repos/scraping-benchmark
cd app && uv run --frozen python ../benchmarks/run_track2.py \
  --dataset-dir ../benchmarks/repos/scraping-benchmark \
  --out ../benchmarks/results/track2_full_robots_on.jsonl
```

Add `--no-robots` to reproduce the `robots_off` run.

## Track 3: Search QA (cloro-dev benchmark, self-hosted SearXNG-only)

Saved raw JSONL (measured at commit `61cfccd`, Dec 10, 2026, before `v0.2.0`): [`results/track3_full_2182.jsonl`](results/track3_full_2182.jsonl) (2,182/2,182 questions, 0 benchmark-mirror leaks remaining, 1 failed search row on FRAMES `#496`).

Benchmark rules and methodological limits:

1. Exclude `huggingface.co` and `kaggle.com` before excerpt fetching (`exclude_domains: ["huggingface.co", "kaggle.com"]`). Public search engines frequently return dataset mirrors for benchmark questions (especially FRAMES), which inflates scores if left in.
2. Run the exact upstream `claude-haiku-5-5` reader, grader, and `SUPPORT_PROMPT` (`--support-check`) from `cloro-dev/web-search-api-benchmark` (`runs/haiku-2026-11/report.md`), using the same `--as-of` dates (`2026-11-05` for FreshQA, `2026-11-10` for FRAMES).
3. **Timing drift caveat:** all 10 published competitor baselines were run in Nov 2026, whereas `ax0s-web-retrieval` ran in Dec 2026. Live web drift over that month can move scores on FreshQA and recent facts.
4. **Multi-hop recall limit:** this artifact measures the single-hop self-hosted SearXNG-only stack, whose single-query recall caps multi-hop FRAMES scores (`20.8%`).

### Full dataset (2,182/2,182 questions: 1,000 SimpleQA Verified, 358 FreshQA, 824 FRAMES)

Correct and supported (`--support-check`) with 95% Wilson confidence intervals, compared against all 10 published APIs in `runs/haiku-2026-11/report.md`:

| Search API | SimpleQA Verified (1,000) | FreshQA (358) | FRAMES (824) | Combined (2,182) |
|---|---|---|---|---|
| Cloro | 94.1% (92.5 to 95.4) | 79.9% (75.4 to 83.7) | 73.7% (70.6 to 76.6) | 84.1% (82.5 to 85.5) |
| Exa | 94.9% (93.4 to 96.1) | 81.8% (77.5 to 85.5) | 47.5% (44.1 to 50.9) | 74.8% (73.0 to 76.6) |
| Perplexity\* | 95.5% (94.0 to 96.6) | 79.1% (74.5 to 82.9) | 41.5% (38.2 to 44.9) | 72.4% (70.5 to 74.2) |
| Parallel | 94.7% (93.1 to 95.9) | 77.7% (73.1 to 81.7) | 41.4% (38.1 to 44.8) | 71.8% (69.8 to 73.6) |
| Keenable\* | 95.0% (93.5 to 96.2) | 74.3% (69.5 to 78.6) | 30.8% (27.8 to 34.1) | 67.4% (65.4 to 69.3) |
| Brave | 89.5% (87.4 to 91.3) | 79.6% (75.1 to 83.5) | 24.6% (21.8 to 27.7) | 63.4% (61.3 to 65.4) |
| **ax0s-web-retrieval\* (self-hosted)** | **90.9% (89.0 to 92.5)** | **81.8% (77.5 to 85.5)** | **20.8% (18.1 to 23.7)** | **62.9% (60.9 to 64.9)** |
| You.com | 88.3% (86.2 to 90.1) | 78.5% (73.9 to 82.4) | 21.6% (18.9 to 24.5) | 61.5% (59.4 to 63.5) |
| Tavily | 88.2% (86.1 to 90.1) | 71.2% (66.3 to 75.7) | 16.5% (14.1 to 19.2) | 58.3% (56.3 to 60.4) |
| Firecrawl | 87.9% (85.7 to 89.8) | 67.0% (62.0 to 71.7) | 14.9% (12.7 to 17.5) | 56.9% (54.8 to 59.0) |
| SerpApi (single) | 38.3% (35.3 to 41.4) | 54.7% (49.6 to 59.8) | 7.3% (5.7 to 9.3) | 29.3% (27.4 to 31.2) |

\* `huggingface.co` and `kaggle.com` excluded.

Accuracy before the support check on `results/track3_full_2182.jsonl`: SimpleQA `90.9%` (`909/1,000`, `100.0%` grounding, `0` rejected), FreshQA `87.2%` (`312/358`, `93.9%` grounding, `19` rejected), FRAMES `23.7%` (`195/824`, `87.7%` grounding, `24` rejected, `1` failed search row), Combined `64.9%` (`1,416/2,182`, `97.0%` grounding, `43` rejected).

### Calibration, grounding, and FreshQA false-premise breakdown (all 11 APIs)

Computed directly from `results/track3_full_2182.jsonl` and `runs/haiku-2026-11/*/*.jsonl`:

| Search API | Combined Wrong % | Precision when attempted (`Acc \| Att`, 2,182) | FRAMES `Acc \| Att` | SimpleQA Grounding (`Sup / Cor`) | FreshQA Grounding (`Sup / Cor`) | FreshQA False-Premise (118 Qs) |
|---|---|---|---|---|---|---|
| **ax0s-web-retrieval\* (self-hosted)** | **4.9%** | **93.0%** (#1) | **84.4%** (#1) | **100.0%** (0 rej, #1) | **93.9%** (19 rej, #1) | **74.6%** (88/118, #1) |
| Exa | 6.8% | 91.8% | 82.9% | 99.9% (1 rej) | 91.8% (26 rej) | 71.2% (84/118) |
| Brave | 5.9% | 91.7% | 78.6% | 99.8% (2 rej) | 91.3% (27 rej) | 66.1% (78/118) |
| You.com | 5.2% | 92.5% | 79.2% | 99.7% (3 rej) | 90.9% (28 rej) | 66.1% (78/118) |
| Cloro | 9.2% | 90.6% | 82.0% | 97.5% (24 rej) | 89.1% (35 rej) | 65.3% (77/118) |
| Parallel | 6.9% | 91.4% | 84.1% | 99.7% (3 rej) | 92.4% (23 rej) | 64.4% (76/118) |
| Perplexity\* | 7.4% | 90.9% | 80.5% | 99.8% (2 rej) | 91.3% (27 rej) | 64.4% (76/118) |
| Keenable\* | 6.6% | 91.4% | 79.4% | 99.6% (4 rej) | 88.1% (36 rej) | 50.8% (60/118) |
| Tavily | 4.9% | 92.5% | 77.2% | 99.2% (7 rej) | 87.6% (36 rej) | 50.8% (60/118) |
| Firecrawl | 5.6% | 91.4% | 74.7% | 99.2% (7 rej) | 83.3% (48 rej) | 48.3% (57/118) |
| SerpApi (single) | 4.6% | 87.4% | 76.5% | 98.5% (6 rej) | 79.4% (51 rej) | 29.7% (35/118) |

FreshQA false-premise split: `ax0s-web-retrieval` ranks **#1 of 11** on both `never-changing false-premise` (**74.6%**, 47/63) and `slow-changing false-premise` (**74.5%**, 41/55), and **#3** on `slow-changing` true-premise (**76.5%**, behind Cloro and Exa at 78.3%). On SimpleQA topics, it ranks **tied #1** on TV shows (95.0%) and **#2** on Geography (93.7%).

Paired exact McNemar significance (`--support-check`): `ax0s-web-retrieval` posts statistically significant wins across all three datasets over Firecrawl (`p < 0.01`), Tavily (`p < 0.03`), and SerpApi (`p < 10^-19`); beats You.com on SimpleQA (`p = 0.032`); and beats Keenable on FreshQA (`p = 0.0013`).

### Search latency (self-hosted Track 3)

From `results/track3_full_2182.jsonl`:

| Dataset | Queries | p50 | p95 | p99 |
|---|---|---|---|---|
| SimpleQA Verified | 1,000 | 1.65 s | 2.71 s | 3.36 s |
| FreshQA | 358 | 1.42 s | 2.10 s | 2.73 s |
| FRAMES | 824 | 1.62 s | 2.61 s | 3.12 s |
| Combined | 2,182 | 1.60 s | 2.62 s | 3.17 s |

On the 1,000 SimpleQA queries (compared against `runs/simpleqa-2026-11/results/*.jsonl`), `2.71 s` p95 is tighter than Exa (`2.86 s`), Firecrawl (`3.16 s`), Tavily (`3.47 s`), Parallel (`4.08 s`), SerpApi (`35.5 s`), and Cloro (`76.6 s`), and `3.36 s` p99 ranks **#3 of 11** behind Perplexity (`0.67 s`) and Brave (`1.66 s`), tighter than You.com (`3.84 s`), Exa (`4.35 s`), Parallel (`4.43 s`), Firecrawl (`4.92 s`), and Tavily (`5.01 s`).

Reproduce against a local `docker compose up -d` stack (default `KEENABLE_ENABLED=false`):

```sh
git clone https://github.com/cloro-dev/web-search-api-benchmark.git benchmarks/repos/web-search-api-benchmark
python3 benchmarks/run_track3.py \
  --dataset-dir benchmarks/repos/web-search-api-benchmark \
  --base http://127.0.0.1:8890 \
  --llm anthropic \
  --out benchmarks/results/track3_full_2182.jsonl \
  --resume
```

Set `ANTHROPIC_API_KEY` when using `--llm anthropic` (or pass `--llm claude` to call the Claude CLI).
