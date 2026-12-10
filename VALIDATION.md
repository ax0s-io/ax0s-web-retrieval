# Validation report

Validation notes for the `ax0s-web-retrieval` Docker Compose stack.

**Result: all fixture, live validation, and network-jail checks pass.**
- It answered 20 of 20 representative research tasks from the local stack, with no paid API.
- It passes 50 offline fixture tests and 42 live end-to-end checks.
- No check reached a private address.

Earlier runs found six real bugs. All were fixed before sign-off; see "Bugs found and fixed" below.

## What runs, and why

| Component | State | Evidence for the decision |
|---|---|---|
| SearXNG (pinned digest) | active, primary | All 4 search cases pass. Active general engines are Yahoo, Yandex, Brave, DuckDuckGo d.js (`duckduckgo web`), and DuckDuckGo HTML (`duckduckgo`), each relevance-checked by canary and benched with backoff on refusal. |
| App: FastAPI + FastMCP | active | One gateway, one shared cache, three tools. |
| smokescreen v0.1.0 | active | Every SSRF case below is refused at the proxy, including after redirects and DNS rebinding. |
| Trafilatura 2.3.1 | active | It wins on prose pages: Python docs prose, Wikipedia, sqlite.org. |
| html-to-markdown 3.18.1 | active | It fills the gaps the article cut leaves (see "Article vs page"). |
| pdfium | active | arXiv 1706.03762 gives 39,739 chars with page markers. Scanned PDFs are flagged `incomplete`. |
| Scrapling (base parser) | active | Fields and tables come from cached HTML with no refetch. A miss stays empty, with a warning. |
| DDGS 9.16.0 | active, news only | Text backends proved unreliable from server IPs, so text was dropped. News backends (`duckduckgo`, `bing`) are set explicitly and checked at startup; they are used when SearXNG's news fails, returns undated items, or returns fewer than 4 results. |
| StackExchange API / GitHub raw | active | StackOverflow returns 403 to plain fetches; the API returns the question and answers. |
| Crawl4AI 0.9.5 | **installed, disabled** | On a 30-URL comparison of rendering off vs on, rendering changed the outcome of exactly one page (StackOverflow), and the API now covers that page. It is a 8.2 GB image that would run idle. Pages that need a browser are flagged for agent-browser instead. One command turns it on (README). |
| mcp-searxng 2.6.0 | **evaluated, not adopted** | See "Comparison with mcp-searxng" below. |

## Offline fixture tests: 50 pass, about 6 s

These run in `app/tests` against a local server that plays the internet, plus 10 frozen real pages (`tests/fixtures/html`). They cover:

**Content**
- Content-type sniffing: a PDF labelled HTML is read; a non-PDF labelled PDF gives `malformed_content`.
- Scanned PDF gives `incomplete`.
- A short FAQ is complete, while an empty JavaScript-app shell is `incomplete`.
- Article vs list pages.
- `offset`, `section` and `objective`.

**HTTP behaviour**
- 403 and challenge pages; 404 is cached briefly.
- `Retry-After`, with exactly one retry and no retry on timeouts.
- The 15 MB byte cap, robots.txt, per-host pacing and the `busy` queue limit.
- Concurrent identical reads share one request, and a continued read sees one snapshot.
- `no-store` is not cached and cookies are discarded.
- Poisoned instructions in a page are returned as data.
- Extract reuses cached HTML.

**Search**
- `ok`, `degraded`, `empty` and `failed` are told apart.
- A failed general query stays `failed` (no DDGS text fallback); news gets one DDGS attempt, at most.
- DDGS backs off for 5 minutes after a rate limit.
- An engine is excluded from DDGS only when it refused us.
- A degraded search is briefly cached, so a repeat doesn't re-hit the failing engine.
- Undated news gets one dated attempt, and a DDGS duplicate lends its date to the SearXNG copy.
- Credential-looking queries are refused, and the DDGS backend validator rejects bad lists.

**Frozen pages:** each page must pick the expected representation and keep its evidence markers. For example:
- The Python docs keep every code block with its line breaks.
- Vercel keeps each plan with its price.
- The searxng repo keeps its README.
- Wikipedia keeps its links.

## Live end-to-end checks: `scripts/validate.py`, 42 cases

**Final run: 42 of 42 pass**, against the deployed build, after all fixes. Earlier runs failed the cases that exposed bugs 2, 4, 5 and 6.

| Group | Cases |
|---|---|
| search | general search; news search with dated results; a nonsense query comes back `empty` rather than failed; engine provenance |
| read | Wikipedia article; HN list (60 links kept); GitHub repo page keeps its README; native Markdown from a Cloudflare site; StackExchange API; GitHub blob turned into the raw file; JSON; PDF; section by heading; objective; offset continuation with a stable hash; JavaScript-only page flagged `incomplete` with a browser hint |
| extract | CSS fields; a field that matches nothing stays empty with a warning; tables as rows |
| security | refused before any request: literal private, loopback and link-local IPs, `localhost`, `.internal`, credentials in the URL, `file:`. Refused by smokescreen: nip.io names resolving to 10.x, 192.168.x, 100.64.x and loopback; httpbin redirects into loopback, private and link-local space; DNS rebinding (`1u.ms` public/loopback round robin: 1 `http_error` from the public answer, every loopback answer `blocked`); a foreign Host header (421); a cross-site Origin (403) |
| failure | 403 gives `access_denied`; 404 gives `not_found`, cached; 429 gives `rate_limited` after one retry; a persistent 503 is retried exactly once; TLS errors are reported, not bypassed; a PNG gives `unsupported_content`; a misleading content type gives `malformed_content`; an oversized download stops at the cap in 0.5 s; an unknown host fails in 28 ms; a blackholed port times out once (15 s), with no retry storm; robots.txt is honoured; bad requests get 400 with a reason |
| concurrency | 4 agents × 5 URLs at once: 19 of 20 ok in 3.2 s (the 20th is `robots_disallowed` by lobste.rs); 6 simultaneous callers for one URL make 1 upstream request; 6 pages from one host take 5.9 s (1 s pacing holds); a repeat search is served from cache in 1 ms |
| mcp | streamable-HTTP MCP lists exactly 3 tools, and `web_search` and `web_read` (with `section`) both work through it |

The security cases use only reserved or unused addresses (169.254.1.1, 10.255.255.1, 192.168.255.254, 100.64.0.1, loopback). No real metadata endpoint or internal service was probed.

**Network jail** (`scripts/check-jail.sh`). The app container has no route to:
- the internet directly (1.1.1.1)
- RFC 1918 private LAN addresses
- CGNAT / overlay network addresses (`100.64.0.0/10`)
- 169.254.169.254
- the docker0 gateway

The host has no address on the jail bridge.

## Agent tasks through the real harness: 20 of 20 answered from the local stack

Each task was run through `pi -p` with **only** `web_search`, `web_fetch` and `web_extract` enabled, on Sol 6.1 at medium effort, 4 at a time. **No task fell back to Parallel or Luna.**

Totals:
- median 10 s per task
- $1.38 for all 20 at list price
- 1.75 tool calls per task on average

| Task type | Task | Calls | s | Correct, and supported by the text read? |
|---|---|---:|---:|---|
| direct docs | asyncio TaskGroup failure semantics | 1 | 6 | yes, the exact sentence quoted |
| current release | latest Bun release and date | 2 | 10 | yes: v1.4.3, Oct 10 2026, from the GitHub release |
| comparison | SQLite WAL vs rollback journal | 1 | 6 | yes, from sqlite.org |
| exact table | Vercel Pro price and credit | 2 | 8 | yes: $20/month, $20 credit (native Markdown) |
| community | StackOverflow "regex HTML" top answer | 2 | 8 | yes: score 4,394 from the API |
| known URL | RFC 9110 on status 418 | 1 | 10 | yes, quoted "418 (Unused)" |
| multilingual (de) | current Debian stable | 1 | 7 | yes: 13 "trixie", 13.7 |
| multilingual (fr) | adult passport validity (service-public.fr) | 2 | 12 | yes: 10 ans |
| list page | HN top 3 with links | 1 | 7 | yes, links kept |
| text PDF | Transformer N and d_model | 1 | 6 | yes: 6 and 512, page 3 |
| unsupported media | text in a PNG | 1 | 7 | **service correct, agent not**: the read failed with `unsupported_content` and the tool said nothing was read, yet the model answered "python" from what it already knew about the Python logo |
| JS-only page | quotes on quotes.toscrape.com/js | 2 | 12 | yes. The read was flagged `incomplete`; the agent then used `web_extract` on the inline script data, which really is in the HTML |
| news freshness | latest FOMC decision | 3 | 13 | yes: Sep 16 2026, from federalreserve.gov |
| repo file | bun's license | 1 | 6 | yes: MIT, from the raw file |
| concurrent reads | titles of 5 pages in one call | 1 | 10 | yes, all 5 |
| specification | Workers Free CPU limit | 2 | 10 | yes: 10 ms |
| current release | latest trafilatura on PyPI | 5 | 12 | yes: 2.3.1, Oct 6 2026. The JSON API is disallowed by PyPI's robots.txt, so it took more calls |
| article | hiQ v. LinkedIn 2019 holding | 3 | 11 | yes, from the Ninth Circuit opinion PDF |
| redirect | OpenAI API token price | 1 | 6 | yes, correctly refused: the URL redirects to Business pricing, which has no API prices, and the agent said so |
| clean empty | nonsense exact phrase | 2 | 12 | yes, nothing found, with the caveat that some engines were degraded |

For each task, the key facts in the answer were checked against the text the tools returned. Every task except the PNG was supported by its source.

## Article vs page: measured on the frozen pages

| Page | Article chars | Page chars | Link share | Chosen | Why |
|---|---:|---:|---:|---|---|
| Python asyncio docs | 44,262 | 69,341 | 0.07 | page | the article flattened 26 of 32 code blocks |
| Effective Go | 101,487 | 102,976 | 0.00 | page | the article lost 34 of 153 code blocks |
| Wikipedia | 27,154 | 56,995 | 0.21 | article | the article keeps the prose and links; the page adds references and navigation |
| sqlite.org/wal | 30,433 | 37,609 | — | article | |
| HN front page | 4,128 | 18,845 | 0.80 | page | list page; the article drops every link |
| BBC Technology | 2,474 | 22,121 | 0.78 | page | list page |
| Rust blog index | 193 | 81,377 | 0.73 | page | the article kept 1% |
| bun releases | 3,234 | 24,131 | 0.35 | page | list page |
| searxng repo | 436 | 17,888 | 0.52 | page | the article kept 16% and lost the README |
| Vercel pricing | 9,542 | 15,913 | 0.08 | page | the article lost 14 of 59 prices, including the plan cards |

## Comparison with mcp-searxng 2.6.0 (the handoff's suggested adapter)

An independent helper installed the exact npm artifact (0 audit advisories) and ran 12 reads, 3 searches and 2 private-address reads against both this gateway and the adapter. Its findings, at the time:

**The adapter was better at:**
- keeping links on hub pages (README guides, BBC article URLs, HN story links)
- keeping the Vercel plan cards
- keeping Python code blocks

**The gateway was better at:**
- concision: the adapter spent much of its budget on site menus, badges and a padded HN layout table
- PDF page markers
- truncation metadata
- routing diagnostics

**Both:**
- failed StackOverflow over plain HTTP; the gateway now uses the StackExchange API
- returned the same search pool
- refused private reads

**What changed in response:**
- Article mode now keeps links.
- The article/page choice now falls back to the page when the article loses code blocks, table rows or prices. That fixes Python docs and Vercel.
- Redirects are visible in the response: `final_url` shows the destination and `url` shows the requested address.

The adapter's remaining advantage is its section and offset reading, which this gateway now also has. Adopting it would add a second gateway, with its own cache and its own SSRF boundary, in front of the same SearXNG. **Not adopted.**

## Bugs found by validation, and fixed

1. **A short page with an analytics tag was flagged as a JavaScript shell** (example.com). Now a page is only flagged if it shows the marks of an app: an empty mount node, a `<noscript>` JavaScript plea, heavy inline script, or many scripts.
2. **News with a time range came back undated.** With a time range, SearXNG only uses bing news, which has no dates. DDGS returned dated copies of the same stories, but deduplication dropped them. Now a duplicate lends its date and publisher to the kept copy, and dated results go first.
3. **Cache survived a deploy.** Documents cached under the previous code, which had a one-hour lifetime, were still served 36 minutes later. Cache keys now carry a hash of the service code.
4. **An engine was kept out of the DDGS attempt for any SearXNG failure.** It is now kept out only when it refused us (rate limit, CAPTCHA, access denied). SearXNG's own bing parser failing doesn't mean DDGS's bing client will.
5. **Headings in the outline carried link markup.** They are now plain text.
6. **Degraded searches were never cached.** While google cse was suspended for "too many requests", every search was `degraded`, so every repeat went upstream again. Degraded results are now kept for 60 s.

## Runtime cost

**Idle memory:**

| Service | Memory |
|---|---|
| app | 92 MiB |
| SearXNG | 148 MiB |
| smokescreen | 8 MiB |
| gate | 1 MiB |

**Images:**

| Image | Size |
|---|---|
| app | 617 MB |
| SearXNG | 384 MB |
| smokescreen | 18 MB |
| socat | 24 MB |

**Latency:**
- searches: 0.3–1 s
- a cached read: about 1 ms
- a fresh article read: 0.3–1.5 s

## Known limits

**Blocked or limited sites:**
- StackOverflow over plain HTTP (the API covers it).
- Some anti-bot sites return 403. These come back as `access_denied` or `needs_browser`; use agent-browser.
- robots.txt disallows PyPI's JSON API and lobste.rs.
- openai.com/api/pricing redirects to a page without API prices.

**Engine availability depends on egress IP:** bing (returns single-word results), gmx, google, qwant, and startpage are disabled by default in `searxng/settings.yml`. Run `bash scripts/probe-searxng.sh` to verify engine relevance from your own deployment IP.

**Freshness:**
- Searches and reads are cached for 5 minutes; `fresh: true` bypasses that.
- `published_at` is metadata, not verified. DDGS converts bing's relative dates ("3d"), and its `week` filter returned stories up to 16 days old.

**Unsupported media:**
- images, audio and video
- scanned PDFs (no OCR)
- Office documents

**Not tested:**
- the Crawl4AI path, since it is off. It was jailed and tested before it was disabled.
- load beyond 4 concurrent agents × 5 URLs
- authenticated or per-user pages (deliberately unsupported: there are no cookies or credentials)

**Exposure:** MCP and HTTP bind to `127.0.0.1:8890` by default with no auth token. Put the service behind a private network or reverse proxy if exposing it off localhost, and keep `ALLOWED_HOSTS` restricted. Host and Origin checks block browser-based cross-site calls.
