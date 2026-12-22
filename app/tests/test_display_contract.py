"""Public display limits, distinct from the internal evidence retained for ranking."""

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
from fastmcp import Client

from retrieval import server
from retrieval.config import Settings
from retrieval.response_budget import bounded, cap_passages
from retrieval.service import Service


def make(tmp_path):
    svc = Service(Settings(data_dir=str(tmp_path), egress_proxy="", keenable_enabled=True, keenable_api_key="mock",
                           keenable_mode="pro", keenable_hedge_enabled=False, keenable_rescue_enabled=False,
                           wikipedia_fast_path=False))
    svc.keenable.client.post = AsyncMock(return_value=httpx.Response(200, json={"results": [
        {"url": "https://example.org/", "snippet": "The length of a blue whale can exceed 24 meters. " * 80},
        {"url": "https://example.com/", "snippet": "Background information. " * 120 +
         "\n\nBlue whale length records reach 29 metres.\n\nNote: only mature adults were measured."}]}))
    return svc


def test_total_and_page_caps_protect_a_distant_qualification():
    note = "Correction: the last count applies only\nto adults."
    claim = "Blue whale length in this table is 29 metres."
    original = {"excerpts": ["Introduction. " * 120, claim, "Unrelated details. " * 120 + "\n\n" + note]}
    query = "blue whale length"
    row = original.copy()
    cap_passages(row, 500, query)
    data = {"notice": "warning", "queries": [{"query": query, "results": [original]}]}
    trimmed = bounded(data, 1000)["queries"][0]["results"][0]
    for item, size in [(row, 500), (trimmed, 1000)]:
        text = "\n".join(item["excerpts"])
        assert len(text) <= size and claim in text and note in text
    assert len(original["excerpts"]) == 3


@pytest.mark.parametrize("fuse", [True, False])
def test_explicit_excerpt_cap_http_mcp_and_cached_default(tmp_path, monkeypatch, fuse):
    async def run():
        svc = make(tmp_path)
        monkeypatch.setattr(server, "svc", svc)
        args = {"queries": ["blue whale length", "blue whale length records"], "excerpts": True, "fuse": fuse}
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://localhost") as client:
                async def ask(**options):
                    return (await client.post("/v1/search", json={**args, **options})).json()["queries"][0]["results"]

                original = await ask()
                assert all(len(r["excerpts"][0]) > 2200 for r in original)
                explicit = await ask(excerpt_chars=2200)
                assert all(len("\n".join(r["excerpts"])) <= 2200 and r["excerpt_truncated"] for r in explicit)
                assert await ask() == original and svc.keenable.client.post.await_count == 2
            async with Client(server.mcp) as client:
                reply = await client.call_tool("web_search", dict(args, excerpt_chars=500))
                rows = reply.structured_content["queries"][0]["results"]
                assert all(0 < len("\n".join(r["excerpts"])) <= 500 for r in rows)
                late = next(r for r in rows if r["source"] == "example.com")
                assert "29 metres" in late["excerpts"][0] and "only mature adults" in late["excerpts"][0]
        finally:
            await svc.close()

    asyncio.run(run())
