"""Outbound HTTP: one connection pool through the egress proxy, with a global concurrency cap and
bounded queue, one request at a time per host with a minimum gap between starts, at most one
retry, Retry-After handling, a deadline and a size cap per transfer, a memory budget for all bodies,
redirects followed one checked hop at a time, no cookies kept between reads, and robots.txt checks."""

import asyncio
import email.utils
import io
import random
import re
import socket
import tempfile
import threading
import time
from collections import defaultdict
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from curl_cffi import AsyncCurl, CurlECode, CurlOpt
from curl_cffi.curl import CURL_WRITEFUNC_ERROR
from curl_cffi.requests import AsyncSession, Cookies
from curl_cffi.requests import exceptions as cx

from . import public_apis, tls_chain
from .cache import Cache, SingleFlight
from .config import Settings
from .ssrf import pin
from .urls import URLRejected, host_of, normalize, origin_of

RETRY_STATUS = {429, 500, 502, 503, 504}
REDIRECT_STATUS = {301, 302, 303, 307, 308}  # curl resolves a Location header on any other answer too
MAX_REDIRECTS = 8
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


class Budget:
    """Bytes of downloaded bodies in memory at this moment, for the whole service."""

    def __init__(self, limit: int):
        self.limit, self.used = limit, 0
        self.lock = threading.RLock()  # a body can be dropped in a worker thread, or by the garbage collector

    def add(self, n: int) -> bool:
        with self.lock:
            if self.used + n > self.limit:
                return False
            self.used += n
            return True

    def drop(self, n: int) -> None:
        with self.lock:
            self.used -= n


class Body:
    """One response body as curl delivers it. It counts against the budget until nothing refers to it:
    the Response keeps it, so a body waiting for a parser counts and a cancelled or failed read frees it."""

    def __init__(self, cap: int, budget: Budget):
        self.cap, self.budget, self.size, self.refused = cap, budget, 0, None
        self.buffer = io.BytesIO()
        self.extend = None  # moves the deadline while data keeps arriving

    def write(self, chunk: bytes) -> int:
        """curl's write callback. Anything but the chunk's length ends the transfer."""
        if self.extend:
            self.extend()
        if self.size + len(chunk) > self.cap:
            self.refused = "too_large"
        elif not self.budget.add(len(chunk)):
            self.refused = "busy"
        if self.refused:
            return CURL_WRITEFUNC_ERROR
        self.size += len(chunk)
        return self.buffer.write(chunk)

    def close(self) -> None:
        self.budget.drop(self.size)
        self.size, self.buffer, self.refused, self.extend = 0, None, "closed", None

    __del__ = close


@dataclass
class Response:
    url: str
    final_url: str
    status: int
    content_type: str
    body: bytes
    headers: dict = field(default_factory=dict)
    seconds: float = 0.0  # spent on this transfer
    redirect: str = ""  # where the site sends us next, already resolved against this URL
    cookies: Cookies | None = None  # for the next hop of the same read only
    held: Body | None = field(default=None, repr=False)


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
    if "closed abruptly" in low:  # hung up during the handshake, which may be passing
        return FetchError("the site closed the connection", kind="network")
    if isinstance(err, cx.CertificateVerifyError) or "certificate" in low or "ssl" in low:
        return FetchError(f"TLS error: {text[:160]}", kind="tls")
    if isinstance(err, cx.TooManyRedirects):
        return FetchError("too many redirects", kind="redirects")
    return FetchError(text[:200], kind="network")


# Search-only policy inherited by child tasks (including robots and rewritten source URLs).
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
        self.curl: AsyncCurl | None = None  # the connection pool to the proxy, once a loop is running
        self.held = Budget(s.max_held_bytes)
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
        if self.curl is not None:
            await self.curl.close()
        self.bundle_dir.cleanup()

    @asynccontextmanager
    async def _connect(self, url: str, max_bytes: int, cookies: Cookies | None):
        """A curl session for one request. Through the proxy they all share one connection pool;
        without it each resolves, checks and pins its own addresses, so nothing may be shared."""
        options = {CurlOpt.MAXFILESIZE_LARGE: max_bytes}  # refuses a declared length before the body starts
        if self.s.egress_proxy:
            self.curl = self.curl or AsyncCurl()
            # curl keeps a failed lookup of the proxy's name for half a minute otherwise.
            options[CurlOpt.DNS_CACHE_TIMEOUT] = 2
            route = {"async_curl": self.curl, "proxy": self.s.egress_proxy}
        else:
            route = {}
            options.update(await pin(url))
        async with AsyncSession(
            max_clients=1, trust_env=False, verify=True, allow_redirects=False, timeout=None,
            impersonate="chrome", cookies=cookies, curl_options=options, **route,
        ) as session:
            yield session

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
        check=None,
    ) -> Response:
        """GET with redirects. `timeout` covers every transfer it takes, not the waits for a turn.
        `await check(url)` runs before each redirect is followed and raises to refuse it."""
        retries = self.s.retries if retries is None else retries
        kwargs = {"headers": headers} if headers is not None else {}
        if timeout is None:  # an ordinary read: a slow download may finish, a silent site may not
            kwargs["arriving"] = self.s.slow_fetch_timeout
        timeout, max_bytes = timeout or self.s.fetch_timeout, max_bytes or self.s.max_bytes
        if host_of(url) in ("doi.org", "dx.doi.org"):
            # Asked for Markdown, doi.org sends us to Crossref's converter, which takes seconds to answer 406.
            kwargs.setdefault("headers", HTML_HEADERS)
        if self.pending >= self.s.max_pending:
            raise FetchError(f"{self.pending} fetches already queued; try again shortly", kind="busy", retry_after=5)
        for attempt in range(retries + 1):
            if attempt:
                self.retries += 1
            self.pending += 1
            try:
                resp = await self._follow(url, timeout, max_bytes, check=check, exclusive=exclusive_host,
                                          paced=paced or attempt > 0, **kwargs)
            except FetchError as e:
                # A timeout already spent the whole budget; retrying it would multiply the wait.
                if e.kind in ("network", "proxy") and attempt < retries:
                    await asyncio.sleep(0.5 * 2**attempt + random.random() * 0.3)
                    continue
                raise
            finally:
                self.pending -= 1
            if (resp.status in (403, 406) and attempt == 0 and retries > 0
                    and not public_apis.interval(url) and not public_apis.interval(resp.final_url)):
                # Some sites reject a non-browser `Accept: text/markdown` or the newest Chrome fingerprint.
                # Others (Zenodo) turn away anything posing as a browser but serve a program that says its name.
                self.retries += 1
                for extra in ({"headers": HTML_HEADERS, "impersonate": "chrome136"},
                              {"headers": {**HTML_HEADERS, "User-Agent": public_apis.USER_AGENT}}):
                    try:
                        again = await self._follow(url, timeout, max_bytes, check=check, exclusive=True, paced=paced,
                                                   **{**kwargs, **extra})
                    except FetchError:
                        break
                    if again.status < 400 or resp.status == 406:
                        return again
                    if again.status != 403 or "cf-mitigated" in again.headers:
                        break
            if resp.status in RETRY_STATUS and attempt < retries:
                wait = retry_after_seconds(resp.headers.get("retry-after"))
                if wait is not None and wait > self.s.retry_after_cap:
                    return resp  # caller reports it with the server's Retry-After
                await asyncio.sleep(wait if wait is not None else 0.5 * 2**attempt + random.random() * 0.3)
                continue
            return resp
        raise FetchError("fetch failed")

    async def _follow(self, url: str, timeout: float, max_bytes: int, *, check=None, exclusive: bool = False,
                      paced: bool = False, **kwargs) -> Response:
        """One request and the redirects after it, each checked before it is sent."""
        first, blocked, held = url, _destination_blocked.get(), None
        try:
            async with AsyncExitStack() as turn:
                for hop in range(MAX_REDIRECTS + 1):
                    url = normalize(url, redirect=True)
                    if blocked and blocked(url):
                        raise URLRejected("excluded destination")
                    if hop and check:
                        await check(url)
                    gap = public_apis.interval(url)
                    # A redirect to another host gives this one back, so doi.org isn't held while a publisher answers.
                    if gap or (exclusive and host_of(url) != held):
                        await turn.aclose()  # never wait for one host while holding another
                        held = host_of(url)
                        await turn.enter_async_context(self.host_slots[held])
                        if gap or paced:
                            await self.pace(held, gap or 0.0)
                    if hop:  # curl has encoded a redirect; encoding it again could break a signed query
                        kwargs.update(cookies=resp.cookies, quote=False)
                    resp = await self._hop(url, timeout, max_bytes, **{**kwargs, **({"headers": public_apis.HEADERS} if gap else {})})
                    if not resp.redirect:
                        resp.url = first
                        return resp
                    url, timeout = resp.redirect, timeout - resp.seconds
                raise FetchError("too many redirects", kind="redirects")
        except URLRejected as e:
            raise FetchError(str(e), kind="blocked") from None

    async def _hop(self, url: str, timeout: float, max_bytes: int, **kwargs) -> Response:
        try:
            return await self._once(url, timeout, max_bytes, **kwargs)
        except FetchError as e:
            if e.kind == "tls" and tls_chain.MISSING_ISSUER in str(e) and await self._complete_chain(url):
                return await self._once(url, timeout, max_bytes, **kwargs)
            raise

    async def _complete_chain(self, url: str) -> bool:
        host = host_of(url)
        if host not in self.bundles and not _destination_blocked.get():
            async def download(issuer: str) -> bytes:
                return (await self._follow(issuer, 5, 64 * 1024, headers={"Accept": "*/*"})).body

            if len(self.bundles) >= 5000:
                self.bundles.clear()
            self.bundles[host] = await tls_chain.complete(url, self.s.egress_proxy, download, self.bundle_dir.name)
        return bool(self.bundles.get(host))

    async def _once(self, url: str, timeout: float, max_bytes: int, *, headers: dict | None = None,
                    impersonate: str | None = None, cookies: Cookies | None = None, quote: str | bool = "",
                    arriving: float = 0) -> Response:
        """One request, without following a redirect. Cancelling this call, or its deadline, removes the
        transfer from curl at once, whatever state it is in. A download still arriving at the deadline may
        run for `arriving` seconds in all, as long as it never pauses for 5."""
        async with self.sem:
            self.requests += 1
            start, body = time.monotonic(), Body(max_bytes, self.held)
            kwargs = {"impersonate": impersonate} if impersonate else {}
            if bundle := self.bundles.get(host_of(url)):
                kwargs["verify"] = bundle
            try:
                async with asyncio.timeout(timeout) as limit, self._connect(url, max_bytes, cookies) as session:
                    if arriving > timeout:
                        loop = asyncio.get_running_loop()
                        first, last = limit.when(), loop.time() + arriving
                        body.extend = lambda: limit.expired() or limit.reschedule(min(last, max(first, loop.time() + 5)))
                    r = await session.get(url, headers=headers or HEADERS, content_callback=body.write, quote=quote, **kwargs)
                    cookies = session.cookies
                    body.extend = None
            except URLRejected as e:
                raise FetchError(str(e), kind="blocked") from None
            except socket.gaierror:
                raise FetchError("host name did not resolve", kind="dns") from None
            except TimeoutError:
                body.close()
                raise FetchError("timed out", kind="timeout") from None
            except asyncio.CancelledError:
                body.close()  # now, since the exception can keep this frame alive for a while
                raise
            except Exception as e:  # curl_cffi raises its own hierarchy plus CurlError
                refused = body.refused
                body.close()
                if refused == "busy":
                    raise FetchError("too many downloads are waiting to be read; try again shortly", kind="busy", retry_after=5) from None
                if refused or getattr(e, "code", None) == CurlECode.FILESIZE_EXCEEDED:
                    raise self._too_large(e, max_bytes) from None
                raise describe(e) from None
        headers = {k.lower(): v for k, v in r.headers.items()}
        if proxy_error := headers.get("x-smokescreen-error"):  # plain-http hop refused or failed
            raise proxy_failure(r.status_code, proxy_error)
        return Response(
            url=url,
            final_url=str(r.url),
            status=r.status_code,
            content_type=headers.get("content-type", "").split(";")[0].strip().lower(),
            body=body.buffer.getvalue(),
            headers=headers,
            seconds=time.monotonic() - start,
            # curl encodes a relative address but leaves a space in an absolute one, then refuses it.
            redirect=r.redirect_url.replace(" ", "%20") if r.status_code in REDIRECT_STATUS else "",
            cookies=cookies,
            held=body,
        )

    @staticmethod
    def _too_large(err: Exception, max_bytes: int) -> FetchError:
        headers = getattr(getattr(err, "response", None), "headers", None) or {}
        declared = headers.get("content-length") or ""
        size = f"is {declared} bytes, over" if declared.isdigit() and int(declared) > max_bytes else "exceeded"
        return FetchError(f"response {size} the {max_bytes} byte cap", kind="too_large",
                          pdf="application/pdf" in (headers.get("content-type") or "").lower())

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
            if e.kind in ("blocked", "busy", "dns", "unreachable", "timeout"):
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
