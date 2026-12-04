"""Tests for meta-tronome."""

from __future__ import annotations

import time

import pytest

from app.cache import Cache
from app.config import settings
from app.main import make_query_key
from app.rate_limiter import RateLimiter


@pytest.fixture
async def cache(tmp_path):
    """Create a cache connected to a temporary file."""
    cache = Cache(str(tmp_path / "test.db"))
    await cache.connect()
    yield cache
    await cache.close()


class TestQueryKey:
    def test_deterministic(self):
        key1 = make_query_key("GET", "/path", params={"a": "1", "b": "2"})
        key2 = make_query_key("GET", "/path", params={"a": "1", "b": "2"})
        assert key1 == key2

    def test_sorts_params(self):
        key1 = make_query_key("GET", "/p", params={"a": "1", "b": "2"})
        key2 = make_query_key("GET", "/p", params={"b": "2", "a": "1"})
        assert key1 == key2

    def test_different_params_differ(self):
        key1 = make_query_key("GET", "/p", params={"a": "1"})
        key2 = make_query_key("GET", "/p", params={"a": "2"})
        assert key1 != key2

    def test_method_matters(self):
        key1 = make_query_key("GET", "/p")
        key2 = make_query_key("POST", "/p")
        assert key1 != key2

    def test_case_insensitive_params(self):
        key1 = make_query_key("GET", "/p", params={"a": "ABC"})
        key2 = make_query_key("GET", "/p", params={"a": "abc"})
        assert key1 == key2

    def test_sha256_length(self):
        key = make_query_key("GET", "/p")
        assert len(key) == 64


class TestCache:
    @pytest.mark.asyncio
    async def test_put_and_get(self, cache):
        await cache.put("musicbrainz", "test-key", {"result": "data"}, ttl_days=1)
        result = await cache.get("musicbrainz", "test-key")
        assert result == {"result": "data"}

    @pytest.mark.asyncio
    async def test_miss(self, cache):
        result = await cache.get("musicbrainz", "nonexistent")
        assert result is None

    @pytest.mark.asyncio
    async def test_expiry(self, cache):
        await cache.put("musicbrainz", "test-key", {"data": 1}, ttl_days=0)
        # Manually expire it by updating the timestamp
        import time

        conn = cache._require()
        await conn.execute(
            "UPDATE lookup SET expires_at = ? WHERE query_key = ?",
            (int(time.time()) - 1, "test-key"),
        )
        await conn.commit()
        result = await cache.get("musicbrainz", "test-key")
        assert result is None

    @pytest.mark.asyncio
    async def test_replace(self, cache):
        await cache.put("s", "k", {"v": 1}, ttl_days=1)
        await cache.put("s", "k", {"v": 2}, ttl_days=1)
        result = await cache.get("s", "k")
        assert result == {"v": 2}

    @pytest.mark.asyncio
    async def test_prune(self, cache):
        await cache.put("s", "old", {"v": 1}, ttl_days=0)
        await cache.put("s", "new", {"v": 2}, ttl_days=1)
        deleted = await cache.prune()
        assert deleted == 1
        assert await cache.get("s", "old") is None
        assert await cache.get("s", "new") is not None

    @pytest.mark.asyncio
    async def test_stats(self, cache):
        await cache.put("s", "k1", {"v": 1}, ttl_days=1)
        await cache.put("s", "k2", {"v": 2}, ttl_days=1)
        stats = await cache.stats()
        assert stats["total"] == 2
        assert stats["expired"] == 0


class TestRateLimiter:
    @pytest.mark.asyncio
    async def test_initial_no_wait(self, cache):
        limiter = RateLimiter(cache)
        start = time.monotonic()
        await limiter.wait_and_record("musicbrainz")
        elapsed = time.monotonic() - start
        assert elapsed < 0.5

    @pytest.mark.asyncio
    async def test_records_time(self, cache):
        limiter = RateLimiter(cache)
        await limiter.wait_and_record("musicbrainz")
        service_cfg = settings.services["musicbrainz"]
        next_at = limiter.next_allowed_at("musicbrainz")
        now = time.monotonic()
        assert next_at > now
        assert next_at - now <= service_cfg.default_rate_limit + 0.5

    @pytest.mark.asyncio
    async def test_backoff(self, cache):
        limiter = RateLimiter(cache)
        await limiter.wait_and_record("musicbrainz")
        limiter.record_backoff("musicbrainz", 100.0)
        next_at = limiter.next_allowed_at("musicbrainz")
        now = time.monotonic()
        assert next_at - now > 90.0


class TestConfig:
    def test_default_services(self):
        expected = {"musicbrainz", "discogs", "acoustid", "itunes", "lrclib", "shazam"}
        assert expected.issubset(set(settings.services.keys()))

    def test_service_defaults(self):
        mb = settings.services["musicbrainz"]
        assert mb.default_rate_limit == 1.1
        assert mb.default_ttl_days == 90
