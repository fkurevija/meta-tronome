"""Tests for query-param upstream auth (e.g. AcoustID api_key)."""

from __future__ import annotations

import httpx
import pytest

from app.config import Settings, settings
from app.upstream import UpstreamClient


def test_query_param_auth_config_from_env(monkeypatch):
    monkeypatch.setenv("ACOUSTID_AUTH_TOKEN", "key123")
    monkeypatch.setenv("ACOUSTID_AUTH_QUERY_PARAM", "api_key")
    s = Settings.from_env()
    svc = s.services["acoustid"]
    assert svc.auth_env_var == "ACOUSTID_AUTH_TOKEN"
    assert svc.auth_query_param == "api_key"
    assert svc.auth_header is None


def test_query_param_only_active_with_token(monkeypatch):
    monkeypatch.delenv("ACOUSTID_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("ACOUSTID_AUTH_QUERY_PARAM", "api_key")
    s = Settings.from_env()
    svc = s.services["acoustid"]
    assert svc.auth_env_var is None
    assert svc.auth_query_param is None


def _make_capture_client(captured: dict) -> UpstreamClient:
    client = UpstreamClient()

    def handler(request):
        captured["url"] = str(request.url)
        captured["params"] = dict(request.url.params)
        return httpx.Response(200, json={"ok": True})

    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return client


@pytest.mark.asyncio
async def test_forward_injects_query_param_and_preserves_others(monkeypatch):
    monkeypatch.setenv("TEST_API_KEY", "key123")
    svc = settings.services["musicbrainz"]
    monkeypatch.setattr(svc, "auth_env_var", "TEST_API_KEY")
    monkeypatch.setattr(svc, "auth_query_param", "api_key")
    monkeypatch.setattr(svc, "auth_header", None)
    captured: dict = {}
    client = _make_capture_client(captured)
    try:
        await client.forward("musicbrainz", "GET", "lookup", params={"method": "lookup"})
        assert captured["params"].get("api_key") == "key123"
        assert captured["params"].get("method") == "lookup"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_forward_omits_query_param_without_token(monkeypatch):
    monkeypatch.delenv("TEST_API_KEY", raising=False)
    svc = settings.services["musicbrainz"]
    monkeypatch.setattr(svc, "auth_env_var", "TEST_API_KEY")
    monkeypatch.setattr(svc, "auth_query_param", "api_key")
    captured: dict = {}
    client = _make_capture_client(captured)
    try:
        await client.forward("musicbrainz", "GET", "lookup", params={"method": "lookup"})
        assert "api_key" not in captured["url"]
        assert "method=lookup" in captured["url"]
    finally:
        await client.close()