# Security policy

## Supported versions

| Version | Supported |
|---|---|
| `0.2.x` | Yes |
| `< 0.2.0` | No |

## Reporting a vulnerability

Do not open a public GitHub issue for security vulnerabilities. Report them privately through one of these channels:

1. **GitHub Security Advisories (preferred):** [Report a vulnerability](https://github.com/chrisblaschke/ax0s-web-retrieval/security/advisories/new)
2. **Email:** `open@ax0s.io`

Include a concise description of the issue, reproduction steps or a minimal proof of concept, and the affected version or commit hash.

We aim to acknowledge reports within 3 business days and provide a status update or fix timeline within 7 business days.

## Scope

Security reports in scope for `ax0s-web-retrieval` include:

- **SSRF and egress-jail bypasses:** reaching loopback, RFC 1918 private networks, link-local metadata (`169.254.0.0/16`), CGNAT (`100.64.0.0/10`), NAT64, or host Docker bridges directly, via HTTP redirects, via proxy-wrapped URLs, or via DNS rebinding.
- **Host and Origin check bypasses:** bypassing HTTP 421 `Host` allowlist enforcement (`ALLOWED_HOSTS`) or HTTP 403 cross-origin browser protection.
- **Credential guard bypasses:** leaking recognizable secrets or tokens through `/v1/search` or `web_search` in ways the local sensitive-query filter should block.
- **Container isolation bugs:** escaping the `jail` internal Docker network (`inhibit_ipv4: true`), exposing unintended ports, or bypassing the Smokescreen proxy path in `compose.yaml`.
- **Untrusted web content handling:** code execution or parser/extractor denial-of-service vulnerabilities triggered by crafted HTML, Markdown, JSON, CSV, or PDF responses.

Out of scope:
- Prompt injection originating inside third-party web pages (the gateway labels web content as untrusted data and does not run an LLM).
- Exposure caused by binding `gate` to a public interface without a reverse proxy, firewall, or restricted `ALLOWED_HOSTS`.
- Vulnerabilities in upstream third-party containers (`searxng/searxng`, `stripe/smokescreen`, `alpine/socat`, `chromedp/headless-shell`); report those upstream unless the issue is in how this repository configures them.
