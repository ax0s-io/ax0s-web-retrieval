"""The robots.txt exception covers four public APIs, under our own name and at their pace."""

import asyncio
import time

import pytest

from retrieval import content, public_apis, sources
from retrieval.config import Settings
from retrieval.net import Fetcher, Response

ALLOWED = {
    "https://export.arxiv.org/api/query?search_query=all:electron": 3.0,
    "https://zenodo.org/api/records?q=climate": 2.0,
    "https://zenodo.org/api/records/1234567": 2.0,
    "https://api.dblp.org/v1/search/publ/api?q=attention&format=json": 1.0,
    "https://api.dblp.org/v1/rec/conf/semweb/AuerBKLCI07.bib": 1.0,
    "https://pypi.org/pypi/requests/json": 1.0,
    "https://pypi.org/pypi/requests/2.32.0/json": 1.0,
}
REFUSED = [
    "https://export.arxiv.org/abs/1706.03762", "https://export.arxiv.org/list/cs/new",
    "https://zenodo.org/api/users", "https://zenodo.org/search?q=x", "https://zenodo.org/api/records/1/files-archive",
    "https://pypi.org/search/?q=x", "https://pypi.org/simple/requests/", "https://dblp.org/search?q=x",
    "https://api.dblp.org/v1/lookup", "https://evil.example/https://pypi.org/pypi/requests/json",
    "https://pypi.org.evil.example/pypi/requests/json",
    "https://zenodo.org/api/records/../users", "https://zenodo.org/api/records/%2e%2e/users",
    "https://zenodo.org/api/records/1/%66iles-archive", "https://api.dblp.org/v1/rec/../lookup",
    "https://api.dblp.org/v1/search/publ/api/other",
]


def test_only_the_named_apis_are_exempt():
    async def run():
        f = Fetcher(Settings(egress_proxy="", respect_robots=True), None)
        async def robots(origin, timeout=0):
            return "User-agent: *\nDisallow: /"
        f._fetch_robots = robots
        for url, gap in ALLOWED.items():
            assert public_apis.interval(url) == gap and await f.robots_allows(url)
        for url in REFUSED:
            assert public_apis.interval(url) is None and not await f.robots_allows(url), url
    asyncio.run(run())


@pytest.mark.parametrize("status", [200, 403])
def test_api_calls_use_our_name_and_pace_and_take_no_for_an_answer(status):
    async def run():
        f = Fetcher(Settings(egress_proxy="", domain_interval=0), None)
        seen = []

        async def once(url, timeout, max_bytes, headers=None, impersonate=None, **_):
            seen.append((headers["User-Agent"], impersonate))
            return Response(url, url, status, "application/json", b"{}")

        f._once = once
        await f.get("https://pypi.org/pypi/requests/json", paced=False, exclusive_host=False)
        assert seen == [(public_apis.HEADERS["User-Agent"], None)]
        assert 0.5 < f.host_next["pypi.org"] - time.monotonic() <= 1
    asyncio.run(run())


@pytest.mark.parametrize("url, target", [
    ("https://dblp.org/search/publ/api?q=a%26b&format=json", "https://api.dblp.org/v1/search/publ/api?q=a%26b&format=json&app=ax0s-web-retrieval_0.2.1"),
    ("https://dblp.org/rec/conf/semweb/AuerBKLCI07.bib", "https://api.dblp.org/v1/rec/conf/semweb/AuerBKLCI07.bib?app=ax0s-web-retrieval_0.2.1"),
    ("https://api.dblp.org/v1/pid/g/JimGray.xml", "https://api.dblp.org/v1/pid/g/JimGray.xml?app=ax0s-web-retrieval_0.2.1"),
    ("https://api.dblp.org/v1/pid/g/JimGray.xml?app=mine_1", None),
    ("https://dblp.org/search/publ/api?q=a&app=mine_1", "https://api.dblp.org/v1/search/publ/api?q=a&app=mine_1"),
    ("http://api.dblp.org/v1/pid/g/JimGray.xml?app=mine_1", "https://api.dblp.org/v1/pid/g/JimGray.xml?app=mine_1"),
    ("https://dblp.org/rec/conf/semweb/AuerBKLCI07.html", None),
    ("https://dblp.org/pid/g/JimGray", None),
    ("https://dblp.org/search/publ/api/other", None),
    ("https://dblp.org/search/publ/api.html", None),
    ("https://dblp.org/rec/../lookup/x.xml", None),
])
def test_dblp_exports_go_to_the_api_server(url, target):
    rewritten = sources.rewrite_url(url)
    assert (rewritten and rewritten[0]) == target
    if target:
        assert public_apis.interval(target) and sources.rewrite_url(target) is None


def test_citation_exports_are_text():
    for kind in ("application/x-bibtex; charset=utf-8", "application/x-research-info-systems"):
        assert content.kind_of(kind, b"@inproceedings{a, title={B}}", "https://api.dblp.org/v1/rec/a.bib") == "text"
        assert content.kind_of(kind, b"\0\1\2", "https://api.dblp.org/v1/rec/a.bib") == "binary"
