"""URL validation and normalization.

The egress proxy is the real network control (it resolves names itself and refuses non-public
addresses, so DNS rebinding and redirects into the private network fail there). This module
rejects what is obviously wrong early, with a clear message, and gives every URL one canonical
form for caching and deduplication.
"""

import ipaddress
import re
from urllib.parse import quote, unquote_plus, urlsplit, urlunsplit

import idna

TRACKING = re.compile(
    r"^(utm_[a-z_]+|gclid|dclid|fbclid|msclkid|yclid|mc_cid|mc_eid|igshid|_hsenc|_hsmi|ref_src|si)$",
    re.I,
)
# Never part of a host name, though urlsplit lets them through. Browsers read "a.com\.b.org" as a.com, and wide
# forms such as ＼ map to these. urlsplit already refuses the wide forms of / ? # @ and :
NOT_IN_HOST = re.compile(r"[\x00-\x20\x7f%<>\[\\\]^|]")
BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa", ".ts.net", ".onion")


class URLRejected(ValueError):
    pass


def ascii_host(host: str) -> str:
    """The name to look up, as browsers derive it (UTS #46, nontransitional). Python's own codec is IDNA 2003,
    which turns straße.de into strasse.de, a different site. Raises UnicodeError."""
    if not host.isascii():
        labels = idna.uts46_remap(host, std3_rules=False, transitional=False).split(".")
        if any(x.startswith("xn--") and not x.isascii() for x in labels):
            raise UnicodeError("half-encoded label")
        host = ".".join(x if x.isascii() else "xn--" + x.encode("punycode").decode() for x in labels)
    if NOT_IN_HOST.search(host):
        raise UnicodeError("character not allowed in a host name")
    # The codec checks the length of each label. Mapping can leave a final dot, which check_host would not expect.
    return host.encode("idna").decode().rstrip(".")


def normalize(url: str, *, redirect: bool = False) -> str:
    """Validate the authority on every hop, but keep redirect queries opaque."""
    url = (url or "").strip()
    if not url:
        raise URLRejected("empty URL")
    if not redirect and "://" not in url:
        url = "https://" + url
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as e:
        raise URLRejected(f"malformed URL: {e}") from None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise URLRejected(f"unsupported scheme {scheme!r}; only http and https")
    if parts.username is not None or parts.password is not None:
        raise URLRejected("URLs with credentials are not allowed")
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        raise URLRejected("URL has no host")
    try:
        host = ascii_host(host)
    except UnicodeError:
        raise URLRejected("invalid international host name") from None
    check_host(host)

    netloc = f"[{host}]" if ":" in host else host
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc += f":{port}"
    # Leave the rest of the query as written: %E9 is not UTF-8, and `?raw` is not `?raw=`.
    query = parts.query if redirect else "&".join(
        quote(p, safe="!$%'()*+,-./:;=?@_~") for p in parts.query.split("&")
        if p and not TRACKING.match(unquote_plus(p.partition("=")[0]))
    )
    return urlunsplit((scheme, netloc, parts.path or "/", query, ""))


def search_key(canonical: str) -> str:
    """Fold the mobile Wikipedia host on a normalized search key, never on fetches or redirects."""
    if ".m.wikipedia.org" not in canonical:
        return canonical
    return re.sub(r"^(https?://[a-z0-9-]+)\.m\.wikipedia\.org(?=[:/])", r"\1.wikipedia.org", canonical)


def check_host(host: str) -> None:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if host == "localhost" or host.endswith(BLOCKED_SUFFIXES) or "." not in host:
            raise URLRejected(f"host {host!r} is not a public internet name") from None
        return
    if not ip.is_global or ip.is_multicast:
        raise URLRejected(f"address {host} is not a public internet address")


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def origin_of(url: str) -> str:
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}"
