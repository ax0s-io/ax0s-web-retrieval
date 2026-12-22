"""Outbound HTTP: one shared session through the egress proxy, with a global concurrency cap and
bounded queue, one request at a time per host with a minimum gap between starts, at most one
retry, Retry-After handling, a size cap, no cookie jar, and robots.txt checks."""

import asyncio
import email.utils
import random
import re
import socket
import tempfile
import time
from collections import defaultdict
from contextlib import asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

from curl_cffi import CurlOpt
from curl_cffi.requests import AsyncSession
from curl_cffi.requests import exceptions as cx

from . import public_apis, tls_chain
from .cache import Cache, SingleFlight
from .config import Settings
from .ssrf import direct_get, stop
from .urls import URLRejected, host_of, normalize, origin_of

RETRY_STATUS = {429, 500, 502, 503, 504}
# Ask for native Markdown first (publishers that support it, such as Cloudflare's Markdown for
# Agents, answer with text/markdown); everyone else ignores it and sends HTML as usual.
ACCEPT = "text/markdown, text/html;q=0.9, application/xhtml+xml;q=0.9, application/pdf;q=0.8, */*;q=0.7"
ACCEPT_HTML = "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8"
NAV_HEADERS = {
    "Accept-Language": "en-US,en;q=0.9",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}
HEADERS = {"Accept": ACCEPT, **NAV_HEADERS}
HTML_HEADERS = {"Accept": ACCEPT_HTML, **NAV_HEADERS}
ROBOTS_HEADERS = {"Accept": "text/plain, */*;q=0.1"}
ROBOTS_MEM_MAX = 2048


class RobotsRules:
    """Minimal RFC 9309 robots.txt matcher: supports `*` wildcards, `$` end-anchors, and
    longest-match Allow/Disallow precedence (which Python's stdlib RobotFileParser lacks)."""

    def __init__(self, text: str):
        self.groups: list[tuple[list[str], list[tuple[bool, str]]]] = []
        agents: list[str] = []
        rules: list[tuple[bool, str]] = []
        saw_rule = False
        for raw in text.removeprefix("\ufeff").splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line or ":" not in line:
                continue
            k, v = (p.strip() for p in line.split(":", 1))
            kl = k.lower()
            if kl == "user-agent":
                if saw_rule:
                    self.groups.append((agents, rules))
                    agents, rules, saw_rule = [], [], False
                if v:
                    agents.append(v.lower())
            elif kl in ("allow", "disallow") and agents:
                saw_rule = True
                if not v:
                    continue
                rules.append((kl == "allow", v))
        if agents:
            self.groups.append((agents, rules))

    @staticmethod
    def _matches(rule: str, target: str) -> bool:
        """Take each `*`-separated part at its earliest place. Unlike a regex, this never backtracks."""
        first, *parts = rule.removesuffix("$").split("*")
        last = (parts.pop() if parts else None) if rule.endswith("$") else ""
        if last is None:
            return target == first
        if not target.startswith(first):
            return False
        at = len(first)
        for part in parts:
            if (at := target.find(part, at)) < 0:
                return False
            at += len(part)
        return target.endswith(last) and len(target) - len(last) >= at

    def can_fetch(self, token: str, url: str) -> bool:
        tok = token.lower()
        named, everyone = None, []  # a group for us applies even when it has no rules
        for agents, rules in self.groups:
            if tok in agents:
                named = [] if named is None else named
                named += rules
            elif "*" in agents:
                everyone += rules
        active = everyone if named is None else named
        p = urlsplit(url)
        target = (p.path or "/") + (f"?{p.query}" if p.query else "")
        best_len, best_allow = -1, True
        for allow, rule in active:
            length = len(rule)
            if self._matches(rule, target):
                if length > best_len or (length == best_len and allow):
                    best_len, best_allow = length, allow
        return best_allow


class FetchError(Exception):
    def __init__(self, message: str, *, kind: str = "fetch", status: int | None = None, retry_after: float | None = None, pdf: bool = False):
        super().__init__(message)
        self.kind = kind
        self.pdf = pdf
        self.status = status
        self.retry_after = retry_after


@dataclass
class Response:
    url: str
    final_url: str
    status: int
    content_type: str
    body: bytes
    headers: dict = field(default_factory=dict)
    elapsed_ms: int = 0


def retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    value = value.strip()
    if re.fullmatch(r"\d{1,9}", value, re.A):
        return float(value)
    try:
        return max(0.0, email.utils.parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError):
        return None


PROXY_STATUS = re.compile(r"CONNECT tunnel failed, response (\d{3})", re.I)


def proxy_failure(status: int, message: str = "") -> FetchError:
    """Map an egress-proxy refusal or failure (smokescreen) to an error kind."""
    low = message.lower()
    if status == 407 or "denied" in low:
        return FetchError("refused by the egress policy: the destination is not a public internet address", kind="blocked")
    if "resolve" in low:
        return FetchError("host name did not resolve", kind="dns")
    if status == 504 or "timed out" in low:
        return FetchError("timed out connecting to the site", kind="timeout")
    detail = message[:160] if message else "DNS failure or connection refused"
    return FetchError(f"could not connect to the site ({detail})", kind="unreachable")


def describe(err: Exception) -> FetchError:
    """FetchError for a curl_cffi exception."""
    text = str(err)
    low = text.lower()
    if m := PROXY_STATUS.search(text):
        return proxy_failure(int(m.group(1)))
    if isinstance(err, cx.ProxyError) or "proxy" in low:
        return FetchError(f"egress proxy error: {text[:200]}", kind="proxy")
    if isinstance(err, (cx.Timeout, cx.ConnectTimeout, cx.ReadTimeout)) or "timed out" in low:
        return FetchError("timed out", kind="timeout")
    if isinstance(err, cx.DNSError) or "resolve" in low:
        return FetchError("host name did not resolve", kind="dns")
    if isinstance(err, cx.CertificateVerifyError) or "certificate" in low or "ssl" in low:
        return FetchError(f"TLS error: {text[:160]}", kind="tls")
    if isinstance(err, cx.TooManyRedirects):
        return FetchError("too many redirects", kind="redirects")
    return FetchError(text[:200], kind="network")


# Search-only policy inherited by child tasks (including robots and rewritten
# source URLs). Ordinary reads keep the original session redirect behavior.
_destination_blocked = ContextVar("destination_blocked", default=None)


@contextmanager
def restrict_destinations(blocked):
    token = _destination_blocked.set(blocked)
    try:
        yield
    finally:
        _destination_blocked.reset(token)


class Fetcher:
    def __init__(self, s: Settings, cache: Cache):
        self.s = s
        self.cache = cache
        self.session = AsyncSession(
            impersonate="chrome",
            proxy=s.egress_proxy or None,
            timeout=s.fetch_timeout,
            allow_redirects=True,
            max_redirects=8,
            max_clients=s.fetch_concurrency + 8,
            # curl keeps a failed lookup of the proxy's name for half a minute otherwise.
            curl_options={CurlOpt.DNS_CACHE_TIMEOUT: 2},
        ) if s.egress_proxy else None
        self.sem = asyncio.Semaphore(s.fetch_concurrency)
        self.pending = 0
        self.host_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.host_slots: defaultdict[str, asyncio.Semaphore] = defaultdict(lambda: asyncio.Semaphore(s.host_concurrency))
        self.host_next: dict[str, float] = {}
        self.robots_flight = SingleFlight()
        self.bundles: dict[str, str | None] = {}  # hosts whose certificate chain we completed
        self.bundle_dir = tempfile.TemporaryDirectory(prefix="ca-")
        self.robots_mem: dict[str, tuple[float, RobotsRules | None]] = {}
        self.requests = 0
        self.retries = 0

    async def close(self):
        if self.session is not None:
            await self.session.close()
        self.bundle_dir.cleanup()

    @asynccontextmanager
    async def _stream(self, url, **kwargs):
        blocked = _destination_blocked.get()
        if self.session is None:
            async with direct_get(url, blocked=blocked, **kwargs) as response:
                yield response
            return
        if blocked:
            # Keep Smokescreen, but inspect Location before curl follows it.
            async with asyncio.timeout(kwargs["timeout"]):
                for hop in range(9):
                    url = normalize(url, redirect=True)
                    if blocked(url):
                        raise URLRejected("excluded destination")
                    response = await self.session.get(url, allow_redirects=False, **kwargs)
                    try:
                        location = response.headers.get("location")
                        if (response.status_code not in (301, 302, 303, 307, 308) or not location
                                or response.headers.get("x-smokescreen-error")):
                            yield response
                            return
                        if hop == 8:
                            raise FetchError("too many redirects", kind="redirects")
                        try:
                            url = urljoin(url, location)
                        except ValueError:
                            raise URLRejected("malformed redirect") from None
                        kwargs["quote"] = False  # Keep signed redirect queries opaque.
                    finally:
                        await stop(self.session, response)
            return
        response = await self.session.get(url, **kwargs)
        try:
            yield response
        finally:
            try:
                await stop(self.session, response)
            except Exception:
                pass

    async def pace(self, host: str, gap: float = 0.0):
        """At most one request start per host per domain_interval, across all clients."""
        async with self.host_locks[host]:
            now = time.monotonic()
            wait = self.host_next.get(host, 0.0) - now
            if wait > 0:
                await asyncio.sleep(wait)
            self.host_next[host] = max(now, self.host_next.get(host, 0.0)) + max(gap, self.s.domain_interval)
        if len(self.host_next) > 5000:
            cutoff = time.monotonic() - 60
            for h in [h for h, t in self.host_next.items() if t < cutoff]:
                self.host_next.pop(h, None)
                self.host_locks.pop(h, None)
                self.host_slots.pop(h, None)

    async def get(
        self,
        url: str,
        *,
        timeout: float | None = None,
        retries: int | None = None,
        max_bytes: int | None = None,
        paced: bool = True,
        headers: dict | None = None,
        exclusive_host: bool = True,
    ) -> Response:
        if (blocked := _destination_blocked.get()) and blocked(url):
            raise FetchError("excluded destination", kind="blocked")
        retries = self.s.retries if retries is None else retries
        host = host_of(url)
        if api_gap := public_apis.interval(url) or 0.0:
            headers, paced, exclusive_host = public_apis.HEADERS, True, True
        kwargs = {"headers": headers} if headers is not None else {}
        if self.pending >= self.s.max_pending:
            raise FetchError(f"{self.pending} fetches already queued; try again shortly", kind="busy", retry_after=5)
        for attempt in range(retries + 1):
            if attempt:
                self.retries += 1
            self.pending += 1
            try:
                async with self.host_slots[host] if exclusive_host else nullcontext():
                    if exclusive_host and (paced or attempt):
                        await self.pace(host, api_gap)
                    resp = await self._once(url, timeout or self.s.fetch_timeout, max_bytes or self.s.max_bytes, **kwargs)
            except FetchError as e:
                if e.kind == "tls" and tls_chain.MISSING_ISSUER in str(e) and await self._complete_chain(url, host):
                    return await self._once(url, timeout or self.s.fetch_timeout, max_bytes or self.s.max_bytes, **kwargs)
                # A timeout already spent the whole budget; retrying it would multiply the wait.
                if e.kind in ("network", "proxy") and attempt < retries:
                    await asyncio.sleep(0.5 * 2**attempt + random.random() * 0.3)
                    continue
                raise
            finally:
                self.pending -= 1
            if resp.status in (403, 406) and attempt == 0 and retries > 0 and not api_gap:
                # Some WAFs reject non-browser `Accept: text/markdown` or newest Chrome fingerprints;
                # retry once inside the host slot with standard HTML Accept and Chrome 136 TLS.
                # doi.org answers 406 to Markdown for every Crossref DOI, so there the retry's
                # answer is the real one even when the publisher then refuses us.
                self.retries += 1
                try:
                    async with self.host_slots[host]:
                        if paced:
                            await self.pace(host)
                        retry_resp = await self._once(
                            url, timeout or self.s.fetch_timeout, max_bytes or self.s.max_bytes,
                            headers=HTML_HEADERS, impersonate="chrome136",
                        )
                    if retry_resp.status < 400 or resp.status == 406:
                        return retry_resp
                except FetchError:
                    pass
            if resp.status in RETRY_STATUS and attempt < retries:
                wait = retry_after_seconds(resp.headers.get("retry-after"))
                if wait is not None and wait > self.s.retry_after_cap:
                    return resp  # caller reports it with the server's Retry-After
                await asyncio.sleep(wait if wait is not None else 0.5 * 2**attempt + random.random() * 0.3)
                continue
            return resp
        raise FetchError("fetch failed")

    async def _complete_chain(self, url: str, host: str) -> bool:
        if host not in self.bundles and self.session is not None and not _destination_blocked.get():
            async def download(issuer: str) -> bytes:
                return (await self._once(issuer, 5, 64 * 1024, headers={"Accept": "*/*"})).body

            if len(self.bundles) >= 5000:
                self.bundles.clear()
            self.bundles[host] = await tls_chain.complete(url, self.s.egress_proxy, download, self.bundle_dir.name)
        return bool(self.bundles.get(host))

    async def _once(
        self, url: str, timeout: float, max_bytes: int, headers: dict | None = None, impersonate: str | None = None,
    ) -> Response:
        start = time.monotonic()
        async with self.sem:
            self.requests += 1
            try:
                kw = {"stream": True, "timeout": timeout, "headers": headers or HEADERS, "discard_cookies": True}
                if impersonate:
                    kw["impersonate"] = impersonate
                if bundle := self.bundles.get(host_of(url)):
                    kw["verify"] = bundle
                async with self._stream(url, **kw) as r:
                    if proxy_error := r.headers.get("x-smokescreen-error"):  # plain-http hop refused or failed
                        raise proxy_failure(r.status_code, proxy_error)
                    pdf = "application/pdf" in (r.headers.get("content-type") or "").lower()
                    declared = int(r.headers.get("content-length") or 0)
                    if declared > max_bytes:
                        raise FetchError(f"response is {declared} bytes, over the {max_bytes} byte cap", kind="too_large", pdf=pdf)
                    chunks, size = [], 0
                    async for chunk in r.aiter_content():
                        size += len(chunk)
                        if size > max_bytes:
                            raise FetchError(f"response exceeded the {max_bytes} byte cap", kind="too_large", pdf=pdf)
                        chunks.append(chunk)
                    headers = {k.lower(): v for k, v in r.headers.items()}
                    return Response(
                        url=url,
                        final_url=str(r.url),
                        status=r.status_code,
                        content_type=headers.get("content-type", "").split(";")[0].strip().lower(),
                        body=b"".join(chunks),
                        headers=headers,
                        elapsed_ms=int((time.monotonic() - start) * 1000),
                    )
            except URLRejected as e:
                raise FetchError(str(e), kind="blocked") from None
            except socket.gaierror:
                raise FetchError("host name did not resolve", kind="dns") from None
            except TimeoutError:
                raise FetchError("timed out", kind="timeout") from None
            except FetchError:
                raise
            except Exception as e:  # curl_cffi raises its own hierarchy plus CurlError
                raise describe(e) from None

    async def _fetch_robots(self, origin: str, timeout: float = 8.0) -> str:
        try:
            # Unpaced: a tiny file, cached for a day, that shouldn't delay the page behind it.
            r = await self.get(
                origin + "/robots.txt",
                timeout=timeout,
                retries=0,
                max_bytes=512 * 1024,
                paced=False,
                headers=ROBOTS_HEADERS,
                exclusive_host=False,
            )
            text = r.body.decode("utf-8", "replace") if r.status == 200 else ""
        except FetchError as e:
            # If the site can't even serve robots.txt, the page fetch would fail the same way.
            if e.kind in ("blocked", "dns", "unreachable", "timeout"):
                raise
            text = ""
        if self.cache is not None:
            self.cache.set("robots", origin, text, self.s.robots_ttl)
        return text

    async def robots_allows(self, url: str, *, timeout: float = 8.0) -> bool:
        """robots.txt check for our token (falls back to the * group).

        Missing or unreadable robots.txt allows the fetch: this service reads pages an agent asked
        for, one at a time, rather than crawling.
        """
        if not self.s.respect_robots or public_apis.interval(url):
            return True
        origin = origin_of(url)
        now = time.monotonic()
        cached = self.robots_mem.get(origin)
        if cached is not None and cached[0] > now:
            rp = cached[1]
            return True if rp is None else rp.can_fetch(self.s.robots_token, url)
        text = self.cache.get("robots", origin) if self.cache is not None else None
        if text is None:
            # A search-only redirect policy must not affect concurrent reads, or vice versa.
            if _destination_blocked.get():
                text = await self._fetch_robots(origin, timeout=timeout)
            else:
                text, _ = await self.robots_flight.do(origin, lambda: self._fetch_robots(origin, timeout=timeout))
        if not text.strip():
            rp = None
        else:
            rp = RobotsRules(text)
        if len(self.robots_mem) >= ROBOTS_MEM_MAX:
            self.robots_mem.clear()
        self.robots_mem[origin] = (now + self.s.robots_ttl, rp)
        return True if rp is None else rp.can_fetch(self.s.robots_token, url)
