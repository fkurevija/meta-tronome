"""Tests for the bounded cache (max_entries eviction)."""

from __future__ import annotations

import sqlite3

import pytest

import app.cache as cache_mod
from app.cache import Cache
from app.config import Settings


class _FakeTime:
    def __init__(self) -> None:
        self.now = 1000.0

    def time(self) -> int:
        return int(self.now)


@pytest.mark.asyncio
async def test_evicts_oldest_over_cap(tmp_path, monkeypatch):
    fake = _FakeTime()
    monkeypatch.setattr(cache_mod, "time", fake)
    cache = Cache(str(tmp_path / "cap.db"), max_entries=3)
    await cache.connect()
    try:
        for i in range(10):
            fake.now += 100
            await cache.put("svc", f"k{i}", {"i": i}, ttl_days=1)
        assert (await cache.stats())["total"] == 3
        # Newest entries survive, oldest are evicted.
        assert await cache.get("svc", "k9") is not None
        assert await cache.get("svc", "k7") is not None
        assert await cache.get("svc", "k0") is None
    finally:
        await cache.close()


@pytest.mark.asyncio
async def test_no_cap_means_unlimited(tmp_path):
    cache = Cache(str(tmp_path / "nocap.db"))
    await cache.connect()
    try:
        for i in range(20):
            await cache.put("svc", f"k{i}", {"i": i}, ttl_days=1)
        assert (await cache.stats())["total"] == 20
    finally:
        await cache.close()


@pytest.mark.asyncio
async def test_byte_cap_evicts_oldest(tmp_path):
    cache = Cache(str(tmp_path / "bytes.db"), max_bytes=2500)
    await cache.connect()
    try:
        for i in range(6):
            await cache.put("svc", f"k{i}", {"pad": "x" * 1000}, ttl_days=1)
        stats = await cache.stats()
        assert stats["size_bytes"] <= 2500
        assert stats["evictions"] > 0
        assert await cache.get("svc", "k0") is None
        assert await cache.get("svc", "k5") is not None
    finally:
        await cache.close()


@pytest.mark.asyncio
async def test_stats_reports_size_and_utilization(tmp_path):
    cache = Cache(str(tmp_path / "stats.db"), max_entries=1000, max_bytes=10**9)
    await cache.connect()
    try:
        await cache.put("svc", "k", {"a": 1}, ttl_days=1)
        stats = await cache.stats()
        assert stats["total"] == 1
        assert stats["size_bytes"] > 0
        assert stats["max_bytes"] == 10**9
        assert stats["bytes_utilization"] == pytest.approx(stats["size_bytes"] / 10**9)
        assert stats["max_entries"] == 1000
        assert stats["entries_utilization"] == pytest.approx(1 / 1000)
        assert stats["evictions"] == 0
    finally:
        await cache.close()


@pytest.mark.asyncio
async def test_migration_backfills_response_bytes(tmp_path):
    # A pre-existing DB without the response_bytes column must be migrated.
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute(
        """CREATE TABLE lookup (
            service TEXT NOT NULL, query_key TEXT NOT NULL, response_json TEXT NOT NULL,
            created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
            PRIMARY KEY (service, query_key))"""
    )
    conn.execute("INSERT INTO lookup VALUES ('svc','k','{\"a\":1}',1000,9999999999)")
    conn.commit()
    conn.close()

    cache = Cache(str(db), max_entries=100)
    await cache.connect()
    try:
        conn = cache._conn
        assert conn is not None
        row = await (
            await conn.execute(
                "SELECT response_bytes FROM lookup WHERE query_key = 'k'"
            )
        ).fetchone()
        assert row["response_bytes"] == len('{"a":1}')
        assert await cache.get("svc", "k") == {"a": 1}
    finally:
        await cache.close()


def test_settings_cache_defaults(monkeypatch):
    monkeypatch.delenv("META_TRONOME_CACHE_MAX_ENTRIES", raising=False)
    monkeypatch.delenv("META_TRONOME_CACHE_MAX_BYTES", raising=False)
    s = Settings()
    assert s.cache_max_entries == 100_000
    assert s.cache_max_bytes == 1 << 30


def test_settings_zero_means_default_not_unbounded(monkeypatch):
    monkeypatch.setenv("META_TRONOME_CACHE_MAX_ENTRIES", "0")
    monkeypatch.setenv("META_TRONOME_CACHE_MAX_BYTES", "0")
    s = Settings()
    assert s.cache_max_entries == 100_000  # 0 -> default, not unbounded
    assert s.cache_max_bytes == 1 << 30


def test_settings_negative_unbounded(monkeypatch):
    monkeypatch.setenv("META_TRONOME_CACHE_MAX_ENTRIES", "-1")
    s = Settings()
    assert s.cache_max_entries is None
