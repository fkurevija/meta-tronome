"""Tests for per-service upstream authentication wiring (env -> request header)."""

from __future__ import annotations

import httpx
import pytest

from app.config import Settings, settings
from app.upstream import UpstreamClient


def test_auth_config_from_env(monkeypatch):
    monkeypatch.setenv("DISCOGS_AUTH_TOKEN", "discogs-tok")
    monkeypatch.setenv("DISCOGS_AUTH_HEADER", "X-API-Key")
    s = Settings.from_env()
    d = s.services["discogs"]
    assert d.auth_header == "X-API-Key"
    assert d.auth_env_var == "DISCOGS_AUTH_TOKEN"


def test_auth_defaults_to_authorization_header(monkeypatch):
    monkeypatch.setenv("LRCLIB_AUTH_TOKEN", "lrclib-tok")
    s = Settings.from_env()
    svc = s.services["lrclib"]
    assert svc.auth_header == "Authorization"
    assert svc.auth_env_var == "LRCLIB_AUTH_TOKEN"


def test_no_auth_when_token_unset(monkeypatch):
    monkeypatch.delenv("MUSICBRAINZ_AUTH_TOKEN", raising=False)
    s = Settings.from_env()
    mb = s.services["musicbrainz"]
    assert mb.auth_header is None
    assert mb.auth_env_var is None


def _make_capture_client(captured: dict) -> UpstreamClient:
    client = UpstreamClient()

    def handler(request):
        captured["headers"] = dict(request.headers)
        return httpx.Response(200, json={"ok": True})

    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return client


@pytest.mark.asyncio
async def test_forward_injects_auth_header(monkeypatch):
    monkeypatch.setenv("TEST_API_TOKEN", "s3cr3t")
    svc = settings.services["musicbrainz"]
    monkeypatch.setattr(svc, "auth_header", "Authorization")
    monkeypatch.setattr(svc, "auth_env_var", "TEST_API_TOKEN")
    captured: dict = {}
    client = _make_capture_client(captured)
    try:
        await client.forward("musicbrainz", "GET", "artist")
        assert captured["headers"].get("authorization") == "s3cr3t"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_forward_omits_auth_without_token(monkeypatch):
    monkeypatch.delenv("TEST_API_TOKEN", raising=False)
    svc = settings.services["musicbrainz"]
    monkeypatch.setattr(svc, "auth_header", "Authorization")
    monkeypatch.setattr(svc, "auth_env_var", "TEST_API_TOKEN")
    captured: dict = {}
    client = _make_capture_client(captured)
    try:
        await client.forward("musicbrainz", "GET", "artist")
        assert "authorization" not in {k.lower() for k in captured["headers"]}
    finally:
        await client.close()