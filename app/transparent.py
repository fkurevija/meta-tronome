"""Transparent HTTPS MITM proxy for music metadata services.

Terminates TLS with a local-CA multi-SAN certificate (see transparent_ca.py),
reads the plaintext HTTP request, routes the Host header to the upstream origin,
and re-originates the request with the existing cache + rate limiter — exactly
like the reverse proxy, but transparent (the app keeps real hostnames and only
trusts the local CA).

One request per connection (respond, then close). Content-Encoding is normalized
to identity (the proxy does not advertise Accept-Encoding to upstreams), which is
fine for JSON metadata. Keep-alive/chunked-response streaming and automatic
retries are follow-ups; the cached JSON path is the common case.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import ssl
from typing import Any, cast
from urllib.parse import parse_qsl, urlparse

import httpx

from .cache import Cache
from .config import Settings
from .proxy_core import Stats, _log_rejection, _response_body_preview, make_query_key
from .rate_limiter import RateLimiter
from .transparent_ca import TransparentCA
from .upstream import UpstreamClient

logger = logging.getLogger(__name__)

# Hop-by-hop + transport headers the proxy owns; never forwarded verbatim.
_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
    "accept-encoding",
}

# Only these client headers are forwarded to third-party upstreams in MITM mode.
# Everything else — including Authorization, Cookie, and any token-like headers —
# is stripped, mirroring the reverse proxy's minimal forward set. These metadata
# APIs need no per-client headers beyond content negotiation and a User-Agent.
_FORWARD_ALLOWLIST = {"accept", "accept-language", "user-agent"}


def _filter_forward_headers(headers: dict[str, str]) -> dict[str, str]:
    """Return only allowlisted headers (matched case-insensitively, lowercased)."""
    return {k.lower(): v for k, v in headers.items() if k.lower() in _FORWARD_ALLOWLIST}


_REASONS = {
    200: "OK",
    201: "Created",
    204: "No Content",
    400: "Bad Request",
    404: "Not Found",
    429: "Too Many Requests",
    500: "Internal Server Error",
    502: "Bad Gateway",
    503: "Service Unavailable",
    504: "Gateway Timeout",
}


def build_transparent_host_map(settings: Settings) -> dict[str, tuple[str, str]]:
    """Map lowercase Host -> (service, origin). Built-in services by netloc; extras from config."""
    host_map: dict[str, tuple[str, str]] = {}
    for name, svc in settings.services.items():
        parsed = urlparse(svc.base_url)
        if parsed.scheme and parsed.netloc:
            host_map[parsed.netloc.lower()] = (name, f"{parsed.scheme}://{parsed.netloc}")
    for host, origin in settings.transparent_extra_hosts.items():
        host_only = host.lower().split(":")[0]
        host_map[host_only] = (host_only, origin)
    return host_map


class TransparentProxy:
    """An asyncio TLS server that MITMs HTTPS for configured metadata hosts."""

    def __init__(
        self,
        settings: Settings,
        cache: Cache,
        limiter: RateLimiter,
        stats: Stats,
        upstream: UpstreamClient,
        host_map: dict[str, tuple[str, str]] | None = None,
    ) -> None:
        self.settings = settings
        self.cache = cache
        self.limiter = limiter
        self.stats = stats
        self.upstream = upstream
        self.host_map = host_map if host_map is not None else build_transparent_host_map(settings)
        self._ca = TransparentCA(settings.transparent_ca_dir, passphrase=settings.ca_key_passphrase)
        self._ssl_context: ssl.SSLContext | None = None
        self._server: asyncio.Server | None = None
        self._bound_port: int = 0

    @property
    def bound_port(self) -> int:
        return self._bound_port

    async def start(self) -> None:
        hosts = list(self.host_map.keys())
        self._ssl_context = self._ca.ssl_context(hosts)
        self._server = cast(
            asyncio.Server,
            await asyncio.start_server(
                self._handle_client,
                self.settings.transparent_host,
                self.settings.transparent_port,
                ssl=self._ssl_context,
            ),
        )
        self._bound_port = self._server.sockets[0].getsockname()[1]
        logger.info(
            "Transparent MITM proxy listening on %s:%d for %d host(s): %s",
            self.settings.transparent_host,
            self.bound_port,
            len(hosts),
            ", ".join(hosts),
        )

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            request = await self._read_request(reader)
            if request is None:
                return
            method, target, headers, body = request
            response = await self._proxy_request(method, target, headers, body)
            writer.write(response)
            await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        except Exception:
            logger.exception("transparent proxy handler error")
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                logger.debug("transparent proxy: error closing writer", exc_info=True)

    async def _read_request(
        self, reader: asyncio.StreamReader
    ) -> tuple[str, str, dict[str, str], bytes] | None:
        try:
            header_data = await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            return None
        except Exception:  # noqa: BLE001
            return None
        header_text = header_data[:-4].decode("latin-1")
        lines = header_text.split("\r\n")
        if len(lines) < 1:
            return None
        parts = lines[0].split()
        if len(parts) != 3:
            return None
        method, target, _version = parts
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                key, value = line.split(":", 1)
                headers[key.strip().lower()] = value.strip()
        body = b""
        if "chunked" in headers.get("transfer-encoding", "").lower():
            body = await self._read_chunked(reader)
        else:
            content_length = headers.get("content-length")
            if content_length:
                try:
                    body = await reader.readexactly(int(content_length))
                except (asyncio.IncompleteReadError, ValueError):
                    body = b""
        return method, target, headers, body

    async def _read_chunked(self, reader: asyncio.StreamReader) -> bytes:
        body = b""
        while True:
            line = await reader.readuntil(b"\r\n")
            size = int(line.strip().split(b";")[0], 16)
            if size == 0:
                # Consume trailers until the terminating blank line.
                while True:
                    trailer = await reader.readuntil(b"\r\n")
                    if trailer in (b"\r\n", b"\n"):
                        break
                break
            chunk = await reader.readexactly(size)
            await reader.readexactly(2)  # trailing CRLF
            body += chunk
        return body

    def _forward_headers(self, headers: dict[str, str]) -> dict[str, str]:
        return _filter_forward_headers(headers)

    def _response(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> bytes:
        reason = _REASONS.get(status, "OK" if 200 <= status < 300 else "Unknown")
        lines = [
            f"HTTP/1.1 {status} {reason}",
            f"Content-Type: {content_type}",
            f"Content-Length: {len(body)}",
            "Connection: close",
        ]
        for key, value in (extra_headers or {}).items():
            lines.append(f"{key}: {value}")
        return ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + body

    async def _proxy_request(
        self,
        method: str,
        target: str,
        headers: dict[str, str],
        body: bytes,
    ) -> bytes:
        # Resolve the target: origin-form "/path?query" (transparent) or absolute-form.
        origin_override: str | None = None
        if target.startswith(("http://", "https://")):
            parsed = urlparse(target)
            host = parsed.netloc.split("@")[-1].split(":")[0].lower()
            path = parsed.path or "/"
            if parsed.query:
                path = f"{path}?{parsed.query}"
            origin_override = f"{parsed.scheme}://{parsed.netloc}"
        else:
            host = headers.get("host", "").split(":")[0].lower()
            path = target or "/"

        entry = self.host_map.get(host)
        if entry is None:
            return self._response(404, b'{"error":"unknown_host"}', "application/json")
        service, origin = entry
        if origin_override is not None:
            origin = origin_override

        path_only, _, query = path.partition("?")
        params = dict(parse_qsl(query)) if query else {}
        # Pass params to forward_url so httpx handles query encoding.
        # Using path_only (without query) prevents duplication when forward_url
        # adds its own params (e.g. auth query params).

        content_type = headers.get("content-type", "")
        json_body: Any = None
        if body and "json" in content_type.lower():
            try:
                json_body = json.loads(body)
            except (json.JSONDecodeError, ValueError):
                json_body = None

        if json_body is not None:
            query_key = make_query_key(
                method, path_only, params=params, json_body=json_body, base_url=origin
            )
        elif body:
            query_key = make_query_key(
                method,
                path_only,
                params=params,
                data={"_raw": hashlib.sha256(body).hexdigest()},
                base_url=origin,
            )
        else:
            query_key = make_query_key(method, path_only, params=params, base_url=origin)

        cached = await self.cache.get(service, query_key)
        if cached is not None:
            self.stats.hits += 1
            return self._response(200, json.dumps(cached).encode("utf-8"), "application/json")
        self.stats.misses += 1

        service_cfg = self.settings.services.get(service)
        fwd_headers = self._forward_headers(headers)
        try:
            await self.limiter.wait_and_record(service)
            upstream_response = await self.upstream.forward_url(
                origin + path_only,
                method,
                params=params,
                data=body or None,
                headers=fwd_headers,
                service_config=service_cfg,
            )
        except httpx.RequestError as exc:
            _log_rejection(
                self.stats,
                service,
                method,
                path_only,
                "upstream_request_failed",
                level=logging.ERROR,
                exc=exc,
            )
            self.stats.upstream_errors += 1
            return self._response(
                502,
                json.dumps({"error": "upstream_request_failed", "detail": str(exc)}).encode(),
                "application/json",
            )

        if upstream_response.status_code == 429:
            retry_after = upstream_response.headers.get("retry-after")
            try:
                retry_seconds = float(retry_after) if retry_after else 60.0
            except ValueError:
                retry_seconds = 60.0
            await self.limiter.record_backoff(service, retry_seconds)
            _log_rejection(
                self.stats,
                service,
                method,
                path_only,
                "upstream_rate_limited",
                status_code=429,
                retry_after=retry_seconds,
                upstream_body=_response_body_preview(upstream_response),
            )
            return self._response(
                429,
                json.dumps(
                    {
                        "error": "upstream_rate_limited",
                        "detail": "Upstream returned 429",
                        "retry_after": retry_seconds,
                    }
                ).encode(),
                "application/json",
                extra_headers={"Retry-After": str(int(retry_seconds))},
            )

        if not upstream_response.is_success:
            _log_rejection(
                self.stats,
                service,
                method,
                path_only,
                f"upstream_{upstream_response.status_code}",
                level=logging.ERROR if upstream_response.status_code >= 500 else logging.WARNING,
                status_code=upstream_response.status_code,
                upstream_body=_response_body_preview(upstream_response),
            )
            self.stats.upstream_errors += 1
            return self._response(
                upstream_response.status_code,
                json.dumps(
                    {"error": "upstream_error", "status": upstream_response.status_code}
                ).encode(),
                "application/json",
            )

        up_ct = upstream_response.headers.get("content-type", "")
        if upstream_response.status_code == 200:
            try:
                response_json = upstream_response.json()
            except Exception:  # noqa: BLE001 - non-JSON: pass through uncached
                response_json = None
            if response_json is not None:
                ttl = service_cfg.default_ttl_days if service_cfg else 90
                await self.cache.put(service, query_key, response_json, ttl_days=ttl)
                return self._response(
                    200,
                    json.dumps(response_json).encode("utf-8"),
                    up_ct or "application/json",
                )

        return self._response(
            upstream_response.status_code,
            upstream_response.content,
            up_ct or "application/octet-stream",
        )
