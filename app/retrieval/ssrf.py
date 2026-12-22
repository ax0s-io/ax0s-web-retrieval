"""Direct egress, without the proxy: resolve once, check every address, pin the connection to them."""

import asyncio
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network
import re
import socket
from urllib.parse import urlsplit

from curl_cffi import CurlOpt

from .urls import URLRejected

# Whole special allocations including globally routed exceptions (as in wirecall).
_SPECIAL = tuple(map(ip_network, """
    192.0.0.0/24 192.31.196.0/24 192.52.193.0/24 192.88.99.0/24 192.175.48.0/24
    ::/96 100::/64 100:0:0:1::/64 2001::/23 2620:4f:8000::/48 3fff::/20
    5f00::/16 fec0::/10
""".split()))
_NAT64 = ip_network("64:ff9b::/96")
_LOCAL_NAT64 = ip_network("64:ff9b:1::/48")
_SIX_TO_FOUR = ip_network("2002::/16")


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


async def pin(url: str) -> dict:
    """curl options that hold a request to the public addresses its host resolves to now."""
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
