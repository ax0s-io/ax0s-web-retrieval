# Routing

The routing is a fixed decision table in `app/retrieval/service.py`, and no model is involved. Every response has a `route` list. Each step in it says which backend ran, why, how long it took and what it returned, so any answer can be traced to the step that produced it.

The service makes **mechanical** decisions: timeouts, sizes, retries, which representation keeps the evidence, and when to stop. It does **not** judge relevance. The calling agent judges relevance; a clean but irrelevant result list is returned as is.

## Search (`web_search`)

| Situation | What happens | `outcome` |
|---|---|---|
| The query looks like it contains a credential (API key, token, private key) | It is refused and never sent to any engine | `failed` (`sensitive_query`) |
| `backend: searxng` | SearXNG only | as below |
| `backend: ddgs` | DDGS news only, with the explicit configured backends. A general query with it is refused (HTTP 400) | as below |
| `auto`: SearXNG returns results | Results are used. Engines SearXNG reports as failing are listed in `unresponsive_engines` | `ok`, or `degraded` if engines failed |
| `auto`, general: SearXNG raises an error, or returns nothing while engines failed | No fallback in the gateway | `failed` (`search_failed`) |
| `auto`, news: SearXNG raises an error (down, timeout, bad response) | **One** DDGS news attempt | `degraded` if DDGS returns results, `failed` otherwise |
| `auto`, news: SearXNG returns nothing while engines failed | **One** DDGS news attempt | same as above |
| `auto`: SearXNG returns nothing and no engine failed | No fallback: nothing was found | `empty` |
| `auto`, news with a time range, and no result has a date | One DDGS news attempt. Its dated results go first | `ok` |
| `auto`: results exist but are few | No fallback. A fixed result count says nothing about relevance | `ok` |
| DDGS reported a rate limit in the last 5 min | DDGS is skipped; the route records the cooldown | `failed` (`rate_limited`) if nothing else answered |

**General engines** are SearXNG's `yahoo`, `yandex`, and `duckduckgo web` (`brave` remains configured in SearXNG and available via `SEARXNG_TEXT_ENGINES`), each relevance-checked and benched with backoff on refusals or repeated errors, with per-engine burst pacing (`ENGINE_PACE_SCALE`). Each query pairs two soonest-ready engines from distinct upstream families (skipping `duckduckgo web` on `site:` queries), hedges to a remaining healthy engine if the first pair returns empty or collapses to a single engine, and merges results with Reciprocal Rank Fusion plus lexical query-term coverage, script/language alignment, and recency scoring (scoring against `objective` when supplied, otherwise `query`). Natural-language queries of 9 or more words also generate 1 to 2 distilled keyword backup queries on idle engines (disabled for operator queries like `site:` and code traces). When `excerpts: true` on general queries, the gateway streams engine batches to start fetching top web pages before slower engines finish, runs the official Wikipedia MediaWiki API in parallel (with exact-title batching, prefix/Cirrus search, clean wikitext conversion, and a deterministic 2-hop infobox follower for indirect role questions), batch-fetches any remaining Wikipedia URLs in a single API call, and focuses passages with coverage-aware submodular BM25. Optional `exclude_domains` filters matching hosts and subdomains before `max_results` slicing and excerpt fetching.

**DDGS is news only.** Its text backends are disabled because they frequently return empty or single-word results from server IPs. Its news backends (`duckduckgo`, `bing`) return dated stories when SearXNG news fails, returns undated items, or returns fewer than 4 results. The DDGS attempt never retries an engine SearXNG just saw refuse us. DDGS runs one search at a time.

**Merging:** results are deduplicated on a canonical URL. The canonical form lowercases the host and drops the fragment, a default port and tracking parameters (`utm_*` and similar). The first source wins.

**Each result** carries:
- `source` (the domain)
- `publisher` when a news engine names it
- `published_at` when the engine gives a date, otherwise null
- `backend` and `engines`

These are search snippets, not evidence; read the page.

**Caching:** `ok` and `empty` general searches are cached for 15 min (news 5 min), and `degraded` ones for 60 s (repeating them at once would only re-hit the failing engine). Failed searches are never cached. The key normalizes query case/whitespace and shares across `max_results`. `fresh: true` skips the cache.

## Read (`web_read`)

These rules apply to each URL. A batch never fails because one URL did.

| # | Situation | What happens | `outcome` / `error.kind` |
|---|---|---|---|
| 1 | The URL is not a public http(s) URL: it carries credentials, has a non-http scheme, points at a literal private/loopback/CGNAT IP, `localhost`, `.internal`, `.local` or `.ts.net` | Rejected before any network use | `invalid_url` |
| 2 | `render: always` and rendering is off | Refused | `render_unavailable` |
| 3 | stackoverflow.com and the other StackExchange sites | StackExchange API 2.3 (question plus answers by votes, as Markdown) | `ok`. Falls through to a plain fetch if the API fails |
| 4 | `github.com/<owner>/<repo>/blob/<ref>/<path>`, or public Google Docs / Slides / Sheets / Drive share URLs | Rewritten to raw file or public HTML/download export | |
| 5 | robots.txt disallows us (token `web-retrieval`) | Not fetched | `robots_disallowed` |
| 6 | The fetch goes through smokescreen. It sends `Accept: text/markdown` first, has no cookies, follows at most 8 redirects, and checks every hop | | |
| 6a | The destination resolves to a non-public address (directly, after a redirect, or after DNS rebinding) | Refused by smokescreen | `blocked` |
| 6b | DNS failure, timeout, or the site is unreachable | Not retried if it timed out. Other failures get at most one retry | `dns` / `timeout` / `unreachable` |
| 6c | 429, or 5xx with `Retry-After` ≤ 15 s | One retry after the wait | |
| 6d | 429 with a longer wait, or still 429 | The wait is returned to the caller; we don't sleep it | `rate_limited`, `retry_after_s` |
| 6e | 404 / 410 | Cached for 5 min | `not_found` |
| 6f | 401 / 403 / challenge page (Cloudflare, Akamai, captcha) | Rendered if rendering is on; otherwise the caller is pointed at a browser | `needs_browser` / `access_denied` |
| 6g | Body larger than 15 MB | Stopped mid-download | `too_large` |
| 6h | More than 64 fetches waiting | Fails fast | `busy` |
| 7 | The body starts with `%PDF-` (whatever the header says) | pdfium text, with `[page N]` markers | `ok`. **`incomplete`** with a warning if there is no text layer (scanned) |
| 8 | Labelled PDF, but the bytes are not a PDF | | `malformed_content` |
| 9 | Markdown, JSON, plain text, or an untyped body that decodes as text | Kept as is (JSON pretty-printed) | `ok` |
| 10 | Images, archives, other binaries | | `unsupported_content` |
| 11 | HTML | The article-vs-page choice below | `ok` |
| 12 | HTML with under 200 chars of text plus the marks of a JavaScript app: an empty app mount, a `<noscript>` plea, heavy inline script, or many script tags | Rendered if rendering is on, otherwise flagged | **`incomplete`** + browser hint |
| 13 | HTML with under 200 chars of text and no such marks (a short FAQ, example.com) | Short counts as complete | `ok` |

**Choosing article or page.** Both are made from the same bytes, with no refetch and no browser:

- **article:** Trafilatura's main-content extraction. It keeps links, tables and formatting.
- **page:** the whole main region converted to Markdown, after removing nav, header, footer, aside, forms, scripts and heading permalinks.

The **page** wins if any of these hold, checked in order. The first that applies is the `route` reason:

1. The article kept less than 30% of the page's text (repo pages, landing pages).
2. 30% or more of the page's text is link text, so it is a list or hub page (HN, BBC section fronts, release lists, blog indexes). Trafilatura would drop the list as boilerplate.
3. The page has at least 3 code blocks, table rows or prices, and the article lost more than a tenth of them. This happens with code inside list items (Python docs) and with pricing cards (Vercel).

Otherwise the **article** wins. Both versions are cached, so `format: article` or `format: page` can override the choice later without fetching again.

**Shaping the output** (applied in this order):
1. `section`: only the part under the first heading that contains this text.
2. `objective`: the passages that best match it.
3. `offset` / `max_chars`: a window. `next_offset` continues it.

`content_sha256` hashes the whole text, so every chunk of one snapshot has the same hash. If the hash changes, the page changed between reads.

**Caching:**

| Response | Kept for |
|---|---|
| Normal | 5 min |
| `private`, or `incomplete` | 5 min (`error_ttl`) |
| `no-store` | never |
| Transient failures (timeouts, 5xx, 429, network) | never |

## Extract (`web_extract`)

| Situation | What happens |
|---|---|
| A cached copy of the page's HTML exists (from a read in the last 5 min) | Scrapling runs on it: no refetch |
| Otherwise | One HTTP fetch, with the same rules as a read, then Scrapling |
| A field selector matches nothing | The field comes back empty, with a warning. It is never guessed |
| Nothing matched and rendering is on | The page is rendered once and the selectors are tried again |
| `tables: true` | Every `<table>` comes back as rows of cells |

Adaptive selector relocation is off.

## Limits that apply to everything

**Concurrency:**
- 8 SearXNG searches at a time (per-engine locks and pacing enforce upstream spacing)
- 1 DDGS search at a time
- 8 fetches at a time
- 1 request per host at a time, at least 1 s apart (shared HTTP/2 multiplexing for Wikipedia API and `robots.txt`)

**Retries:** at most one, and never on a timeout.

**Identical requests:** concurrent identical searches and reads share one upstream call, for every caller.

All values are in `app/retrieval/config.py`, and each can be overridden with an environment variable of the same name.
