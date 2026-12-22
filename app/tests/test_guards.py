"""Host/Origin, body limits, robots, size caps and egress."""

import time

import pytest
from fastapi.testclient import TestClient

from conftest import SITE, page
from retrieval import net


@pytest.fixture
def client(monkeypatch, tmp_path):
    from dataclasses import replace
    from retrieval import server
    monkeypatch.setattr(server, "settings", replace(server.settings, data_dir=str(tmp_path), egress_proxy=""))
    # No lifespan: the guard and validation run before the service is needed.
    return TestClient(server.app, base_url="http://localhost", raise_server_exceptions=False)


@pytest.mark.parametrize("host", ["evil.example", "localhost.evil.example", "127.0.0.1.nip.io", "", "localhost@evil.example"])
@pytest.mark.parametrize("path", ["/v1/stats", "/mcp", "/health", "/docs"])
def test_unknown_hosts_are_refused_everywhere(client, host, path):
    assert client.get(path, headers={"host": host}).status_code == 421


@pytest.mark.parametrize("origin", ["https://evil.example", "http://localhost.evil.example", "http://evil.example:8890", "file://", "http://"])
@pytest.mark.parametrize("path", ["/v1/read", "/mcp"])
def test_cross_origin_requests_are_refused(client, origin, path):
    assert client.post(path, headers={"origin": origin}, json={}).status_code == 403


@pytest.mark.parametrize("ctype", ["text/plain", "application/x-www-form-urlencoded"])
def test_simple_cors_content_types_are_not_parsed_as_json(client, ctype):
    # These need no preflight, so accepting them would allow blind cross-site calls.
    r = client.post("/v1/read", content=b'{"urls": ["http://a.example/"]}', headers={"content-type": ctype})
    assert r.status_code == 422


def test_preflight_is_not_approved(client):
    r = client.options("/v1/read", headers={"origin": "null", "access-control-request-method": "POST"})
    assert "access-control-allow-origin" not in r.headers


def test_gzip_bomb_is_capped_on_decompressed_bytes(web, svc):
    import gzip
    web.add("/gz", gzip.compress(b"a" * 60 * 1024 * 1024), "text/plain", content_encoding="gzip")
    assert svc().get(SITE + "/gz")["error"]["kind"] == "too_large"


def test_redirect_to_an_excluded_host_is_refused_only_inside_its_context(web, svc):
    import asyncio
    from retrieval.net import FetchError, restrict_destinations
    web.add("/r", b"", status=302, location="http://blocked.example/x")
    web.routes["http://blocked.example/x"] = (200, {"content-type": "text/plain"}, b"other host")
    s = svc()

    async def limited():
        with restrict_destinations(lambda u: "blocked.example" in u):
            try:
                return (await s.fetcher.get(SITE + "/r")).body
            except FetchError as e:
                return e.kind

    async def both():
        return await asyncio.gather(limited(), s.fetcher.get(SITE + "/r"))
    kind, open_ = s.run(both())
    assert kind == "blocked" and open_.body == b"other host"


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://[::1]/", "http://2130706433/", "http://localhost/",
                                 "http://169.254.169.254/latest", "http://[::ffff:10.0.0.1]/", "file:///etc/passwd", "ftp://a.example/",
                                 "http://user:pw@a.example/"])
def test_private_and_non_http_urls_never_reach_the_network(web, svc, url):
    assert svc().get(url)["error"]["kind"] in ("blocked", "invalid_url", "bad_url")
    assert not web.hits


def test_every_tool_labels_its_output_untrusted(web, svc, hits, monkeypatch):
    s, url = svc(), web.add("/a", page())
    monkeypatch.setattr(s.searxng, "search", hits(url))
    outs = [s.run(s.read([url])), s.run(s.extract(url, fields={"t": "h1"})), s.run(s.search(["gardening"]))]
    assert all("untrusted" in o["notice"].lower() for o in outs)


def test_abandoned_reads_release_every_slot(web, svc):
    # A disconnect does not cancel the shared fetch (by design), so slots free only when it ends.
    import asyncio
    web.routes["/slow"] = lambda h: time.sleep(0.5)
    s = svc(fetch_timeout=1.0)

    async def go():
        tasks = [asyncio.create_task(s.read([f"http://h{i}.example/slow"])) for i in range(40)]
        await asyncio.sleep(0.3)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        async with asyncio.timeout(10):
            while s.fetcher.pending or s.flight.inflight:
                await asyncio.sleep(0.05)
        return s.fetcher.pending, s.fetcher.sem._value, len(s.flight.inflight)
    assert s.run(go()) == (0, 24, 0)


def test_an_oversized_body_stops_downloading_once_refused(web, svc):
    total, sent = 400 * 1024 * 1024, [0]

    def flood(h):
        h.send_response(200)
        h.send_header("content-type", "text/html")
        h.send_header("content-length", str(total))
        h.end_headers()
        block = b"x" * 1024 * 1024
        try:
            while sent[0] < total:
                h.wfile.write(block)
                sent[0] += len(block)
        except OSError:
            pass
    web.routes["/flood"] = flood
    s = svc()
    assert s.get(SITE + "/flood")["error"]["kind"] == "too_large"
    time.sleep(0.2)
    assert sent[0] < 40 * 1024 * 1024  # the cap is 15 MB


@pytest.mark.parametrize("excluding", [False, True], ids=["plain", "with excluded domains"])
def test_a_host_that_declares_too_much_then_stalls_is_dropped_at_once(web, svc, excluding):
    def big(h):
        h.send_response(200)
        h.send_header("content-type", "text/html")
        h.send_header("content-length", "99999999")
        h.end_headers()
        h.wfile.write(b"x")
        time.sleep(4)
    web.routes["/big"] = big
    web.add("/after", page())
    s = svc(fetch_concurrency=1)

    async def go():
        with net.restrict_destinations((lambda u: False) if excluding else None):
            return await s.read([SITE + "/big"])
    doc = s.run(go())["results"][0]
    assert doc["error"]["kind"] == "too_large" and doc["duration_ms"] < 1500
    assert s.fetcher.sem._value == 1
    assert s.get(SITE + "/after")["outcome"] == "ok"  # the connection pool still works


def test_robots_group_for_us_wins_even_when_it_allows_everything():
    rules = net.RobotsRules("User-agent: *\nDisallow: /\n\nUser-agent: web-retrieval\nDisallow:\n")
    assert rules.can_fetch("web-retrieval", "http://a.example/x")


def test_robots_group_for_another_agent_is_not_ours():
    assert net.RobotsRules("User-agent: web\nDisallow: /\n").can_fetch("web-retrieval", "http://a.example/x")


def test_robots_with_a_byte_order_mark_is_obeyed():
    assert not net.RobotsRules("\ufeffUser-agent: *\nDisallow: /\n").can_fetch("web-retrieval", "http://a.example/x")


@pytest.mark.parametrize("value", ["²", "9" * 400])
def test_odd_retry_after_is_ignored(value):
    wait = net.retry_after_seconds(value)
    assert wait is None or wait < 1e12


@pytest.mark.parametrize("path,body", [("/v1/search", {"queries": ["a" * 1_000_000]}),
                                       ("/v1/read", {"urls": ["http://a.example/"], "objective": "a " * 500_000})])
def test_request_text_has_a_length_limit(client, path, body):
    # Today it passes validation (then answers 500 here, because this client starts no service).
    assert client.post(path, json=body).status_code in (400, 413, 422)


def test_robots_is_checked_again_after_an_http_redirect(web, svc):
    # A <meta refresh> to the same page is refused today; an HTTP redirect is not.
    web.add("/go", b"", status=302, location="http://other.example/private")
    web.routes["http://other.example/robots.txt"] = (200, {"content-type": "text/plain"}, b"User-agent: *\nDisallow: /private")
    web.routes["http://other.example/private"] = (200, {"content-type": "text/plain"}, b"disallowed page")
    assert svc().get(SITE + "/go")["outcome"] == "failed"


def test_an_oversized_request_is_read_to_its_end_before_the_refusal(client):
    sent = []

    def body():
        for i in range(20):
            sent.append(i)
            yield b"x" * 100_000
    assert client.post("/v1/read", content=body()).status_code == 413 and len(sent) == 20


def test_a_chunked_body_has_the_same_limit(client):
    r = client.post("/v1/read", content=(b"x" * 100_000 for _ in range(20)), headers={"content-type": "application/json"})
    assert r.status_code == 413


@pytest.mark.parametrize("shared", [True, False])
def test_each_origin_has_its_own_robots_unless_one_redirects_to_the_other(web, svc, shared):
    www, rules = "http://www.fixture.example", b"User-agent: *\nDisallow: /private"
    web.routes[www + "/robots.txt"] = (200, {}, rules)
    web.routes[SITE + "/robots.txt"] = (301, {"location": www + "/robots.txt"}, b"") if shared else (200, {}, b"")
    web.add("/go", b"", status=302, location=www + "/page")
    web.add("/bad", b"", status=302, location=www + "/private")
    web.add("/page", page())
    web.add("/private", page())
    s = svc()
    # Two requests either way: with the redirect, asking for the first file has already brought the second.
    assert s.get(SITE + "/go")["outcome"] == "ok" and web.hits["/robots.txt"] == 2
    assert s.get(SITE + "/bad")["error"]["kind"] == "robots_disallowed" and "/private" not in web.hits
    assert s.get(SITE + "/private")["outcome"] == ("failed" if shared else "ok") and web.hits["/robots.txt"] == 2


def test_a_leftover_crawl4ai_setting_is_reported(tmp_path):
    import asyncio

    from retrieval.config import Settings
    from retrieval.service import Service

    async def note(**settings):
        svc = Service(Settings(data_dir=str(tmp_path), egress_proxy="", searxng_url="http://127.0.0.1:9", **settings))
        try:
            return (await svc.health())["backends"]["browser"]["note"]
        finally:
            await svc.close()

    assert "BROWSER_URL" in asyncio.run(note(crawl4ai_url="http://crawl4ai:11235"))
    assert "BROWSER_URL" not in asyncio.run(note())
