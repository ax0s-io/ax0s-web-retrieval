# Contributing to ax0s-web-retrieval

Contributions are welcome. Keep changes focused, deterministic, and backed by offline tests.

## Design rules

- **Zero LLM inside the gateway.** All routing, ranking, multi-hop planning, extraction, and excerpt budgeting must stay deterministic and mechanical. Relevance judgment belongs in the calling agent, not inside this service.
- **100% self-hosted by default.** The default stack must run via `docker compose up -d` with zero API keys, zero search/scraping API fees, and no headless browser. Optional integrations (such as browser rendering or the third-party Keenable backend) must stay disabled by default and degrade cleanly to the self-hosted path.
- **Preserve the security boundary.** Every outbound fetch of a user-supplied URL must go through Smokescreen from inside the jailed `app` container, with `robots.txt` respected by default, cookies disabled, and `Host`/`Origin` and credential-guard checks intact.

## Prerequisites

- Python 3.13 and [`uv`](https://docs.astral.sh/uv/) for offline unit and fixture tests
- Docker and Docker Compose for live stack validation and network-jail verification

## Running tests and verification

Run the offline unit and fixture suite (no internet required):

```sh
cd app && uv run --frozen --with pytest==9.0.3 pytest -q tests
CHROME_TEST=1 uv run --frozen --with pytest==9.0.3 pytest -q tests/test_chrome.py  # real Chrome in Docker; after changing its image, flags or render.py
```

Start the stack locally and run the live end-to-end suite (42 cases):

```sh
docker compose up -d
python3 scripts/validate.py --base http://127.0.0.1:8890
```

Verify the Docker network jail (confirms `app` cannot reach the internet directly, RFC 1918 LAN ranges, CGNAT, metadata IPs, or the host Docker bridge):

```sh
bash scripts/check-jail.sh
```

Check multi-term SearXNG engine relevance from your deployment IP:

```sh
bash scripts/probe-searxng.sh
```

## Pull request guidelines

1. Add or update offline tests in `app/tests/` for every behavior change or bug fix. Prefer local fixtures over live internet calls in `pytest`.
2. If you change routing, caching, timeouts, or limits in `app/retrieval/config.py` or `app/retrieval/service.py`, update [`ROUTING.md`](ROUTING.md) in the same PR.
3. If you touch `compose.yaml`, `smokescreen/`, or `app/retrieval/net.py` / `urls.py`, run `scripts/check-jail.sh` and the security group in `scripts/validate.py`.
4. Keep commits and PR descriptions concise: state what changed, why, how you tested it, and any trade-offs or limits.

## License

By contributing, you agree that your contributions to `app/`, scripts, and documentation are licensed under the MIT License ([`LICENSE`](LICENSE)).
