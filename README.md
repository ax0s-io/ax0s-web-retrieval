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

Every benchmark script and raw result file lives in [`benchmarks/`](benchmarks/README.md).

- **Track 1 (Scrapinghub article extraction, 181/181 pages):** F1 **0.9705** (precision 0.9590, recall 0.9823) at **11.9 ms/page** with Markdown links unwrapped to match plain-text ground truth (**#1 of 36**, ahead of AutoExtract 0.9700, `rs_trafilatura` 0.9700, `go_trafilatura` 0.9597, `trafilatura` 0.9575, and Diffbot 0.9509; 0.9172 F1 on raw Markdown with URLs left in).
- **Track 2 (WebCrawlerAPI live scraping, 867/867 valid URLs):** **#1 on both F1 and latency** — F1 (ok) **0.6282**, recall 71.3%, precision proxy 70.0%, no-lie rate 99.0%, p50 latency **727 ms** with `robots.txt` on (**0.6290 F1** at **467 ms** p50 with `robots.txt` off). Beats headless-Chrome WebCrawlerAPI (0.6218 F1, 8,295 ms — 11x to 18x slower), Context.dev (0.5669 F1, 3,561 ms), Crawl4AI (0.5605 F1, 1,604 ms), Spider (0.5202 F1, 5,755 ms), Firecrawl (0.5150 F1, 3,548 ms), Crawlbase (0.4646 F1, 9,841 ms), and Jina (0.1783 F1, 5,388 ms). Without a browser, its OK rate on JS-only and robots-disallowed URLs stays lower (628/867 robots on, 651/867 robots off vs 770/867 for headless Chrome).
- **Track 3 (cloro-dev Search QA, full 2,182/2,182 questions, leak-clean + `SUPPORT_PROMPT`):** With `huggingface.co` and `kaggle.com` excluded pre-fetch (`exclude_domains`), achieves **62.9% Supported** overall (1,373/2,182, 95% CI 60.9% to 64.9%, 64.9% Correct, p50 search latency **1.60 s**, p95 **2.62 s**, 0 leaks remaining, 1/2,182 search error):
  - **FreshQA (358):** **81.8% Supported** (293/358, 87.2% Correct, p50 1.42 s) — **tied #1 with Exa (81.8%)**, ahead of Cloro (79.9%), Brave (79.6%), Perplexity (79.1%), You.com (78.5%), Parallel (77.7%), Keenable (74.3%), Tavily (71.2%), Firecrawl (67.0%), and SerpApi (54.7%).
  - **SimpleQA Verified (1,000):** **90.9% Supported** (909/1,000, p50 1.65 s), ahead of Brave (89.5%), You.com (88.3%), Tavily (88.2%), Firecrawl (87.9%), and SerpApi (38.3%).
  - **FRAMES (824):** **20.8% Supported** (171/824, 23.7% Correct, p50 1.62 s), ahead of Tavily (16.5%), Firecrawl (14.9%), and SerpApi (7.3%).
  - Overall beats You.com (61.5%), Tavily (58.3%), Firecrawl (56.9%), and SerpApi (29.3%), and sits 0.5 points behind Brave (63.4%). Paid pre-crawled index APIs (Cloro, Exa, Perplexity, Parallel, Keenable) still lead on single-shot multi-hop FRAMES, long-tail SimpleQA, and sub-second latency. Full tables and raw JSONL live in [`benchmarks/README.md`](benchmarks/README.md).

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
