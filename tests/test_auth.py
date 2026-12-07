"""Tests for the optional API-key authentication middleware on /proxy and /admin."""

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app


class _NoopLimiter:
    async def wait_and_record(self, service):
        pass

    async def record_backoff(self, service, seconds):
        pass


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "cache_path", str(tmp_path / "test.db"))
    monkeypatch.setattr(settings, "api_key", "test-key-123")
    with TestClient(app) as c:
        c.app.state.rate_limiter = _NoopLimiter()

        async def fake_forward(**kwargs):
            return httpx.Response(200, json={"ok": True})

        monkeypatch.setattr(c.app.state.upstream, "forward", fake_forward)
        yield c


def test_proxy_requires_key(client):
    assert client.get("/proxy/musicbrainz/artist?query=x").status_code == 401
    r = client.get(
        "/proxy/musicbrainz/artist?query=x",
        headers={"Authorization": "Bearer test-key-123"},
    )
    assert r.status_code == 200
    assert (
        client.get("/proxy/musicbrainz/artist?query=x", headers={"X-API-Key": "wrong"}).status_code
        == 401
    )
    assert (
        client.get(
            "/proxy/musicbrainz/artist?query=x", headers={"X-API-Key": "test-key-123"}
        ).status_code
        == 200
    )


def test_admin_requires_key(client):
    assert client.get("/admin/stats").status_code == 401
    assert (
        client.get("/admin/stats", headers={"Authorization": "Bearer test-key-123"}).status_code
        == 200
    )


def test_health_is_open(client):
    assert client.get("/health").status_code == 200


def test_no_key_allows_access(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "cache_path", str(tmp_path / "test.db"))
    monkeypatch.setattr(settings, "api_key", None)
    with TestClient(app) as c:
        # With no key configured, /admin/stats must be allowed (no 401).
        assert c.get("/admin/stats").status_code == 200
