"""Offline policy and transport tests. No real DNS or network access."""

import asyncio
from ipaddress import ip_address
from types import SimpleNamespace
from urllib.parse import urljoin

from curl_cffi import CurlOpt
from curl_cffi.requests.exceptions import CertificateVerifyError
import pytest

from retrieval import net, ssrf
from retrieval.config import Settings
from retrieval.net import FetchError, Fetcher


@pytest.fixture
def dial(monkeypatch):
    state = SimpleNamespace(dns=[], calls=[], responses=[], closed=[], answers={})
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://localhost:4567")

    async def lookup(loop, host, port, **kwargs):
        state.dns.append((host, port))
        ips = state.answers.get(host, [["8.8.8.8"]]).pop(0)
        return [(None, None, None, None, (ip, port)) for ip in ips]

    class Session:
        def __init__(self, **options):
            self.options, self.cookies = options, None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            state.closed.append(self)

        async def get(self, url, **kwargs):
            state.calls.append((url, self.options, kwargs))
            await asyncio.sleep(0)
            result = state.responses.pop(0) if state.responses else (200, {})
            if isinstance(result, Exception):
                raise result
            status, headers = result
            kwargs["content_callback"](b"User-agent: *\nDisallow: /secret")
            location = headers.get("location")
            return SimpleNamespace(url=url, status_code=status, headers=headers,
                                   redirect_url=urljoin(url, location) if location else "")

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", lookup)
    monkeypatch.setattr(net, "AsyncSession", Session)
    state.fetcher = Fetcher(Settings(egress_proxy="", domain_interval=0, retries=0), None)
    return state


@pytest.mark.parametrize("ip", [
    "0.0.0.0", "127.0.0.1", "10.1.2.3", "172.16.1.2", "192.168.1.1", "100.64.0.1",
    "169.254.169.254", "224.1.2.3", "240.0.0.1", "192.0.0.9", "192.31.196.9",
    "::", "::1", "fe80::1", "fc01::1", "fd00::1", "ff01::1", "fec0::1", "2001:db8::1",
    "::ffff:127.0.0.1", "::ffff:169.254.169.254", "::ffff:100.64.0.1", "2001:1::1",
    "64:ff9b::a00:1", "64:ff9b:1:7f00:0:100::", "2002:7f00:1::", "2606:4700::1%eth0",
])
def test_any_bad_answer_refuses_entire_host(dial, ip):
    dial.answers["example.org"] = [["8.8.8.8", ip]]
    with pytest.raises(FetchError) as exc:
        asyncio.run(dial.fetcher.get("https://example.org/"))
    assert exc.value.kind == "blocked"
    assert not dial.calls


@pytest.mark.parametrize("ip", ["8.8.8.8", "2606:4700::1", "::ffff:8.8.8.8", "64:ff9b::808:808", "2002:808:808::"])
def test_public_addresses(ip):
    assert ssrf.permitted(ip_address(ip))


def test_one_lookup_preserves_original_authority_and_tls(dial):
    dial.answers["example.org"] = [["8.8.8.8", "2606:4700::1"], ["127.0.0.1"]]
    asyncio.run(dial.fetcher.get("https://Example.ORG:9443/a"))
    assert dial.dns == [("example.org", 9443)]
    (url, session, request), = dial.calls
    assert url == "https://example.org:9443/a" and "Host" not in request["headers"]
    assert session["verify"] and not session["trust_env"] and not session["allow_redirects"]
    opts = session["curl_options"]
    assert opts[CurlOpt.RESOLVE] == ["example.org:9443:8.8.8.8,[2606:4700::1]"]
    assert opts[CurlOpt.SSL_VERIFYHOST] == 2 and opts[CurlOpt.SSL_VERIFYPEER] == 1
    assert opts[CurlOpt.PROXY] == ""


def test_bad_certificate_is_not_retried_insecurely(dial):
    dial.responses.append(CertificateVerifyError("certificate name mismatch"))
    with pytest.raises(FetchError) as exc:
        asyncio.run(dial.fetcher.get("https://example.org/"))
    assert exc.value.kind == "tls" and len(dial.calls) == len(dial.closed) == 1


def test_redirects_repeat_validation_and_pin_per_hop(dial):
    dial.answers["example.org"] = [["8.8.8.8"], ["1.1.1.1"]]
    dial.responses = [(302, {"location": "../b#frag"}), (308, {"location": "http://next.org/d"})]
    result = asyncio.run(dial.fetcher.get("https://example.org/a/c"))
    assert result.final_url == "http://next.org/d"
    assert dial.dns == [("example.org", 443), ("example.org", 443), ("next.org", 80)]
    assert dial.calls[1][0] == "https://example.org/b"
    assert dial.calls[1][1]["curl_options"][CurlOpt.RESOLVE] == ["example.org:443:1.1.1.1"]
    assert len(dial.closed) == 3


def test_redirect_query_is_preserved_and_each_hop_is_pinned(dial):
    query = "flag&si=a%20b&ref_src=%7E&name=x%2By&utm_source=signed"
    dial.answers["next.org"] = [["1.1.1.1"], ["10.0.0.1"]]
    dial.responses = [(302, {"location": "//next.org/start?" + query}),
                      (307, {"location": "/finish?" + query})]
    with pytest.raises(FetchError) as exc:
        asyncio.run(dial.fetcher.get("https://example.org/a"))
    assert exc.value.kind == "blocked"
    assert dial.dns == [("example.org", 443), ("next.org", 443), ("next.org", 443)]
    assert len(dial.calls) == 2
    url, session, request = dial.calls[1]
    assert url == "https://next.org/start?" + query
    assert request["quote"] is False
    assert session["curl_options"][CurlOpt.RESOLVE] == ["next.org:443:1.1.1.1"]


@pytest.mark.parametrize("target", [
    "http://127.0.0.1/", "//169.254.169.254/", "http://[::1]/", "http://[::ffff:127.0.0.1]/",
    "http://127.1/", "http://0x7f.1/", "http://0177.0.0.1/", "file:///etc/hosts",
    "/same-host", "//other.example/x", "https://user:pass@public.org/x", "mailto:public.org",
])
def test_robots_redirect_refuses_rebinding_or_private_target(dial, target):
    dial.answers = {"example.org": [["8.8.8.8"], ["10.0.0.1"]], "other.example": [["fd00::1"]]}
    dial.responses.append((301, {"location": target}))
    with pytest.raises(FetchError) as exc:
        asyncio.run(dial.fetcher.robots_allows("https://example.org/page"))
    assert exc.value.kind == "blocked"
    assert [c[0] for c in dial.calls] == ["https://example.org/robots.txt"]


def test_robots_rules_and_redirect_limit(dial):
    assert not asyncio.run(dial.fetcher.robots_allows("https://example.org/secret"))
    dial.responses = [(307, {"location": "/"})] * 9
    with pytest.raises(FetchError) as exc:
        asyncio.run(dial.fetcher.get("https://example.org/"))
    assert exc.value.kind == "redirects" and len(dial.closed) == 10


def test_concurrent_pins_never_share_options(dial):
    async def run():
        await asyncio.gather(*(dial.fetcher.get(f"https://{name}/") for name in ("a.org", "b.org")))

    dial.answers = {"a.org": [["8.8.8.8"]], "b.org": [["1.1.1.1"]]}
    asyncio.run(run())
    assert {c[1]["curl_options"][CurlOpt.RESOLVE][0] for c in dial.calls} == {
        "a.org:443:8.8.8.8", "b.org:443:1.1.1.1",
    }


def test_empty_dns_is_not_a_usable_pin(dial):
    dial.answers["example.org"] = [[]]
    with pytest.raises(FetchError) as exc:
        asyncio.run(dial.fetcher.get("https://example.org/"))
    assert exc.value.kind == "dns" and not dial.calls


def test_a_redirect_gives_the_first_host_back_and_doi_org_is_not_asked_for_markdown(dial):
    dial.responses += [(302, {"location": "https://pub.example/a"}), (200, {})]
    held = []

    async def go():
        once = dial.fetcher._once

        async def spy(url, *args, **kwargs):
            held.append(sorted(h for h, lock in dial.fetcher.host_slots.items() if lock.locked()))
            return await once(url, *args, **kwargs)
        dial.fetcher._once = spy
        await dial.fetcher.get("https://doi.org/10.1234/x")

    asyncio.run(go())
    assert held == [["doi.org"], ["pub.example"]]
    assert "markdown" not in dial.calls[0][2]["headers"]["Accept"]


def test_a_site_that_refuses_browsers_is_asked_again_under_our_own_name(dial):
    dial.responses += [(403, {}), (403, {}), (200, {})]
    fetcher = Fetcher(Settings(egress_proxy="", domain_interval=0, retries=1), None)
    assert asyncio.run(fetcher.get("https://zenodo.org/records/1")).status == 200
    assert dial.calls[2][2]["headers"]["User-Agent"].startswith("ax0s-web-retrieval/")
