"""Direct egress: resolve once, check every address, pin a fresh curl handle per hop."""

import asyncio
from contextlib import asynccontextmanager
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network
import re
import socket
from urllib.parse import urljoin, urlsplit

from curl_cffi import CurlOpt
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import TooManyRedirects

from .urls import URLRejected, normalize

# Whole special allocations including globally routed exceptions (as in wirecall).
_SPECIAL = tuple(map(ip_network, """
    192.0.0.0/24 192.31.196.0/24 192.52.193.0/24 192.88.99.0/24 192.175.48.0/24
    ::/96 100::/64 100:0:0:1::/64 2001::/23 2620:4f:8000::/48 3fff::/20
    5f00::/16 fec0::/10
""".split()))
_NAT64 = ip_network("64:ff9b::/96")
_LOCAL_NAT64 = ip_network("64:ff9b:1::/48")
_SIX_TO_FOUR = ip_network("2002::/16")
_MAX_REDIRECTS = 8


def permitted(ip: IPv4Address | IPv6Address) -> bool:
    if isinstance(ip, IPv6Address):
        if ip.scope_id:
            return False
        b = ip.packed
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif ip in _NAT64:
            ip = IPv4Address(b[-4:])
        elif ip in _LOCAL_NAT64:
            if b[8] or any(b[11:]):
                return False
            ip = IPv4Address(b[6:8] + b[9:11])
        elif ip in _SIX_TO_FOUR:
            ip = IPv4Address(b[2:6])
    return (ip.is_global and not ip.is_multicast and not ip.is_reserved
            and not any(ip in net for net in _SPECIAL))


async def _pin(url: str) -> dict:
    parts = urlsplit(url)
    host = parts.hostname
    port = parts.port or (443 if parts.scheme == "https" else 80)
    # An empty proxy string explicitly disables libcurl's environment proxy discovery.
    options = {CurlOpt.PROXY: "", CurlOpt.SSL_VERIFYHOST: 2, CurlOpt.SSL_VERIFYPEER: 1}
    try:
        literal = ip_address(host)
    except ValueError:
        # Never let curl and getaddrinfo disagree about the authority or legacy numeric IPs.
        if (not re.fullmatch(r"[a-z0-9_-]+(?:\.[a-z0-9_-]+)+", host)
                or re.fullmatch(r"(?:[0-9]+|0x[0-9a-f]*)", host.rsplit(".", 1)[-1])):
            raise URLRejected("ambiguous host name") from None
    else:
        if not permitted(literal):
            raise URLRejected("non-public address")
        return options  # already pinned by the literal itself

    answers = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not answers:
        raise socket.gaierror("no addresses")
    addresses = {}
    for *_, sockaddr in answers:
        ip = ip_address(sockaddr[0])
        if not permitted(ip) or (len(sockaddr) == 4 and sockaddr[3]):
            raise URLRejected(f"address of {host} is not public")
        addresses[f"[{ip}]" if ip.version == 6 else str(ip)] = None
    # RESOLVE leaves the original URL, SNI, Host header and certificate name intact.
    options[CurlOpt.RESOLVE] = [f"{host}:{port}:{','.join(addresses)}"]
    return options


async def stop(session: AsyncSession, response) -> None:
    """Close a streamed response, dropping any body still on its way.

    aclose() alone waits for the transfer, so a refused body would keep filling memory. quit_now
    ends it at the next chunk; removing the handle ends it now, even if no chunk ever comes."""
    if getattr(response, "quit_now", None) is not None:
        response.quit_now.set()
    task = getattr(response, "astream_task", None)
    if task is not None and not task.done():  # once done, the handle may already serve another request
        session.acurl.set_result(response.curl)
    await response.aclose()


@asynccontextmanager
async def direct_get(url: str, *, timeout: float, blocked=None, **kwargs):
    """Own both the DNS cache and the connection pool until the streamed body is consumed."""
    async with asyncio.timeout(timeout):
        for hop in range(_MAX_REDIRECTS + 1):
            url = normalize(url, redirect=hop > 0)
            if blocked and blocked(url):
                raise URLRejected("excluded destination")
            options = await _pin(url)
            if hop:
                # curl_cffi otherwise rewrites escapes like %7E in signed queries.
                kwargs["quote"] = False
            async with AsyncSession(
                max_clients=1, trust_env=False, verify=True, allow_redirects=False,
                impersonate="chrome", curl_options=options,
            ) as session:
                response = await session.get(url, timeout=timeout, **kwargs)
                try:
                    location = response.headers.get("location")
                    if response.status_code not in (301, 302, 303, 307, 308) or not location:
                        yield response
                        return
                    if hop == _MAX_REDIRECTS:
                        raise TooManyRedirects("too many redirects")
                    try:
                        url = urljoin(url, location)
                    except ValueError:
                        raise URLRejected("malformed redirect") from None
                finally:
                    await stop(session, response)
