# Benchmarks

This folder contains reproducible scripts and raw result files for four public benchmarks.

## Upstream benchmark repositories

| Track | Repository | Pinned commit | What it measures |
|---|---|---|---|
| Track 1 | `https://github.com/scrapinghub/article-extraction-benchmark` | `4a3bc979f76c0df73cb95fe272e2fc1b96f9f010` | Offline HTML main-text extraction on 181 articles |
| Track 2 | `https://github.com/WebCrawlerAPI/scraping-benchmark` | `944293a88f4ce5350a19be3287cd88447a48800f` | Live web scraping to Markdown on 867 valid URLs |
| Track 3 | `https://github.com/cloro-dev/web-search-api-benchmark` | `8d4d62a8c45c48c87170882c45f7d87e94b0fc5d` | End-to-end Search QA on SimpleQA Verified (1,000), FreshQA (358), and FRAMES (824) |
| Track 4 | `https://artificialanalysis.ai/agents/search-api` | `Stirrup / GPT-5.6 Luna (medium)` | Multi-turn agentic search on BrowseComp, DeepSearchQA, and AA-Omniscience v1.1 |

## Track 1: article extraction (Scrapinghub, 181/181 pages)

Saved summary: [`results/track1_scrapinghub_181.json`](results/track1_scrapinghub_181.json).

Scrapinghub ground truth stores plain text (`articleBody`). Because `ax0s-web-retrieval` outputs Markdown with inline links, `run_track1.py` reports both scores: with Markdown links unwrapped (`[text](url)` to `text`) for apples-to-apples comparison against plain-text extractors, and raw Markdown with URLs left in.

| Scoring mode | F1 | Precision | Recall | Speed |
|---|---|---|---|---|
| Plain text (links unwrapped) | **0.9705** (+/- 0.0037) | 0.9590 | 0.9823 | 11.9 ms/page |
| Raw Markdown (links intact) | 0.9172 (+/- 0.0056) | 0.8728 | 0.9664 | 11.9 ms/page |

Backends selected on the 181 pages: `trafilatura` (181). Ranks **#1 of 36** extractors on the Scrapinghub benchmark, ahead of AutoExtract (0.9700), `rs_trafilatura` (0.9700), `go_trafilatura` (0.9597), `trafilatura` (0.9575), and Diffbot (0.9509).

Reproduce:

```sh
git clone https://github.com/scrapinghub/article-extraction-benchmark.git benchmarks/repos/article-extraction-benchmark
cd app && uv run --frozen python ../benchmarks/run_track1.py \
  --dataset-dir ../benchmarks/repos/article-extraction-benchmark \
  --out ../benchmarks/results/track1_scrapinghub_181.json
```

## Track 2: live scraping to Markdown (WebCrawlerAPI, 867/867 valid URLs)

Saved raw JSONLs: [`results/track2_full_robots_on.jsonl`](results/track2_full_robots_on.jsonl) and [`results/track2_full_robots_off.jsonl`](results/track2_full_robots_off.jsonl).

Competitor numbers below come directly from the upstream `results/*/results.json` files filtered to the same 867 valid rows in `dataset-1-0-0.csv`. `ax0s-web-retrieval` runs without a headless browser and respects `robots.txt` by default, so its `ok` count is lower on JS-only and robots-disallowed URLs than cloud scrapers that run headless Chrome and ignore `robots.txt`.

| Scraper | OK / 867 | F1 (ok) | Coverage (ok) | Recall | Precision proxy | No-lie rate | Median chars | p50 latency | p95 latency (ok) |
|---|---|---|---|---|---|---|---|---|---|
| **ax0s-web-retrieval (robots off)** | **651** | **0.6290** | **94.3%** | **71.2%** | **70.1%** | **99.1%** | **3,020** | **467 ms** | **2.40 s** |
| **ax0s-web-retrieval (robots on)** | **628** | **0.6282** | **94.1%** | **71.3%** | **70.0%** | **99.0%** | **3,074** | **727 ms** | **3.11 s** |
| WebCrawlerAPI (headless Chrome) | 770 | 0.6218 | 92.6% | 72.6% | 70.1% | 99.1% | 3,959 | 8,295 ms | 34.11 s |
| Context.dev | 786 | 0.5669 | 92.6% | 78.8% | 60.2% | 98.0% | 5,989 | 3,561 ms | 13.56 s |
| Crawl4AI | 775 | 0.5605 | 92.3% | 75.7% | 60.5% | 98.2% | 4,954 | 1,604 ms | 22.66 s |
| Spider | 770 | 0.5202 | 88.7% | 73.0% | 60.6% | 98.8% | 6,229 | 5,755 ms | 47.03 s |
| Firecrawl | 839 | 0.5150 | 89.0% | 74.9% | 58.4% | 98.5% | 7,821 | 3,548 ms | 14.84 s |
| Crawlbase | 768 | 0.4646 | 74.9% | 46.6% | 83.1% | 99.7% | 717 | 9,841 ms | 67.52 s |
| Jina | 835 | 0.1783 | 87.4% | 73.5% | 28.3% | 96.4% | 16,399 | 5,388 ms | 17.06 s |

Paired head-to-head on exact shared OK URLs (`robots off`), `ax0s-web-retrieval` beats 6 of 7 competitors on F1: Jina (`+0.4439`, 548W/53L), Crawlbase (`+0.1050`, 354W/146L), Spider (`+0.0757`, 325W/238L), Firecrawl (`+0.0682`, 330W/233L), Crawl4AI (`+0.0524`, 330W/220L), and Context.dev (`+0.0446`, 283W/264L). On the 637 URLs both it and WebCrawlerAPI succeed on, headless-Chrome WebCrawlerAPI edges F1 by `+0.0170` while running `16.7x` slower on p50 (`8,311 ms` vs `501 ms` on OK URLs) and `14.2x` slower on p95 (`34.1 s` vs `2.40 s`).

Reproduce:

```sh
git clone https://github.com/WebCrawlerAPI/scraping-benchmark.git benchmarks/repos/scraping-benchmark
cd app && uv run --frozen python ../benchmarks/run_track2.py \
  --dataset-dir ../benchmarks/repos/scraping-benchmark \
  --out ../benchmarks/results/track2_full_robots_on.jsonl
```

Add `--no-robots` to reproduce the `robots_off` run.

## Track 3: Search QA (cloro-dev benchmark, leak-clean + support-checked)

Benchmark rules that matter for honesty:

1. Exclude `huggingface.co` and `kaggle.com` before excerpt fetching (`exclude_domains: ["huggingface.co", "kaggle.com"]`). Public search engines frequently return dataset mirrors for benchmark questions (especially FRAMES), which artificially inflates scores if left in.
2. Run the exact upstream `claude-haiku-5-5` reader, grader, and `SUPPORT_PROMPT` (`--support-check`) from `cloro-dev/web-search-api-benchmark` (`runs/haiku-2026-11/report.md`), using the same `--as-of` dates (`2026-11-05` for FreshQA, `2026-11-10` for FRAMES).

### Full dataset (2,182/2,182 questions: 1,000 SimpleQA Verified, 358 FreshQA, 824 FRAMES)

Saved raw JSONLs: [`results/track3_final_2182.jsonl`](results/track3_final_2182.jsonl) (current default build with Keenable primary + Wikipedia/Scholar + SearXNG fallback, run 2026-12-11, 0 leaks remaining, 0/2,182 search errors, p50 search latency 0.31 s, p95 0.93 s, p99 1.15 s) and [`results/track3_full_2182.jsonl`](results/track3_full_2182.jsonl) (earlier SearXNG-only baseline, 62.9% combined at 1.60 s p50).

Correct and supported (`--support-check`) with 95% Wilson confidence intervals, compared against all 10 published APIs in `runs/haiku-2026-11/report.md`:

| Search API | SimpleQA Verified (1,000) | FreshQA (358) | FRAMES (824) | Combined (2,182) |
|---|---|---|---|---|
| Cloro | 94.1% (92.5 to 95.4) | 79.9% (75.4 to 83.7) | 73.7% (70.6 to 76.6) | 84.1% (82.5 to 85.5) |
| Exa | 94.9% (93.4 to 96.1) | 81.8% (77.5 to 85.5) | 47.5% (44.1 to 50.9) | 74.8% (73.0 to 76.6) |
| Perplexity\* | 95.5% (94.0 to 96.6) | 79.1% (74.5 to 82.9) | 41.5% (38.2 to 44.9) | 72.4% (70.5 to 74.2) |
| **ax0s-web-retrieval\*** | **97.1% (95.9 to 98.0)** | **82.4% (78.1 to 86.0)** | **37.6% (34.4 to 41.0)** | **72.2% (70.3 to 74.1)** |
| Parallel | 94.7% (93.1 to 95.9) | 77.7% (73.1 to 81.7) | 41.4% (38.1 to 44.8) | 71.8% (69.8 to 73.6) |
| Keenable\* | 95.0% (93.5 to 96.2) | 74.3% (69.5 to 78.6) | 30.8% (27.8 to 34.1) | 67.4% (65.4 to 69.3) |
| Brave | 89.5% (87.4 to 91.3) | 79.6% (75.1 to 83.5) | 24.6% (21.8 to 27.7) | 63.4% (61.3 to 65.4) |
| ax0s-web-retrieval\* (SearXNG-only) | 90.9% (89.0 to 92.5) | 81.8% (77.5 to 85.5) | 20.8% (18.1 to 23.7) | 62.9% (60.9 to 64.9) |
| You.com | 88.3% (86.2 to 90.1) | 78.5% (73.9 to 82.4) | 21.6% (18.9 to 24.5) | 61.5% (59.4 to 63.5) |
| Tavily | 88.2% (86.1 to 90.1) | 71.2% (66.3 to 75.7) | 16.5% (14.1 to 19.2) | 58.3% (56.3 to 60.4) |
| Firecrawl | 87.9% (85.7 to 89.8) | 67.0% (62.0 to 71.7) | 14.9% (12.7 to 17.5) | 56.9% (54.8 to 59.0) |
| SerpApi (single) | 38.3% (35.3 to 41.4) | 54.7% (49.6 to 59.8) | 7.3% (5.7 to 9.3) | 29.3% (27.4 to 31.2) |

\* `huggingface.co` and `kaggle.com` excluded.

Accuracy before the support check on the current `ax0s-web-retrieval` build: SimpleQA 97.1% (971/1,000, 100.0% grounding, 0 rejected), FreshQA 86.3% (309/358, 95.5% grounding, 14 rejected), FRAMES 41.3% (340/824, 91.2% grounding), Combined 74.2% (1,620/2,182, 93.0% precision when attempted, 5.6% wrong-answer rate). Search latency across all 2,182 queries: p50 0.31 s, p95 0.93 s, p99 1.15 s (SimpleQA: 0.30 s p50, 0.90 s p95, 1.07 s p99; FreshQA: 0.32 s p50, 0.78 s p95, 0.99 s p99; FRAMES: 0.32 s p50, 0.96 s p95, 1.52 s p99).

### Earlier SearXNG-only calibration and FreshQA false-premise breakdown (all 11 APIs)

Computed directly from `results/track3_full_2182.jsonl` and `runs/haiku-2026-11/*/*.jsonl`:

| Search API | Combined Wrong % | Precision when attempted (`Acc \| Att`, 2,182) | FRAMES `Acc \| Att` | SimpleQA Grounding (`Sup / Cor`) | FreshQA Grounding (`Sup / Cor`) | FreshQA False-Premise (118 Qs) |
|---|---|---|---|---|---|---|
| **ax0s-web-retrieval\*** | **4.9%** | **93.0%** (#1) | **84.4%** (#1) | **100.0%** (0 rej, #1) | **93.9%** (19 rej, #1) | **74.6%** (88/118, #1) |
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

FreshQA false-premise split: `ax0s-web-retrieval` ranks **#1 of 11** on both `never-changing false-premise` (**74.6%**, 47/63) and `slow-changing false-premise` (**74.5%**, 41/55), and **#3** on `slow-changing` true-premise (**76.5%**, behind only Cloro and Exa at 78.3%). On SimpleQA topics, it ranks **tied #1** on TV shows (95.0%) and **#2** on Geography (93.7%).

Paired exact McNemar significance (`--support-check`): `ax0s-web-retrieval` posts statistically significant wins across **all three datasets** over Firecrawl (`p < 0.01`), Tavily (`p < 0.03`), and SerpApi (`p < 10^-19`); beats You.com on SimpleQA (`p = 0.032`); and beats Keenable on FreshQA (`p = 0.0013`).

Tail latency across the 1,000 SimpleQA queries (from `runs/simpleqa-2026-11/results/*.jsonl` and `results/track3_full_2182.jsonl`): `ax0s-web-retrieval` posts `1.65 s` p50, **`2.71 s` p95**, and **`3.36 s` p99** (`1.60 s` / `2.62 s` / `3.17 s` across all 2,182 queries; `1.42 s` / `2.10 s` on FreshQA) — tighter p95 than Exa (`2.86 s`), Firecrawl (`3.16 s`), Keenable-nodata (`3.39 s`), Tavily (`3.47 s`), Parallel (`4.08 s`), SerpApi (`35.5 s`), and Cloro (`76.6 s`), and **#3 of 11 on p99** behind only Perplexity (`0.67 s`) and Brave (`1.66 s`), tighter than You.com (`3.84 s`), Exa (`4.35 s`), Parallel (`4.43 s`), Firecrawl (`4.92 s`), Tavily (`5.01 s`), and Keenable (`7.44–14.9 s`).

Reproduce against a local `docker compose up -d` stack:

```sh
git clone https://github.com/cloro-dev/web-search-api-benchmark.git benchmarks/repos/web-search-api-benchmark
python3 benchmarks/run_track3.py \
  --dataset-dir benchmarks/repos/web-search-api-benchmark \
  --base http://127.0.0.1:8890 \
  --llm claude \
  --out benchmarks/results/track3_full_2182.jsonl \
  --resume
```

Pass `--llm anthropic` with `ANTHROPIC_API_KEY` set to call the Anthropic Messages API directly, or `--llm pi` when running through Pi.

## Track 4: Artificial Analysis Search API benchmark (Stirrup / GPT-5.6 Luna medium)

Harness: [`run_aa_bench.py`](run_aa_bench.py), [`aa_stirrup_ext.ts`](aa_stirrup_ext.ts), and [`aa_stirrup_fetch.py`](aa_stirrup_fetch.py). Implements Artificial Analysis's published Search API methodology: `GPT-5.6 Luna (medium)` as both answer model and grader, Stirrup 25-turn cap, `web_search` (`max_results=10`) plus fixed 15 s text-only `trafilatura` `web_fetch`, and pre-fetch contamination blocking on benchmark hosts and dataset strings.

Because Artificial Analysis evaluates on a 1,700-task pool (200 BrowseComp, 900 DeepSearchQA, 600 AA-Omniscience), we evaluate on stratified held-out splits (90 `val` + 180 `test` = 270 untouched tasks, 0 errors) and run live `raw_keenable_pro` on the exact same tasks to anchor local deltas directly to Artificial Analysis's published `Keenable Search (pro)` row (83.01 Index, 15.07 s Time, $0.00835 model cost).

### Measured local held-out results vs. live `raw_keenable_pro`

| Split | System | Search Index | BrowseComp | DeepSearchQA F1 | AA-Omniscience | AA-wt Cost (USD) | AA-wt Time | Input Tokens | Fetches / Task |
|---|---|---|---|---|---|---|---|---|---|
| 180 `test` (untouched) | **ax0s-web-retrieval (`pro`)** | **89.57** (+4.56, CI +0.19 to +9.12) | **83.33%** (50/60) | **95.37%** | **90.00%** (54/60) | **$0.00835** ($0 API) | **15.44 s** | 139,262 | 1.49 |
| 180 `test` (untouched) | `raw_keenable_pro` (anchor) | 85.01 | 78.33% (47/60) | 93.36% | 83.33% (50/60) | $0.00950 model (+$0.0294 API) | 15.49 s | 166,760 | 1.91 |
| 270 `val+test` (combined) | **ax0s-web-retrieval (`pro`)** | **88.35** (+3.44, CI +0.33 to +6.70) | **82.22%** (74/90) | **96.16%** | **86.67%** (78/90) | **$0.00843** ($0 API) | **15.69 s** | 134,209 | 1.48 |
| 270 `val+test` (combined) | `raw_keenable_pro` (anchor) | 84.91 | 78.89% (71/90) | 94.73% | 81.11% (73/90) | $0.00994 model (+$0.0306 API) | 16.21 s | 173,071 | 1.88 |

### Calibrated comparison to published Artificial Analysis leaderboard (2026-12-11)

Applying the 270-task paired delta to Artificial Analysis's published `Keenable Search (pro)` anchor gives an estimated public rank of **#1 on Search Index** (86.45 calibrated on 270 held-out tasks; 87.57 calibrated on the 180-task Pass 22 `test` split, ahead of #1 `Octen Search (premier, dynamic)` at 85.89), **#1 on Cost per Task** ($0.00708 calibrated / $0.00835 raw under self-hosted or Keenable 100k req/mo free-tier usage, ahead of #1 `TinyFish Search (web)` at $0.00862), and **#4 to #5 on Time per Task** (14.55 s calibrated, ahead of `Octen Search (premier)` at 15.27 s and `Keenable Search (pro)` at 15.07 s, behind #1 `Exa Search (lite, objective)` at 12.93 s and 81.91 Index). If deployed above Keenable's 100,000 req/mo free tier at Keenable's $4/1k paid overage rate, API fees would add about $0.0297 per task.

Reproduce:

```sh
python3 benchmarks/run_aa_bench.py \
  --name final_ax0s_pro_test \
  --split test \
  --workers 4 \
  --max-results 10 \
  --excerpt-chars 1600
```
