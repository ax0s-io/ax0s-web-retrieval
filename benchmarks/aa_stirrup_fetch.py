#!/usr/bin/env python3
"""Fixed AA Stirrup web_fetch helper (15s timeout, trafilatura markdown, 40k char cap).

Intentionally kept fixed across all ax0s-web-retrieval iterations so improvements reflect
only our search gateway (web_search), matching Artificial Analysis's provider-swap protocol.
"""
import ipaddress
import socket
import sys
from urllib.parse import urlsplit

import httpx
import trafilatura

MAX_CHARS = 40000
TIMEOUT = 15.0
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
BLOCKED_DOMAINS = (
    "huggingface.co",
    "kaggle.com",
    "artificialanalysis.ai",
    "openaipublic.blob.core.windows.net",
)
BLOCKED_SUBSTRINGS = (
    "browse_comp",
    "browsecomp",
    "deepsearchqa",
    "dsqa-full",
    "aa-omniscience",
    "simple-evals",
)


def is_blocked(url: str) -> str | None:
    low = url.lower()
    host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
    if any(host == d or host.endswith("." + d) for d in BLOCKED_DOMAINS):
        return f"Blocked benchmark mirror domain: {host}"
    if any(s in low for s in BLOCKED_SUBSTRINGS):
        return "Blocked benchmark mirror URL"
    return None


def ensure_public(url: str) -> None:
    p = urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError("Only http/https URLs are supported")
    infos = socket.getaddrinfo(p.hostname, p.port or (443 if p.scheme == "https" else 80), type=socket.SOCK_STREAM)
    for _, _, _, _, sa in infos:
        ip = ipaddress.ip_address(sa[0])
        if not ip.is_global or ip.is_reserved or ip.is_multicast:
            raise ValueError(f"Non-public IP blocked: {ip}")


def main() -> None:
    if len(sys.argv) < 2:
        print("<web_fetch><error>Missing URL</error></web_fetch>")
        return
    url = sys.argv[1].strip()
    if reason := is_blocked(url):
        print(f"<web_fetch><url>{url}</url><error>{reason}</error></web_fetch>")
        return
    try:
        ensure_public(url)
        with httpx.Client(timeout=TIMEOUT, follow_redirects=True, max_redirects=8, headers=HEADERS) as c:
            r = c.get(url)
            r.raise_for_status()
            if reason := is_blocked(str(r.url)):
                print(f"<web_fetch><url>{url}</url><error>{reason}</error></web_fetch>")
                return
            body = trafilatura.extract(r.content, output_format="markdown") or ""
            if len(body) > MAX_CHARS:
                body = body[:MAX_CHARS] + "\n...[truncated]"
            print(f"<web_fetch><url>{url}</url><body>{body}</body></web_fetch>")
    except Exception as e:
        print(f"<web_fetch><url>{url}</url><error>{str(e)[:400]}</error></web_fetch>")


if __name__ == "__main__":
    main()
