"""meta-tronome: a forward proxy for music metadata services with caching
and per-service rate limiting."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from .cache import Cache
from .config import settings
from .rate_limiter import RateLimiter
from .upstream import UpstreamClient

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


@asynccontextmanager
async def lifespan(app: FastAPI):
    cache = Cache(settings.cache_path)
    await cache.connect()
    limiter = RateLimiter(cache)
    upstream = UpstreamClient()

    app.state.cache = cache
    app.state.rate_limiter = limiter
    app.state.upstream = upstream
    app.state.stats = Stats()

    # Periodically prune expired cache entries.
    async def prune_loop() -> None:
        while True:
            try:
                await asyncio.sleep(300)  # every 5 minutes
                await cache.prune()
            except Exception:
                logger.exception("Cache prune failed")

    prune_task = asyncio.create_task(prune_loop())
    try:
        yield
    finally:
        prune_task.cancel()
        await upstream.close()
        limiter.close()
        await cache.close()


app = FastAPI(
    title="meta-tronome",
    description="Forward proxy for music metadata services with caching and rate limiting",
    version="0.1.0",
    lifespan=lifespan,
)


def _get_cache(request: Request) -> Cache:
    return request.app.state.cache


def _get_limiter(request: Request) -> RateLimiter:
    return request.app.state.rate_limiter


def _get_upstream(request: Request) -> UpstreamClient:
    return request.app.state.upstream


def _get_stats(request: Request) -> Stats:
    return request.app.state.stats


def _service_path(service: str, path: str) -> str:
    """Strip the service prefix from the incoming path."""
    prefix = f"/proxy/{service}"
    if path == prefix:
        return ""
    if path.startswith(prefix + "/"):
        return path[len(prefix) + 1:]
    return path


@app.get("/proxy/{service}/{path:path}")
async def proxy_get(
    service: str,
    path: str,
    request: Request,
):
    return await _handle_request(service, "GET", path, request, params=dict(request.query_params))


@app.post("/proxy/{service}/{path:path}")
async def proxy_post(
    service: str,
    path: str,
    request: Request,
):
    try:
        body = await request.json()
    except json.JSONDecodeError:
        body = None
    return await _handle_request(
        service, "POST", path, request, params=dict(request.query_params), json_body=body
    )


async def _handle_request(
    service: str,
    method: str,
    path: str,
    request: Request,
    params: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
) -> Response:
    if service not in settings.services:
        return JSONResponse(
            {"error": f"Unknown service: {service}"},
            status_code=404,
        )

    cache = _get_cache(request)
    limiter = _get_limiter(request)
    upstream = _get_upstream(request)
    stats = _get_stats(request)

    query_key = make_query_key(method, path, params=params, json_body=json_body)

    # Cache lookup
    cached = await cache.get(service, query_key)
    if cached is not None:
        stats.hits += 1
        logger.debug("Cache hit: %s %s", service, query_key[:16])
        return JSONResponse(cached)
    stats.misses += 1

    # Forward to upstream, retrying transient failures on idempotent methods.
    # Each attempt (including retries) is rate-limited before forwarding, so
    # retries respect the per-service minimum interval.
    # Pass the incoming User-Agent so the upstream sees the requesting app's UA.
    incoming_headers = dict(request.headers)
    user_agent = incoming_headers.get("user-agent") or incoming_headers.get("User-Agent")
    forward_headers: dict[str, str] = {}
    if user_agent:
        forward_headers["User-Agent"] = user_agent

    is_idempotent = method.upper() in ("GET", "HEAD", "OPTIONS")
    max_retries = 2 if is_idempotent else 0
    last_exc: httpx.RequestError | None = None
    last_response: httpx.Response | None = None

    for attempt in range(max_retries + 1):
        await limiter.wait_and_record(service)
        try:
            upstream_response = await upstream.forward(
                service=service,
                method=method,
                path=path,
                params=params,
                json_body=json_body,
                headers=forward_headers or None,
            )
        except httpx.RequestError as exc:
            last_exc = exc
            if attempt < max_retries:
                stats.retries += 1
                logger.info(
                    "retrying service=%s method=%s path=%s attempt=%d/%d after request error: %s",
                    service,
                    method,
                    path,
                    attempt + 1,
                    max_retries,
                    _preview(exc),
                )
                await asyncio.sleep(2**attempt)
                continue
            _log_rejection(
                stats,
                service,
                method,
                path,
                reason="upstream_request_failed",
                level=logging.ERROR,
                exc=exc,
            )
            stats.upstream_errors += 1
            return JSONResponse(
                {"error": "upstream_request_failed", "detail": str(exc)},
                status_code=502,
            )

        if upstream_response.status_code in (500, 502, 503, 504) and attempt < max_retries:
            stats.retries += 1
            logger.info(
                "retrying service=%s method=%s path=%s attempt=%d/%d after upstream %d",
                service,
                method,
                path,
                attempt + 1,
                max_retries,
                upstream_response.status_code,
            )
            await asyncio.sleep(2**attempt)
            continue

        last_response = upstream_response
        break

    if last_response is None:
        _log_rejection(
            stats,
            service,
            method,
            path,
            reason="upstream_request_failed",
            level=logging.ERROR,
            exc=last_exc,
        )
        stats.upstream_errors += 1
        return JSONResponse(
            {"error": "upstream_request_failed", "detail": str(last_exc)},
            status_code=502,
        )

    upstream_response = last_response

    if upstream_response.status_code == 429:
        # Parse Retry-After if present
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
            reason="upstream_rate_limited",
            status_code=upstream_response.status_code,
            retry_after=retry_seconds,
            upstream_body=_response_body_preview(upstream_response),
        )
        return JSONResponse(
            {
                "error": "upstream_rate_limited",
                "detail": "Upstream returned 429",
                "retry_after": retry_seconds,
            },
            status_code=429,
            headers={"Retry-After": str(int(retry_seconds))},
        )

    if not upstream_response.is_success:
        _log_rejection(
            stats,
            service,
            method,
            path,
            reason=f"upstream_{upstream_response.status_code}",
            level=logging.ERROR
            if upstream_response.status_code >= 500
            else logging.WARNING,
            status_code=upstream_response.status_code,
            upstream_body=_response_body_preview(upstream_response),
        )
        stats.upstream_errors += 1
        return JSONResponse(
            {
                "error": "upstream_error",
                "status": upstream_response.status_code,
            },
            status_code=upstream_response.status_code,
        )

    # Parse and cache the response
    try:
        response_body = upstream_response.json()
    except json.JSONDecodeError:
        response_body = {"raw": upstream_response.text[:10000]}

    service_cfg = settings.services[service]
    await cache.put(
        service=service,
        query_key=query_key,
        response=response_body,
        ttl_days=service_cfg.default_ttl_days,
    )

    return JSONResponse(response_body)


@app.get("/admin/stats")
async def admin_stats(request: Request) -> Response:
    cache = _get_cache(request)
    cache_stats = await cache.stats()
    return JSONResponse({**cache_stats, **_get_stats(request).as_dict()})


@app.get("/health")
async def health(request: Request) -> Response:
    """Liveness/readiness check. Returns 503 if the cache DB is not accessible."""
    cache = _get_cache(request)
    try:
        await cache.stats()
    except Exception:
        logger.exception("Health check failed: cache DB unavailable")
        return JSONResponse(
            {"status": "unhealthy", "detail": "cache db unavailable"},
            status_code=503,
        )
    return JSONResponse({"status": "ok"})
