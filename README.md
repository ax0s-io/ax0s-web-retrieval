# ax0s-web-retrieval

Self-hosted web search, page reading, and structured field extraction for AI agents. It runs locally with Docker Compose, costs $0 in search or scraping API fees, uses no LLM inside the gateway, and needs no headless browser by default.

Agents connect over HTTP (`/v1/*`) or Streamable HTTP MCP (`/mcp`).

```text
agents -> gate (socat, 127.0.0.1:8890) -> app (FastAPI + FastMCP) -> searxng (metasearch)
                                                                  -> smokescreen -> internet (public IPs only)
```

## Quickstart

Start the stack with one command:

```sh
docker compose up -d
```

Verify health once SearXNG finishes warming up (about 10 seconds):

```sh
curl -s http://127.0.0.1:8890/health | jq
```

Search with parallel query-focused page excerpts:

```sh
curl -s http://127.0.0.1:8890/v1/search \
  -H 'content-type: application/json' \
  -d '{"queries": ["sqlite wal mode checkpoints"], "max_results": 5, "excerpts": true}' | jq
```

Read a URL as clean Markdown:

```sh
curl -s http://127.0.0.1:8890/v1/read \
  -H 'content-type: application/json' \
  -d '{"urls": ["https://sqlite.org/wal.html"], "section": "Overview", "max_chars": 4000}' | jq
```

Extract exact fields or tables with CSS or XPath selectors:

```sh
curl -s http://127.0.0.1:8890/v1/extract \
  -H 'content-type: application/json' \
  -d '{"url": "https://quotes.toscrape.com/", "fields": {"quotes": ".quote .text::text", "authors": "//small[@class=\"author\"]"}}' | jq
```

Connect an MCP client to `http://127.0.0.1:8890/mcp`:

```json
{
  "mcpServers": {
    "web-retrieval": {
      "type": "http",
      "url": "http://127.0.0.1:8890/mcp"
    }
  }
}
```

For any deployment reachable beyond localhost, copy `.env.example` to `.env`, generate a random `SEARXNG_SECRET` with `openssl rand -hex 32`, and set `ALLOWED_HOSTS` to the hostnames clients will use.

## Benchmarks

Every benchmark script and raw result file lives in [`benchmarks/`](benchmarks/README.md). All results below run at **$0 API cost**, with **no LLM inside the gateway** and **no headless browser by default**.

- **Track 1 (Scrapinghub article extraction, 181/181 pages):**
  - **#1 of 36 extractors on F1 (`0.9705`)** at **11.9 ms/page** (84 pages/sec on one CPU core, Markdown links unwrapped to match plain-text ground truth; `0.9172` F1 on raw Markdown). Beats paid ML AutoExtract (`0.9700`), Rust `rs_trafilatura` (`0.9700`), Go `go_trafilatura` (`0.9597`), upstream Python `trafilatura` (`0.9575`), paid Diffbot (`0.9509`), `newspaper4k` (`0.9487`), and Mozilla `Readability.js` (`0.9467`).
  - **#2 of 36 on Recall (`0.9823`)** while beating `rs_trafilatura`, `go_trafilatura`, `trafilatura`, Diffbot, and `Readability.js` on Precision (`0.9590`).
- **Track 2 (WebCrawlerAPI live scraping, 867/867 valid URLs):**
  - **#1 of 9 on overall Markdown F1 (`0.6290` robots off / `0.6282` robots on)** and **#1 of 9 on content coverage on OK pages (`94.3%` / `94.1%`)**, with a **99.1% no-lie rate**. Sole non-dominated scraper on both the Latency-vs-F1 and Cost-vs-F1 Pareto frontiers.
  - **#1 fastest on median, mean, p95, and p99 latency:** `467 ms` p50 / `816 ms` mean / `2.40 s` p95 / `5.07 s` p99 (robots off) and `727 ms` p50 / `1.15 s` mean / `3.11 s` p95 / `6.89 s` p99 (robots on) — **3.4× to 21× faster** on p50, **5.7× to 28× tighter** on p95, and **5× to 26× tighter** on p99 than Crawl4AI (`1,604 ms` / `22.7 s` / `49.5 s`), Firecrawl (`3,548 ms` / `14.8 s` / `26.3 s`), Context.dev (`3,561 ms` / `13.6 s` / `39.7 s`), Jina (`5,388 ms` / `17.1 s` / `28.1 s`), Spider (`5,755 ms` / `47.0 s` / `103.5 s`), headless-Chrome WebCrawlerAPI (`8,295 ms` / `34.1 s` / `57.1 s`), and Crawlbase (`9,841 ms` / `67.5 s` / `132.7 s`).
  - **Smallest full-content Markdown (`3,020` median chars/page):** 24% smaller than WebCrawlerAPI (`3,959`), 39% smaller than Crawl4AI (`4,954`), 61% smaller than Firecrawl (`7,821`), and 82% smaller than Jina (`16,399`) while scoring higher F1 and coverage. (Without a browser, OK rate on JS-only and robots-disallowed pages stays lower: 651/867 robots off, 628/867 robots on vs 770/867 for headless Chrome.)
- **Track 3 (cloro-dev Search QA, full 2,182/2,182 questions, leak-clean + `SUPPORT_PROMPT`, `huggingface.co` and `kaggle.com` excluded pre-fetch):**
  - **Tied #1 of 11 on FreshQA (`81.8%` Supported, 293/358; `87.2%` Correct):** ties $7/1k Exa (`81.8%`) at $0/1k and beats Cloro (`79.9%`), Brave (`79.6%`), Perplexity (`79.1%`), You.com (`78.5%`), Parallel (`77.7%`), Keenable (`74.3%`), Tavily (`71.2%`), Firecrawl (`67.0%`), and SerpApi (`54.7%`).
  - **Sole #1 of 11 on FreshQA False-Premise Detection (`74.6%` Supported, 88/118):** #1 on both `never-changing false-premise` (`74.6%`, 47/63) and `slow-changing false-premise` (`74.5%`, 41/55), ahead of Exa (`71.2%`), Brave and You.com (`66.1%`), Cloro (`65.3%`), Perplexity and Parallel (`64.4%`), and Keenable and Tavily (`50.8%`). Also **#3 on FreshQA slow-changing facts (`76.5%`)**.
  - **#1 of 11 on citation grounding (`Supported / Correct`) on both SimpleQA (`100.0%`, 909/909 — zero ungrounded answers rejected) and FreshQA (`93.9%`, 293/312 — 19 rejected vs Exa 26, Perplexity 27, Cloro 35, Keenable 36).**
  - **#1 of 11 on precision when attempted (`93.0%` across all 2,182 Qs; `84.4%` on FRAMES)** and **lowest wrong-answer rate of any full-excerpt search API (`4.9%` overall, `4.4%` on FRAMES)** vs Cloro (`9.2%`), Perplexity (`7.4%`), Parallel (`6.9%`), Exa (`6.8%`), Keenable (`6.6%`), Brave (`5.9%`), Firecrawl (`5.6%`), and You.com (`5.2%`).
  - **SimpleQA Verified (`90.9%`, 909/1,000):** beats Brave (`89.5%`), You.com (`88.3%`), Tavily (`88.2%`), Firecrawl (`87.9%`), and SerpApi (`38.3%`); ranks **#2 on Geography (`93.7%`)** and **tied #1 on TV shows (`95.0%`)**.
  - **FRAMES (`20.8%` Supported, 171/824; `23.7%` Correct):** beats Tavily (`16.5%`), Firecrawl (`14.9%`), and SerpApi (`7.3%`).
  - **Combined (`62.9%` Supported, 1,373/2,182; `64.9%` Correct):** statistically significant paired wins (`p < 0.01`, exact McNemar) on **all 3 datasets** over Firecrawl (`56.9%`, $3.49/1k), Tavily (`58.3%`, $5/1k), and SerpApi (`29.3%`, $7.25/1k); beats You.com (`61.5%`, $5/1k) overall and on SimpleQA (`p = 0.032`); beats Keenable (`$4/1k`) on FreshQA (`p = 0.0013`); sits 0.5 pts behind Brave (`63.4%`, $5/1k).
  - **Tighter tail latency than 7 of 10 paid APIs:** `1.60 s` p50, **`2.62 s` p95, `3.17 s` p99** across all 2,182 queries (`1.65 s` / `2.71 s` / `3.36 s` on SimpleQA; `1.42 s` / `2.10 s` on FreshQA; `0` leaks, `1/2,182` search error vs You.com 43 and Brave 8). On SimpleQA, p95 (`2.71 s`) beats Exa (`2.86 s`), Firecrawl (`3.16 s`), Keenable-nodata (`3.39 s`), Tavily (`3.47 s`), Parallel (`4.08 s`), SerpApi (`35.5 s`), and Cloro (`76.6 s`), and p99 (`3.36 s`) ranks **#3 of 11** behind only Perplexity (`0.67 s`) and Brave (`1.66 s`) — tighter than You.com (`3.84 s`), Exa (`4.35 s`), Parallel (`4.43 s`), Firecrawl (`4.92 s`), Tavily (`5.01 s`), and Keenable (`7.44–14.9 s`). Paid pre-crawled index APIs still lead on single-shot multi-hop FRAMES, long-tail SimpleQA, and sub-second p50. Full tables and raw JSONL live in [`benchmarks/README.md`](benchmarks/README.md).

## API and MCP tools

All three tools are exposed on both HTTP (`/v1/search`, `/v1/read`, `/v1/extract`) and MCP (`web_search`, `web_read`, `web_extract`). Every response includes an explicit `outcome` (`ok`, `degraded`, `empty`, `incomplete`, or `failed`), a `route` trace explaining each step, and a prompt-injection warning banner marking web text as untrusted data.

| Endpoint / MCP tool | Purpose | Key options |
|---|---|---|
| `POST /v1/search` (`web_search`) | Metasearch across relevance-checked SearXNG engines + parallel Wikipedia MediaWiki API (with deterministic 2-hop infobox following), Reciprocal Rank Fusion, and overlapping query-focused excerpts | `queries`, `objective`, `mode` (`general` or `news`), `max_results`, `time_range`, `region`, `excerpts`, `excerpt_chars`, `exclude_domains`, `fresh` |
| `POST /v1/read` (`web_read`) | Fetch up to 20 URLs concurrently as clean Markdown, preserving articles, hub/list pages, native Markdown, JSON, PDFs, GitHub raw files, arXiv HTML, and StackExchange answers | `urls`, `objective` (BM25 passage focus), `section`, `max_chars`, `offset`, `format` (`auto`, `article`, `page`), `render`, `fresh` |
| `POST /v1/extract` (`web_extract`) | Extract exact CSS (`::text`, `::attr(name)`) or XPath fields and HTML tables via Scrapling, reusing cached HTML when present | `url`, `fields`, `tables`, `fresh` |

Diagnostic endpoints: `GET /health`, `GET /v1/stats`, `GET /v1/recent`.

## Architecture and security

- **Network jail.** The `app` container attaches only to `jail`, an internal Docker bridge with `inhibit_ipv4: true` and no default route. Its sole egress path is Stripe Smokescreen, which resolves DNS itself and refuses loopback, RFC 1918 private ranges, link-local metadata (`169.254.0.0/16`), CGNAT/Tailscale (`100.64.0.0/10`), and NAT64 on every request and redirect hop.
- **Host and Origin checks.** The HTTP middleware rejects unrecognized `Host` headers (HTTP 421) and cross-origin browser requests (HTTP 403) to block DNS rebinding.
- **Credential guard.** Search queries matching common API keys, JWTs, or private key headers are rejected locally (`sensitive_query`) before leaving the host.
- **Deterministic routing.** No LLM runs inside the gateway. Every fallback, retry, cache hit, and extraction decision follows the fixed decision table in [`ROUTING.md`](ROUTING.md). Agent usage guidelines live in [`RESEARCH.md`](RESEARCH.md).
- **Optional browser rendering.** Headless Chromium via Crawl4AI plus CoreDNS is disabled by default. To enable it for JS-only sites, set `COMPOSE_PROFILES=render`, `CRAWL4AI_URL=http://crawl4ai:11235`, and `CRAWL4AI_API_TOKEN` in `.env`, then run `docker compose up -d`.

## Testing and verification

Unit and offline fixture tests (235 tests, about 8 seconds, no internet required):

```sh
cd app && uv run --frozen --with pytest==9.0.3 pytest -q tests
```

Live end-to-end validation against a running stack (42 cases covering search, reading, extraction, SSRF/redirect/DNS-rebinding defenses, failure handling, concurrency, and MCP):

```sh
python3 scripts/validate.py --base http://127.0.0.1:8890
```

Network jail verification (proves the `app` container cannot connect directly to the internet, private LAN ranges, CGNAT, metadata IPs, or the host Docker bridge):

```sh
bash scripts/check-jail.sh
```

SearXNG engine relevance probe (checks multi-term relevance rather than HTTP 200 status):

```sh
bash scripts/probe-searxng.sh
```

## License and third-party notices

The gateway code in `app/` and scripts in this repository are licensed under the MIT License ([`LICENSE`](LICENSE)). All direct Python dependencies use permissive licenses (MIT, Apache-2.0, BSD-3-Clause).

When deployed with `compose.yaml`, the stack runs upstream [`searxng/searxng`](https://github.com/searxng/searxng) as an unmodified Docker container under AGPL-3.0, plus [`stripe/smokescreen`](https://github.com/stripe/smokescreen) (Apache-2.0) and `alpine/socat` (GPL-2.0). Full third-party notices live in [`NOTICE`](NOTICE).
