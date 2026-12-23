"""Keenable Search API backend (official keyless public endpoint + optional API key).

Uses Keenable's documented JSON API over persistent HTTP keep-alive connections through the
Smokescreen egress proxy. Keyless mode uses `/v1/search/public` with `X-Keenable-Title`;
setting `KEENABLE_API_KEY` switches to `/v1/search` (subject to provider billing).
Respects `X-RateLimit-Remaining` / `429` cleanly by cooling down until reset so SearXNG serves
uninterrupted fallback.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from functools import cached_property, partial
import math
import re
import string
import time
from typing import NamedTuple
from urllib.parse import urlsplit

import httpx

from . import content, routing
from .config import Settings
from .search import RECENCY_QUERY, SiteScope, result
from .service_common import SourcePolicy, _excluded_source, encodable
from .net import retry_after_seconds

KEENABLE_BASE = "https://api.keenable.ai"
NO_CREDITS_SECONDS = 3600  # try the key again hourly, in case someone added credits
KEENABLE_TITLE = "ax0s-web-retrieval/0.2.1"
MIN_EXCERPT_CHARS = 160
HEDGE_PRO_AFTER_S = 0.85
HEDGE_PRO_CAP_S = 1.6
WORD_SEPARATORS = str.maketrans(dict.fromkeys(string.punctuation, " "))
QUOTED_PHRASE_RE = re.compile(r'"([^"]{1,80})"')
INTEGER_RE = re.compile(r"(?<!\d[.,])\b(?:[1-9]\d{0,2}(?:,\d{3})+|[1-9]\d*)\b(?![.,]\d)")
IDENTIFIER_RE = re.compile(r"\d+(?:,\d{3})+|\d{2,}")
ID_SEPARATORS = ("#", "/", ":", "-")
ID_WORDS = frozenset(
    "pmid isbn issn doi zip zipcode postal patent no number issue ticket id code fig table section rfc cve "
    "sku part model case docket form".split()
)
QUANTITY_WORDS = frozenset(
    "sales units population people dollars usd euros pounds miles km feet meters acres tonnes tons copies "
    "votes budget revenue cost price income salary worth capacity attendance views members employees "
    "students cases deaths rooms seats books pages words total over about nearly sold first month year annual".split()
)
URL_TOKEN_RE = re.compile(r"\b(?:site:|[a-z]+://|www\.|[\w-]+\.[a-z]{2,}\b)\S*", re.I)
SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+|\n+|\Z")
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


def _extra_fact(primary: str, secondary: str, *, focused: bool, query_terms: set[str]) -> str:
    """Keep up to two short sentences with evidence missing from the other field."""
    if not secondary or secondary in primary:
        return ""
    known = set(_words(primary))
    facts = []
    for sentence in content.SENT_SPLIT.split(secondary):
        if len(sentence) > 180 or (facts and len(facts[0]) + 1 + len(sentence) > 360):
            continue
        words = set(content.tokens(sentence))
        new = words - known
        if not new:
            continue
        # Initial capitals alone are weak evidence ("Read more", "Generic description").
        salient = any(
            m[0].lower() in new and (m.start() or m[0].isdigit() or m[0].isupper())
            for m in content.PROPER_OR_NUM.finditer(sentence)
        )
        if salient or new & query_terms or (focused and len(new) >= 3 and len(new) * 2 >= len(words)):
            facts.append(sentence)
            known.update(new)
            if len(facts) == 2:
                break
    return " ".join(facts)


def _words(text: str) -> list[str]:
    if text.isascii():
        return text.lower().translate(WORD_SEPARATORS).split()
    return content.WORD.findall(text.casefold().replace("_", " "))


def _normalized(text: str) -> str:
    # Boundaries keep e.g. "York" from matching "Yorkshire".
    return " " + " ".join(_words(text)) + " "


def _straight_quotes(query: str) -> str:
    query = query.replace("“", '"').replace("”", '"')
    return re.sub(r"(?<!\w)['‘](.{1,80}?)['’](?!\w)", r'"\1"', query)


def _phrases(query: str) -> set[str]:
    return {phrase for q in QUOTED_PHRASE_RE.findall(query) if (phrase := _normalized(q)).strip()}


def _matches(text: str, phrases: set[str]) -> set[str]:
    if not phrases:
        return set()
    normalized = _normalized(text)
    return {p for p in phrases if p in normalized}


def _phrase_count(row: dict, phrases: set[str]) -> int:
    fields = [_normalized(field) for field in [row.get("title") or "", *routing.evidence_passages(row)]]
    return sum(any(phrase in field for field in fields) for phrase in phrases)


def _promote_late_match(text: str, phrases: set[str], budget: int) -> str:
    """Move the matching sentence, not a duplicate, ahead of the excerpt cutoff."""
    late = phrases - _matches(text[:budget], phrases)
    if not late:
        return text
    start = 0
    for boundary in SENTENCE_BREAK.finditer(text):
        end = boundary.start()
        if end > budget and (hits := _matches(text[start:end], late)):
            # A punctuation-free line can itself exceed the consumer's entire budget.
            if not _matches(text[start:start + budget], hits):
                phrase = min(hits, key=_normalized(text[start:end]).index)
                pattern = r"(?<![^\W_])" + r"[\W_]+".join(phrase.split()) + r"(?![^\W_])"
                match = re.search(pattern, text[start:end], re.I)
                if match:
                    start += match.start()
            return text[start:end] + " " + text[:start].rstrip() + text[end:]
        start = boundary.end()
    return text


def _head_size(visible: int) -> int:
    return 7 if visible >= 10 else max(visible - 2, 1)


class _Rescue(NamedTuple):
    query: str
    mode: str
    accept: Callable[[dict], bool]
    head: int
    slots: int


def _numbers(row: dict) -> set[str]:
    return {
        n.replace(",", "")
        for field in [row.get("title") or "", *routing.evidence_passages(row)]
        for n in INTEGER_RE.findall(field)
    }


def _is_quantity(match: re.Match[str]) -> bool:
    """Reformat counts, not quoted values, identifiers or numbers embedded in URLs."""
    raw = match[0]
    if "," not in raw and len(raw) < 5:
        return False
    query = match.string
    before, after = query[:match.start()], query[match.end():]
    if before.count('"') % 2 or before.endswith(ID_SEPARATORS) or after.startswith(ID_SEPARATORS):
        return False
    if ID_WORDS.intersection(_words(before)[-1:] + _words(after)[:1]):
        return False
    urls = list(URL_TOKEN_RE.finditer(query))
    if any(url.start() <= match.start() < url.end() for url in urls):
        return False
    if "," in raw:
        return True
    words = set(_words(URL_TOKEN_RE.sub(" ", query) if urls else query))
    return bool(words & QUANTITY_WORDS) or (len(raw) >= 6 and not urls and words.isdisjoint(ID_WORDS))


def _rescue(query: str, rows: list[dict], vis_n: int, *, hedged_realtime: bool) -> _Rescue | None:
    """Pick at most one variant. Only visible evidence can rule out a rescue."""
    visible = rows[:vis_n]
    head = min(len(rows), _head_size(vis_n))
    phrases = _phrases(query)
    if query.count('"') == 2 and phrases:
        relaxed = " ".join(query.replace('"', " ").split())
        if len(relaxed.split()) >= 5 and (len(rows) < 5 or not any(_phrase_count(r, phrases) for r in visible)):
            # The original single-quote rescue can displace trailing stubs.
            while head and not rows[head - 1]["snippet"]:
                head -= 1
            return _Rescue(
                relaxed, "realtime", lambda r: bool(r.get("excerpts")) or len(r["snippet"]) >= 80,
                head, max(1, vis_n - head),
            )

    # A realtime hedge already ran the original query. Don't add another round trip.
    slots = vis_n - head
    if hedged_realtime or slots <= 0:
        return None

    for match in INTEGER_RE.finditer(query):
        if not _is_quantity(match):
            continue
        raw = match[0]
        digits = raw.replace(",", "")
        if any(digits in _numbers(row) for row in visible):
            continue
        alternate = digits if "," in raw else f'"{int(raw):,}"'
        variant = query[:match.start()] + alternate + query[match.end():]
        return _Rescue(variant, "realtime", lambda r, n=digits: n in _numbers(r), head, slots)

    if len(phrases) < 2 or max((float(r.get("_cov") or 0.0) for r in visible), default=0.0) >= 0.45:
        return None
    best = max((_phrase_count(r, phrases) for r in visible), default=0)
    if best >= 2:
        return None

    def specificity(m: re.Match) -> tuple[bool, bool, int]:
        return (any(c.isdigit() for c in m[1]), bool(content.PROPER_OR_NUM.search(m[1])), len(m[1]))

    keep = max(QUOTED_PHRASE_RE.finditer(query), key=specificity)
    relaxed = QUOTED_PHRASE_RE.sub(lambda m: m[0] if m.start() == keep.start() else m[1], query)

    def better(row: dict) -> bool:
        count = _phrase_count(row, phrases)
        return count > best or (count >= 1 and float(row.get("_cov") or 0.0) >= 0.45)

    return _Rescue(relaxed, "realtime", better, head, min(slots, 2))


async def _hedge_delay(dispatched: asyncio.Event) -> None:
    if HEDGE_PRO_AFTER_S <= 0:
        return
    try:
        async with asyncio.timeout(HEDGE_PRO_CAP_S):
            await dispatched.wait()
            await asyncio.sleep(HEDGE_PRO_AFTER_S)
    except TimeoutError:
        pass  # Absolute cap includes time waiting for a permit or token.


class _Passage:
    def __init__(self, words: list[str]):
        self.words = words
        self.sample = set(words[:32] + words[-32:])

    @cached_property
    def pairs(self) -> set[tuple[str, str]]:
        return set(zip(self.words, self.words[1:]))

    def matches(self, other: _Passage) -> bool:
        # Screen cheaply, then check the entire passage. A repeated introduction
        # alone shouldn't displace an article with independent evidence.
        if len(self.sample & other.sample) < 0.5 * max(len(self.sample), len(other.sample)):
            return False
        return len(self.pairs & other.pairs) >= 0.82 * max(len(self.pairs), len(other.pairs))


def _rank_candidates(rows: list[dict], *, realtime: list[dict] | None = None) -> list[dict]:
    """Keep neural order within each group. Independent pro evidence always leads on escalation."""
    primary, extras, copies, stubs = [], [], [], []
    passages = []
    short_texts = set()
    for i, row in enumerate([*rows, *(realtime or [])]):
        extra = i >= len(rows)
        words = [word for passage in routing.evidence_passages(row) for word in _words(passage)]
        if not words:
            if not extra:
                stubs.append(row)
            continue
        # Only demote substantial syndicated copies; short encyclopedia/species stubs share boilerplate.
        url_l = (row.get("canonical_url") or row.get("url") or "").lower()
        is_wiki_stub = ("wikipedia.org/" in url_l or "wikimedia.org/" in url_l) and len(words) < 90
        if realtime and len(words) < 12 and not is_wiki_stub:
            # Different URLs may still repeat a short pro answer verbatim.
            if extra and tuple(words) in short_texts:
                continue
            short_texts.add(tuple(words))
        if len(words) >= 12 and not is_wiki_stub:
            candidate = _Passage(words)
            if any(candidate.matches(prev) for prev in passages):
                if not extra:
                    copies.append(row)
                continue
            passages.append(candidate)

        if extra:
            extras.append(row)
            if len(extras) == 2:
                break
        else:
            primary.append(row)
    return [*primary, *extras, *copies, *stubs]


def _dedup_key(canon_url: str) -> tuple[str, str, str]:
    p = urlsplit(canon_url)
    host = (p.hostname or "").lower().removeprefix("www.")
    path = p.path.rstrip("/") or "/"
    return (host, path, p.query)


def _quota_reset(raw: str | None) -> str | None:
    """Normalize only known timestamps/deltas. Never expose an arbitrary response header."""
    if not raw:
        return None
    try:
        try:
            value = float(raw)
            reset = datetime.fromtimestamp(value if value > 1_700_000_000 else time.time() + value, timezone.utc)
        except ValueError:
            reset = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if reset.tzinfo is None:
                return None
        return reset.astimezone(timezone.utc).isoformat(timespec="seconds")
    except (ValueError, OverflowError, OSError):
        return None


def _reset_delay_seconds(reset_hdr: str | None, default_s: float = 120.0) -> float:
    if not reset_hdr:
        return default_s
    raw = reset_hdr.strip()
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(10.0, min(delta + 2.0, 3600.0))
    except (ValueError, TypeError):
        pass
    try:
        val = float(raw)
        if val > 1_700_000_000:
            return max(10.0, min(val - time.time() + 2.0, 3600.0))
        return max(10.0, min(val, 3600.0))
    except ValueError:
        return default_s


def initial_mode(query: str, settings: Settings, mode: str | None = None) -> tuple[str, bool]:
    """Resolve the wire mode and whether realtime may auto-escalate, also used for caching."""
    if not (settings.keenable_api_key or "").strip():
        return "pro", False
    effective = (mode or settings.keenable_mode or "auto").strip().lower()
    if effective not in ("pro", "realtime"):
        effective = routing.classify_fast_first(query, explicit_mode="auto", has_api_key=True)
        return effective, effective == "realtime"
    if not mode and effective == "pro" and RECENCY_QUERY.search(query):
        effective = "realtime"
    return effective, False


class KeenableSearch:
    def __init__(self, s: Settings):
        self.s = s
        self.client = httpx.AsyncClient(
            proxy=s.egress_proxy or None,
            trust_env=False,
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16, keepalive_expiry=60.0),
        )
        # Token-bucket rate limiter matching Keenable's documented 10 req/s cap: allows an agent's
        # 1-4 parallel tool calls in one turn to fire immediately (0ms sleep!) while smoothly pacing
        # sustained load at 9.0 req/s (keyed) / 7 req/s (keyless) with zero 429 burst storms.
        self.sem = asyncio.Semaphore(8 if (s.keenable_api_key or "").strip() else 4)
        self.pace_lock = asyncio.Lock()
        self._tokens: float = 4.0 if (s.keenable_api_key or "").strip() else 2.0
        self._last_refill: float = time.monotonic()
        self.cooldown_until: float = 0.0
        self.no_credits_until: float = 0.0
        self.last_remaining: int | None = None
        self.consecutive_errors: int = 0
        self.reset_at: str | None = None
        self.dispatches = Counter()
        self.statuses = Counter()

    def request_stats(self) -> dict:
        sent = self.dispatches.total()
        return {"dispatched": sent, "in_flight": sent - self.statuses.total(),
                "by_purpose": dict(self.dispatches), "by_status": dict(self.statuses),
                "quota_remaining": self.last_remaining, "quota_reset_at": self.reset_at,
                "key_out_of_credits": self.out_of_credits,
                "cooldown_s": max(0, math.ceil(self.cooldown_until - time.monotonic()))}

    async def close(self):
        await self.client.aclose()

    @property
    def available(self) -> bool:
        return bool(self.s.keenable_enabled) and time.monotonic() >= self.cooldown_until

    @property
    def out_of_credits(self) -> bool:
        return time.monotonic() < self.no_credits_until

    def _api_key(self) -> str:
        """The key to send now: none while its credits are used up and the public pool may stand in."""
        if self.s.keenable_public_fallback and self.out_of_credits:
            return ""
        return (self.s.keenable_api_key or "").strip()

    async def _post_once(
        self,
        url: str,
        payload: dict,
        headers: dict,
        *,
        api_key: str,
        timeout: float,
        dispatched: asyncio.Event | None = None,
        purpose: str = "primary",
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
                # Other in-flight calls can exhaust quota while we wait for a slot.
                if not self.available:
                    return None, ["keenable: cooling down"]
                if dispatched is not None:
                    dispatched.set()
                self.dispatches["retry" if attempt else purpose] += 1
                status = "error"
                try:
                    r = await self.client.post(url, json=payload, headers=headers, timeout=timeout)
                    status = str(r.status_code)
                except asyncio.CancelledError:
                    status = "cancelled"
                    raise
                except httpx.HTTPError as e:
                    status = "timeout" if isinstance(e, httpx.TimeoutException) else "http_error"
                    self.consecutive_errors += 1
                    if self.consecutive_errors >= (3 if isinstance(e, httpx.TimeoutException) else 5):
                        self.cooldown_until = max(self.cooldown_until, time.monotonic() + 30.0)
                    return None, [f"keenable: {type(e).__name__}"]
                finally:
                    self.statuses[status] += 1

            rem_hdr = r.headers.get("x-ratelimit-remaining")
            reset_hdr = r.headers.get("x-ratelimit-reset")
            retry_hdr = r.headers.get("retry-after")
            self.reset_at = _quota_reset(reset_hdr)
            try:
                self.last_remaining = int(rem_hdr) if rem_hdr else None
            except ValueError:
                self.last_remaining = None
            if r.status_code == 402 and api_key:
                self.no_credits_until = time.monotonic() + NO_CREDITS_SECONDS
                if self.s.keenable_public_fallback:
                    return None, ["keenable: HTTP 402 (out of credits; using the public pool)"]
            if r.status_code in (401, 402, 403):
                self.cooldown_until = max(self.cooldown_until, time.monotonic() + 300)
                return None, [f"keenable: HTTP {r.status_code} (cooldown 300s)"]

            depleted = self.last_remaining is not None and self.last_remaining <= 1
            if r.status_code == 429:
                try:
                    error = r.json()
                except (ValueError, RecursionError):
                    error = None
                error = error if isinstance(error, dict) else {}
                if error.get("retryable") is False or error.get("code") == "public_domain_requires_api_key":
                    return None, ["keenable: HTTP 429 non-retryable"]
                limit = error.get("limit")
                if isinstance(limit, dict):
                    reset_hdr = reset_hdr or str(limit.get("resets_at") or "")
                    self.reset_at = _quota_reset(reset_hdr)
                    depleted |= limit.get("window") == "hour"
                retry = str(retry_hdr or error.get("retry_after_seconds") or "")
                try:
                    wait = float(retry)
                except ValueError:
                    wait = retry_after_seconds(retry) or 0.35 * (attempt + 1)
                if not math.isfinite(wait):
                    wait = 0.35 * (attempt + 1)
                if depleted or wait > 2.5:
                    delay = max(wait, _reset_delay_seconds(reset_hdr, 180) if depleted else 0)
                    self.cooldown_until = max(self.cooldown_until, time.monotonic() + delay)
                    return None, [f"keenable: HTTP 429 quota exhausted (cooldown {delay:.0f}s)"]
                # One quick retry handles a transient burst. A second unexplained
                # refusal should not start a three-POST storm on every new query.
                if attempt and not (retry_hdr or error.get("retry_after_seconds") or rem_hdr or reset_hdr):
                    self.cooldown_until = max(self.cooldown_until, time.monotonic() + 60)
                    return None, ["keenable: repeated HTTP 429 (cooldown 60s)"]
                if attempt < 2:
                    await asyncio.sleep(max(0.25, wait))
                    continue
                self.cooldown_until = max(self.cooldown_until, time.monotonic() + max(0.25, wait))
                return None, ["keenable: HTTP 429 burst"]
            if depleted:
                self.cooldown_until = max(self.cooldown_until, time.monotonic() + _reset_delay_seconds(reset_hdr, 180))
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
        scope: SiteScope | None = None,
    ) -> list[dict]:
        out: list[dict] = []
        phrases = _phrases(_straight_quotes(focus_obj))
        q_toks = set(content.tokens(focus_obj))
        for item in items:
            if not isinstance(item, dict) or any(
                value is not None and not isinstance(value, str)
                for value in (item.get("url"), item.get("title"), item.get("snippet"), item.get("description"))
            ):
                continue
            item = encodable(item)
            raw_url = (item.get("url") or "").strip()
            if scope and not scope.matches(raw_url):
                continue
            title = (item.get("title") or "").strip()
            raw_snip = _clean_snippet((item.get("snippet") or "").strip())
            desc = _clean_snippet((item.get("description") or "").strip())
            # Prefer Keenable's query-focused snippet over generic meta description.
            use_desc = len(raw_snip) < 60 and bool(desc)
            primary, other = (desc, raw_snip) if use_desc else (raw_snip, desc)
            prefix = suffix = ""
            if use_desc and (
                _matches(raw_snip, phrases) - _matches(desc, phrases)
                or set(IDENTIFIER_RE.findall(raw_snip)) - set(IDENTIFIER_RE.findall(desc))
            ):
                prefix = raw_snip + "\n\n"
            elif extra := _extra_fact(primary, other, focused=use_desc, query_terms=q_toks):
                suffix = "\n\n" + extra
            lead = prefix + primary
            best_text = lead + suffix
            snippet = lead[:400].rstrip()
            if suffix:
                # Try both facts, then just the first. Never crowd out the focused text.
                for tail in (suffix, content.SENT_SPLIT.split(suffix, maxsplit=1)[0]):
                    kept = lead[:400 - len(tail)].rstrip()
                    if len(kept) >= min(240, len(lead)):
                        snippet = kept + tail
                        break
            pub = item.get("published_at")
            row = result(raw_url, title, snippet, "keenable", ["keenable"], pub)
            if not row:
                continue
            dkey = _dedup_key(row["canonical_url"])
            if dkey in seen_keys:
                continue
            seen_keys.add(dkey)
            idx = rank_offset + len(out)
            if excerpts:
                cap = max(excerpt_chars, 6500 if idx < 5 else 4500)
                if len(best_text) > cap:
                    budget = max(0, cap - len(prefix) - len(suffix))
                    focused, _, cov = content.focus_with_coverage(primary, focus_obj, budget)
                    if not focused and primary.strip() and budget > 0:
                        focused, cov = primary[:budget].rstrip(), 0.0
                    best_text = (prefix + focused + suffix)[:cap]
                else:
                    t_toks = set(content.tokens(f"{title} {best_text}"))
                    cov = len(q_toks & t_toks) / len(q_toks) if q_toks else 0.0
                row["_cov"] = round(cov, 4)
                if len(best_text.strip()) >= MIN_EXCERPT_CHARS:
                    exact = _matches(best_text, phrases)
                    if exact and len(best_text) > excerpt_chars:
                        best_text = _promote_late_match(best_text, exact, excerpt_chars)[:cap]
                    row["excerpts"] = [best_text]
                    row["excerpt_matched"] = cov >= 0.25 or bool(exact or _matches(title, phrases))
            out.append(row)
        return out

    async def search(
        self,
        query: str,
        *,
        mode: str | None = None,
        objective: str | None = None,
        max_results: int = 10,
        visible_results: int | None = None,
        time_range: str | None = None,
        excerpts: bool = False,
        excerpt_chars: int = 1600,
        timeout: float = 6.0,
        allow_rescue: bool = True,
        allow_hedge: bool = True,
        policy: SourcePolicy | None = None,
        followup: bool = False,
    ) -> tuple[list[dict], list[str]]:
        """Return the full overfetch pool, ranking for visible_results (default min(max_results, 10))."""
        if not self.available:
            return [], ["keenable: cooling down"]
        api_key = self._api_key()
        url = f"{KEENABLE_BASE}/v1/search" if api_key else f"{KEENABLE_BASE}/v1/search/public"
        headers = {
            "Content-Type": "application/json",
            "X-Keenable-Title": KEENABLE_TITLE,
            "User-Agent": KEENABLE_TITLE,
        }
        if api_key:
            headers["X-API-KEY"] = api_key
        eff_mode, routed_realtime = initial_mode(query, self.s, mode)
        if not api_key:
            eff_mode, routed_realtime = "pro", False

        if visible_results is None:
            visible_results = 10
        vis_n = min(visible_results or max_results, max_results)
        # One request costs the same for 1 or 50 rows. Deep searches ask for a large pool.
        req_n = min(int(max_results), 50) if max_results > 20 else 15 if eff_mode == "pro" else max(10, min(int(max_results) + 2, 15))
        # Cards are pages Keenable writes itself with AI. Some expire within a day, and some answer public benchmark
        # questions. Ordinary web pages take their place.
        payload: dict = {"query": query, "mode": eff_mode, "max_results": req_n, "disable_cards": True}
        if policy:
            payload["query"] = policy.hint(query)
            if policy.start:
                payload["published_after"] = policy.start
            if policy.end:
                payload["published_before"] = policy.end
        if time_range and (days := TIME_RANGE_DAYS.get(time_range)):
            after = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
            payload["published_after"] = after

        parse_pool = partial(
            self._parse_items, focus_obj=objective or query, excerpts=excerpts,
            excerpt_chars=excerpt_chars, scope=SiteScope.parse(query),
        )

        def parse_items(items, **kwargs):
            rows = parse_pool(items, **kwargs)
            if not policy:
                return rows
            # An off-policy hedge must not cancel a slower, usable response.
            return [r for r in policy.dated_rows(rows) if not _excluded_source(r, policy.domains)]

        def parse(response: httpx.Response) -> list[dict] | None:
            # Each contender owns its dedup state. Distinguish malformed from a valid empty pool.
            try:
                items = response.json().get("results")
                if items is None:
                    return []
                if not isinstance(items, list):
                    return None
                return parse_items(items, seen_keys=set())
            except (ValueError, TypeError, AttributeError, RecursionError):
                return None

        def post(body, purpose, seconds=timeout, dispatched=None):
            try:
                return self._post_once(url, body, headers, api_key=api_key, timeout=seconds,
                                       dispatched=dispatched, purpose=purpose)
            except TypeError as e:
                # Legacy overrides have no pacing or dispatch hooks.
                if "unexpected keyword argument" not in str(e):
                    raise
                if dispatched is not None:
                    dispatched.set()
                return self._post_once(url, body, headers, api_key=api_key, timeout=seconds)

        # Start the upstream timer after local pacing. Keep an absolute deadline for a stalled queue.
        primary = "followup" if followup else "primary"
        hedged_realtime = False
        parsed = None
        if allow_hedge and self.s.keenable_hedge_enabled and api_key and eff_mode == "pro":
            dispatched = asyncio.Event()
            pro = asyncio.create_task(post(payload, primary, dispatched=dispatched))
            pending = {pro, asyncio.create_task(_hedge_delay(dispatched))}
            try:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                if pro in done:
                    r, errs = pro.result()
                else:
                    rt_payload = {**payload, "mode": "realtime"}
                    realtime = post(rt_payload, "hedge")
                    realtime_task = asyncio.create_task(realtime)
                    pending.add(realtime_task)
                    r, errs = None, []
                    while pending:
                        done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                        for task in sorted(done, key=lambda t: t is realtime_task):
                            cand_r, cand_errs = task.result()
                            if cand_r is not None and cand_r.status_code == 200:
                                rows = parse(cand_r)
                                if rows:
                                    hedged_realtime = task is realtime_task
                                    r, errs, parsed = cand_r, [], rows
                                    # A simultaneous loser isn't in pending for the cleanup below.
                                    for other in done - {task}:
                                        if not other.cancelled():
                                            other.exception()
                                    break
                                # Prefer a well-formed empty result to a failed request if both miss.
                                if rows is not None or r is None:
                                    r, errs, parsed = cand_r, [], rows
                            elif r is None:
                                r, errs = cand_r, cand_errs
                        if parsed:
                            break
            finally:
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
        else:
            r, errs = await post(payload, primary)

        if errs and r is None:
            if api_key and not self._api_key():
                return await self.search(
                    query, mode=mode, objective=objective, max_results=max_results, visible_results=visible_results,
                    time_range=time_range, excerpts=excerpts, excerpt_chars=excerpt_chars, timeout=timeout,
                    allow_rescue=allow_rescue, allow_hedge=allow_hedge, policy=policy, followup=followup)
            return [], errs
        assert r is not None
        if r.status_code != 200:
            self.consecutive_errors += 1
            if self.consecutive_errors >= 3:
                self.cooldown_until = max(self.cooldown_until, time.monotonic() + 60.0)
            return [], [f"keenable: HTTP {r.status_code}"]

        if parsed is None:
            parsed = parse(r)
        if parsed is None:
            self.consecutive_errors += 1
            return [], ["keenable: malformed JSON"]

        self.consecutive_errors = 0
        out = _rank_candidates(parsed)
        if not (allow_rescue and self.s.keenable_rescue_enabled and api_key and self._tokens >= 1.5 and self.available):
            return out, []

        # Quality safety net for fast-path realtime queries: if visible evidence looks sparse or
        # misses salient entities/numbers, escalate once to `pro` and keep the richer pool.
        if routed_realtime and routing.needs_pro_escalation(query, out, visible_results=vis_n):
            pro_payload = {**payload, "mode": "pro", "max_results": 15}
            pr, _ = await post(pro_payload, "escalation", min(timeout, 2.5))
            if pr is not None and pr.status_code == 200:
                try:
                    pdata = pr.json()
                    pro_items = pdata.get("results") or []
                except Exception:
                    pro_items = []
                if isinstance(pro_items, list) and pro_items:
                    pro_seen: set[tuple[str, str, str]] = set()
                    pro_rows = parse_items(pro_items, seen_keys=pro_seen)
                    if pro_rows:
                        complementary = [row for row in out if _dedup_key(row["canonical_url"]) not in pro_seen]
                        out = _rank_candidates(pro_rows, realtime=complementary)
            if self._tokens < 1.5 or not self.available:
                return out, []

        plan = _rescue(_straight_quotes(query), out, vis_n, hedged_realtime=hedged_realtime)
        if not plan:
            return out, []

        comp_payload = {**payload, "query": policy.hint(plan.query) if policy else plan.query, "mode": plan.mode, "max_results": 6}
        cr, _ = await post(comp_payload, "rescue", min(timeout, 2.0))
        if cr is not None and cr.status_code == 200:
            try:
                comp_items = cr.json().get("results") or []
            except (ValueError, AttributeError):
                comp_items = []
            if isinstance(comp_items, list) and comp_items:
                seen_keys = {_dedup_key(row["canonical_url"]) for row in out}
                comp_rows = parse_items(comp_items, seen_keys=seen_keys, rank_offset=plan.head)
                out[plan.head:plan.head] = [row for row in comp_rows if plan.accept(row)][:plan.slots]
        return out, []
