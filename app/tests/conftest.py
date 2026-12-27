"""A real service whose egress proxy is a local fixture server, so fetches run through curl."""

import asyncio
import http.server
import threading
from dataclasses import replace
from urllib.parse import urlsplit

import pytest

from retrieval.config import Settings
from retrieval.search import result
from retrieval.service import Service

SITE = "http://fixture.example"
PROSE = "<p>Real words of an article body that go on for a while and say something useful.</p>"


def page(body="", head="", n=20):
    return f"<html><head><title>T</title>{head}</head><body><article><h1>T</h1>{PROSE * n}{body}</article></body></html>".encode()


class Web:
    def __init__(self):
        self.routes, self.hits, self.sent = {}, {}, {}

    def add(self, path, body, ctype="text/html; charset=utf-8", status=200, **headers):
        self.routes[path] = (status, {"content-type": ctype, **{k.replace("_", "-"): v for k, v in headers.items()}}, body)
        return SITE + path


@pytest.fixture
def web():
    state = Web()

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True

        def log_message(self, *_):
            pass

        def do_GET(self):
            url = urlsplit(self.path)
            path = url.path + ("?" + url.query if url.query else "")
            state.hits[path] = state.hits.get(path, 0) + 1
            route = state.routes.get(path) or state.routes.get(f"{url.scheme}://{url.netloc}{path}")
            if callable(route):
                return route(self)
            status, headers, body = route or (404, {"content-type": "text/plain"}, b"no route")
            if callable(body):
                body = body(state.hits[path])
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, args=(0.01,), daemon=True).start()
    state.proxy = f"http://127.0.0.1:{srv.server_address[1]}"
    yield state
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def svc(web, tmp_path):
    loop = asyncio.new_event_loop()
    made = []

    def build(**over):
        base = dict(egress_proxy=web.proxy, data_dir=str(tmp_path), domain_interval=0.0,
                    fetch_timeout=5.0, retries=0, wikipedia_fast_path=False)
        s = Service(replace(Settings(), **{**base, **over}))
        s.run = loop.run_until_complete
        s.get = lambda url, **kw: s.run(s.read([url], **kw))["results"][0]
        made.append(s)
        return s

    yield build
    for s in made:
        loop.run_until_complete(s.close())
    loop.close()


@pytest.fixture
def hits():
    """A stub for searxng.search that returns the given rows."""
    def stub(*urls, exc=None):
        async def search(*_a, **_k):
            if exc:
                raise exc
            return [result(u, f"Title for {u}", "a snippet about gardening", "searxng", ["yandex"], None) for u in urls], []
        return search
    return stub
