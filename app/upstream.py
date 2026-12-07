"""Upstream HTTP client for metadata services."""

from __future__ import annotations

import os
from typing import Any

import httpx

from .config import ServiceConfig, settings


class UpstreamClient:
    """Async client that forwards requests to configured upstream services."""

    def __init__(self, timeout: float = 15.0) -> None:
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout),
            follow_redirects=True,
        )

    async def close(self) -> None:
        await self._client.aclose()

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
                os.environ.get("META_TRONOME_DEFAULT_USER_AGENT")
                or "MetaTronome/0.1"
            )
        if config.auth_env_var:
            token = os.environ.get(config.auth_env_var)
            if token and config.auth_query_param:
                params = {**(params or {}), config.auth_query_param: token}
            elif token and config.auth_header:
                request_headers[config.auth_header] = token

        return await self._client.request(
            method,
            url,
            params=params,
            json=json_body,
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
                os.environ.get("META_TRONOME_DEFAULT_USER_AGENT")
                or "MetaTronome/0.1"
            )
        if service_config and service_config.auth_env_var:
            token = os.environ.get(service_config.auth_env_var)
            if token and service_config.auth_query_param:
                params = {**(params or {}), service_config.auth_query_param: token}
            elif token and service_config.auth_header:
                request_headers[service_config.auth_header] = token
        return await self._client.request(
            method,
            url,
            params=params,
            json=json_body,
            data=data,
            headers=request_headers,
        )
