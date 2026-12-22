"""Shared proxy helpers: stats, cache-keying, rejection logging.

Moved here so the reverse proxy (FastAPI routes) and the transparent TLS proxy
(asyncio server) can share identical counters/logging without a circular import.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any, NamedTuple

import httpx

from .cache import Cache
from .rate_limiter import RateLimiter

logger = logging.getLogger(__name__)


class Stats:
    """In-memory counters for cache and upstream health."""

    def __init__(self) -> None:
        self.hits = 0
        self.misses = 0
        self.upstream_errors = 0
        self.retries = 0
        self.rejections: dict[str, int] = {}

    def record_rejection(self, reason: str) -> None:
        self.rejections[reason] = self.rejections.get(reason, 0) + 1

    def as_dict(self) -> dict[str, Any]:
        total = self.hits + self.misses
        hit_rate = (self.hits / total) if total else 0.0
        return {
            "cache_hits": self.hits,
            "cache_misses": self.misses,
            "hit_rate": round(hit_rate, 4),
            "upstream_errors": self.upstream_errors,
            "retries": self.retries,
            "rejections": dict(sorted(self.rejections.items())),
        }


def make_query_key(
    method: str,
    path: str,
    params: dict[str, str | None] | None = None,
    json_body: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    base_url: str | None = None,
) -> str:
    """Build a deterministic cache key from the request parameters.

    ``base_url`` scopes the key to a specific upstream origin so that changing a
    service's base URL cannot serve stale entries cached against the old endpoint.
    """
    # Keys are exact and case-sensitive. Lowercasing/trimming would let
    # distinct requests (IDs, API keys, whitespace-significant values) share a
    # cache entry and return one caller's response to another.
    normalized_params = {k: v for k, v in sorted((params or {}).items()) if v is not None}
    body = json_body if json_body is not None else data
    payload: dict[str, Any] = {
        "method": method.upper(),
        "path": path,
        "params": normalized_params,
        "body": body,
    }
    if base_url:
        payload["base_url"] = base_url
    raw = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _preview(value: Any, limit: int = 300) -> str:
    """Collapse whitespace and truncate text to fit on a single log line."""
    if value is None:
        return ""
    text = value if isinstance(value, str) else repr(value)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


_SENSITIVE_ASSIGN = re.compile(
    r"(?i)\b(token|api_?key|apikey|access_?token|refresh_?token|id_?token|"
    r"password|passwd|secret|client_?secret|session_?id|signature|sig)\b"
    r"[\"']?\s*([=:]\s*)(?:'[^']*'|\"[^\"]*\"|[^\s,}&]+)"
)
# long opaque tokens / base64ish blobs that are likely secrets
_LONG_TOKEN = re.compile(r"[A-Za-z0-9_/\-=+]{24,}")


def _redact(text: str) -> str:
    """Mask credential-like values and long opaque tokens before logging."""
    if not text:
        return text
    text = _SENSITIVE_ASSIGN.sub(lambda m: f"{m.group(1)}{m.group(2)}<redacted>", text)
    return _LONG_TOKEN.sub("<redacted>", text)


def _response_body_preview(response: httpx.Response, limit: int = 300) -> str:
    try:
        return _preview(response.text, limit)
    except Exception:  # noqa: BLE001 - a preview failure must not affect the response
        return ""


def _log_rejection(
    stats: Stats,
    service: str,
    method: str,
    path: str,
    reason: str,
    *,
    level: int = logging.WARNING,
    status_code: int | None = None,
    retry_after: float | None = None,
    upstream_body: str | None = None,
    exc: Exception | None = None,
) -> None:
    """Count and log a rejected request with the upstream reason for diagnostics."""
    stats.record_rejection(reason)
    logger.log(
        level,
        "rejected service=%s method=%s path=%s reason=%s status=%s retry_after=%s "
        "upstream_body=%r exc=%r",
        service,
        method,
        path,
        reason,
        status_code,
        retry_after,
        _redact(upstream_body) if upstream_body else None,
        _redact(_preview(exc)) if exc is not None else None,
    )


class _UpstreamOutcome(NamedTuple):
    """Outcome of handling an upstream response, shared by the reverse proxy
    (_handle_request) and the transparent proxy (_proxy_request).

    ``kind`` is one of ``rate_limited`` (429), ``upstream_error`` (non-success),
    or ``success``. Callers render the final response themselves (JSONResponse
    vs. raw HTTP bytes), so nothing here depends on FastAPI or the asyncio
    server.
    """

    kind: str  # "rate_limited" | "upstream_error" | "success"
    status: int
    retry_after: float | None = None
    body: Any = None  # parsed JSON, or {"raw": ...} when the body is not JSON


async def _cache_lookup(
    stats: Stats,
    cache: Cache,
    service: str,
    query_key: str,
) -> dict[str, Any] | None:
    """Return the cached response for (service, query_key), updating hit/miss stats."""
    cached = await cache.get(service, query_key)
    if cached is not None:
        stats.hits += 1
    else:
        stats.misses += 1
    return cached


async def _handle_upstream_response(
    stats: Stats,
    limiter: RateLimiter,
    service: str,
    method: str,
    path: str,
    upstream_response: httpx.Response,
) -> _UpstreamOutcome:
    """Map an upstream response to a shared outcome: 429 backoff, error
    mapping/logging, or JSON parse.

    The reverse and transparent proxies previously duplicated this ~60-line
    cache-lookup/backoff/error mapping. Callers render the final response and
    cache successes themselves (TTL and content-type handling differ between
    the two entry points).
    """
    if upstream_response.status_code == 429:
        retry_after = upstream_response.headers.get("retry-after")
        try:
            retry_seconds = float(retry_after) if retry_after else 60.0
        except ValueError:
            retry_seconds = 60.0
        await limiter.record_backoff(service, retry_seconds)
        _log_rejection(
            stats,
            service,
            method,
            path,
            "upstream_rate_limited",
            status_code=429,
            retry_after=retry_seconds,
            upstream_body=_response_body_preview(upstream_response),
        )
        return _UpstreamOutcome(
            kind="rate_limited",
            status=429,
            retry_after=retry_seconds,
        )

    if not upstream_response.is_success:
        _log_rejection(
            stats,
            service,
            method,
            path,
            f"upstream_{upstream_response.status_code}",
            level=logging.ERROR if upstream_response.status_code >= 500 else logging.WARNING,
            status_code=upstream_response.status_code,
            upstream_body=_response_body_preview(upstream_response),
        )
        stats.upstream_errors += 1
        return _UpstreamOutcome(
            kind="upstream_error",
            status=upstream_response.status_code,
        )

    try:
        body = upstream_response.json()
    except Exception:  # noqa: BLE001 - non-JSON bodies are passed through raw
        body = {"raw": upstream_response.text[:10000]}
    return _UpstreamOutcome(kind="success", status=200, body=body)
