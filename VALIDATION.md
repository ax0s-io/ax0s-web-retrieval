# Validation report

Validation notes for the `ax0s-web-retrieval` Docker Compose stack.

**Verification status:**
- **v0.3.0 (Dec 27, 2026):** All offline tests passed, plus 10 with real Chrome. A fresh stack passed 38 of 38 live checks (4 skipped because the browser was on and the robots and pacing checks were off) and 7/7 jail checks. Against the previous dependencies, Scrapinghub F1 was 0.9717 (0.9718 before) and WCXB test F1 0.8639 (0.8610 before).
- **Offline (Dec 21, 2026):** 1,330 app tests and 21 Track 3 harness tests passed (1,644 app tests on Dec 23). All 10 frozen pages retained their expected evidence and passed cold and cached reads. [Extraction benchmarks](benchmarks/README.md) reproduced Scrapinghub plain-text F1 of 0.9715, WebMainBench overall of 0.4513 and WCXB test-exclusive F1 of 0.8711.
- **Live (Dec 21, 2026):** The running stack passed 42/42 checks in `scripts/validate.py` and 7/7 in `scripts/check-jail.sh`. These checks predate the extraction and search fixes above.
- **Initial stack baseline (Dec 10, 2026):** 42/42 live end-to-end checks passed (`scripts/validate.py`), 7/7 network-jail checks passed (no direct internet, RFC 1918, CGNAT, metadata, or `docker0` reach, and no host address on the jail bridge via `scripts/check-jail.sh`), and 19 of 20 representative agent tasks answered correctly from the local stack (on the 20th, a PNG URL, the service correctly returned `unsupported_content` while the agent guessed from prior knowledge).

Earlier validation runs found six bugs in the initial build. All were fixed; see "Bugs found by validation, and fixed" below.

## What runs, and why

| Component | State | Evidence for the decision |
|---|---|---|
| SearXNG 2026.11.21 (pinned digest) | active, default primary | Later images break DuckDuckGo: 11 of 20 searches failed, against 1 of 20 here ([searxng #7028](https://github.com/searxng/searxng/issues/7028)). All search cases pass. Default general engines in `SEARXNG_TEXT_ENGINES` are `duckduckgo web,yandex,yahoo` (`brave` remains enabled in `searxng/settings.yml` and available via `SEARXNG_TEXT_ENGINES`), each relevance-checked by canary and benched with backoff on refusal. |
| App: FastAPI + FastMCP | active | One gateway, one shared cache (`page_ttl = 900`, `search_ttl = 900`, `search_concurrency = 24`, `fetch_concurrency = 24`, `max_pending = 128`), three tools. |
| Smokescreen v1.0.1 | active | Every SSRF case below is refused at the proxy, including after redirects and DNS rebinding. |
| Trafilatura 2.4.0 | active | The gateway selected it on 180 of 181 Scrapinghub articles. Trafilatura 2.3.1 alone scored 0.9598 F1 with comments disabled. |
| html-to-markdown 3.24.0 | active | 4.x puts a backslash before every bracket in page text, which spoils quotes. Fills the gaps article extraction drops on hub pages, code blocks, and pricing cards (see "Article vs page"). |
| pdfium | active | arXiv 1706.03762 yields 39,739 chars with `[page N]` markers. Scanned PDFs go through local OCR. |
| Scrapling (base parser) | active | Fields and tables come from cached HTML with no refetch. A miss stays empty, with a warning. |
| Wikipedia MediaWiki + scholarly lane | active | Parallel zero-key MediaWiki API plus OpenAlex, CrossRef, and NIH PMC for encyclopedic and scholarly cues. |
| DDGS 9.16.1 | active, news only | Text backends proved unreliable from server IPs, so text was dropped. News backends (`duckduckgo`, `bing`) are set explicitly and checked at startup; used when SearXNG news fails, returns undated items, or returns fewer than 4 results. |
| StackExchange API / GitHub raw | active | StackOverflow returns 403 to plain fetches; the API returns the question and answers. |
| Keenable adapter | **installed, disabled by default** | Off by default (`KEENABLE_ENABLED=false`) so the stack runs 100% self-hosted at $0 API fees. Opt in via `KEENABLE_ENABLED=true` in `.env`. |
| headless-shell (Chromium 160) | **optional, disabled by default** | Replaced Crawl4AI on December 21, 2026. On 189 benchmark URLs that plain HTTP could not read, 32 qualified for the browser and 24 became readable. The two peaked at 524 MB (this) and 2,418 MB (Crawl4AI) of memory, 39% and 142% of a core on average; the image is 833 MB instead of 8.18 GB. Crawl4AI in the shipped setup read almost nothing: it pinned IPv6 addresses the container could not reach. |
| mcp-searxng 2.6.0 | **evaluated, not adopted** | See "Comparison with mcp-searxng" below. |

## Offline unit and fixture tests

These run in `app/tests` against a local mock server plus 10 frozen real pages (`tests/fixtures/html`), requiring no internet access:

```sh
cd app && uv run --frozen pytest -q tests
```

They cover:

**Content and extraction**
- Content-type sniffing: a PDF labelled HTML is read; a non-PDF labelled PDF gives `malformed_content`.
- Image-only PDFs give `incomplete` even when the page cap truncates the scan.
- A short FAQ is complete, while an empty JavaScript-app shell is `incomplete`.
- Article vs list/hub pages, plus CSV/TSV, Markdown table, footnote, and release-year/vintage preservation.
- `offset`, `section`, and `objective` passage focusing.

**HTTP behavior**
- 403 and challenge pages; 404 is cached briefly (`error_ttl = 300`).
- `Retry-After`, with at most one retry and no retry on timeouts.
- Request limits: 1 MB body (413); 8 queries of 2,000 characters, 4,000 for `objective`, 8,192 per URL, 50 fields (400).
- One body over 2 MB is parsed at a time, and pages over 30,000 elements or 6 MB skip the article pass.
- The 15 MB byte cap, `robots.txt`, per-host pacing, and the `max_pending = 128` `busy` queue limit.
- Concurrent identical reads share one request, and a continued read sees one snapshot (`page_ttl = 900`).
- `no-store` is not cached and cookies are discarded.
- Poisoned instructions in a page are returned as untrusted data.
- `web_extract` reuses cached HTML.

**Search, routing, and multi-hop**
- `ok`, `degraded`, `empty`, and `failed` are told apart.
- A failed general query stays `failed` (no DDGS text fallback); news gets at most one DDGS attempt.
- DDGS backs off for 5 minutes after a rate limit and skips engines SearXNG just saw refuse us.
- Degraded searches are cached for 60 s so repeats do not re-hit a failing engine.
- Undated news gets one dated attempt, and a DDGS duplicate lends its date to the SearXNG copy.
- Credential-looking queries are refused (`sensitive_query`), and the DDGS backend validator rejects invalid lists.
- Query-focused excerpt budgeting and qualification preservation (`excerpts.py`), site echo-spam filtering, wrapped-URL domain exclusions, Wikipedia/scholarly fast paths, and opt-in Keenable (`KEENABLE_ENABLED=true`) `auto` routing, hedging, rescue, deterministic multi-hop follow-ups (`multihop.py`), and SearXNG fallback.

**Frozen pages:** each page must pick the expected representation and keep its evidence markers:
- Python docs keep every code block with its line breaks.
- Vercel pricing keeps each plan with its price.
- The SearXNG repo page keeps its README.
- Wikipedia keeps its links.

## Live end-to-end checks: `scripts/validate.py`, 42 cases (Dec 10, 2026 baseline)

**Recorded baseline run (Dec 10, 2026): 42 of 42 pass** against a running stack after all initial fixes. Earlier runs failed the cases that exposed bugs 2, 4, 5, and 6.

| Group | Cases |
|---|---|
| search | general search; news search with dated results; nonsense query returns `empty` rather than `failed`; engine provenance |
| read | Wikipedia article; HN list (60 links kept); GitHub repo page keeps its README; native Markdown from a Cloudflare site; StackExchange API; GitHub blob rewritten to raw file; JSON; PDF; section by heading; objective; offset continuation with a stable hash; JavaScript-only page flagged `incomplete` with a browser hint |
| extract | CSS fields; field matching nothing stays empty with a warning; tables as rows |
| security | refused before any request: literal private, loopback, and link-local IPs, `localhost`, `.internal`, credentials in URL, `file:`. Refused by Smokescreen: nip.io names resolving to 10.x, 192.168.x, 100.64.x, and loopback; httpbin redirects into loopback, private, and link-local space; DNS rebinding (`1u.ms` public/loopback round robin: public answer returns `http_error`, every loopback answer `blocked`); foreign `Host` header (421); cross-site `Origin` (403) |
| failure | 403 gives `access_denied`; 404 gives `not_found` (cached); 429 gives `rate_limited` after one retry; persistent 503 retried once; TLS errors reported, not bypassed; PNG gives `unsupported_content`; misleading content type gives `malformed_content`; oversized download stops at the cap in 0.5 s; unknown host fails in 28 ms; blackholed port times out once without retry storm; `robots.txt` honoured; bad requests return 400 with a reason |
| concurrency | 4 agents x 5 URLs at once: 19 of 20 ok in 3.2 s (the 20th is `robots_disallowed` by lobste.rs); 6 simultaneous callers for one URL make 1 upstream request; 6 pages from one host take 5.9 s (1 s pacing holds); repeat search served from cache in 1 ms |
| mcp | Streamable HTTP MCP lists exactly 3 tools, and `web_search` and `web_read` (with `section`) both work through it |

The security cases use only reserved or unused addresses (`169.254.1.1`, `10.255.255.1`, `192.168.255.254`, `100.64.0.1`, loopback). No real metadata endpoint or internal service is probed.

**Network jail** (`scripts/check-jail.sh`). The `app` container has no route to:
- the internet directly (`1.1.1.1`)
- RFC 1918 private LAN addresses
- CGNAT / overlay network addresses (`100.64.0.0/10`)
- `169.254.169.254`
- the `docker0` gateway

The host has no address on the jail bridge.

## End-to-end agent task evaluation (Dec 10, 2026 baseline): 19 of 20 correct, 1 service-correct refusal

Each task was run through an MCP agent harness with only `web_search`, `web_fetch` (since renamed `web_read`), and `web_extract` enabled, 4 tasks concurrently, with no external paid search fallback.

Totals:
- median 10 s per task
- 1.75 tool calls per task on average

| Task type | Task | Calls | s | Correct, and supported by the text read? |
|---|---|---:|---:|---|
| direct docs | asyncio TaskGroup failure semantics | 1 | 6 | yes, exact sentence quoted |
| current release | latest Bun release and date | 2 | 10 | yes: v1.4.3, Oct 10 2026, from the GitHub release |
| comparison | SQLite WAL vs rollback journal | 1 | 6 | yes, from sqlite.org |
| exact table | Vercel Pro price and credit | 2 | 8 | yes: $20/month, $20 credit (native Markdown) |
| community | StackOverflow "regex HTML" top answer | 2 | 8 | yes: score 4,394 from the API |
| known URL | RFC 9110 on status 418 | 1 | 10 | yes, quoted "418 (Unused)" |
| multilingual (de) | current Debian stable | 1 | 7 | yes: 13 "trixie", 13.7 |
| multilingual (fr) | adult passport validity (service-public.fr) | 2 | 12 | yes: 10 ans |
| list page | HN top 3 with links | 1 | 7 | yes, links kept |
| text PDF | Transformer N and d_model | 1 | 6 | yes: 6 and 512, page 3 |
| unsupported media | text in a PNG | 1 | 7 | **service correct, agent not**: the read failed with `unsupported_content` and the tool said nothing was read, yet the model answered "python" from prior knowledge of the Python logo |
| JS-only page | quotes on quotes.toscrape.com/js | 2 | 12 | yes: read flagged `incomplete`; agent then used `web_extract` on the inline script data present in HTML |
| news freshness | latest FOMC decision | 3 | 13 | yes: Sep 16 2026, from federalreserve.gov |
| repo file | bun's license | 1 | 6 | yes: MIT, from the raw file |
| concurrent reads | titles of 5 pages in one call | 1 | 10 | yes, all 5 |
| specification | Workers Free CPU limit | 2 | 10 | yes: 10 ms |
| current release | latest trafilatura on PyPI | 5 | 12 | yes: 2.3.1, Oct 6 2026 (PyPI JSON API is disallowed by `robots.txt`, so it took more calls) |
| article | hiQ v. LinkedIn 2019 holding | 3 | 11 | yes, from the Ninth Circuit opinion PDF |
| redirect | OpenAI API token price | 1 | 6 | yes, correctly refused: the URL redirects to Business pricing with no API prices, and the agent said so |
| clean empty | nonsense exact phrase | 2 | 12 | yes, nothing found, with the caveat that some engines were degraded |

For each task, the key facts in the answer were checked against the text the tools returned. Every task except the PNG was supported by its source.

## Article vs page: original frozen-page measurements

The counts below describe the original comparison. The Dec 21 tests check the selected view and retained evidence, not exact character counts.

| Page | Article chars | Page chars | Link share | Chosen | Why |
|---|---:|---:|---:|---|---|
| Python asyncio docs | 44,262 | 69,341 | 0.07 | page | article flattened 26 of 32 code blocks |
| Effective Go | 101,487 | 102,976 | 0.00 | page | article lost 34 of 153 code blocks |
| Wikipedia | 27,154 | 56,995 | 0.21 | article | article keeps prose and links; page adds references and navigation |
| sqlite.org/wal | 30,433 | 37,609 | n/a | article | |
| HN front page | 4,128 | 18,845 | 0.80 | page | list page; article drops every link |
| BBC Technology | 2,474 | 22,121 | 0.78 | page | list page |
| Rust blog index | 193 | 81,377 | 0.73 | page | article kept 1% |
| bun releases | 3,234 | 24,131 | 0.35 | page | list page |
| searxng repo | 436 | 17,888 | 0.52 | page | article kept 16% and lost the README |
| Vercel pricing | 9,542 | 15,913 | 0.08 | page | article lost 14 of 59 prices, including plan cards |

## Comparison with `mcp-searxng` 2.6.0

During evaluation, `mcp-searxng` 2.6.0 (0 npm audit advisories) was tested on 12 reads, 3 searches, and 2 private-address reads against this gateway.

**Where `mcp-searxng` was stronger at the time:**
- keeping links on hub pages (README guides, BBC article URLs, HN story links)
- keeping the Vercel plan cards
- keeping Python code blocks

**Where this gateway was stronger:**
- concision: `mcp-searxng` spent much of its budget on site menus, badges, and a padded HN layout table
- PDF page markers
- truncation metadata (`next_offset`, `content_sha256`)
- routing diagnostics

**Both:**
- failed StackOverflow over plain HTTP (this gateway now uses the StackExchange API)
- returned the same search pool
- refused private reads

**What changed in response:**
- Article mode now keeps links.
- The article/page choice now falls back to page mode when article mode loses code blocks, table rows, or prices (fixing Python docs and Vercel).
- Redirects are visible in the response: `final_url` shows the destination and `url` shows the requested address.

`mcp-searxng`'s remaining advantage was section and offset reading, which this gateway also implements. Adopting it would add a second gateway, cache, and SSRF boundary in front of the same SearXNG. **Not adopted.**

## Bugs found by validation, and fixed

1. **A short page with an analytics tag was flagged as a JavaScript shell** (example.com). Now a page is flagged only if it shows marks of a JS app: an empty mount node, a `<noscript>` plea, heavy inline script, or many scripts.
2. **News with a time range came back undated.** With a time range, SearXNG returned undated news while DDGS returned dated copies that deduplication dropped. Now a duplicate lends its date and publisher to the kept copy, and dated results go first.
3. **Cache survived a deploy.** Documents cached under previous code were still served after code changes. Cache keys now include a hash of the service code.
4. **An engine was kept out of DDGS fallback for any SearXNG failure.** It is now excluded only when it refused us (rate limit, CAPTCHA, access denied).
5. **Headings in the outline carried link markup.** They are now plain text.
6. **Degraded searches were never cached.** While an engine was suspended for rate limits, every repeat hit upstream again. Degraded results are now cached for 60 s.

## Runtime cost

**Idle memory:**

| Service | Memory |
|---|---|
| app | 92 MiB |
| SearXNG | 148 MiB |
| Smokescreen | 8 MiB |
| gate | 1 MiB |

**Images:**

| Image | Size |
|---|---|
| app | 746 MB |
| SearXNG | 384 MB |
| Smokescreen | 26 MB |
| socat | 24 MB |

**Latency:**
- cached read: about 1 ms
- fresh article read: 0.3 to 1.5 s
- self-hosted search with excerpts: 1.6 s p50 across 2,182 Track 3 queries

## Known limits

**Blocked or limited sites:**
- StackOverflow over plain HTTP (the StackExchange API covers it).
- Some anti-bot sites return 403 (`access_denied` or `needs_browser`); open those with a browser tool or enable the optional `render` profile.
- `robots.txt` disallows PyPI's JSON API and `lobste.rs`.
- `openai.com/api/pricing` redirects to a page without API prices.

**Engine availability depends on egress IP:** `bing` (returns single-word results), `gmx`, `google`, `qwant`, and `startpage` are disabled by default in `searxng/settings.yml`. Run `bash scripts/probe-searxng.sh` to verify multi-term engine relevance from your own deployment IP.

**Freshness:**
- General searches and page reads are cached for 15 minutes (`search_ttl = 900`, `page_ttl = 900`), news searches for 5 minutes (`news_ttl = 300`); pass `fresh: true` to bypass the cache.
- `published_at` is metadata, not verified. DDGS converts Bing's relative dates ("3d"), and its `week` filter has returned stories up to 16 days old.

**Unsupported media:**
- images, audio, and video
- scanned PDFs in languages other than English

**Not tested:**
- the browser path in continuous use, since it is off by default
- authenticated or per-user pages (deliberately unsupported: there are no cookies or credentials)

**Exposure:** MCP and HTTP bind to `127.0.0.1:8890` by default with no auth token. Put the service behind a private network or reverse proxy if exposing it off localhost, and keep `ALLOWED_HOSTS` restricted. Host and Origin checks block browser-based cross-site calls.
