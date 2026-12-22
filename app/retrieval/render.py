"""Optional browser rendering (compose `render` profile): headless Chromium over the DevTools
protocol. Each page gets its own throwaway profile, and every request goes through Smokescreen.

It runs a page's own JavaScript and nothing else: no stealth patches, no simulated input and no
challenge solving. Pages that refused the plain request are never sent here."""

import asyncio
import ipaddress
import itertools
import json
import socket
from urllib.parse import urlsplit

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from .config import Settings

SETTLE = 0.75  # seconds the visible text must stay unchanged before the page counts as finished
QUIET = 4.0  # seconds to keep waiting for a page that still shows almost nothing
SKIP_TYPES = ("Image", "Media", "Font")
TEXT_LEN = "document.readyState + ' ' + (document.body ? document.body.innerText.length : 0)"
# Open shadow roots are part of what a visitor reads but not of outerHTML. A page that has any is copied
# into a document that runs no scripts, with each root as an ordinary <div>.
SERIALIZE = """(() => {
  const inert = document.implementation.createHTMLDocument('');
  let shadows = 0;
  const copy = n => {
    const c = inert.importNode(n, false);
    if (n.shadowRoot instanceof ShadowRoot) {
      shadows++;
      c.append(inert.createElement('div'));
      for (const k of n.shadowRoot.childNodes) c.firstChild.append(copy(k));
    }
    for (const k of n.childNodes) c.append(copy(k));
    return c;
  };
  let html;
  try { html = copy(document.documentElement).outerHTML; } catch {}
  if (!shadows || !html) html = document.documentElement.outerHTML;
  return JSON.stringify({html, url: location.href, title: document.title});
})()"""


class RenderError(Exception):
    def __init__(self, message: str, *, kind: str = "render"):
        super().__init__(message)
        self.kind = kind


class Page:
    """One CDP session. Replies are matched by id; the only event kept is the document status."""

    def __init__(self, ws):
        self.ws, self.ids, self.waiting = ws, itertools.count(1), {}
        self.session = self.status = self.frame = None
        self.reader = asyncio.create_task(self._read())

    async def _read(self):
        error = RenderError("the browser closed the connection")
        try:
            async for raw in self.ws:
                m = json.loads(raw)
                if (fut := self.waiting.pop(m.get("id"), None)) and not fut.done():
                    if "error" in m:
                        fut.set_exception(RenderError(f"browser: {m['error'].get('message', '')[:160]}"))
                    else:
                        fut.set_result(m.get("result") or {})
                elif m.get("method") == "Network.responseReceived":
                    p = m["params"]
                    if p.get("type") == "Document" and p.get("frameId") == self.frame:
                        self.status = p["response"]["status"]
                elif m.get("method") == "Fetch.requestPaused":
                    await self._post("Fetch.failRequest", requestId=m["params"]["requestId"], errorReason="BlockedByClient")
        except WebSocketException as e:
            error = RenderError(f"browser connection failed: {type(e).__name__}")
        finally:
            for fut in self.waiting.values():
                if not fut.done():
                    fut.set_exception(error)

    async def _post(self, method: str, reply: asyncio.Future | None = None, **params):
        n = next(self.ids)
        if reply:
            self.waiting[n] = reply
        await self.ws.send(json.dumps({"id": n, "method": method, "params": params,
                                       **({"sessionId": self.session} if self.session else {})}))

    async def call(self, method: str, **params) -> dict:
        fut = asyncio.get_running_loop().create_future()
        await self._post(method, fut, **params)
        return await fut

    async def eval(self, expression: str):
        r = await self.call("Runtime.evaluate", expression=expression, returnByValue=True)
        return (r.get("result") or {}).get("value")


class Chrome:
    def __init__(self, s: Settings, client: httpx.AsyncClient):
        self.s = s
        self.client = client
        self.sem = asyncio.Semaphore(s.render_concurrency)

    async def endpoint(self) -> str:
        """DevTools only answers a Host header that is an IP address or localhost."""
        p = urlsplit(self.s.browser_url)
        try:
            host = str(ipaddress.ip_address(p.hostname))
        except ValueError:
            info = await asyncio.get_running_loop().getaddrinfo(p.hostname, p.port, type=socket.SOCK_STREAM)
            host = info[0][4][0]
        base = f"{f'[{host}]' if ':' in host else host}:{p.port or 9222}"
        v = (await self.client.get(f"http://{base}/json/version", timeout=5)).json()
        return f"ws://{base}{urlsplit(v['webSocketDebuggerUrl']).path}"

    async def render(self, url: str) -> dict:
        """{final_url, status, html, title} after the page's scripts have run."""
        async with self.sem:
            try:
                async with asyncio.timeout(self.s.render_timeout):
                    ws_url = await self.endpoint()
                    async with connect(ws_url, max_size=self.s.max_bytes * 2, proxy=None, open_timeout=5, close_timeout=1) as ws:
                        return await self._load(Page(ws), url)
            except TimeoutError:
                raise RenderError("the browser timed out", kind="timeout") from None
            except (httpx.HTTPError, OSError, ValueError, KeyError, WebSocketException) as e:
                raise RenderError(f"browser unavailable: {type(e).__name__}: {str(e)[:120]}", kind="unavailable") from None

    async def _load(self, page: Page, url: str) -> dict:
        # Closing the connection disposes of the context and everything the page stored.
        context = (await page.call("Target.createBrowserContext", disposeOnDetach=True))["browserContextId"]
        await page.call("Browser.setDownloadBehavior", behavior="deny", browserContextId=context)
        target = (await page.call("Target.createTarget", url="about:blank", browserContextId=context))["targetId"]
        page.frame = target
        page.session = (await page.call("Target.attachToTarget", targetId=target, flatten=True))["sessionId"]
        await page.call("Network.enable")
        await page.call("Emulation.setDeviceMetricsOverride", width=1280, height=4000, deviceScaleFactor=1, mobile=False)
        await page.call("Fetch.enable", patterns=[{"resourceType": t} for t in SKIP_TYPES])
        nav = await page.call("Page.navigate", url=url)
        if nav.get("isDownload"):
            raise RenderError("the page is a file download", kind="unsupported")
        if err := nav.get("errorText"):
            raise RenderError(f"navigation failed: {err}", kind="network")
        loop = asyncio.get_running_loop()
        start = changed = loop.time()
        last, budget = None, max(8.0, self.s.render_timeout / 4)
        while True:
            await asyncio.sleep(0.25)
            state, _, n = (await page.eval(TEXT_LEN) or "loading  0").partition(" ")
            now, size = loop.time(), int(n or 0)
            if size != last:
                last, changed = size, now
            quiet = SETTLE if size >= self.s.thin_chars else QUIET
            if (state != "loading" and now - changed >= quiet) or now - start > budget:
                break
        out = json.loads(await page.eval(SERIALIZE) or "{}")
        if not out:
            raise RenderError("the browser returned no page")
        if not out["url"].startswith(("http://", "https://")):
            raise RenderError("the page did not load", kind="network")
        return {"final_url": out["url"], "status": page.status or 200, "html": out["html"], "title": out["title"]}
