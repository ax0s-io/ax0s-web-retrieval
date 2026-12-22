"""Shared SQLite cache (one file, WAL) plus in-flight request sharing.

Every agent talks to one service, so a page fetched for one agent is free for the next, and two
agents asking for the same page at the same moment share one download (SingleFlight).
"""

import asyncio
import json
import logging
import os
import sqlite3
import threading
import time
import zlib
from collections.abc import Awaitable, Callable, Hashable
from copy import deepcopy
from dataclasses import dataclass
from typing import Any


log = logging.getLogger("retrieval.cache")


class Cache:
    def __init__(self, path: str, max_mb: int, version: str = ""):
        self.version = version
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.path = path
        self.max_bytes = max_mb * 1024 * 1024
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.execute("pragma auto_vacuum=incremental")
        self.db.execute("pragma journal_mode=wal")
        self.db.execute("pragma synchronous=normal")
        self.db.execute(
            "create table if not exists kv (k text primary key, v blob not null, expires real not null, created real not null)"
        )
        self.db.execute("create index if not exists kv_created on kv(created)")
        # Evicting a page changes its number here, so that a read begun earlier can't store its older copy.
        self.evictions: dict[str, int] = {}
        self.evicted = self.floor = 0
        self.hits = 0
        self.misses = 0

    def get(self, ns: str, key: str) -> Any | None:
        with self.lock:
            row = self.db.execute("select v, expires from kv where k = ?", (f"{self.version}:{ns}:{key}",)).fetchone()
        if not row or row[1] < time.time():
            self.misses += 1
            return None
        self.hits += 1
        value = json.loads(zlib.decompress(row[0]))
        if ns == "doc" and isinstance(value, dict):
            for name, text in (value.get("variants") or {}).items():
                if text is True:
                    value["variants"][name] = value["content"]
        return value

    def present(self, ns: str, keys: list[str]) -> set[str]:
        """Return the subset of keys currently unexpired in `ns` without decompressing or counting misses."""
        if not keys:
            return set()
        prefix = f"{self.version}:{ns}:"
        full = [prefix + k for k in keys]
        placeholders = ",".join("?" for _ in full)
        now = time.time()
        with self.lock:
            rows = self.db.execute(
                f"select k from kv where k in ({placeholders}) and expires >= ?",
                (*full, now),
            ).fetchall()
        plen = len(prefix)
        return {r[0][plen:] for r in rows}

    def eviction(self, page: str) -> int:
        """Changes whenever `page` is evicted. A read takes it at the start and gives it to `set`."""
        return self.evictions.get(page, self.floor)

    def evict(self, page: str, rows: list[tuple[str, str]]) -> int:
        with self.lock:
            self.evicted += 1
            if len(self.evictions) >= 10_000:  # forget the numbers, and turn away every read under way
                self.evictions.clear()
                self.floor = self.evicted
            self.evictions[page] = self.evicted
            self._delete(rows)
            return self.evicted

    def set(self, ns: str, key: str, value: Any, ttl: float, since: tuple[str, int] | None = None) -> None:
        """`since` is (page, its eviction number when the work began); a later eviction wins."""
        if ttl <= 0:
            return
        # Only the serialized copy aliases identical text. None still means not extracted.
        if ns == "doc" and isinstance(value, dict) and value.get("variants"):
            variants = {k: True if v is not None and v == value.get("content") else v
                        for k, v in value["variants"].items()}
            value = {**value, "variants": variants}
        blob = zlib.compress(json.dumps(value, ensure_ascii=False).encode("utf-8", "surrogatepass"), 1)
        now = time.time()
        try:
            with self.lock:
                if since and self.eviction(since[0]) != since[1]:
                    return
                self.db.execute(
                    "insert or replace into kv (k, v, expires, created) values (?, ?, ?, ?)",
                    (f"{self.version}:{ns}:{key}", blob, now + ttl, now),
                )
        except sqlite3.Error as e:  # a full or read-only disk costs the cache, not the answer
            log.warning("cache write failed: %s", e)

    def delete(self, ns: str, *keys: str) -> None:
        with self.lock:
            self._delete([(ns, key) for key in keys])

    def _delete(self, rows: list[tuple[str, str]]) -> None:
        try:
            self.db.executemany("delete from kv where k = ?", [(f"{self.version}:{ns}:{key}",) for ns, key in rows])
        except sqlite3.Error as e:
            log.warning("cache delete failed: %s", e)

    def _reclaim(self, *, full: bool = False) -> None:
        # Drain the cursor: SQLite returns one row per reclaimed page. Don't wait
        # for external readers to release WAL snapshots while holding our lock.
        self.db.execute("pragma incremental_vacuum" if full else "pragma incremental_vacuum(2048)").fetchall()
        self.db.execute("pragma busy_timeout=0").fetchone()
        try:
            self.db.execute("pragma wal_checkpoint(truncate)").fetchone()
        finally:
            self.db.execute("pragma busy_timeout=5000").fetchone()

    def clear(self) -> int:
        with self.lock:
            n = self.db.execute("delete from kv").rowcount
            if n or self.db.execute("pragma freelist_count").fetchone()[0]:
                self._reclaim(full=True)
            return n

    def purge(self) -> int:
        """Drop expired rows, then the oldest rows while live data exceeds the budget."""
        with self.lock:
            n = self.db.execute("delete from kv where expires < ?", (time.time(),)).rowcount
            # Count live pages including the WAL, not free space waiting for vacuum.
            free = self.db.execute("pragma freelist_count").fetchone()[0]
            pages = self.db.execute("pragma page_count").fetchone()[0]
            if (pages - free) * self.db.execute("pragma page_size").fetchone()[0] > self.max_bytes:
                total = self.db.execute("select count(*) from kv").fetchone()[0]
                n += self.db.execute(
                    "delete from kv where k in (select k from kv order by created limit ?)", (max(1, total // 4),)
                ).rowcount
            if n or free:  # Bound each sweep unless the entire cache is empty.
                self._reclaim(full=self.db.execute("select 1 from kv limit 1").fetchone() is None)
            return n

    def stats(self) -> dict:
        with self.lock:
            rows = self.db.execute("select count(*) from kv").fetchone()[0]
        size = os.path.getsize(self.path)
        total = self.hits + self.misses
        return {
            "rows": rows,
            "code_version": self.version,
            "mb": round(size / 1048576, 1),
            "hits": self.hits,
            "misses": self.misses,
            "hit_rate": round(self.hits / total, 3) if total else None,
        }


@dataclass(slots=True)
class _Flight:
    task: asyncio.Task
    shared: bool = False


class SingleFlight:
    """Concurrent callers with the same key share one execution.

    The work runs as its own task, so a caller that disconnects doesn't cancel it for the others.
    """

    def __init__(self):
        self.inflight: dict[Hashable, _Flight] = {}

    async def do(self, key: Hashable, fn: Callable[[], Awaitable[Any]], *, copy_shared: bool = False) -> tuple[Any, bool]:
        flight = self.inflight.get(key)
        joined = flight is not None
        if not joined:
            flight = _Flight(asyncio.create_task(fn()))
            self.inflight[key] = flight

            def done(t: asyncio.Task, key=key):
                self.inflight.pop(key, None)
                if not t.cancelled():
                    t.exception()  # mark retrieved; callers still see it

            flight.task.add_done_callback(done)
        else:
            # Sticky even after cancellation: the first caller to wake must copy too.
            flight.shared = True
        value = await asyncio.shield(flight.task)
        if copy_shared and flight.shared:
            value = deepcopy(value)
        return value, joined
