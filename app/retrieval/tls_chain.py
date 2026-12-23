"""Complete a certificate chain the server sent without its intermediate, as browsers do.

The leaf names its issuer's download address (AIA). That certificate counts only after the whole
chain verifies for this host name against the normal public roots, so nothing here can make an
expired, self-signed, mismatched or untrusted certificate acceptable."""

import asyncio
import base64
import hashlib
import os
import ssl
import tempfile
from datetime import datetime, timezone
from urllib.parse import urlsplit

import certifi
from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding, pkcs7
from cryptography.x509.oid import AuthorityInformationAccessOID
from cryptography.x509.verification import PolicyBuilder, Store, VerificationError

MAX_BUNDLES = 64  # about 250 KB each, on a memory-backed /tmp
MISSING_ISSUER = "unable to get local issuer certificate"


async def _leaf(host: str, port: int, proxy: str) -> x509.Certificate:
    """The server's certificate, read through the egress proxy without sending a request."""
    p = urlsplit(proxy)
    reader, writer = await asyncio.open_connection(p.hostname, p.port)
    try:
        auth = f"Proxy-Authorization: Basic {base64.b64encode(f'{p.username}:{p.password}'.encode()).decode()}\r\n" if p.username else ""
        writer.write(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n{auth}\r\n".encode())
        await writer.drain()
        if b" 200" not in (await reader.readuntil(b"\r\n\r\n")).split(b"\r\n", 1)[0]:
            raise ValueError("the proxy refused the connection")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname, context.verify_mode = False, ssl.CERT_NONE  # only to look at the certificate
        await writer.start_tls(context, server_hostname=host)
        return x509.load_der_x509_certificate(writer.get_extra_info("ssl_object").getpeercert(True))
    finally:
        writer.close()


def _issuer_url(cert: x509.Certificate) -> str | None:
    try:
        access = cert.extensions.get_extension_for_class(x509.AuthorityInformationAccess).value
    except (x509.ExtensionNotFound, ValueError):
        return None
    urls = (d.access_location.value for d in access
            if d.access_method == AuthorityInformationAccessOID.CA_ISSUERS and isinstance(d.access_location, x509.UniformResourceIdentifier))
    return next((u for u in urls if u.startswith("http://")), None)


def _certificates(data: bytes) -> list[x509.Certificate]:
    """An issuer address serves one certificate or, like Sectigo's, a PKCS #7 bundle of them (.p7c)."""
    if data.startswith(b"-----"):
        return x509.load_pem_x509_certificates(data)
    try:
        return [x509.load_der_x509_certificate(data)]
    except ValueError:
        return pkcs7.load_der_pkcs7_certificates(data)


def _verified_bundle(host: str, leaf: x509.Certificate, chain: list[x509.Certificate], folder: str) -> str:
    with open(certifi.where(), "rb") as f:
        roots = f.read()
    verifier = PolicyBuilder().store(Store(x509.load_pem_x509_certificates(roots))).time(
        datetime.now(timezone.utc)).build_server_verifier(x509.DNSName(host))
    trusted = verifier.verify(leaf, chain)  # raises VerificationError
    extra = b"".join(c.public_bytes(Encoding.PEM) for c in trusted[1:-1])
    # Named by content: hosts with the same issuer share a file, and none is removed while a request may use it.
    path = os.path.join(folder, hashlib.sha256(extra).hexdigest() + ".pem")
    if not os.path.exists(path):
        if len(os.listdir(folder)) >= MAX_BUNDLES:
            raise ValueError("too many certificate bundles")
        fd, new = tempfile.mkstemp(dir=folder)
        with os.fdopen(fd, "wb") as f:
            f.write(roots + b"\n" + extra)
        os.replace(new, path)
    return path


async def complete(url: str, proxy: str, download, folder: str) -> str | None:
    """Path of a CA bundle that lets `url` verify, or None. `download(url) -> bytes` must use the proxy."""
    p = urlsplit(url)
    if p.scheme != "https" or not p.hostname or not proxy:
        return None
    try:
        async with asyncio.timeout(10):
            leaf = await _leaf(p.hostname, p.port or 443, proxy)
            chain, cert = [], leaf
            for _ in range(3):
                if cert.issuer == cert.subject or not (issuer := _issuer_url(cert)):
                    break
                found = _certificates(await download(issuer))
                chain += found
                try:  # often the first one is all that was missing
                    return await asyncio.to_thread(_verified_bundle, p.hostname, leaf, chain, folder)
                except VerificationError:
                    cert = next((c for c in found if c.subject == cert.issuer), found[0])
            return None
    except Exception:  # any doubt at all leaves the original TLS failure in place
        return None
