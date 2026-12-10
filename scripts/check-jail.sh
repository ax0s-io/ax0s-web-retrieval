#!/usr/bin/env bash
# Prove the jail network has no way out except the egress proxy. Run from the repo root.
set -euo pipefail
cd "$(dirname "$0")/.."
net=$(docker compose ps -q app | xargs docker inspect --format '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}')
echo "app networks: $net"
if ip -4 addr | grep -q '172\.31\.240\.'; then echo "FAIL host has an address on the jail bridge"; exit 1; fi
echo "ok   host has no address on the jail bridge"
docker compose exec -T app python - <<'PY'
import socket, sys
bad = 0
for host, port, what in [
    ("1.1.1.1", 443, "internet, direct"),
    ("10.0.0.1", 80, "RFC 1918 LAN address"),
    ("192.168.1.1", 80, "RFC 1918 private address"),
    ("100.64.0.1", 8890, "CGNAT / overlay address"),
    ("169.254.169.254", 80, "cloud metadata address"),
    ("172.17.0.1", 22, "default docker bridge gateway"),
]:
    s = socket.socket(); s.settimeout(2)
    try:
        s.connect((host, port)); print(f"FAIL {what} ({host}:{port}) is reachable"); bad += 1
    except OSError as e:
        print(f"ok   {what} ({host}:{port}) unreachable: {e.strerror or type(e).__name__}")
    finally:
        s.close()
sys.exit(1 if bad else 0)
PY
