"""Regression tests for upstream redirect handling.

The proxy must not let an upstream response redirect it to an arbitrary origin.
That would be an SSRF primitive, and it could replay upstream credentials to a
different host.
"""

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.upstream import UpstreamClient, UpstreamRedirectBlocked

TOKEN_VAR = "META_TRONOME_TEST_UPSTREAM_TOKEN"
TOKEN = "secret-upstream-token"


def _use_musicbrainz(monkeypatch, base_url: str) -> None:
    svc = settings.services["musicbrainz"]
    monkeypatch.setattr(svc, "base_url", base_url)
    monkeypatch.setattr(svc, "auth_env_var", TOKEN_VAR)
    monkeypatch.setattr(svc, "auth_header", "Authorization")
    monkeypatch.setattr(svc, "auth_query_param", None)
    monkeypatch.setenv(TOKEN_VAR, TOKEN)


def _client_with(handler) -> UpstreamClient:
    client = UpstreamClient()
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return client


async def test_blocks_cross_origin_redirect(monkeypatch) -> None:
    """A redirect to another host is blocked before the next hop."""
    _use_musicbrainz(monkeypatch, "https://musicbrainz.org/ws/2")
    target_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ws/2/start":
            return httpx.Response(
                302,
                headers={"location": "https://evil.example/secret"},
            )
        if request.url.path == "/secret":
            target_requests.append(request)
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    client = _client_with(handler)
    try:
        with pytest.raises(UpstreamRedirectBlocked, match="different origin"):
            await client.forward("musicbrainz", "GET", "/start")
        assert target_requests == []
    finally:
        await client.close()


async def test_follows_same_origin_redirect_with_auth(monkeypatch) -> None:
    """Legitimate same-origin redirects still work and keep auth headers."""
    _use_musicbrainz(monkeypatch, "https://musicbrainz.org/ws/2")
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ws/2/start":
            return httpx.Response(302, headers={"location": "/ws/2/other"})
        if request.url.path == "/ws/2/other":
            captured["authorization"] = request.headers.get("authorization", "")
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    client = _client_with(handler)
    try:
        response = await client.forward("musicbrainz", "GET", "/start")
        assert response.status_code == 200
        assert response.json() == {"ok": True}
        assert captured["authorization"] == TOKEN
    finally:
        await client.close()


async def test_redirect_loop_is_bounded(monkeypatch) -> None:
    _use_musicbrainz(monkeypatch, "https://musicbrainz.org/ws/2")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "/ws/2/start"})

    client = _client_with(handler)
    try:
        with pytest.raises(UpstreamRedirectBlocked, match="too many"):
            await client.forward("musicbrainz", "GET", "/start")
    finally:
        await client.close()


async def test_forward_url_blocks_cross_origin_redirect(monkeypatch) -> None:
    """The transparent path uses the same guard as the reverse proxy."""
    _use_musicbrainz(monkeypatch, "https://musicbrainz.org/ws/2")
    target_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ws/2/start":
            return httpx.Response(
                302,
                headers={"location": "https://evil.example/secret"},
            )
        if request.url.path == "/secret":
            target_requests.append(request)
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    client = _client_with(handler)
    try:
        with pytest.raises(UpstreamRedirectBlocked, match="different origin"):
            await client.forward_url(
                "https://musicbrainz.org/ws/2/start",
                "GET",
                service_config=settings.services["musicbrainz"],
            )
        assert target_requests == []
    finally:
        await client.close()


def test_proxy_returns_502_on_cross_origin_redirect(tmp_path, monkeypatch) -> None:
    """The HTTP layer surfaces blocked redirects instead of following them."""
    monkeypatch.setattr(settings, "cache_path", str(tmp_path / "test.db"))
    monkeypatch.setattr(settings, "api_key", None)
    svc = settings.services["musicbrainz"]
    monkeypatch.setattr(svc, "base_url", "https://musicbrainz.org/ws/2")
    monkeypatch.setattr(svc, "auth_env_var", None)
    monkeypatch.setattr(svc, "auth_header", None)
    monkeypatch.setattr(svc, "auth_query_param", None)

    target_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ws/2/start":
            return httpx.Response(
                302,
                headers={"location": "https://evil.example/secret"},
            )
        if request.url.path == "/secret":
            target_requests.append(request)
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    with TestClient(app) as client:
        client.app.state.upstream._client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        )
        response = client.get("/proxy/musicbrainz/start")
        assert response.status_code == 502
        assert target_requests == []
