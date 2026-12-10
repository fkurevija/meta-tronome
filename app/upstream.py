"""Upstream HTTP client for metadata services."""

from __future__ import annotations

import os
from typing import Any

import httpx

from .config import ServiceConfig, settings

MAX_UPSTREAM_REDIRECTS = 3
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


class UpstreamRedirectBlocked(httpx.RequestError):
    """Raised when an upstream redirect would leave the configured origin."""


class UpstreamClient:
    """Async client that forwards requests to configured upstream services."""

    def __init__(self, timeout: float = 15.0) -> None:
        # Redirects are handled manually below. Following them blindly would let
        # an upstream response proxy traffic to an arbitrary host (SSRF); also
        # never let the client decide to follow a cross-origin redirect.
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout),
            follow_redirects=False,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def _request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None,
        json_body: dict[str, Any] | None,
        data: Any,
        headers: dict[str, str],
    ) -> httpx.Response:
        """Request an upstream URL, following only same-origin redirects.

        Cross-origin redirects are rejected before the next hop. This keeps
        upstream auth from being replayed elsewhere and prevents an upstream
        response from being used as an SSRF proxy into internal networks.
        """
        current_method = method
        current_url = httpx.URL(url)
        current_params = params
        current_json = json_body
        current_data = data

        for _ in range(MAX_UPSTREAM_REDIRECTS + 1):
            response = await self._client.request(
                current_method,
                current_url,
                params=current_params,
                json=current_json,
                data=current_data,
                headers=headers,
                follow_redirects=False,
            )
            if response.status_code not in _REDIRECT_STATUSES:
                return response

            location = response.headers.get("location")
            if not location:
                return response

            next_url = response.request.url.join(location)
            current = response.request.url
            if (next_url.scheme, next_url.host, next_url.port) != (
                current.scheme,
                current.host,
                current.port,
            ):
                raise UpstreamRedirectBlocked("upstream redirect to a different origin was blocked")

            # Match browser behavior for redirect statuses that change the
            # method/body; 307/308 preserve them.
            if response.status_code == 303 or (
                current_method in {"POST", "PATCH", "PUT"} and response.status_code in {301, 302}
            ):
                current_method = "GET"
                current_json = None
                current_data = None

            current_url = next_url
            current_params = None

        raise UpstreamRedirectBlocked("too many upstream redirects")

    def _service_config(self, service: str) -> ServiceConfig:
        return settings.services.get(service) or ServiceConfig(
            name=service,
            base_url="",
            default_rate_limit=1.0,
            default_ttl_days=90,
        )

    async def forward(
        self,
        service: str,
        method: str,
        path: str,
        params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """Forward a request to the configured upstream for ``service``.

        Returns the raw httpx.Response so the caller can inspect status
        and cache the body. The caller should handle 429 and error cases.
        """
        config = self._service_config(service)
        url = f"{config.base_url.rstrip('/')}/{path.lstrip('/')}"

        request_headers = dict(headers or {})
        # Use the requesting application's User-Agent if provided;
        # fall back to the environment-configured default.
        if "User-Agent" not in request_headers:
            request_headers["User-Agent"] = (
                os.environ.get("META_TRONOME_DEFAULT_USER_AGENT") or "MetaTronome/0.1"
            )
        if config.auth_env_var:
            token = os.environ.get(config.auth_env_var)
            if token and config.auth_query_param:
                params = {**(params or {}), config.auth_query_param: token}
            elif token and config.auth_header:
                request_headers[config.auth_header] = token

        return await self._request(
            method,
            url,
            params=params,
            json_body=json_body,
            data=data,
            headers=request_headers,
        )

    async def forward_url(
        self,
        url: str,
        method: str,
        params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        data: Any = None,
        headers: dict[str, str] | None = None,
        service_config: ServiceConfig | None = None,
    ) -> httpx.Response:
        """Forward to an explicit full URL (used by the transparent proxy, which
        re-originates to origin + the client's full path rather than the service base_url)."""
        request_headers = dict(headers or {})
        if "User-Agent" not in request_headers:
            request_headers["User-Agent"] = (
                os.environ.get("META_TRONOME_DEFAULT_USER_AGENT") or "MetaTronome/0.1"
            )
        if service_config and service_config.auth_env_var:
            token = os.environ.get(service_config.auth_env_var)
            if token and service_config.auth_query_param:
                params = {**(params or {}), service_config.auth_query_param: token}
            elif token and service_config.auth_header:
                request_headers[service_config.auth_header] = token
        return await self._request(
            method,
            url,
            params=params,
            json_body=json_body,
            data=data,
            headers=request_headers,
        )
