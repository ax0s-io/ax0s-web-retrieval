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
  - **#1 of 8 on overall Markdown F1 (`0.6290` robots off / `0.6282` robots on)** and **#1 of 8 on content coverage on OK pages (`94.3%` / `94.1%`)**, with a **99.1% no-lie rate**. Sole non-dominated scraper on both the Latency-vs-F1 and Cost-vs-F1 Pareto frontiers.
  - **#1 fastest on median, mean, p95, and p99 latency:** `467 ms` p50 / `816 ms` mean / `2.40 s` p95 / `5.07 s` p99 (robots off) and `727 ms` p50 / `1.15 s` mean / `3.11 s` p95 / `6.89 s` p99 (robots on) — **3.4× to 21× faster** on p50, **5.7× to 28× tighter** on p95, and **5× to 26× tighter** on p99 than Crawl4AI (`1,604 ms` / `22.7 s` / `49.5 s`), Firecrawl (`3,548 ms` / `14.8 s` / `26.3 s`), Context.dev (`3,561 ms` / `13.6 s` / `39.7 s`), Jina (`5,388 ms` / `17.1 s` / `28.1 s`), Spider (`5,755 ms` / `47.0 s` / `103.5 s`), headless-Chrome WebCrawlerAPI (`8,295 ms` / `34.1 s` / `57.1 s`), and Crawlbase (`9,841 ms` / `67.5 s` / `132.7 s`).
  - **Smallest full-content Markdown (`3,020` median chars/page):** 24% smaller than WebCrawlerAPI (`3,959`), 39% smaller than Crawl4AI (`4,954`), 61% smaller than Firecrawl (`7,821`), and 82% smaller than Jina (`16,399`) while scoring higher F1 and coverage. (Without a browser, OK rate on JS-only and robots-disallowed pages stays lower: 651/867 robots off, 628/867 robots on vs 770/867 for headless Chrome.)
- **Track 3 (cloro-dev Search QA, full 2,182/2,182 questions, leak-clean + `SUPPORT_PROMPT`, `huggingface.co` and `kaggle.com` excluded pre-fetch, 0 search errors, 0 leaks):**
  - **#1 of 11 on SimpleQA Verified (`97.1%` Supported, 971/1,000, 100.0% citation grounding with 0 rejected):** beats Perplexity (`95.5%`), Keenable (`95.0%`), Exa (`94.9%`), Parallel (`94.7%`), Cloro (`94.1%`), Brave (`89.5%`), You.com (`88.3%`), Tavily (`88.2%`), and Firecrawl (`87.9%`).
  - **#1 of 11 on FreshQA (`82.4%` Supported, 295/358; `86.3%` Correct; `95.5%` citation grounding, #1 of 11):** beats Exa (`81.8%`), Cloro (`79.9%`), Brave (`79.6%`), Perplexity (`79.1%`), You.com (`78.5%`), Parallel (`77.7%`), Keenable (`74.3%`), Tavily (`71.2%`), and Firecrawl (`67.0%`).
  - **FRAMES (`37.6%` Supported, 310/824; `41.3%` Correct):** up 16.8 points from SearXNG-only (`20.8%`), beating Keenable (`30.8%`), Brave (`24.6%`), You.com (`21.6%`), Tavily (`16.5%`), and Firecrawl (`14.9%`).
  - **Combined (`72.2%` Supported, 1,576/2,182; `74.2%` Correct; `93.0%` precision when attempted, #1 of 11):** tied #3 of 11 alongside Perplexity (`72.4%`), beating Parallel (`71.8%`), raw Keenable (`67.4%`), Brave (`63.4%`), You.com (`61.5%`), Tavily (`58.3%`), Firecrawl (`56.9%`), and SerpApi (`29.3%`), at **`0.31 s` p50 / `0.93 s` p95 / `1.15 s` p99** (`1.07 s` SimpleQA p99, #2 of 11 behind only Perplexity). Full tables (including SearXNG-only `62.9%` baseline) live in [`benchmarks/README.md`](benchmarks/README.md).
- **Track 4 (Artificial Analysis Search API benchmark, Stirrup 25-turn cap, GPT-5.6 Luna medium, 270 untouched held-out tasks paired head-to-head against live `raw_keenable_pro`):**
  - **180-task untouched `test` split (60 BrowseComp, 60 DeepSearchQA, 60 AA-Omniscience, 0 errors):** **`89.57` Search Index** (`+4.56` over raw Keenable Pro `85.01`, 95% bootstrap CI `[+0.19, +9.12]`: BrowseComp `83.3%` vs `78.3%`, DeepSearchQA `95.4%` vs `93.4%`, Omniscience `90.0%` vs `83.3%`), **`$0.00835`** AA-weighted cost (`$0` API), and **`15.44 s`** AA-weighted time (`1.49` fetches vs `1.91`, `-16.5%` input tokens).
  - **270-task combined held-out (`90 val + 180 test`, 0 errors):** **`88.35` Search Index** (`+3.44` over raw Keenable Pro `84.91`, 95% CI `[+0.33, +6.70]`). Anchored to Artificial Analysis's published `Keenable Search (pro)` baseline (`83.01` Index, `15.07 s` Time, `$0.00835` model cost), this calibrates to **`86.45` Search Index** (`87.57` on the 180-task `test` split, estimated **#1** ahead of Octen Premier `85.89`), **`$0.00708` Cost per Task** (estimated **#1** under self-hosted/free-tier `$0` API ahead of TinyFish `$0.00862`), and **`14.55 s` Time per Task** (estimated **#4 to #5**, faster than Octen Premier `15.27 s` and Keenable Pro `15.07 s`, behind Exa Lite `12.93 s`). Full methodology and cost caveats live in [`benchmarks/README.md`](benchmarks/README.md).

## API and MCP tools

All three tools are exposed on both HTTP (`/v1/search`, `/v1/read`, `/v1/extract`) and MCP (`web_search`, `web_read`, `web_extract`). Every response includes an explicit `outcome` (`ok`, `degraded`, `empty`, `incomplete`, or `failed`), a `route` trace explaining each step, and a prompt-injection warning banner marking web text as untrusted data.

| Endpoint / MCP tool | Purpose | Key options |
|---|---|---|
| `POST /v1/search` (`web_search`) | Neural web search (Keenable primary with selective unquoted semantic rescue and automatic SearXNG fallback), parallel Wikipedia MediaWiki API + OpenAlex/CrossRef/NIH PMC scholarly lane, optional multi-query `fuse`, and cleaned query-focused excerpts | `queries`, `objective`, `mode` (`general` or `news`), `max_results`, `time_range`, `region`, `excerpts`, `excerpt_chars`, `exclude_domains`, `fuse`, `fresh` |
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

Unit and offline fixture tests (248 tests, about 9 seconds, no internet required):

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
