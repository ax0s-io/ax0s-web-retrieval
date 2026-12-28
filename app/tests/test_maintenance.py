"""Hourly cache and heap maintenance, without waiting an hour or requiring glibc."""

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from courlan.hosts import get_registrable_domain
from htmldate.validators import is_valid_format
from trafilatura import meta, utils

from retrieval import content, server


def test_reclaim_memory_resets_parser_caches_before_trimming(monkeypatch):
    utils.return_printables_and_spaces("x")
    is_valid_format("%Y-%m-%d")
    get_registrable_domain("https://example.org/a")
    meta.LRU_TEST.put("article", 1)
    caches = (utils.return_printables_and_spaces, is_valid_format, get_registrable_domain)
    assert all(cache.cache_info().currsize for cache in caches)

    events = []

    def reset():
        assert content.LXML_LOCK.locked()
        meta.reset_caches()

    def collect():
        assert all(cache.cache_info().currsize == 0 for cache in caches)
        assert meta.LRU_TEST.get("article") == -1
        events.append("collect")

    def trim(pad):
        assert not content.LXML_LOCK.locked()
        events.append(("trim", pad))

    monkeypatch.setattr(server, "reset_caches", reset)
    monkeypatch.setattr(meta, "gc", SimpleNamespace(collect=collect))
    load = Mock(return_value=SimpleNamespace(malloc_trim=trim))
    monkeypatch.setattr(server.ctypes, "CDLL", load)
    server.reclaim_memory()
    load.assert_called_once_with("libc.so.6")
    assert events == ["collect", ("trim", 0)]


@pytest.mark.parametrize("libc", [OSError("no libc.so.6"), SimpleNamespace()])
def test_reclaim_memory_without_glibc_or_trim(monkeypatch, libc):
    reset = Mock()
    monkeypatch.setattr(server, "reset_caches", reset)
    monkeypatch.setattr(server.ctypes, "CDLL", Mock(side_effect=[libc]))
    server.reclaim_memory()
    reset.assert_called_once_with()


def test_purge_loop_survives_failure_and_propagates_cancellation(monkeypatch, caplog):
    calls = []
    sleeps = []
    loop_thread = threading.get_ident()

    def purge():
        calls.append(("purge", threading.get_ident()))
        if len(calls) == 1:
            raise OSError("cache busy")

    def reclaim():
        calls.append(("reclaim", threading.get_ident()))

    async def run():
        third_sleep = asyncio.Event()

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) < 3:
                return
            third_sleep.set()
            await asyncio.get_running_loop().create_future()

        monkeypatch.setattr(server.asyncio, "sleep", fake_sleep)
        monkeypatch.setattr(server, "reclaim_memory", reclaim)
        svc = SimpleNamespace(cache=SimpleNamespace(purge=purge))
        task = asyncio.create_task(server.purge_loop(svc))
        await third_sleep.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert sleeps == [3600, 3600, 3600]
    assert [name for name, _ in calls] == ["purge", "reclaim"] * 2
    assert all(thread != loop_thread for _, thread in calls)
    assert "Hourly maintenance failed: purge" in caplog.text
    assert "cache busy" in caplog.text
