# Benchmarks

This folder contains reproducible scripts and raw result files for three public benchmarks.

## Upstream benchmark repositories

| Track | Repository | Pinned commit | What it measures |
|---|---|---|---|
| Track 1 | `https://github.com/scrapinghub/article-extraction-benchmark` | `4a3bc979f76c0df73cb95fe272e2fc1b96f9f010` | Offline HTML main-text extraction on 181 articles |
| Track 2 | `https://github.com/WebCrawlerAPI/scraping-benchmark` | `944293a88f4ce5350a19be3287cd88447a48800f` | Live web scraping to Markdown on 867 valid URLs |
| Track 3 | `https://github.com/cloro-dev/web-search-api-benchmark` | `8d4d62a8c45c48c87170882c45f7d87e94b0fc5d` | End-to-end Search QA on SimpleQA Verified (1,000), FreshQA (358), and FRAMES (824) |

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

| Scraper | OK / 867 | F1 (ok) | Recall | Precision proxy | No-lie rate | p50 latency |
|---|---|---|---|---|---|---|
| **ax0s-web-retrieval (robots off)** | **651** | **0.6290** | **71.2%** | **70.1%** | **99.1%** | **467 ms** |
| **ax0s-web-retrieval (robots on)** | **628** | **0.6282** | **71.3%** | **70.0%** | **99.0%** | **727 ms** |
| WebCrawlerAPI (headless Chrome) | 770 | 0.6218 | 72.6% | 70.1% | 99.1% | 8,295 ms |
| Context.dev | 786 | 0.5669 | 78.8% | 60.2% | 98.0% | 3,561 ms |
| Crawl4AI | 775 | 0.5605 | 75.7% | 60.5% | 98.2% | 1,604 ms |
| Spider | 770 | 0.5202 | 73.0% | 60.6% | 98.8% | 5,755 ms |
| Firecrawl | 839 | 0.5150 | 74.9% | 58.4% | 98.5% | 3,548 ms |
| Crawlbase | 768 | 0.4646 | 46.6% | 83.1% | 99.7% | 9,841 ms |
| Jina | 835 | 0.1783 | 73.5% | 28.3% | 96.4% | 5,388 ms |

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

Saved raw JSONL: [`results/track3_full_2182.jsonl`](results/track3_full_2182.jsonl) (run against a fresh local `docker compose up -d` stack on 2026-12-10/11, 0 leaks remaining, 1/2,182 search error, p50 search latency 1.60 s, p95 2.62 s).

Correct and supported (`--support-check`) with 95% Wilson confidence intervals, compared against all 10 published APIs in `runs/haiku-2026-11/report.md`:

| Search API | SimpleQA Verified (1,000) | FreshQA (358) | FRAMES (824) | Combined (2,182) |
|---|---|---|---|---|
| Cloro | 94.1% (92.5 to 95.4) | 79.9% (75.4 to 83.7) | 73.7% (70.6 to 76.6) | 84.1% (82.5 to 85.5) |
| Exa | 94.9% (93.4 to 96.1) | 81.8% (77.5 to 85.5) | 47.5% (44.1 to 50.9) | 74.8% (73.0 to 76.6) |
| Perplexity\* | 95.5% (94.0 to 96.6) | 79.1% (74.5 to 82.9) | 41.5% (38.2 to 44.9) | 72.4% (70.5 to 74.2) |
| Parallel | 94.7% (93.1 to 95.9) | 77.7% (73.1 to 81.7) | 41.4% (38.1 to 44.8) | 71.8% (69.8 to 73.6) |
| Keenable\* | 95.0% (93.5 to 96.2) | 74.3% (69.5 to 78.6) | 30.8% (27.8 to 34.1) | 67.4% (65.4 to 69.3) |
| Brave | 89.5% (87.4 to 91.3) | 79.6% (75.1 to 83.5) | 24.6% (21.8 to 27.7) | 63.4% (61.3 to 65.4) |
| **ax0s-web-retrieval\*** | **90.9% (89.0 to 92.5)** | **81.8% (77.5 to 85.5)** | **20.8% (18.1 to 23.7)** | **62.9% (60.9 to 64.9)** |
| You.com | 88.3% (86.2 to 90.1) | 78.5% (73.9 to 82.4) | 21.6% (18.9 to 24.5) | 61.5% (59.4 to 63.5) |
| Tavily | 88.2% (86.1 to 90.1) | 71.2% (66.3 to 75.7) | 16.5% (14.1 to 19.2) | 58.3% (56.3 to 60.4) |
| Firecrawl | 87.9% (85.7 to 89.8) | 67.0% (62.0 to 71.7) | 14.9% (12.7 to 17.5) | 56.9% (54.8 to 59.0) |
| SerpApi (single) | 38.3% (35.3 to 41.4) | 54.7% (49.6 to 59.8) | 7.3% (5.7 to 9.3) | 29.3% (27.4 to 31.2) |

\* `huggingface.co` and `kaggle.com` excluded.

Accuracy before the support check on `ax0s-web-retrieval`: SimpleQA 90.9% (909/1,000), FreshQA 87.2% (312/358), FRAMES 23.7% (195/824), Combined 64.9% (1,416/2,182). Median search latency per dataset: SimpleQA 1.65 s, FreshQA 1.42 s, FRAMES 1.62 s.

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
