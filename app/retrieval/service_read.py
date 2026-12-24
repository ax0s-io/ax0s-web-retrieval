"""Read and extract routes, sharing the same fetch policies and document cache."""

import asyncio
import ctypes
import functools
import hashlib
import json
import os
import re
import sys
import threading
import time
from collections import OrderedDict
from contextvars import ContextVar
from urllib.parse import urlsplit

from . import content, extract, feeds, public_apis, sources
from .net import FetchError, Response, retry_after_seconds
from .documents import KINDS as DOCUMENT_KINDS, LARGE_PDF_SECONDS, OCR_PAGES, OCR_SECONDS, SECONDS, DocumentFailure, has_ocr
from .render import RenderError
from .urls import URLRejected, host_of, normalize, origin_of
from .service_common import (
    BROWSER_HINT, BadRequest, check_length, encodable, FORMATS, Failure, NOTICE, PDF_MAX_PAGES, RAW_CACHE_MAX, RENDER, log, ms,
    now_iso,
)


# Cache only immutable ranking results, never source documents or response metadata.
# Cap both entry count and retained string bytes (8 MiB total, plus fixed overhead).
_FOCUS_VIEWS = OrderedDict()
_FOCUS_LOCK = threading.Lock()


def _focused_view(text: str, digest: str | None, view: dict) -> tuple[str, bool, float]:
    objective, budget = view["objective"], view["max_chars"]
    lead, fill = bool(view.get("include_lead")), not view.get("_track_cov")
    if digest is None:  # Fresh reads and Cache-Control: no-store bypass the LRU.
        return content.focus_with_coverage(text, objective, budget, include_lead=lead, fill=fill)
    key = (digest, objective, budget, view["format"], view["section"], lead, fill)
    with _FOCUS_LOCK:
        if key in _FOCUS_VIEWS:
            _FOCUS_VIEWS.move_to_end(key)
            return _FOCUS_VIEWS[key][0]
    result = content.focus_with_coverage(text, objective, budget, include_lead=lead, fill=fill)
    size = sum(map(sys.getsizeof, (*key, result[0])))
    if size <= 256 * 1024:
        with _FOCUS_LOCK:
            _FOCUS_VIEWS[key] = result, size
            _FOCUS_VIEWS.move_to_end(key)
            total = sum(n for _, n in _FOCUS_VIEWS.values())
            while len(_FOCUS_VIEWS) > 256 or total > 8 * 1024 * 1024:
                _, (_, evicted) = _FOCUS_VIEWS.popitem(last=False)
                total -= evicted
    return result


# A parsed page takes about 20 times its download size in memory. Bodies up to 15 MB arrive 24 at a
# time, but only one this large is decoded, parsed and stored at once.
LARGE_BODY = 2 * 1024 * 1024


class LargeSlot:
    def __init__(self, lock: asyncio.Lock):
        self.lock, self.held, self.work = lock, False, None

    async def claim(self, size: int) -> None:
        if size > LARGE_BODY and not self.held:
            await self.lock.acquire()
            self.held = True

    def release(self) -> None:
        if self.held:
            self.held = False
            if self.work and not self.work.done():  # the caller was cancelled, but its thread can't be
                self.work.add_done_callback(lambda _: self.lock.release())
            else:
                self.lock.release()


_large_slot: ContextVar[LargeSlot | None] = ContextVar("large_slot", default=None)


async def _claim_large(size: int) -> None:
    if slot := _large_slot.get():
        await slot.claim(size)


def _release_large() -> None:
    """Before waiting on the network or a browser, which can take a minute."""
    if slot := _large_slot.get():
        slot.release()


try:
    _malloc_trim = ctypes.CDLL(None).malloc_trim
except AttributeError:  # not glibc
    def _malloc_trim(_pad): pass


async def _in_thread(fn, *args, **kwargs):
    """asyncio.to_thread, but if the caller is cancelled the slot stays taken until the thread ends."""
    slot = _large_slot.get()

    def run():
        try:
            return fn(*args, **kwargs)
        finally:
            if slot and slot.held:  # glibc would keep the hundreds of MB just freed
                _malloc_trim(0)
    work = asyncio.ensure_future(asyncio.to_thread(run))
    if slot:
        slot.work = work
    return await asyncio.shield(work)


def one_large_body(fn):
    """This call holds the slot from the moment it has a large body until it returns or goes back to the network."""
    @functools.wraps(fn)
    async def run(self, *args, **kwargs):
        slot = LargeSlot(self.large)
        token = _large_slot.set(slot)
        try:
            return await fn(self, *args, **kwargs)
        except (Failure, asyncio.CancelledError) as e:
            # Its traceback would keep the response's body in memory until the next garbage collection.
            e.__context__ = None
            raise e.with_traceback(None)
        finally:
            _large_slot.reset(token)
            slot.release()
    return run


def _compact_urls(row: dict) -> None:
    if row.get("canonical_url") in (row.get("url"), row.get("final_url")):
        row.pop("canonical_url", None)
    if row.get("final_url") == row.get("url"):
        row.pop("final_url", None)


def _needs_variant(doc: dict, want: str) -> bool:
    variants = doc.get("variants") or {}
    return want in variants and variants[want] is None


def _materialize(doc: dict, want: str, html: str, url: str) -> None:
    if want == "article":
        text = content._trafilatura_text(content.XML_DECLARATION.sub("", html, count=1), url)
    else:
        text = content.page_markdown(html, url)
        if article := doc["variants"].get("article"):
            missing, known = content.left_out(text, article)
            if missing > max(300, 0.4 * known):  # about 1 page in 50: the article sat in what looked like a sidebar
                text = f"{content.only_in(article, text)}\n\n{text}"
    doc["variants"][want] = text


def _weigh_article(doc: dict) -> None:
    """Article extraction can drop real content: tables, cards, facts beside the text. Passages for an
    objective come from the whole page. Without one, use the page when the article is a small part of it,
    and otherwise say how much is missing."""
    variants = doc.get("variants") or {}
    article, page = variants.get("article"), variants.get("page")
    if not article or not page or doc.get("content") != article or len(page) <= len(article):
        return
    doc["_whole"] = page
    lost, total = content.left_out(article, page)
    if lost > max(1000, 0.6 * total, 0.5 * len(article)):
        doc["content"] = page
        doc["backend"] = doc["backend"].replace("trafilatura", "page-markdown")
    elif lost > max(500, 0.25 * total, 0.25 * len(article)):
        doc["_left_out"] = f"about {lost} characters of other text on this page are left out; format=page has all of it"


def _api_message(resp: Response) -> str:
    """What a data API says is wrong with a request, such as a misspelt column."""
    if "json" not in resp.content_type or len(resp.body) > 20_000:
        return ""
    try:
        data = encodable(json.loads(resp.body))
        data = data.get("error") if isinstance(data, dict) and isinstance(data.get("error"), dict) else data
        said = next((v for k in ("message", "detail", "error", "title") if isinstance(v := data.get(k), str) and v.strip()), "")
    except (ValueError, AttributeError, RecursionError):
        return ""
    return f"; the site says: {' '.join(said.split())[:300]}" if said else ""


EXCERPT_PAGE_SOURCE = 1_000_000  # characters of HTML; converting that much takes about 0.05 s
BURST_READS = 16  # excerpt reads at once; past this, converting whole pages makes others miss the clock
STAND_IN_SECONDS = 15.0  # a dead page should not cost more than a slow one
PAPER_FAILURES = ("access_denied", "needs_browser", "timeout", "unreachable", "dns", "tls", "network", "http_error", "rate_limited", "not_found")
OPEN_COPY_CHARS = 5000  # shorter than any paper

# A forced article is not the automatic document, so it is cached apart. Canonical URLs have no fragment.
ARTICLE_KEY = "#article"


def _waf_challenge(resp: Response) -> bool:
    return resp.status == 202 and ("x-amzn-waf-action" in resp.headers or len(resp.body) < 4096)


def _same_site(url: str, target: str) -> str:
    """`target`, but on `url`'s origin when only http/https or www. differs, so one robots.txt covers both."""
    if urlsplit(url).netloc.removeprefix("www.") == urlsplit(target).netloc.removeprefix("www."):
        return origin_of(url) + target[len(origin_of(target)):]
    return target


def whole_text(doc: dict) -> str:
    """What passages of a cached document are chosen from: the whole page, when it is known and says more."""
    text, variants = doc.get("content") or "", doc.get("variants") or {}
    page = variants.get("page") or ""
    return page if text == variants.get("article") and len(page) > len(text) else text


class ReadMixin:
    _excerpt_reads = 0

    @one_large_body
    async def _on_text(self, size: int, fn, *args, **kwargs):
        """Work on text that is already here, one large text at a time."""
        await _claim_large(size)
        return await _in_thread(fn, *args, **kwargs)

    # ---- fetching -------------------------------------------------------------------------------

    def _canon(self, url: str) -> str:
        try:
            return normalize(url)
        except URLRejected as e:
            raise Failure("invalid_url", str(e)) from None

    async def _robots(self, url: str, route: list, *, timeout: float | None = None, **step):
        if not self.s.respect_robots:
            return
        _release_large()
        t = time.monotonic()
        try:
            if timeout is not None and "robots_allows" not in self.fetcher.__dict__:
                ok = await self.fetcher.robots_allows(url, timeout=timeout)
            else:
                ok = await self.fetcher.robots_allows(url)
        except FetchError as e:
            route.append({"step": "robots", **step, "ms": ms(t), "error": e.kind})
            raise Failure.of(e) from None
        route.append({"step": "robots", **step, "ms": ms(t), "allowed": ok})
        if not ok:
            raise Failure("robots_disallowed", "the site's robots.txt disallows this URL")

    def _redirect_check(self, url: str, route: list, timeout: float | None = None):
        """For Fetcher.get: robots.txt has to allow each redirect before it is followed."""
        site = url

        async def check(target: str):
            nonlocal site
            site = _same_site(site, target)
            await self._robots(site, route, timeout=min(1.5, timeout) if timeout else None, redirect=target)
        return check

    async def _http(self, url: str, route: list, *, timeout: float | None = None, retries: int | None = None,
                    max_bytes: int | None = None) -> Response:
        _release_large()
        t = time.monotonic()
        try:
            resp = await self.fetcher.get(url, timeout=timeout, retries=retries, max_bytes=max_bytes,
                                          check=self._redirect_check(url, route, timeout))
        except FetchError as e:
            self.note("http", ms(t), False)
            route.append({"step": "http", "ms": ms(t), "error": e.kind, "detail": str(e)})
            raise
        self.note("http", ms(t), resp.status < 400)
        route.append({
            "step": "http", "ms": ms(t), "status": resp.status, "bytes": len(resp.body),
            "content_type": resp.content_type or None,
            **({"final_url": resp.final_url} if resp.final_url != url else {}),
        })
        return resp

    async def _other_address(self, url: str, failure: FetchError, route: list) -> Response | None:
        """The page at the same site's other address, with or without www. and always over https, when
        this one doesn't answer or shows a certificate for the other name."""
        if failure.kind not in ("unreachable", "dns") and not re.search(r"connecting to the site|subject name", str(failure)):
            return None
        parts = urlsplit(url)
        host = parts.hostname or ""
        # An IP address has no other name, and a query may hold a token meant for this host alone.
        if parts.port or parts.query or not re.search(r"[a-z]$", host):
            return None
        twin = host.removeprefix("www.") if host.startswith("www.") else f"www.{host}"

        async def ask(name: str) -> Response | None:
            other = parts._replace(scheme="https", netloc=name).geturl()
            try:
                await self._robots(other, route)
                resp = await self._http(other, route, timeout=5.0, retries=0)
            except (Failure, FetchError):
                return None
            return resp if resp.status < 400 else None

        found = await asyncio.gather(*map(ask, ([host] if parts.scheme == "http" else []) + [twin]))
        return next(filter(None, found), None)

    async def _render(self, canon: str, route: list, reason: str) -> dict:
        if public_apis.interval(canon):  # the browser wouldn't send our name or keep the API's pace
            raise RenderError("this is a data API, not a page", kind="unsupported")
        t = time.monotonic()
        _release_large()
        try:
            out = await self.renderer.render(canon, _claim_large)  # it asks robots.txt before every page it goes to
        except (RenderError, Failure) as e:  # Failure: the page led somewhere we don't go
            self.note("browser", ms(t), False)
            route.append({"step": "browser", "reason": reason, "ms": ms(t), "error": e.kind, "detail": str(e)})
            raise
        self.note("browser", ms(t), True)
        route.append({"step": "browser", "reason": reason, "ms": ms(t), "status": out["status"], "html_bytes": len(out["html"])})
        challenge = content.is_challenge(out["html"], self.s.thin_chars)
        resp = Response(canon, out["final_url"], out["status"], "text/html", out["html"].encode())
        if challenge or resp.status in (401, 403):
            raise self._refused(resp, challenge)
        if resp.status >= 400:
            raise self._status_failure(resp)
        return out

    @staticmethod
    def _status_failure(resp: Response) -> Failure:
        wait = retry_after_seconds(resp.headers.get("retry-after"))
        if resp.status == 429:
            return Failure("rate_limited", "the site is rate limiting requests (HTTP 429)", status=429,
                           retry_after_s=round(wait) if wait is not None else None)
        if resp.status in (404, 410):
            return Failure("not_found", f"HTTP {resp.status}{_api_message(resp)}", status=resp.status)
        return Failure("http_error", f"HTTP {resp.status}{_api_message(resp)}", status=resp.status,
                       retry_after_s=round(wait) if wait is not None else None)

    @staticmethod
    def _refused(resp: Response, challenge: bool) -> Failure:
        if challenge:
            return Failure("needs_browser", f"the site answered HTTP {resp.status} with an anti-bot challenge; {BROWSER_HINT}",
                           status=resp.status)
        return Failure("access_denied", f"the site refused access (HTTP {resp.status}); {BROWSER_HINT}", status=resp.status)

    # ---- web_read ------------------------------------------------------------------------------

    async def read(self, urls: list[str], *, objective: str | None = None, max_chars: int | None = None,
                   offset: int = 0, section: str | None = None, format: str = "auto", render: str = "auto",
                   fresh: bool = False, compact: bool = False, client: str = "?") -> dict:
        start = time.monotonic()
        if render not in RENDER:
            raise BadRequest(f"render must be one of {RENDER}")
        if format not in FORMATS:
            raise BadRequest(f"format must be one of {FORMATS}")
        urls = [u for u in dict.fromkeys(u.strip() for u in urls if u and u.strip())]
        if not urls:
            raise BadRequest("at least one URL is required")
        if len(urls) > self.s.max_urls:
            raise BadRequest(f"at most {self.s.max_urls} URLs per call ({len(urls)} given)")
        check_length("URL", *urls)
        check_length("objective", objective)
        check_length("section", section)
        # Default budget shrinks as the batch grows: 40k for one page, 6k each for ten.
        budget = max_chars or max(4000, min(self.s.max_chars, 60_000 // len(urls)))
        budget = max(500, min(int(budget), 200_000))
        view = {"objective": objective, "max_chars": budget, "offset": max(0, int(offset or 0)),
                "section": section, "format": format}
        docs = await asyncio.gather(*(self._read_one(u, view, render, fresh) for u in urls))
        if compact:
            for doc in docs:
                _compact_urls(doc)
                if doc.get("focused") and doc["outcome"] == "ok" and not view["offset"]:
                    doc.pop("headings", None)
        took = self.record("web_read", client, start, {
            "urls": len(urls),
            "backends": [d.get("backend") for d in docs],
            "outcomes": [d["outcome"] for d in docs],
            "cached": sum(bool(d.get("cached")) for d in docs),
            "errors": [d["error"]["kind"] for d in docs if d.get("error")],
        })
        return {"notice": NOTICE, "duration_ms": took, "results": docs}

    def _forget(self, canon: str) -> None:
        """Drop every copy of a page that is gone, or that the site now says not to keep."""
        self.cache.delete("doc", canon, canon + ARTICLE_KEY)
        self.cache.delete("raw", f"{canon}|0", f"{canon}|1")

    def _cached_doc(self, canon: str, pdf_max_pages: int | None) -> dict | None:
        doc = self.cache.get("doc", canon)
        if (doc and doc.get("partial_pdf")
                and doc.get("parsed_pages", 0) < (pdf_max_pages or PDF_MAX_PAGES)):
            return None
        return doc

    async def _cached_variant(self, doc: dict, canon: str, want: str) -> dict | None:
        # arXiv's /abs/ raw entry is not the full paper from /html/.
        rendered = int(doc["backend"].startswith("browser+"))
        raw = None if doc["backend"] == "arxiv-html" else await asyncio.to_thread(self.cache.get, "raw", f"{canon}|{rendered}")
        if raw and raw.get("sha") == doc.get("raw_sha"):
            await self._on_text(len(raw["html"]), _materialize, doc, want, raw["html"], raw["final_url"])
            return doc
        return None  # Refetch when the HTML this document came from is gone, or web_extract has replaced it.

    async def _read_one(self, url: str, view: dict, render: str, fresh: bool, *,
                        http_timeout: float | None = None, http_retries: int | None = None,
                        http_max_bytes: int | None = None, pdf_max_pages: int | None = None) -> dict:
        start = time.monotonic()
        want = view["format"]
        direct = want == "auto" and http_timeout is None
        try:
            canon = self._canon(url)

            def cached(key):
                doc = None if fresh else self._cached_doc(key, pdf_max_pages)
                tried = doc and doc.pop("tried", None)
                if tried and http_timeout is None and tried != render:
                    return None  # it failed or fell short, and this request may try more, such as OCR or the browser
                if (direct and doc and doc.get("backend") == "arxiv-html"
                        and not any(s.get("step") == "arxiv_record" for s in doc.get("route") or ())):
                    return None  # read for a search excerpt, which skips the paper's dates
                usable = doc and (doc.get("error") or render != "always" or "browser" in doc["backend"])
                return doc if usable else None

            doc = cached(canon)
            if want == "article" and (doc is None or _needs_variant(doc, want)):
                doc = cached(canon + ARTICLE_KEY) or doc
            if doc and doc.get("error"):
                return {"url": url, "outcome": "failed", **doc, "cached": True, "duration_ms": ms(start)}
            if doc and _needs_variant(doc, want):
                doc = await self._cached_variant(doc, canon, want)
            elif doc and direct and _needs_variant(doc, "page"):  # first read for a search excerpt
                await self._cached_variant(doc, canon, "page")
            if doc:
                doc["cached"] = True
            else:
                flight_key = ("read", canon, render, want == "article", pdf_max_pages or PDF_MAX_PAGES)
                if http_timeout is not None:
                    # Fast excerpt fetches use a bounded socket timeout and zero retries so a
                    # cancelled straggler can never hold a Fetcher slot for 20-40s in the background.
                    self._excerpt_reads += 1
                    try:
                        doc = await self._read_uncached(
                            canon, render, want=want,
                            http_timeout=http_timeout, http_retries=http_retries,
                            http_max_bytes=http_max_bytes, pdf_max_pages=pdf_max_pages,
                        )
                    finally:
                        self._excerpt_reads -= 1
                    shared = False
                else:
                    doc, shared = await self.flight.do(
                        flight_key,
                        lambda: self._read_uncached(canon, render, want=want, pdf_max_pages=pdf_max_pages),
                        copy_shared=True,
                    )
                if shared:
                    self.counts["singleflight.shared"] += 1
                doc = dict(doc)
                doc["cached"] = shared
                if fresh and not doc.get("incomplete"):  # the other view's entry is now the older one
                    await asyncio.to_thread(self.cache.delete, "doc", canon if want == "article" else canon + ARTICLE_KEY)
            # Auto and page requests share one flight. A page follower can use
            # the leader's transient HTML even when raw caching is forbidden.
            source = doc.pop("_page_source", None)
            if source is not None and _needs_variant(doc, want):
                await self._on_text(len(source), _materialize, doc, want, source, doc["final_url"])
            if want == "auto":
                size = len(doc.get("content") or "")
                await (self._on_text(size, _weigh_article, doc) if size >= 64_000 else _in_thread(_weigh_article, doc))
            doc["url"] = url
            cache_focus = not doc.pop("_no_store", False) and not fresh
            if view["objective"]:
                # Ranking large tables can otherwise block unrelated reads on this loop.
                variant = (doc.get("variants") or {}).get(view["format"])
                if (size := max(len(variant or doc.get("content") or ""), len(doc.get("_whole") or ""))) >= 64_000:
                    return await self._on_text(size, self._shape, doc, view, start, cache_focus=cache_focus)
            return self._shape(doc, view, start, cache_focus=cache_focus)
        except Failure as f:
            return {"url": url, "outcome": "failed", "error": f.as_dict(), "route": f.route, "duration_ms": ms(start)}
        except Exception as e:  # a bug or a parser crash fails this URL, not the whole batch
            log.exception("read %s", url)
            return {"url": url, "outcome": "failed", "duration_ms": ms(start),
                    "error": {"kind": "internal_error", "message": f"{type(e).__name__}: {str(e)[:160]}"}}

    def _shape(self, doc: dict, view: dict, start: float, *, cache_focus: bool = True) -> dict:
        """Cut the cached document down to what was asked for: a format, a section, an objective's
        passages, or a window starting at `offset`."""
        def warn(message: str):
            doc["warning"] = f"{doc['warning']}; {message}" if doc.get("warning") else message

        variants = doc.pop("variants", None)
        whole, left_out = doc.pop("_whole", None), doc.pop("_left_out", None)
        text = default = doc.pop("content", None) or ""
        if (view["objective"] or view.get("_whole")) and whole:
            text = whole
            doc["backend"] = doc["backend"].replace("trafilatura", "page-markdown")
        elif left_out and not view["section"]:
            warn(left_out)
        if view["format"] != "auto" and variants and variants.get(view["format"]) is not None:
            text = default = variants[view["format"]]  # headings and offsets count the text shown
            prefix = next((p for p in ("browser+", "archive+", "open-copy+") if doc["backend"].startswith(p)), "")
            doc["backend"] = prefix + {"article": "trafilatura", "page": "page-markdown"}[view["format"]]
        elif view["format"] == "article" and variants and "article" not in variants:
            warn("this page is too large for article extraction; this is the whole page")
        doc.pop("raw_sha", None)
        outline = doc.pop("outline", None)
        doc["content_sha256"] = hashlib.sha256(text.encode()).hexdigest()
        doc["outcome"] = "incomplete" if doc.pop("incomplete", False) else "ok"
        if (cut := doc.pop("cut", None)) and not view.get("_track_cov"):  # a search excerpt only needs a passage
            doc["outcome"] = "incomplete"
            warn(cut)
        if view["section"]:
            part = (outline and content.outline_section(text, outline, view["section"])) or content.section(text, view["section"]) \
                or (whole and content.section(whole, view["section"]))
            if part is None:
                doc.update(outcome="incomplete", selection_miss="section", content="",
                           chars_total=len(text), truncated=False, headings=content.outline_headings(outline, 80) if outline else content.headings(text))
                warn(f"no heading contains {view['section']!r}; pick one from `headings` or use offset")
                doc["duration_ms"] = ms(start)
                return doc
            text, doc["section"] = part, view["section"]
        budget = view["max_chars"]
        doc["chars_total"] = len(text)
        piece = ""
        offset = view.get("offset", 0)
        if view["objective"] and 0 < len(text) <= budget and not view.get("_track_cov"):  # nothing to choose
            if offset:
                warn("offset does not apply with an objective; this is the whole text")
                offset = 0
        elif view["objective"]:
            piece, matched, cov = _focused_view(text, doc["content_sha256"] if cache_focus else None, view)
            if not piece and text:
                matched = False
                warn("No complete focused passage fit. Showing a document window; qualifying notes may be outside it.")
            doc["focused"] = matched
            if matched:
                doc["truncated"] = False
                if view.get("_track_cov"):
                    doc["_focus_cov"] = round(cov, 4)
                if view.get("offset"):
                    warn("offset does not apply to an objective's passages; leave the objective out to page through the document")
            else:
                piece = ""  # nothing matched, so page through the document as usual
                if text is whole:
                    text = default
                    doc.update(chars_total=len(text), content_sha256=hashlib.sha256(text.encode()).hexdigest())
        if not piece:
            off = min(offset, len(text))
            piece = text[off:off + budget]
            if off:
                doc["offset"] = off
            end = off + len(piece)
            doc["truncated"] = end < len(text)
            if doc["truncated"]:
                doc["next_offset"] = end
        if (doc["truncated"] or doc.get("focused")) and not view["section"]:
            # Offsets into the text a read without an objective pages through.
            doc["headings"] = content.outline_headings(outline, 60) if outline else content.headings(default, 60)
        doc["content"] = piece
        doc["duration_ms"] = ms(start)
        return doc

    @one_large_body
    async def _read_uncached(self, canon: str, render: str, *, want: str = "auto",
                             http_timeout: float | None = None, http_retries: int | None = None,
                             http_max_bytes: int | None = None, pdf_max_pages: int | None = None) -> dict:
        route: list[dict] = []
        tried = render if http_timeout is None else "excerpt"
        try:
            doc = await self._read_route(
                canon, render, route, want=want,
                http_timeout=http_timeout, http_retries=http_retries,
                http_max_bytes=http_max_bytes, pdf_max_pages=pdf_max_pages,
            )
        except Failure as f:
            f.route = route
            _release_large()
            if f.kind == "not_found":  # 404 or 410
                await asyncio.to_thread(self._forget, canon)
            # Excerpt reads are on a tight clock; only a direct read tries a stand-in.
            doc = None
            if http_timeout is None and render != "always":
                try:
                    async with asyncio.timeout(STAND_IN_SECONDS):
                        doc = await self._stand_in(canon, f, route, want, render)
                except TimeoutError:
                    route.append({"step": "stand_in", "error": "timeout"})
            if doc:
                return await self._remember(canon, doc, route, want, pdf_max_pages, tried, stand_in=f.kind != "not_found")
            if want != "article" and f.kind == "not_found":  # worth remembering briefly; transient failures are not
                await asyncio.to_thread(self.cache.set, "doc", canon, {"error": f.as_dict(), "route": route, "tried": tried}, self.s.error_ttl)
            raise
        # A search excerpt is on a tight clock. In a burst, or on a huge page, it settles for the article.
        source = doc.get("_page_source")
        if want == "auto" and source is not None and (
                http_timeout is None or len(source) <= EXCERPT_PAGE_SOURCE and self._excerpt_reads <= BURST_READS):
            del doc["_page_source"]
            await _claim_large(len(source))
            await _in_thread(_materialize, doc, "page", source, doc["final_url"])
        return await self._remember(canon, doc, route, want, pdf_max_pages, tried)

    async def _stand_in(self, canon: str, failure: Failure, route: list, want: str, render: str) -> dict | None:
        """Something true to offer when the page itself can't be had: a paper's public copy or its DOI
        record, or (opt-in) the Internet Archive's copy when the page or host is gone."""
        t, status = time.monotonic(), failure.extra.get("status")
        doi = sources.paper_doi(canon) if failure.kind in PAPER_FAILURES else None
        name = "doi_registry" if doi else "internet_archive"
        try:
            if doi and (doc := await self._paper(canon, doi, failure, route, render)):
                return doc
            gone = failure.kind in ("not_found", "timeout", "unreachable", "dns", "tls") or (status or 0) >= 500
            # Query strings can carry tokens or personal details, so those URLs are never sent to a third party.
            if not self.s.archive_fallback or not gone or "?" in canon or not (found := await sources.archived(self.fetcher, canon)):
                return None
            resp, day, link = found
            kind = content.kind_of(resp.content_type, resp.body, canon)
            if kind == "pdf":
                async with self.documents.lane():
                    doc, backend = await self._pdf(resp.body, PDF_MAX_PAGES, route), "pdfium"
            elif kind == "html" and not content.looks_blocked(resp.body, self.s.thin_chars):
                await _claim_large(len(resp.body))
                text = await _in_thread(content.decode_html, resp.body, resp.headers.get("content-type", ""))
                doc, _ = await _in_thread(self._html, text, canon, want=want)
                backend = doc.pop("backend")
            else:
                return None
            if content.text_len(doc.get("content") or "") < self.s.thin_chars:
                return None
            route.append({"step": name, "ms": ms(t), "captured": day})
            return {**self._doc(doc, resp, f"archive+{backend}"), "final_url": link, "cache_control": "", "archived_at": day,
                    "warning": f"the live page failed ({failure}); this is the Internet Archive's copy from {day} and may be out of date"}
        except Exception as e:  # a stand-in must never replace the real error
            route.append({"step": name, "ms": ms(t), "error": getattr(e, "kind", type(e).__name__)})
            return None

    async def _paper(self, canon: str, doi: str, failure: Failure, route: list, render: str) -> dict | None:
        """A public copy of a paper its publisher won't serve us, or else what the DOI registry says about it."""
        t, status = time.monotonic(), failure.extra.get("status")
        said = f"the publisher refused the page (HTTP {status})" if failure.kind in ("access_denied", "needs_browser") \
            else f"the publisher's page failed ({failure})"
        asked = [canon, "https://doi.org/", "https://dx.doi.org/", *(s["final_url"] for s in route if s.get("final_url"))]
        refused = {host_of(u).removeprefix("www.") for u in asked}
        registry = asyncio.create_task(sources.doi_record(self.fetcher, doi))
        registry.add_done_callback(lambda t: t.cancelled() or t.exception())  # it may fail unread
        try:
            try:
                title, copies = await sources.open_copies(self.fetcher, doi, refused)
            except FetchError:
                title, copies = "", []
            words = set(content.tokens(title))
            for url, version in copies[:3]:
                t_copy, step = time.monotonic(), {"step": "open_copy", "to": url}
                if not words or (left := STAND_IN_SECONDS - 3 - (t_copy - t)) <= 0:
                    break
                route.append(step)
                try:
                    async with asyncio.timeout(left):
                        doc = await self._read_route(self._canon(url), render, [], http_timeout=min(left, 8.0), http_retries=0)
                except (Failure, TimeoutError) as e:
                    step.update(ms=ms(t_copy), error=getattr(e, "kind", "timeout"))
                    continue
                text = doc.get("content") or ""
                step.update(ms=ms(t_copy), chars=len(text))
                # A landing page or some other paper is no stand-in for this one.
                if doc.get("incomplete") or len(text) < OPEN_COPY_CHARS or \
                        len(words & set(content.tokens(text[:6000]))) < 0.7 * len(words):
                    step["error"] = "not_the_paper"
                    continue
                doc.pop("raw_sha", None)
                return {**doc, "title": title, "backend": f"open-copy+{doc['backend']}",
                        "warning": f"{said}; this is a public copy ({version}) from {host_of(url)} that Unpaywall lists for doi:{doi}"}
            try:
                record = await registry
            except (FetchError, ValueError) as e:
                record = None
                route.append({"step": "doi_registry", "ms": ms(t), "error": getattr(e, "kind", "no_record")})
            if not record:
                return None
            route.append({"step": "doi_registry", "ms": ms(t), "chars": len(record["content"])})
            return {**record, "incomplete": True, "final_url": f"https://doi.org/{doi}", "http_status": status,
                    "content_type": "application/json", "backend": "doi-registry",
                    "warning": f"{said}; this is the DOI registry's record, not the full text; {BROWSER_HINT}"}
        finally:
            registry.cancel()

    async def _remember(self, canon: str, doc: dict, route: list, want: str, pdf_max_pages: int | None,
                        tried: str, *, stand_in: bool = False) -> dict:
        page_limit = pdf_max_pages or PDF_MAX_PAGES
        if (doc.get("pages") or 0) > page_limit:
            doc.update(partial_pdf=True, parsed_pages=page_limit)
        doc["route"] = route
        doc["retrieved_at"] = now_iso()
        policy = doc.pop("cache_control", "")
        if "no-store" in policy:
            doc["_no_store"] = True
            route.append({"step": "cache", "stored": False, "why": "the site sent Cache-Control: no-store"})
            await asyncio.to_thread(self._forget, canon)
            return doc
        key = canon + ARTICLE_KEY if want == "article" else canon
        # `private` pages are cached briefly: we never send credentials, so every caller gets the
        # same anonymous representation, but it may still be per-visitor.
        short = doc.get("incomplete") or "private" in policy
        stored = {k: v for k, v in doc.items() if k != "_page_source"}
        if doc.get("incomplete"):
            stored["tried"] = tried

        def store():
            if doc.get("incomplete") or stand_in:  # may be a passing failure, so keep a complete copy we already have
                old = self.cache.get("doc", key)
                if old and not old.get("error") and not old.get("incomplete"):
                    return
            elif "raw_sha" not in doc:  # the page's HTML from an earlier fetch isn't this document
                self.cache.delete("raw", f"{canon}|0", f"{canon}|1")
            self.cache.set("doc", key, stored, self.s.error_ttl if short else self.s.page_ttl)
        await asyncio.to_thread(store)
        return doc

    async def _native(self, canon: str, route: list, want: str, http_timeout: float | None) -> dict | None:
        for name, target, fetch in (
            ("stackexchange", sources.stackexchange_target, sources.stackexchange),
            ("github", sources.github_issue_target, sources.github_issue),
            ("github", sources.github_list_target, sources.github_list),
            ("ncbi", sources.ncbi_target, sources.ncbi),
        ):
            if args := target(canon):
                t = time.monotonic()
                try:
                    doc = await fetch(self.fetcher, *args)
                except FetchError as e:
                    route.append({"step": f"{name}_api", "ms": ms(t), "error": e.kind, "detail": str(e)[:160]})
                    continue
                step = {"step": f"{name}_api", "ms": ms(t), "chars": len(doc["content"])}
                if name == "stackexchange":
                    step["quota_remaining"] = doc.pop("quota_remaining", None)
                route.append(step)
                return {**doc, "final_url": doc.get("final_url") or canon, "http_status": 200,
                        "content_type": "application/json", "backend": f"{name}-api"}
        if ax_html := sources.arxiv_html_url(canon):
            t = time.monotonic()
            try:
                if await self.fetcher.robots_allows(ax_html):
                    ax_resp = await self.fetcher.get(ax_html, timeout=min(http_timeout or 12.0, 12.0), retries=0,
                                                     check=self._redirect_check(ax_html, route))
                    await _claim_large(len(ax_resp.body))
                    if ax_resp.status == 200 and content.kind_of(ax_resp.content_type, ax_resp.body, ax_resp.final_url) == "html" and b"HTML is not available" not in ax_resp.body[:4096]:
                        html_txt = await _in_thread(content.decode_html, ax_resp.body, ax_resp.headers.get("content-type", ""))
                        doc, step = await _in_thread(self._html, html_txt, ax_resp.final_url, want=want)
                        if content.text_len(doc.get("content") or "") >= self.s.thin_chars:
                            route.append({**step, "step": "arxiv_html", "to": ax_html, "ms": ms(t)})
                            if http_timeout is None and want == "auto":
                                await self._add_arxiv_record(doc, canon, ax_resp.final_url, route)
                            return self._doc(doc, ax_resp, "arxiv-html")
                    route.append({"step": "arxiv_html", "to": ax_html, "ms": ms(t), "status": ax_resp.status, "fallback": True})
            except (FetchError, Failure) as e:
                route.append({"step": "arxiv_html", "to": ax_html, "ms": ms(t), "error": e.kind, "fallback": True})
        return None

    async def _add_arxiv_record(self, doc: dict, canon: str, url: str, route: list) -> None:
        """The paper's HTML has no submission dates, versions or comments. Put the abstract page's above it."""
        if (source := doc.pop("_page_source", None)) is not None:
            await _in_thread(_materialize, doc, "page", source, url)
        _release_large()
        t = time.monotonic()
        try:
            await self._robots(canon, route, timeout=4.0)
            resp = await self.fetcher.get(canon, timeout=4.0, retries=0, check=self._redirect_check(canon, route))
            record = sources.arxiv_record(resp.body) if resp.status == 200 else {}
        except (FetchError, Failure) as e:
            route.append({"step": "arxiv_record", "ms": ms(t), "error": e.kind})
            return
        route.append({"step": "arxiv_record", "ms": ms(t), "status": resp.status})
        if lines := record.pop("lines", ""):
            doc["content"] = f"{lines}\n\n{doc['content']}"
            doc["variants"] = {k: v and f"{lines}\n\n{v}" for k, v in doc["variants"].items()}
            doc.update({k: v for k, v in record.items() if v and not doc.get(k)})

    async def _read_route(self, canon: str, render: str, route: list, *, want: str = "auto",
                          http_timeout: float | None = None, http_retries: int | None = None,
                          http_max_bytes: int | None = None, pdf_max_pages: int | None = None) -> dict:
        if render == "always" and not self.renderer:
            raise Failure("render_unavailable", f"browser rendering is not enabled on this server; {BROWSER_HINT}")

        if render != "always" and (native := await self._native(canon, route, want, http_timeout)):
            return native
        target = canon
        raw_rewritten = False
        if rw := sources.rewrite_url(canon):
            target, why = rw
            raw_rewritten = sources.is_raw_file_rewrite(canon, target)
            route.append({"step": "rewrite", "to": target, "why": why})

        # 2. Plain HTTP (following instant <meta http-equiv="refresh"> redirects safely).
        robots_to = min(1.5, http_timeout) if http_timeout is not None else None
        await self._robots(target, route, timeout=robots_to)
        http_doc, reason, challenge = None, "render=always", False
        if render != "always":
            resp = None
            for hop in range(4):
                try:
                    resp = await self._http(target, route, timeout=http_timeout, retries=http_retries, max_bytes=http_max_bytes)
                except FetchError as e:
                    if e.pdf and http_timeout is None and http_max_bytes is None:
                        return await self._large_pdf(target, route, pdf_max_pages or PDF_MAX_PAGES)
                    if http_timeout is not None or not (resp := await self._other_address(target, e, route)):
                        raise Failure.of(e) from None
                if raw_rewritten and resp.status in (404, 410) and target != canon:
                    # Deterministic raw-file rewrite (e.g. GitHub /blob/ pointing to a directory)
                    # returned 404/410; fall back to the original public viewer with normal robots check.
                    raw_rewritten = False
                    route.append({"step": "rewrite_fallback", "to": canon, "from_status": resp.status})
                    target = canon
                    await self._robots(target, route, timeout=robots_to)
                    continue
                kind = content.kind_of(resp.content_type, resp.body, resp.final_url)
                if kind != "pdf" and kind not in DOCUMENT_KINDS:  # those wait in a lane of their own
                    await _claim_large(len(resp.body))
                if kind == "html" and resp.status < 400:
                    html = await _in_thread(content.decode_html, resp.body, resp.headers.get("content-type", ""))
                    refresh = content.meta_refresh_target(html, resp.final_url)
                    if hop < 3 and (nxt := refresh or content.js_redirect_target(html, resp.final_url)):
                        nxt_canon = self._canon(nxt)
                        if nxt_canon != target:
                            route.append({"step": "meta_refresh" if refresh else "js_redirect", "to": nxt_canon})
                            target = nxt_canon
                            await self._robots(target, route)
                            continue
                break
            if resp is not None:
                parse_start = time.monotonic()
                waf_challenge = _waf_challenge(resp)
                if resp.status >= 400 or waf_challenge:
                    # A missing page that only asks for JavaScript is still missing.
                    blocked = content.is_challenge if resp.status in (404, 410) else content.looks_blocked
                    challenge = waf_challenge or (kind == "html" and blocked(resp.body, self.s.thin_chars))
                    if not (challenge or resp.status in (401, 403)):
                        raise self._status_failure(resp)
                    # The site said no. A browser is for pages that need JavaScript, not for getting past that.
                    raise self._refused(resp, challenge)
                elif kind == "malformed":
                    raise Failure("malformed_content", f"labelled {resp.content_type} but the bytes are not that format")
                elif kind == "pdf":
                    try:
                        async with self.documents.lane():
                            doc = await self._pdf(resp.body, pdf_max_pages or PDF_MAX_PAGES, route)
                    except DocumentFailure as e:
                        raise Failure(e.kind, f"the PDF could not be parsed: {e}") from None
                    if not doc["content"].strip():
                        doc["incomplete"] = True
                        doc["warning"] = "the parsed PDF pages have no text layer (scanned or image-only)"
                        if http_timeout is None:  # an excerpt read can't wait for OCR
                            return self._doc(await self._ocr(doc, resp.body, route), resp, "pdfium")
                    return self._doc(doc, resp, "pdfium")
                elif kind in DOCUMENT_KINDS:
                    try:
                        async with self.documents.lane():
                            doc = await self.documents.parse(kind, resp.body)
                    except DocumentFailure as e:
                        if kind == "notebook" and e.kind == "malformed_content":  # JSON that only mentions notebook fields
                            await _claim_large(len(resp.body))
                            doc = await _in_thread(content.json_doc, resp.body, resp.headers.get("content-type", ""))
                            route.append({"step": "native json", "ms": ms(parse_start), "chars": len(doc["content"])})
                            return self._doc(doc, resp, "native-json")
                        raise Failure(e.kind, f"the {kind} file could not be read: {e}") from None
                    del doc["read"], doc["stopped"]  # page counts, for PDFs
                    route.append({"step": kind, "ms": ms(parse_start), "chars": len(doc["content"])})
                    if not doc["content"].strip():
                        doc.update(incomplete=True, warning=f"the {kind} file has no text")
                    return self._doc(doc, resp, kind)
                elif kind in ("markdown", "json", "text"):
                    if kind == "text" and resp.body[:1024].lstrip().startswith((b"<", b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff")):
                        feed = await _in_thread(feeds.parse, resp.body, resp.final_url)
                        if feed is not None:
                            route.append({"step": "feed", "ms": ms(parse_start), "chars": len(feed["content"])})
                            return self._doc(feed, resp, "feed")
                    fn = {"markdown": content.markdown_doc, "json": content.json_doc, "text": content.text_doc}[kind]
                    doc = await _in_thread(fn, resp.body, resp.headers.get("content-type", ""))
                    if kind == "markdown" and (stub := content.MARKDOWN_STUB.fullmatch(doc["content"])) \
                            and self._canon(stub[1]) != target and not any(s["step"] == "markdown_redirect" for s in route):
                        route.append({"step": "markdown_redirect", "to": stub[1]})
                        return await self._read_route(self._canon(stub[1]), render, route, want=want, http_timeout=http_timeout,
                                                      http_retries=http_retries, http_max_bytes=http_max_bytes, pdf_max_pages=pdf_max_pages)
                    route.append({"step": f"native {kind}", "ms": ms(parse_start), "chars": len(doc["content"])})
                    return self._doc(doc, resp, f"native-{kind}")
                elif kind == "binary":
                    raise Failure("unsupported_content", f"content type {resp.content_type or 'unknown'} is not text, HTML, PDF or an Office document")
                else:
                    if video := sources.youtube_doc(canon, html):
                        route.append({"step": "youtube", "chars": len(video["content"])})
                        return self._doc(video, resp, "youtube-page")

                    def parse_html():
                        plea = content.looks_blocked(resp.body, self.s.thin_chars)
                        ch = plea and content.is_challenge(resp.body, self.s.thin_chars)
                        d, st = self._html(html, resp.final_url, want=want)
                        n_chars = content.text_len(d.get("content") or "")
                        # Text recovered from the page's own data settles a passing plea, but not one in its heading.
                        if plea and n_chars >= self.s.thin_chars:
                            js_shell = content.looks_blocked(resp.body, 0)
                        else:
                            js_shell = plea or content.looks_js_shell(resp.body, n_chars, self.s.thin_chars)
                        js_shell = not ch and (js_shell or content.only_asks_for_js(d.get("content") or "", self.s.thin_chars))
                        d["raw_sha"] = self._store_raw(canon, False, resp.final_url, html.encode(), resp.headers.get("cache-control", ""), blocked=ch)
                        return ch, d, st, n_chars, js_shell

                    challenge, doc, step, chars, js_shell = await _in_thread(parse_html)
                    route.append({**step, "ms": ms(parse_start), "challenge": challenge})
                    http_doc = self._doc(doc, resp, doc.pop("backend"))
                    if not challenge and not js_shell:
                        return http_doc
                    if challenge and http_timeout is None and sources.paper_doi(canon):
                        raise self._refused(resp, True)  # the DOI registry has more to say than this page
                    why = "an anti-bot challenge" if challenge else "a page that builds its content with JavaScript"
                    http_doc["incomplete"] = True
                    if challenge:
                        http_doc["cache_control"] = ""  # it was sent with the challenge, not with the page
                    http_doc["warning"] = f"{why}: {chars} chars of text came back over HTTP; {BROWSER_HINT}"
                    if challenge or not self._can_render(render):
                        return http_doc
                    reason = why

        # 3. Optional browser render (the `render` profile).
        try:
            r = await self._render(target, route, reason)
        except RenderError as e:
            if http_doc and http_doc["content"]:
                http_doc["incomplete"] = True
                http_doc["warning"] = f"render failed ({e.kind}); returning the thin HTTP extraction; {BROWSER_HINT}"
                return http_doc
            raise Failure("render_failed", f"{e}; {BROWSER_HINT}") from None
        parse_start = time.monotonic()
        doc, step = await _in_thread(self._html, r["html"], r["final_url"], want=want)
        route.append({**step, "ms": ms(parse_start), "on": "rendered"})
        backend = "browser+" + doc.pop("backend")
        if http_doc and len(http_doc["content"]) > len(doc.get("content") or ""):
            route.append({"step": "choose", "picked": "http extraction", "why": "longer than the rendered one"})
            return http_doc
        chars = content.text_len(doc.get("content") or "")
        # The rendered page is made from both responses, so either one can forbid keeping it.
        policy = ", ".join(filter(None, ((http_doc or {}).get("cache_control"), r.get("cache_control"))))
        if await _in_thread(content.looks_js_shell, r["html"], chars, self.s.thin_chars):
            doc["incomplete"] = True
            doc["warning"] = f"the rendered page still needs JavaScript: {chars} chars of text came back; {BROWSER_HINT}"
        else:
            doc["raw_sha"] = await _in_thread(self._store_raw, canon, True, r["final_url"], r["html"].encode(), policy)
        doc["title"] = doc.get("title") or r["title"]
        return {**doc, "final_url": r["final_url"], "http_status": r["status"], "content_type": "text/html", "backend": backend,
                "cache_control": policy}

    async def _large_pdf(self, url: str, route: list, pages: int) -> dict:
        """A PDF over the ordinary size cap: downloaded and parsed one at a time."""
        try:
            async with self.documents.lane(slow=True):
                resp = await self._http(url, route, timeout=self.s.pdf_fetch_timeout, max_bytes=self.s.pdf_max_bytes)
                if resp.status >= 400:
                    raise self._status_failure(resp)
                doc = await self._pdf(resp.body, pages, route, LARGE_PDF_SECONDS)
        except FetchError as e:
            raise Failure.of(e) from None
        except DocumentFailure as e:
            raise Failure(e.kind, f"the PDF could not be parsed: {e}") from None
        if not doc["content"].strip():
            doc = await self._ocr(doc, resp.body, route)
        return self._doc(doc, resp, "pdfium")

    async def _pdf(self, body: bytes, limit: int, route: list, seconds: float = SECONDS) -> dict:
        t = time.monotonic()
        doc = await self.documents.parse("pdf", body, pages=limit, seconds=seconds)
        read, total, stopped = doc.pop("read"), doc.get("pages") or 0, doc.pop("stopped")
        route.append({"step": "pdfium", "ms": ms(t), "chars": len(doc["content"]), "pages": total,
                      **({"stopped_after": read} if stopped else {})})
        if stopped:
            doc.update(incomplete=True, warning=f"only the first {read} of {total} pages were read: {stopped}")
        elif total > limit >= PDF_MAX_PAGES:  # a search excerpt asks for fewer on purpose
            doc["cut"] = f"only the first {read} of {total} pages were read, the most this service reads"
        if doc["content"] and (stopped or total > limit):
            doc["content"] += f"\n\n[stopped after {read} of {total} pages]"
        return doc

    async def _ocr(self, doc: dict, body: bytes, route: list) -> dict:
        """Fill in a scanned PDF's text, and always say that OCR read it."""
        doc = {**doc, "incomplete": True, "cut": None}
        scanned = "the parsed PDF pages have no text layer (scanned or image-only)"
        if not has_ocr():
            return {**doc, "warning": f"{scanned}; OCR is not available here"}
        t = time.monotonic()
        try:
            async with self.documents.lane(slow=True):
                read = await self.documents.parse("ocr", body, pages=OCR_PAGES, seconds=OCR_SECONDS)
        except DocumentFailure as e:
            route.append({"step": "ocr", "ms": ms(t), "error": e.kind})
            return {**doc, "warning": f"{scanned}; OCR failed: {e}"}
        good = sum(line.startswith("[page ") for line in read["content"].split("\n"))
        route.append({"step": "ocr", "ms": ms(t), "pages": good})
        if content.text_len(read["content"]) < self.s.thin_chars:
            return {**doc, "warning": f"{scanned}; OCR found no readable text"}
        return {**doc, "content": read["content"], "incomplete": good < read["pages"],
                "warning": f"scanned document read by OCR ({good} of {read['pages']} pages"
                           f"{f', the first {OCR_PAGES} at most' if read['pages'] > OCR_PAGES else ''}); "
                           "expect errors in numbers, formulas and names"}

    def _html(self, body: bytes | str, url: str, *, want: str = "auto") -> tuple[dict, dict]:
        """Single-tree HTML extraction: whole-page Markdown first, Trafilatura only when needed."""
        doc, step = content.extract_html(
            body, url,
            article_keep_ratio=self.s.article_keep_ratio,
            hub_link_share=self.s.hub_link_share,
            force_article=want == "article",
            thin_chars=self.s.thin_chars,
        )
        if want == "auto" and _needs_variant(doc, "page"):
            doc["_page_source"] = body
        elif _needs_variant(doc, want):
            _materialize(doc, want, content.decode_html(body), url)
        return doc, step

    @staticmethod
    def _doc(doc: dict, resp: Response, backend: str) -> dict:
        return {
            **encodable(doc),
            "final_url": resp.final_url,
            "http_status": resp.status,
            "content_type": resp.content_type or None,
            "backend": backend,
            "cache_control": resp.headers.get("cache-control", "").lower(),
        }

    def _store_raw(self, canon: str, rendered: bool, final_url: str, body: bytes, cache_control: str = "", *, blocked: bool | None = None) -> str:
        """Keep the HTML for later views and extracts. Returns its hash, which ties a document to it."""
        sha = hashlib.sha256(body).hexdigest()[:16]
        is_blocked = content.looks_blocked(body, self.s.thin_chars) if blocked is None else blocked
        if "no-store" in cache_control.lower():
            if not is_blocked:
                self._forget(canon)
        elif len(body) > RAW_CACHE_MAX:
            self.cache.delete("raw", f"{canon}|{int(rendered)}")
        elif not is_blocked:
            self.cache.set("raw", f"{canon}|{int(rendered)}",
                           {"final_url": final_url, "html": content.decode(body), "sha": sha, "retrieved_at": now_iso()},
                           self.s.page_ttl)
        return sha

    # ---- web_extract ---------------------------------------------------------------------------

    async def extract(self, url: str, *, fields: dict[str, str] | None = None, tables: bool = False,
                      render: str = "auto", adaptive: bool = False, fresh: bool = False, client: str = "?") -> dict:
        start = time.monotonic()
        if render not in RENDER:
            raise BadRequest(f"render must be one of {RENDER}")
        fields = fields or {}
        if len(fields) > 50:
            raise BadRequest(f"at most 50 fields per call ({len(fields)} given)")
        check_length("URL", url)
        check_length("field name", *fields)
        check_length("selector", *fields.values())
        if not fields and not tables:
            raise BadRequest("give at least one field selector or tables=true")
        route: list[dict] = []
        try:
            canon = self._canon(url)
            if render == "always" and not self.renderer:
                raise Failure("render_unavailable", f"browser rendering is not enabled on this server; {BROWSER_HINT}")
            if render != "always":
                html, final_url, cached_at = await self._raw(canon, False, fresh, route, render)
                if html is not None:
                    t = time.monotonic()
                    out = await self._run_extract(html, final_url, fields, tables, adaptive)
                    out["backend"] = "http+scrapling"
                    out.update(cached=bool(cached_at), retrieved_at=cached_at or now_iso())
                    matched = any(out["fields"].values()) or bool(out.get("tables"))
                    route.append({"step": "scrapling", "ms": ms(t), "on": "http", "matched_fields": sum(bool(v) for v in out["fields"].values())})
                    if matched or not self._can_render(render):
                        if not matched:
                            out["warning"] = "nothing matched; check the selectors against the page, or the content may need a browser"
                        return self._extract_done(url, out, route, start, client)
            reason = "render=always" if render == "always" else "nothing matched in the HTTP page"
            store = not any(step.get("stored") is False for step in route)  # an HTTP no-store binds the rendered copy too
            html, final_url, cached_at = await self._raw(canon, True, fresh, route, render, reason, store)
            t = time.monotonic()
            out = await self._run_extract(html, final_url, fields, tables, adaptive)
            out["backend"] = "browser+scrapling"
            out.update(cached=bool(cached_at), retrieved_at=cached_at or now_iso())
            route.append({"step": "scrapling", "ms": ms(t), "on": "rendered", "matched_fields": sum(bool(v) for v in out["fields"].values())})
            if not any(out["fields"].values()) and not out.get("tables"):
                out["warning"] = "nothing matched, even in the rendered page; check the selectors"
            return self._extract_done(url, out, route, start, client)
        except Failure as f:
            return self._extract_done(url, {"error": f.as_dict()}, route, start, client)
        except Exception as e:
            log.exception("extract %s", url)
            return self._extract_done(url, {"error": {"kind": "internal_error", "message": f"{type(e).__name__}: {str(e)[:160]}"}}, route, start, client)

    async def _raw(self, canon, rendered: bool, fresh: bool, route: list, render: str, reason: str = "", store: bool = True):
        """Raw HTML for extraction, from cache or network. Returns (html, final_url, when it was cached)."""
        key = f"{canon}|{int(rendered)}"
        if not fresh and (hit := self.cache.get("raw", key)):
            route.append({"step": "cache", "rendered": rendered})
            if content.is_challenge(hit["html"], self.s.thin_chars):
                raise Failure("needs_browser", f"the cached page is an anti-bot challenge; {BROWSER_HINT}")
            return hit["html"], hit["final_url"], hit.get("retrieved_at")

        async def fetch():
            steps = []
            try:
                return await self._fetch_raw(canon, rendered, steps, reason, store), steps
            except Failure as exc:
                if exc.kind == "not_found":  # 404 or 410
                    await asyncio.to_thread(self._forget, canon)
                exc.route = steps
                raise

        try:
            result, steps = await self._shared(("raw", key, fresh, render, reason, store), fetch)
        except Failure as exc:
            route.extend(exc.route)
            raise
        route.extend(steps)
        return result

    @one_large_body
    async def _fetch_raw(self, canon, rendered, route, reason, store):
        await self._robots(canon, route)
        if rendered:
            try:
                r = await self._render(canon, route, reason)
            except RenderError as e:
                raise Failure("render_failed", str(e)) from None
            await _in_thread(self._store_raw, canon, True, r["final_url"], r["html"].encode(),
                             r.get("cache_control", "") if store else "no-store")
            return r["html"], r["final_url"], None
        try:
            resp = await self._http(canon, route)
        except FetchError as e:
            raise Failure.of(e) from None
        await _claim_large(len(resp.body))
        kind = content.kind_of(resp.content_type, resp.body, resp.final_url)
        challenge = _waf_challenge(resp) or (kind == "html" and content.is_challenge(resp.body, self.s.thin_chars))
        if challenge or resp.status >= 400:
            if challenge or resp.status in (401, 403):
                raise self._refused(resp, challenge)
            raise self._status_failure(resp)
        if "no-store" in resp.headers.get("cache-control", "").lower():
            route.append({"step": "cache", "stored": False, "why": "the site sent Cache-Control: no-store"})
            await asyncio.to_thread(self._forget, canon)
        if kind != "html":
            raise Failure("unsupported_content", f"web_extract needs HTML; got {resp.content_type or kind}")
        html = await _in_thread(content.decode_html, resp.body, resp.headers.get("content-type", ""))
        await _in_thread(self._store_raw, canon, False, resp.final_url, html.encode(), resp.headers.get("cache-control", ""), blocked=False)
        return html, resp.final_url, None

    async def _run_extract(self, html, final_url, fields, tables, adaptive):
        # Scrapling also parses Unicode with lxml, which rejects XML encoding declarations.
        if isinstance(html, str):
            html = content.XML_DECLARATION.sub("", html, count=1)
        storage = os.path.join(self.s.data_dir, "scrapling-adaptive.sqlite3")
        return await self._on_text(len(html), extract.run, html, final_url, fields, tables, adaptive, storage, host_of(final_url))

    def _extract_done(self, url, out, route, start, client) -> dict:
        took = self.record("web_extract", client, start, {
            "backend": out.get("backend"), "cached": bool(out.get("cached")),
            "errors": [out["error"]["kind"]] if out.get("error") else [],
        })
        outcome = "failed" if out.get("error") else "ok"
        return {"notice": NOTICE, "url": url, "outcome": outcome, "retrieved_at": now_iso(), **out, "route": route, "duration_ms": took}
