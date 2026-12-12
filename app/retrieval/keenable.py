"""Keenable Search API backend (official keyless public endpoint + optional API key).

Uses Keenable's documented JSON API over persistent HTTP keep-alive connections through the
Smokescreen egress proxy. Keyless mode uses `/v1/search/public` (1,000 req/hr free) with
`X-Keenable-Title`; setting `KEENABLE_API_KEY` switches to `/v1/search` (100,000 req/mo free).
Respects `X-RateLimit-Remaining` / `429` cleanly by cooling down until reset so SearXNG serves
uninterrupted fallback.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import re
import time
from urllib.parse import urlsplit

import httpx

from . import content
from .config import Settings
from .search import RECENCY_QUERY, result

KEENABLE_BASE = "https://api.keenable.ai"
KEENABLE_TITLE = "ax0s-web-retrieval/0.1"
MIN_EXCERPT_CHARS = 160
HEDGE_PRO_AFTER_S = 0.65
QUOTED_PHRASE_RE = re.compile(r'"([^"]{3,80})"')
MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]+\)")
MD_LINK_RE = re.compile(r"\[([^\]]{1,160})\]\((?:https?://|/)[^)\s]+\)")
WIKI_NOISE_RE = re.compile(r"Jump to navigation\s*Jump to search|\[edit\]", re.I)
MULTI_NL_RE = re.compile(r"\n{3,}")
TIME_RANGE_DAYS = {"day": 2, "week": 8, "month": 32, "year": 366}


def _clean_snippet(text: str) -> str:
    """Strip noisy inline markdown image/link URLs and wiki chrome from search snippets so every
    character of the excerpt budget carries factual prose instead of tracking URLs."""
    if not text:
        return ""
    s = MD_IMAGE_RE.sub("", text)
    s = MD_LINK_RE.sub(r"\1", s)
    s = WIKI_NOISE_RE.sub("", s)
    s = MULTI_NL_RE.sub("\n\n", s)
    return s.strip()


def _dedup_key(canon_url: str) -> tuple[str, str, str]:
    p = urlsplit(canon_url)
    host = (p.hostname or "").lower().removeprefix("www.")
    path = p.path.rstrip("/") or "/"
    return (host, path, p.query)


def _reset_delay_seconds(reset_hdr: str | None, default_s: float = 120.0) -> float:
    if not reset_hdr:
        return default_s
    raw = reset_hdr.strip()
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(10.0, min(delta + 2.0, 3600.0))
    except ValueError:
        pass
    try:
        val = float(raw)
        if val > 1_700_000_000:
            return max(10.0, min(val - time.time() + 2.0, 3600.0))
        return max(10.0, min(val, 3600.0))
    except ValueError:
        return default_s


class KeenableSearch:
    def __init__(self, s: Settings):
        self.s = s
        self.client = httpx.AsyncClient(
            proxy=s.egress_proxy or None,
            trust_env=False,
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        )
        # Token-bucket rate limiter matching Keenable's documented 10 req/s cap: allows an agent's
        # 1-4 parallel tool calls in one turn to fire immediately (0ms sleep!) while smoothly pacing
        # sustained load at 9.0 req/s (keyed) / 7 req/s (keyless) with zero 429 burst storms.
        self.sem = asyncio.Semaphore(8 if (s.keenable_api_key or "").strip() else 4)
        self.pace_lock = asyncio.Lock()
        self._tokens: float = 4.0 if (s.keenable_api_key or "").strip() else 2.0
        self._last_refill: float = time.monotonic()
        self.cooldown_until: float = 0.0
        self.last_remaining: int | None = None
        self.consecutive_errors: int = 0

    async def close(self):
        await self.client.aclose()

    @property
    def available(self) -> bool:
        return bool(self.s.keenable_enabled) and time.monotonic() >= self.cooldown_until

    async def _post_once(
        self,
        url: str,
        payload: dict,
        headers: dict,
        *,
        api_key: str,
        timeout: float,
    ) -> tuple[httpx.Response | None, list[str]]:
        rate_rps = 9.0 if api_key else 7.0
        burst_cap = 4.0 if api_key else 2.0
        r = None
        for attempt in range(3):
            async with self.sem:
                async with self.pace_lock:
                    now_t = time.monotonic()
                    self._tokens = min(burst_cap, self._tokens + (now_t - self._last_refill) * rate_rps)
                    self._last_refill = now_t
                    if self._tokens < 1.0:
                        wait = (1.0 - self._tokens) / rate_rps
                        await asyncio.sleep(wait)
                        self._last_refill = time.monotonic()
                        self._tokens = 0.0
                    else:
                        self._tokens -= 1.0
                try:
                    r = await self.client.post(url, json=payload, headers=headers, timeout=timeout)
                except httpx.TimeoutException:
                    return None, ["keenable: ReadTimeout"]
                except httpx.HTTPError as e:
                    self.consecutive_errors += 1
                    if self.consecutive_errors >= 5:
                        self.cooldown_until = time.monotonic() + 30.0
                    return None, [f"keenable: {type(e).__name__}"]

            rem_hdr = r.headers.get("x-ratelimit-remaining")
            reset_hdr = r.headers.get("x-ratelimit-reset")
            retry_hdr = r.headers.get("retry-after")
            if rem_hdr is not None:
                try:
                    self.last_remaining = int(rem_hdr)
                except ValueError:
                    pass
            if r.status_code == 429:
                # Distinguish short burst 429 (hourly quota still plenty) from hourly exhaustion.
                hourly_exhausted = self.last_remaining is not None and self.last_remaining <= 1
                if hourly_exhausted:
                    delay = _reset_delay_seconds(reset_hdr, default_s=180.0)
                    self.cooldown_until = time.monotonic() + delay
                    return None, [f"keenable: HTTP 429 quota exhausted (cooldown {int(delay)}s)"]
                burst_wait = 0.35 * (attempt + 1)
                if retry_hdr:
                    try:
                        burst_wait = max(0.25, min(float(retry_hdr), 2.5))
                    except ValueError:
                        pass
                if attempt < 2:
                    await asyncio.sleep(burst_wait)
                    continue
                return None, ["keenable: HTTP 429 burst"]
            if self.last_remaining is not None and self.last_remaining <= 1:
                delay = _reset_delay_seconds(reset_hdr, default_s=180.0)
                self.cooldown_until = time.monotonic() + delay
            break
        return r, []

    def _parse_items(
        self,
        items: list,
        *,
        focus_obj: str,
        excerpts: bool,
        excerpt_chars: int,
        seen_keys: set[tuple[str, str, str]],
        rank_offset: int = 0,
    ) -> list[dict]:
        out: list[dict] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_url = (item.get("url") or "").strip()
            title = (item.get("title") or "").strip()
            raw_snip = _clean_snippet((item.get("snippet") or "").strip())
            desc = _clean_snippet((item.get("description") or "").strip())
            # Prefer Keenable's query-focused snippet over generic meta description.
            best_text = raw_snip if len(raw_snip) >= 60 else (desc or raw_snip)
            pub = item.get("published_at")
            row = result(raw_url, title, best_text[:400], "keenable", ["keenable"], pub)
            if not row:
                continue
            dkey = _dedup_key(row["canonical_url"])
            if dkey in seen_keys:
                continue
            seen_keys.add(dkey)
            idx = rank_offset + len(out)
            if excerpts and len(best_text) >= MIN_EXCERPT_CHARS:
                # Keep Keenable's full cleaned semantic passages intact (only capping extreme outliers
                # at max(excerpt_chars, 4000) top 5 / max(excerpt_chars, 2400) ranks 6-10) so BM25
                # never drops indirect BrowseComp/Omniscience clues or forces extra web_fetch calls.
                cap = max(excerpt_chars, 4000) if idx < 5 else max(excerpt_chars, 2400)
                if len(best_text) > cap:
                    focused, matched, cov = content.focus_with_coverage(best_text, focus_obj, cap)
                    row["excerpts"] = [focused]
                    row["excerpt_matched"] = matched
                    row["_cov"] = round(cov, 4)
                else:
                    q_toks = set(content.tokens(focus_obj))
                    t_toks = set(content.tokens(f"{title} {best_text}"))
                    cov = (len(q_toks & t_toks) / len(q_toks)) if q_toks else 0.0
                    row["excerpts"] = [best_text]
                    row["excerpt_matched"] = cov >= 0.25 or len(best_text) >= 240
                    row["_cov"] = round(cov, 4)
            out.append(row)
        return out

    async def search(
        self,
        query: str,
        *,
        mode: str | None = None,
        objective: str | None = None,
        max_results: int = 10,
        time_range: str | None = None,
        excerpts: bool = False,
        excerpt_chars: int = 1600,
        timeout: float = 6.0,
    ) -> tuple[list[dict], list[str]]:
        if not self.available:
            return [], ["keenable: cooling down"]
        api_key = (self.s.keenable_api_key or "").strip()
        url = f"{KEENABLE_BASE}/v1/search" if api_key else f"{KEENABLE_BASE}/v1/search/public"
        headers = {
            "Content-Type": "application/json",
            "X-Keenable-Title": KEENABLE_TITLE,
            "User-Agent": KEENABLE_TITLE,
        }
        if api_key:
            headers["X-API-KEY"] = api_key
        eff_mode = (mode or self.s.keenable_mode or "pro").strip().lower()
        if eff_mode not in ("pro", "realtime", "auto"):
            eff_mode = "pro"
        if eff_mode == "auto":
            # Use fast `realtime` (~200ms) for concise lookups & recency queries, and hedged `pro`
            # for multi-clue / quoted / site: queries that benefit from deeper indexing.
            is_complex = ('"' in query or "site:" in query.lower() or len(query.split()) >= 6)
            eff_mode = "pro" if (is_complex and not RECENCY_QUERY.search(query)) else "realtime"
        elif not mode and eff_mode == "pro" and RECENCY_QUERY.search(query):
            eff_mode = "realtime"
        # Keyless endpoint only supports `pro`.
        if not api_key:
            eff_mode = "pro"

        req_n = max(10, min(int(max_results) + 2, 15))
        payload: dict = {"query": query, "mode": eff_mode, "max_results": req_n}
        if time_range and (days := TIME_RANGE_DAYS.get(time_range)):
            after = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
            payload["published_after"] = after

        # Tail-spike hedge for keyed `pro` queries: ~85% of `pro` calls return in ~300-450ms, while
        # ~10% stall for 1.5-3.8s. If `pro` hasn't finished by HEDGE_PRO_AFTER_S, race a fast
        # `realtime` (~200ms) backup and return whichever answers first with HTTP 200.
        if api_key and eff_mode == "pro":
            pro_task = asyncio.create_task(self._post_once(url, payload, headers, api_key=api_key, timeout=timeout))
            done, _ = await asyncio.wait({pro_task}, timeout=HEDGE_PRO_AFTER_S)
            if pro_task in done:
                r, errs = pro_task.result()
            else:
                rt_payload = {**payload, "mode": "realtime"}
                rt_task = asyncio.create_task(self._post_once(url, rt_payload, headers, api_key=api_key, timeout=timeout))
                r, errs = None, []
                pending = {pro_task, rt_task}
                try:
                    while pending:
                        done2, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                        for t in done2:
                            cand_r, cand_errs = t.result()
                            if cand_r is not None and cand_r.status_code == 200:
                                r, errs = cand_r, []
                                break
                            if r is None:
                                r, errs = cand_r, cand_errs
                        if r is not None and r.status_code == 200:
                            break
                finally:
                    for t in pending:
                        t.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
        else:
            r, errs = await self._post_once(url, payload, headers, api_key=api_key, timeout=timeout)

        if errs and r is None:
            return [], errs
        assert r is not None
        if r.status_code != 200:
            self.consecutive_errors += 1
            if self.consecutive_errors >= 3 or r.status_code in (401, 403):
                self.cooldown_until = time.monotonic() + (300.0 if r.status_code in (401, 403) else 60.0)
            return [], [f"keenable: HTTP {r.status_code}"]

        try:
            data = r.json()
            items = data.get("results") or []
            if not isinstance(items, list):
                raise ValueError("results not a list")
        except Exception:
            self.consecutive_errors += 1
            return [], ["keenable: malformed JSON"]

        self.consecutive_errors = 0
        focus_obj = objective or query
        seen_keys: set[tuple[str, str, str]] = set()
        out = self._parse_items(
            items, focus_obj=focus_obj, excerpts=excerpts, excerpt_chars=excerpt_chars, seen_keys=seen_keys,
        )
        # Demote empty-snippet stubs (e.g. video/media pages with 0 text) behind text-bearing hits
        # so the extra headroom results (max_results + 2) fill the caller's top N with real content.
        if len(out) > max_results:
            with_text = [row for row in out if row.get("excerpts") or len(row.get("snippet") or "") >= 40]
            stubs = [row for row in out if not (row.get("excerpts") or len(row.get("snippet") or "") >= 40)]
            if with_text:
                out = [*with_text, *stubs]

        # Selective unquoted semantic rescue: ONLY when a multi-word quoted query failed to match
        # ANY quoted phrase in the returned results (or returned <5 hits), fire one fast unquoted
        # `realtime` query (~180ms) and blend its top unique hits into the tail slots. Zero extra
        # calls or latency on the ~92% of queries that already matched cleanly.
        quoted_phrases = [m.group(1).lower().strip() for m in QUOTED_PHRASE_RE.finditer(query) if m.group(1).strip()]
        relaxed_q = " ".join(query.replace('"', " ").split())
        if api_key and quoted_phrases and len(relaxed_q.split()) >= 5 and self._tokens >= 1.5:
            phrase_hits = sum(
                1
                for row in out[:max_results]
                if any(
                    ph in f"{row.get('title', '')} {' '.join(row.get('excerpts') or [])} {row.get('snippet', '')}".lower()
                    for ph in quoted_phrases
                )
            )
            if phrase_hits == 0 or len(out) < 5:
                comp_payload = {**payload, "query": relaxed_q, "mode": "realtime", "max_results": 6}
                cr, _ = await self._post_once(url, comp_payload, headers, api_key=api_key, timeout=min(timeout, 2.0))
                if cr is not None and cr.status_code == 200:
                    try:
                        cdata = cr.json()
                        comp_items = cdata.get("results") or []
                    except Exception:
                        comp_items = []
                    if isinstance(comp_items, list) and comp_items:
                        comp_rows = self._parse_items(
                            comp_items,
                            focus_obj=focus_obj,
                            excerpts=excerpts,
                            excerpt_chars=excerpt_chars,
                            seen_keys=seen_keys,
                            rank_offset=min(len(out), 7),
                        )
                        comp_good = [row for row in comp_rows if row.get("excerpts") or len(row.get("snippet") or "") >= 80]
                        if comp_good:
                            keep_primary = min(len(out), max(max_results - 3, 7))
                            take_comp = comp_good[: max(1, max_results - keep_primary)]
                            out = [*out[:keep_primary], *take_comp, *out[keep_primary:]]
        return out, []
