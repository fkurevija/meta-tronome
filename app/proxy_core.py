"""Shared proxy helpers: stats, cache-keying, rejection logging.

Moved here so the reverse proxy (FastAPI routes) and the transparent TLS proxy
(asyncio server) can share identical counters/logging without a circular import.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any

import httpx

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
