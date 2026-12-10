"""Tests for meta-tronome."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.cache import Cache
from app.config import Settings, settings
from app.main import app, make_query_key
from app.rate_limiter import RateLimiter
from app.upstream import UpstreamClient

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
async def cache(tmp_path):
    """Create a cache connected to a temporary file."""
    cache = Cache(str(tmp_path / "test.db"))
    await cache.connect()
    yield cache
    await cache.close()


@pytest.fixture
async def limiter(cache, tmp_path):
    """Create a rate limiter sharing the cache's database."""
    return RateLimiter(cache, lock_dir=str(tmp_path / "locks"))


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

    def test_case_sensitive_params_differ(self):
        key1 = make_query_key("GET", "/p", params={"a": "ABC"})
        key2 = make_query_key("GET", "/p", params={"a": "abc"})
        assert key1 != key2

    def test_whitespace_sensitive_params_differ(self):
        key1 = make_query_key("GET", "/p", params={"a": " a"})
        key2 = make_query_key("GET", "/p", params={"a": "a"})
        assert key1 != key2

    def test_trailing_slash_matters(self):
        key1 = make_query_key("GET", "/p/")
        key2 = make_query_key("GET", "/p")
        assert key1 != key2

    def test_case_sensitive_body_differs(self):
        key1 = make_query_key("POST", "/p", json_body={"q": "ABC"})
        key2 = make_query_key("POST", "/p", json_body={"q": "abc"})
        assert key1 != key2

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
        # ttl_days=0 expires immediately (expires_at == now, check is strict >)
        await cache.put("musicbrainz", "test-key", {"data": 1}, ttl_days=0)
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


class TestWALMode:
    @pytest.mark.asyncio
    async def test_wal_enabled(self, cache):
        """Cache must use WAL journal mode as documented in DESIGN.md."""
        mode = await cache.get_journal_mode()
        assert mode == "wal"


class TestRateLimiter:
    @pytest.mark.asyncio
    async def test_initial_no_wait(self, limiter):
        start = time.monotonic()
        await limiter.wait_and_record("musicbrainz")
        elapsed = time.monotonic() - start
        assert elapsed < 0.5

    @pytest.mark.asyncio
    async def test_shared_state_across_instances(self, cache, tmp_path):
        """Two limiter instances sharing the DB must share rate-limit state.

        Regression test for the per-process in-memory dict: the old code
        stored ``_last_request`` per instance, so limiter2 would not see
        limiter1's backoff.
        """
        limiter1 = RateLimiter(cache, lock_dir=str(tmp_path / "locks1"))
        limiter2 = RateLimiter(cache, lock_dir=str(tmp_path / "locks2"))
        await limiter1.record_backoff("musicbrainz", 100.0)
        next_at = await limiter2.next_allowed_at("musicbrainz")
        now = time.time()
        # limiter2 must see limiter1's 100s backoff
        assert next_at - now > 90.0

    @pytest.mark.asyncio
    async def test_backoff(self, limiter):
        await limiter.wait_and_record("musicbrainz")
        await limiter.record_backoff("musicbrainz", 100.0)
        next_at = await limiter.next_allowed_at("musicbrainz")
        now = time.time()
        assert next_at - now > 90.0

    @pytest.mark.asyncio
    async def test_clock_injection(self, cache, tmp_path):
        """A fake clock should make rate limiting deterministic."""
        fake_now = [1000.0]
        limiter = RateLimiter(
            cache,
            lock_dir=str(tmp_path / "locks"),
            clock=lambda: fake_now[0],
        )
        await limiter.wait_and_record("musicbrainz")
        # Advance the fake clock past the interval
        fake_now[0] += 2.0
        # Next acquire should not sleep
        start = time.monotonic()
        await limiter.wait_and_record("musicbrainz")
        elapsed = time.monotonic() - start
        assert elapsed < 0.1

    @pytest.mark.asyncio
    async def test_acoustid_interval(self, limiter):
        """AcoustID should have the shortest default interval (0.4s)."""
        await limiter.wait_and_record("acoustid")
        # Immediately re-acquire should wait ~0.4s
        start = time.monotonic()
        await limiter.wait_and_record("acoustid")
        elapsed = time.monotonic() - start
        assert 0.3 <= elapsed <= 0.6


class TestRateLimiterCrossProcess:
    """Subprocess tests prove true cross-process coordination."""

    @staticmethod
    def _worker_code(db_path: str, service: str) -> str:
        return (
            "import asyncio, sys, time\n"
            f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
            "from app.cache import Cache\n"
            "from app.rate_limiter import RateLimiter\n"
            "async def main():\n"
            f"    cache = Cache({db_path!r})\n"
            "    await cache.connect()\n"
            "    limiter = RateLimiter(cache)\n"
            f"    await limiter.wait_and_record({service!r})\n"
            "    print(time.time())\n"
            "    await cache.close()\n"
            "asyncio.run(main())\n"
        )

    def test_cross_process_coordination(self, tmp_path):
        """Two processes must serialize on the same service's rate limit."""
        db_path = str(tmp_path / "test.db")
        service = "acoustid"  # 0.4s interval keeps the test fast

        async def init():
            cache = Cache(db_path)
            await cache.connect()
            await cache.close()

        asyncio.run(init())

        code = self._worker_code(db_path, service)
        # Start two workers concurrently
        p1 = subprocess.Popen(
            [sys.executable, "-c", code],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        time.sleep(0.1)  # Stagger start slightly
        p2 = subprocess.Popen(
            [sys.executable, "-c", code],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        out1, err1 = p1.communicate(timeout=15)
        out2, err2 = p2.communicate(timeout=15)
        if p1.returncode != 0 or p2.returncode != 0:
            pytest.fail(f"Worker failed: p1={err1} p2={err2}")

        t1 = float(out1.strip())
        t2 = float(out2.strip())
        # The second acquisition must be at least the interval after the first
        assert abs(t2 - t1) >= 0.35, (
            f"Cross-process rate limit not enforced: "
            f"t1={t1:.3f} t2={t2:.3f} gap={abs(t2 - t1):.3f}s"
        )
        # Upper bound guards against a trivially-passing run where the two
        # workers did not overlap (second started after the first finished).
        assert abs(t2 - t1) <= 5.0, (
            f"Workers did not overlap (gap {abs(t2 - t1):.3f}s too large); "
            f"test did not exercise coordination: t1={t1:.3f} t2={t2:.3f}"
        )


class TestProxyEndpoints:
    @pytest.fixture
    def client(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "cache_path", str(tmp_path / "test.db"))
        with TestClient(app) as c:
            # No-op rate limiter so proxy tests are fast and focused on proxy logic
            class NoopLimiter:
                async def wait_and_record(self, service):
                    pass

                async def record_backoff(self, service, seconds):
                    pass

            c.app.state.rate_limiter = NoopLimiter()
            yield c

    def test_unknown_service(self, client):
        response = client.get("/proxy/unknown/path")
        assert response.status_code == 404
        assert "Unknown service" in response.json()["error"]

    def test_cache_hit(self, client, monkeypatch):
        call_count = {"n": 0}

        async def fake_forward(**kwargs):
            call_count["n"] += 1
            return httpx.Response(200, json={"result": "data"})

        monkeypatch.setattr(client.app.state.upstream, "forward", fake_forward)

        r1 = client.get("/proxy/musicbrainz/artist?query=test")
        assert r1.status_code == 200
        assert r1.json() == {"result": "data"}

        r2 = client.get("/proxy/musicbrainz/artist?query=test")
        assert r2.status_code == 200
        assert r2.json() == {"result": "data"}
        assert call_count["n"] == 1  # Only one upstream call

    def test_user_agent_passthrough(self, client, monkeypatch):
        captured = {}

        async def fake_forward(**kwargs):
            captured.update(kwargs.get("headers") or {})
            return httpx.Response(200, json={"ok": True})

        monkeypatch.setattr(client.app.state.upstream, "forward", fake_forward)

        client.get(
            "/proxy/musicbrainz/artist?query=test",
            headers={"User-Agent": "Blissful/2.0 (test)"},
        )
        assert captured.get("User-Agent") == "Blissful/2.0 (test)"

    def test_429_handling(self, client, monkeypatch):
        async def fake_forward_429(**kwargs):
            return httpx.Response(429, headers={"Retry-After": "30"})

        monkeypatch.setattr(client.app.state.upstream, "forward", fake_forward_429)

        response = client.get("/proxy/musicbrainz/artist?query=test")
        assert response.status_code == 429
        assert response.headers.get("Retry-After") == "30"
        assert response.json()["error"] == "upstream_rate_limited"

    def test_rejection_counters_and_log(self, client, monkeypatch, caplog):
        """Rejections are counted per reason and logged with upstream details."""
        import logging as _logging

        async def fake_429(**kwargs):
            return httpx.Response(429, headers={"Retry-After": "5"}, text="slow down")

        async def fake_503(**kwargs):
            return httpx.Response(503, text="upstream boom")

        async def fake_connerror(**kwargs):
            raise httpx.ConnectError("boom", request=httpx.Request("GET", "https://example.com"))

        async def no_sleep(_delay):
            pass

        monkeypatch.setattr("asyncio.sleep", no_sleep)

        # 429 -> upstream_rate_limited
        monkeypatch.setattr(client.app.state.upstream, "forward", fake_429)
        assert client.get("/proxy/musicbrainz/artist?query=rl429").status_code == 429

        # 5xx (retries exhausted) -> upstream_503, logged with upstream body
        monkeypatch.setattr(client.app.state.upstream, "forward", fake_503)
        with caplog.at_level(_logging.WARNING):
            r = client.get("/proxy/musicbrainz/artist?query=rl503")
        assert r.status_code == 503
        assert "reason=upstream_503" in caplog.text
        assert "status=503" in caplog.text
        assert "upstream boom" in caplog.text

        # Request failure -> upstream_request_failed
        monkeypatch.setattr(client.app.state.upstream, "forward", fake_connerror)
        assert client.get("/proxy/musicbrainz/artist?query=rlerr").status_code == 502

        rejections = client.get("/admin/stats").json()["rejections"]
        assert rejections["upstream_rate_limited"] == 1
        assert rejections["upstream_503"] == 1
        assert rejections["upstream_request_failed"] == 1

    def test_post_proxy(self, client, monkeypatch):
        async def fake_forward(**kwargs):
            assert kwargs["method"] == "POST"
            return httpx.Response(200, json={"posted": True})

        monkeypatch.setattr(client.app.state.upstream, "forward", fake_forward)

        response = client.post(
            "/proxy/discogs/database/search",
            json={"q": "radiohead"},
        )
        assert response.status_code == 200
        assert response.json()["posted"] is True

    def test_post_rejects_non_object_json(self, client):
        response = client.post(
            "/proxy/discogs/database/search",
            json=[1, 2, 3],
        )
        assert response.status_code == 400
        assert response.json()["error"] == "invalid_json_body"

    def test_post_rejects_oversized_body(self, client, monkeypatch):
        monkeypatch.setattr("app.main.MAX_POST_BODY_BYTES", 64)
        response = client.post(
            "/proxy/discogs/database/search",
            content=b"x" * 100,
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 413
        assert response.json()["error"] == "payload_too_large"

    def test_health_check(self, client):
        response = client.get("/health")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}

    def test_stats_includes_metrics(self, client):
        response = client.get("/admin/stats")
        assert response.status_code == 200
        data = response.json()
        # Cache stats
        assert "total" in data
        assert "expired" in data
        # New metrics
        assert "cache_hits" in data
        assert "cache_misses" in data
        assert "hit_rate" in data
        assert "upstream_errors" in data
        assert "retries" in data

    def test_retry_on_transient_5xx(self, client, monkeypatch):
        """A transient 5xx should be retried and succeed."""
        calls = {"n": 0}

        async def flaky_forward(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(503)
            return httpx.Response(200, json={"recovered": True})

        async def no_sleep(_delay):
            pass

        monkeypatch.setattr(client.app.state.upstream, "forward", flaky_forward)
        # Skip the retry backoff sleeps to keep the test fast
        monkeypatch.setattr("asyncio.sleep", no_sleep)

        response = client.get("/proxy/musicbrainz/artist?query=retry-test")
        assert response.status_code == 200
        assert response.json()["recovered"] is True
        assert calls["n"] == 2

    def test_retry_rate_limits_each_attempt(self, client, monkeypatch):
        """Each retry attempt re-applies the rate limit (wait_and_record per attempt)."""
        upstream_calls = {"n": 0}
        rate_limit_calls = {"n": 0}

        class RecordingLimiter:
            async def wait_and_record(self, service):
                rate_limit_calls["n"] += 1

            async def record_backoff(self, service, seconds):
                pass

        client.app.state.rate_limiter = RecordingLimiter()

        async def flaky_forward(**kwargs):
            upstream_calls["n"] += 1
            if upstream_calls["n"] <= 2:
                return httpx.Response(503)
            return httpx.Response(200, json={"ok": True})

        async def no_sleep(_delay):
            pass

        monkeypatch.setattr(client.app.state.upstream, "forward", flaky_forward)
        # Skip the retry backoff sleeps to keep the test fast
        monkeypatch.setattr("asyncio.sleep", no_sleep)

        response = client.get("/proxy/musicbrainz/artist?query=rl-test")
        assert response.status_code == 200
        # 3 attempts (2 failures + 1 success) => rate limit enforced before each
        assert upstream_calls["n"] == 3
        assert rate_limit_calls["n"] == 3


class TestConfigOverrides:
    def test_env_overrides(self, monkeypatch):
        monkeypatch.setenv("MUSICBRAINZ_BASE_URL", "https://example.com/mb")
        monkeypatch.setenv("RATE_LIMIT_MUSICBRAINZ", "2.5")
        monkeypatch.setenv("CACHE_TTL_MUSICBRAINZ", "123")
        s = Settings.from_env()
        mb = s.services["musicbrainz"]
        assert mb.base_url == "https://example.com/mb"
        assert mb.default_rate_limit == 2.5
        assert mb.default_ttl_days == 123

    def test_defaults(self):
        s = Settings.from_env()
        mb = s.services["musicbrainz"]
        assert mb.base_url == "https://musicbrainz.org/ws/2"
        assert mb.default_rate_limit == 1.1
        assert mb.default_ttl_days == 90

    def test_api_key_minimum_length(self, monkeypatch):
        monkeypatch.delenv("META_TRONOME_API_KEY", raising=False)
        with pytest.raises(ValueError, match="at least 32"):
            Settings(api_key="***")

    def test_api_key_accepts_long_value(self, monkeypatch):
        monkeypatch.delenv("META_TRONOME_API_KEY", raising=False)
        s = Settings(api_key="x" * 64)
        assert len(s.api_key) == 64


class TestUpstreamClient:
    @pytest.mark.asyncio
    async def test_forward_builds_url_and_uses_ua(self):
        """UpstreamClient builds the correct URL and forwards the User-Agent."""
        client = UpstreamClient()
        captured = {}

        def handler(request):
            captured["url"] = str(request.url)
            captured["headers"] = dict(request.headers)
            return httpx.Response(200, json={"ok": True})

        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            response = await client.forward(
                "musicbrainz",
                "GET",
                "artist",
                params={"query": "test"},
                headers={"User-Agent": "Blissful/2.0 (test)"},
            )
            assert response.status_code == 200
            assert "musicbrainz.org/ws/2/artist" in captured["url"]
            assert captured["headers"].get("user-agent") == "Blissful/2.0 (test)"
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_forward_uses_env_default_ua(self, monkeypatch):
        """When no User-Agent is sent, the env default is used."""
        monkeypatch.setenv("META_TRONOME_DEFAULT_USER_AGENT", "TestDefault/1.0")
        client = UpstreamClient()
        captured = {}

        def handler(request):
            captured["headers"] = dict(request.headers)
            return httpx.Response(200, json={"ok": True})

        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            await client.forward("musicbrainz", "GET", "artist")
            assert captured["headers"].get("user-agent") == "TestDefault/1.0"
        finally:
            await client.close()
