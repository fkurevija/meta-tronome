"""Tests for the bounded cache (max_entries eviction)."""

from __future__ import annotations

import pytest

import app.cache as cache_mod
from app.cache import Cache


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
