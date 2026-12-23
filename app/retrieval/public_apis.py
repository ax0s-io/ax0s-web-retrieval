"""Four public APIs whose sites' robots.txt keeps crawlers out of them. They are published for programs,
so we call them on their own terms instead: under our real name, one request at a time, within each
API's stated rate. Everything else on these hosts still follows robots.txt."""

import re
from urllib.parse import parse_qs, urlsplit

CONTACT = "open@ax0s.io"
USER_AGENT = f"ax0s-web-retrieval/0.2.1 (mailto:{CONTACT})"
HEADERS = {"User-Agent": USER_AGENT, "Accept": "application/json, application/xml;q=0.9, */*;q=0.8"}
# Seconds between requests. arXiv: 1 per 3 s, one connection. Zenodo: 30 searches a minute.
# dblp: 2 per second for apps that name themselves. PyPI: no fixed limit, asks for serial requests.
APIS = (
    (re.compile(r"https?://(?:export\.)?arxiv\.org/api/query\?", re.I), 3.0),
    (re.compile(r"https://zenodo\.org/api/records(?:[/?](?!.*files-archive)|$)", re.I), 2.0),
    (re.compile(r"https://api\.dblp\.org/v1/(?:search/(?:publ|author|venue|inst)/api(?=[?#]|$)|(?:rec|pid|streams|inst)/)", re.I), 1.0),
    (re.compile(r"https://pypi\.org/pypi/[^/?#]+(?:/[^/?#]+)?/json(?:[?#]|$)", re.I), 1.0),
)
DBLP = re.compile(r"https?://(?:www\.)?(?:api\.dblp\.org/v1|dblp\.org)/((?:search/(?:publ|author|venue|inst)/api(?=[?#]|$)|(?:rec|pid|streams|inst)/[^?#]+\.(?:xml|rdf|nt|ttl|bib|ris|rss)(?=[?#]|$))[^#]*)", re.I)


def interval(url: str) -> float | None:
    """Seconds to leave between requests to this API, or None when the URL isn't one of them."""
    path = urlsplit(url).path
    if "%" in path or "/." in path:  # an escape or dot segment could reach another endpoint
        return None
    return next((gap for pattern, gap in APIS if pattern.match(url)), None)


def dblp_url(url: str) -> str | None:
    """dblp moved programs to api.dblp.org in December 2026 and asks them to name themselves."""
    if not (m := DBLP.match(url)):
        return None
    target = f"https://api.dblp.org/v1/{m[1]}"
    if "app" not in parse_qs(urlsplit(url).query):
        target += f"{'&' if '?' in m[1] else '?'}app=ax0s-web-retrieval_0.2.1"
    return None if target == url or interval(target) is None else target
