"""Shared proxy helpers: stats, cache-keying, rejection logging.

Moved here so the reverse proxy (FastAPI routes) and the transparent TLS proxy
(asyncio server) can share identical counters/logging without a circular import.
"""

from __future__ import annotations

import hashlib
import logging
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
) -> str:
    """Build a deterministic cache key from the request parameters."""
    normalized_params = {
        k: str(v).lower().strip() if isinstance(v, str) else v
        for k, v in sorted((params or {}).items())
        if v is not None
    }
    normalized_body = (
        {
            k: str(v).lower().strip() if isinstance(v, str) else v
            for k, v in sorted((json_body or data or {}).items())
            if v is not None
        }
        if (json_body or data) is not None
        else {}
    )
    payload = {
        "method": method.upper(),
        "path": path.rstrip("/"),
        "params": normalized_params,
        "body": normalized_body,
    }
    raw = repr(payload)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _preview(value: Any, limit: int = 300) -> str:
    """Collapse whitespace and truncate text to fit on a single log line."""
    if value is None:
        return ""
    text = value if isinstance(value, str) else repr(value)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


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
        upstream_body,
        _preview(exc) if exc is not None else None,
    )