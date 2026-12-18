# ax0s-web-retrieval

[![CI](https://github.com/chrisblaschke/ax0s-web-retrieval/actions/workflows/ci.yml/badge.svg)](https://github.com/chrisblaschke/ax0s-web-retrieval/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Self-hosted web search, page reading, and structured field extraction for AI agents. The default stack runs locally with Docker Compose at $0 in search or scraping API fees, with no LLM inside the gateway and no headless browser by default.

Agents connect over HTTP (`/v1/*`) or Streamable HTTP MCP (`/mcp`).

```text
agents -> gate (socat, 127.0.0.1:8890) -> app (FastAPI + FastMCP) -> searxng (metasearch)
                                                                  -> smokescreen -> web pages, Wikipedia MediaWiki,
                                                                                    OpenAlex / CrossRef / NIH PMC (public IPs only)
```

## Quickstart

Requires Docker with Docker Compose. No API keys are needed for the default self-hosted stack.

```sh
git clone https://github.com/chrisblaschke/ax0s-web-retrieval.git
cd ax0s-web-retrieval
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

## What is in v0.2.1

- **Structured RSS and Atom feed parsing:** bounded XML parsing extracts titles, publication dates, links, and summaries from RSS/Atom feeds while keeping XML-declared XHTML routed through HTML extraction.
- **Cross-backend `site:host/path` scope enforcement:** filters search results against `site:` host and path scopes across backends before ranking and speculative excerpt reads.
- **Resolve-once IP-pinned direct-egress SSRF dialer:** pins direct HTTP and `robots.txt` fetches to validated public IP addresses on every redirect hop (preserving redirect query strings) to close DNS-rebinding gaps when running without Smokescreen.
- **Straggler deadlines and read-stage timings:** bounds slow companion search backends once useful coverage arrives, reports backend outages cleanly, and records fetch, extraction, and selector timings on existing read and extract routes.
- **Cohesive module splits:** separates `service.py`, `content.py`, and `multihop.py` into focused sibling modules behind stable facades with no public API changes.

## What is in v0.2.0

- **Deterministic multi-hop follow-up search (when `KEENABLE_ENABLED=true`):** local evidence planning inspects primary search results and issues bounded follow-up Wikipedia or web lookups when a multi-step question has a witnessed bridge entity and a predicate gap, without any LLM inside the gateway.
- **Structured, CSV, footnote, table, and release-year recovery:** keeps complete CSV/TSV rows, Markdown tables, footnotes, and release/vintage sections intact when focusing long pages.
- **Query-focused excerpt budgeting with qualification preservation:** allocates per-rank excerpt budgets while keeping footnotes, exceptions, errata, code blocks, and tables atomic instead of splitting them mid-clause.
- **Site echo-spam filtering:** drops low-value pages whose title or URL merely echoes the raw query string.
- **Wrapped-URL domain exclusions:** unwraps proxy and archive URLs (such as `r.jina.ai`, `web.archive.org`, and query-parameter redirectors) before applying `exclude_domains`.
- **Parallel Wikipedia and scholarly lane:** queries Wikipedia MediaWiki plus OpenAlex, CrossRef, and NIH PubMed Central in parallel with SearXNG when a query matches encyclopedic or scholarly cues, at $0 API cost.
- **Optional third-party Keenable backend (off by default):** `KEENABLE_ENABLED` now defaults to `false` in `v0.2.0` so the stack stays 100% self-hosted unless you opt in. Setting `KEENABLE_ENABLED=true` in `.env` sends general search queries to Keenable's third-party API (`api.keenable.ai`, keyless public endpoint or with `KEENABLE_API_KEY`) using `auto` routing, hedging, and rescue, with automatic fallback to SearXNG. Existing deployments that relied on the previous default must set `KEENABLE_ENABLED=true` explicitly.

## Benchmarks

Every benchmark script and raw result file lives in [`benchmarks/`](benchmarks/README.md) and `benchmarks/results/`. All numbers below come from the artifact-backed **100% self-hosted** stack ($0 API fees, no LLM inside the gateway, no headless browser).

- **Track 1 (Scrapinghub article extraction, `track1_scrapinghub_181.json`, 181/181 pages, measured on `v0.2.0`):**
  - **#1 of 36 extractors on F1 (`0.9713`)** at **12.1 ms/page** (82 pages/sec on one CPU core, Markdown links unwrapped to match plain-text ground truth; `0.9174` F1 on raw Markdown with links intact). Beats paid ML AutoExtract (`0.9700`), Rust `rs_trafilatura` (`0.9700`), Go `go_trafilatura` (`0.9597`), upstream Python `trafilatura` (`0.9575`), paid Diffbot (`0.9509`), `newspaper4k` (`0.9487`), and Mozilla `Readability.js` (`0.9467`).
  - **`0.9821` Recall** (`#2` among extractors with F1 ≥ `0.90`, behind `rs_trafilatura` at `0.990`) and **`0.9607` Precision** (`180` `trafilatura`, `1` `page-markdown`).
- **Track 2 (WebCrawlerAPI live scraping, `track2_full_robots_off.jsonl` and `track2_full_robots_on.jsonl`, 867/867 valid URLs, measured at `61cfccd`, Dec 10, 2026, before `v0.2.0`):**
  - **#1 of 8 on overall Markdown F1 (`0.6290` robots off / `0.6282` robots on)** and **#1 of 8 on content coverage on OK pages (`94.3%` / `94.1%`)**, with a **99.1% / 99.0% no-lie rate**.
  - **Smallest full-content Markdown (`3,020` median chars/page robots off, `3,060` robots on):** smaller than WebCrawlerAPI (`3,959`), Crawl4AI (`4,954`), Firecrawl (`7,821`), and Jina (`16,399`) while scoring higher F1 and coverage.
  - **Latency:** all-867 p50 is `467 ms` (robots off) / `727 ms` (robots on) and all-867 p99 is `9.58 s` (robots off) / `6.39 s` (robots on). On OK pages only, mean / p95 / p99 is `816 ms` / `2.40 s` / `5.07 s` (robots off) and `1.15 s` / `3.11 s` / `6.89 s` (robots on).
  - **Limit:** without a headless browser, OK rate on JS-only and robots-disallowed pages is lower (`651/867` robots off, `628/867` robots on vs `770/867` for headless Chrome).
- **Track 3 (cloro-dev Search QA, `track3_full_2182.jsonl`, 2,182/2,182 questions, self-hosted SearXNG-only, `huggingface.co` and `kaggle.com` excluded pre-fetch, measured at `61cfccd`, Dec 10, 2026, before `v0.2.0`):**
  - **SimpleQA Verified:** `90.9%` Supported (`909/1,000`, `100.0%` citation grounding with 0 rejected).
  - **FreshQA:** `81.8%` Supported (`293/358`, tied #1 of 11; `93.9%` citation grounding, #1 of 11; `74.6%` / `88/118` false-premise detection, sole #1 of 11).
  - **FRAMES:** `20.8%` Supported (`171/824`, including 1 failed search row).
  - **Combined:** `62.9%` Supported (`1,373/2,182`), `93.0%` precision when attempted (#1 of 11), `4.9%` wrong-answer rate, at `1.60 s` p50 search latency.
  - **Limits:** competitor baselines in `cloro-dev/web-search-api-benchmark` ran in Nov 2026 while ax0s ran in Dec 2026 (live web drift affects FreshQA and recent facts), and single-hop SearXNG recall caps multi-hop FRAMES scores. Full tables live in [`benchmarks/README.md`](benchmarks/README.md).

## API and MCP tools

All three tools are exposed on both HTTP (`/v1/search`, `/v1/read`, `/v1/extract`) and MCP (`web_search`, `web_read`, `web_extract`). Every response includes an explicit `outcome` (`ok`, `degraded`, `empty`, `incomplete`, or `failed`), a `route` trace explaining each step, and a prompt-injection warning banner marking web text as untrusted data.

| Endpoint / MCP tool | Purpose | Key options |
|---|---|---|
| `POST /v1/search` (`web_search`) | Self-hosted SearXNG metasearch, parallel Wikipedia MediaWiki API + OpenAlex/CrossRef/NIH PMC scholarly lane, optional multi-query `fuse`, cleaned query-focused excerpts, and optional third-party Keenable backend (with deterministic multi-hop follow-ups) when `KEENABLE_ENABLED=true` | `queries`, `objective`, `mode` (`general` or `news`), `max_results`, `time_range`, `region`, `excerpts`, `excerpt_chars`, `exclude_domains`, `fuse`, `fresh` |
| `POST /v1/read` (`web_read`) | Fetch up to 20 URLs concurrently as clean Markdown, preserving articles, hub/list pages, native Markdown, JSON, CSV/TSV, PDFs, GitHub raw files, arXiv HTML, and StackExchange answers | `urls`, `objective` (BM25 passage focus), `section`, `max_chars`, `offset`, `format` (`auto`, `article`, `page`), `render`, `fresh` |
| `POST /v1/extract` (`web_extract`) | Extract exact CSS (`::text`, `::attr(name)`) or XPath fields and HTML tables via Scrapling, reusing cached HTML when present | `url`, `fields`, `tables`, `fresh` |

Diagnostic endpoints: `GET /health`, `GET /v1/stats`, `GET /v1/recent`.

## Architecture and security

- **Network jail.** The `app` container attaches only to `jail`, an internal Docker bridge with `inhibit_ipv4: true` and no default route. Its sole egress path is Stripe Smokescreen, which resolves DNS itself and refuses loopback, RFC 1918 private ranges, link-local metadata (`169.254.0.0/16`), CGNAT/Tailscale (`100.64.0.0/10`), and NAT64 on every request and redirect hop.
- **Host and Origin checks.** The HTTP middleware rejects unrecognized `Host` headers (HTTP 421) and cross-origin browser requests (HTTP 403) to block DNS rebinding.
- **Credential guard.** Search queries matching common API keys, JWTs, or private key headers are rejected locally (`sensitive_query`) before leaving the host.
- **Deterministic routing.** No LLM runs inside the gateway. Every fallback, retry, cache hit, and extraction decision follows the fixed decision table in [`ROUTING.md`](ROUTING.md). Agent usage guidelines live in [`RESEARCH.md`](RESEARCH.md).
- **Optional browser rendering.** Headless Chromium via Crawl4AI plus CoreDNS is disabled by default. To enable it for JS-only sites, set `COMPOSE_PROFILES=render`, `CRAWL4AI_URL=http://crawl4ai:11235`, and `CRAWL4AI_API_TOKEN` in `.env`, then run `docker compose up -d`.
- **Optional third-party Keenable backend.** Disabled by default (`KEENABLE_ENABLED=false`). Setting `KEENABLE_ENABLED=true` (keyless public endpoint or with `KEENABLE_API_KEY`) sends general search queries to `api.keenable.ai`; see [`ROUTING.md`](ROUTING.md) for `auto` routing, hedging, rescue, multi-hop follow-ups, and SearXNG fallback behavior.

## Testing and verification

Unit and offline fixture tests (1,092 tests, no internet required):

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

## Contributing and security

- Contribution workflow, coding constraints, and test commands: [`CONTRIBUTING.md`](CONTRIBUTING.md)
- Private vulnerability reporting and security scope: [`SECURITY.md`](SECURITY.md)

## License and third-party notices

The gateway code in `app/` and scripts in this repository are licensed under the MIT License ([`LICENSE`](LICENSE)). All direct Python dependencies use permissive licenses (MIT, Apache-2.0, BSD-3-Clause).

When deployed with `compose.yaml`, the stack runs upstream [`searxng/searxng`](https://github.com/searxng/searxng) as an unmodified Docker container under AGPL-3.0, plus [`stripe/smokescreen`](https://github.com/stripe/smokescreen) (Apache-2.0) and `alpine/socat` (GPL-2.0). Full third-party notices live in [`NOTICE`](NOTICE).
