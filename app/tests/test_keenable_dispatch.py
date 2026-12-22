"""Count actual attempted sends even when a hedge is cancelled or a route fails."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from retrieval import keenable
from retrieval.config import Settings
from retrieval.service import Service


def make(tmp_path, **kwargs):
    return Service(Settings(data_dir=str(tmp_path), egress_proxy="", keenable_enabled=True,
                            keenable_api_key="mock-not-for-stats", keenable_mode="pro", **kwargs))


SUCCESS = httpx.Response(200, json={"results": [{"url": "https://example.org/", "snippet": "Report " * 50}]},
                         headers={"X-RateLimit-Remaining": "23", "X-RateLimit-Reset": "2027-01-01T00:00:00Z"})


@pytest.mark.parametrize("recover", [True, False])
def test_headerless_rate_limit(tmp_path, recover):
    async def run():
        svc = make(tmp_path, keenable_hedge_enabled=False, keenable_rescue_enabled=False)
        engine = svc.keenable
        engine.client.post = AsyncMock(side_effect=[httpx.Response(429), SUCCESS if recover else httpx.Response(429), SUCCESS])
        try:
            rows, errors = await engine.search("not-for-stats")
            assert bool(rows) == recover and bool(errors) != recover
            assert engine.client.post.await_count == 2 and engine.available == recover
            stats = svc.stats()["keenable_requests"]
            assert "not-for-stats" not in json.dumps(stats)
            assert stats["dispatched"] == 2 and stats["by_purpose"] == {"primary": 1, "retry": 1}
            if recover:
                assert stats["by_status"] == {"200": 1, "429": 1}
                assert stats["quota_remaining"] == 23 and stats["quota_reset_at"].startswith("2027-01-01")
            else:
                assert stats["cooldown_s"] >= 29 and stats["by_status"] == {"429": 2}
                assert await engine.search("retry") == ([], ["keenable: cooling down"])
                assert engine.client.post.await_count == 2
        finally:
            await svc.close()

    asyncio.run(run())


def test_dispatch_includes_inflight_cancelled_and_followup(tmp_path, monkeypatch):
    async def run():
        svc = make(tmp_path, keenable_rescue_enabled=False)
        monkeypatch.setattr(keenable, "HEDGE_PRO_AFTER_S", .01)

        async def post(url, *, json, **kwargs):
            if json["mode"] == "pro":
                await asyncio.Future()
            stats = svc.stats()["keenable_requests"]
            assert stats["dispatched"] == stats["in_flight"] == 2
            return SUCCESS

        svc.keenable.client.post = post
        try:
            await svc.search(["report"])
            svc.keenable.client.post = AsyncMock(side_effect=httpx.ReadTimeout("not-for-stats"))
            await svc.keenable.search("another report", mode="realtime", followup=True, allow_rescue=False)
            stats = svc.stats()
            assert stats["backends"]["keenable"]["calls"] == 1
            req = stats["keenable_requests"]
            assert req["by_purpose"] == {"primary": 1, "hedge": 1, "followup": 1}
            assert req["by_status"] == {"cancelled": 1, "200": 1, "timeout": 1}
            assert req["in_flight"] == 0 and "not-for-stats" not in json.dumps(stats)
        finally:
            await svc.close()

    asyncio.run(run())


def test_count_escalation_and_rescue(tmp_path, monkeypatch):
    async def run():
        svc = make(tmp_path)
        monkeypatch.setattr(keenable, "initial_mode", lambda *a: ("realtime", True))
        monkeypatch.setattr(keenable.routing, "needs_pro_escalation", lambda *a, **kw: True)
        monkeypatch.setattr(keenable, "_rescue", lambda *a, **kw: SimpleNamespace(query="other", mode="pro", head=1, slots=1))
        svc.keenable.client.post = AsyncMock(side_effect=[SUCCESS, SUCCESS, httpx.Response(500)])
        try:
            await svc.keenable.search("report")
            stats = svc.stats()["keenable_requests"]
            assert stats["by_purpose"] == {"primary": 1, "escalation": 1, "rescue": 1}
            assert stats["by_status"] == {"200": 2, "500": 1}
        finally:
            await svc.close()

    asyncio.run(run())
