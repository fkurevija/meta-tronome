"""meta-tronome: a forward proxy for music metadata services with caching
and per-service rate limiting."""

from __future__ import annotations

import hashlib
import logging
import re
import unicodedata
from contextlib import asynccontextmanager
from typing import Any

import aiosqlite
import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from .cache import Cache
from .config import settings
from .rate_limiter import RateLimiter
from .upstream import UpstreamClient

logger = logging.getLogger(__name__)

_NON_WORD = re.compile(r"[^a-z0-9]+")


def normalize_query(**kwargs: str | None) -> str:
    """Build a normalized query key from the provided fields."""
    parts: list[str] = []
    for key in sorted(kwargs):
        if key in ("service", "path", "method"):
            continue
        value = kwargs.get(key)
        if value is None:
            continue
        text = unicodedata.normalize("NFKD", str(value)).encode(
            "ascii", "ignore"
        ).decode("ascii")
        text = _NON_WORD.sub(" ", text.lower()).strip()
        if text:
            parts.append(f"{key}:{text}")
    return "|".join(parts)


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
        for k, v in (params or {}).items()
        if v is not None
    }
    normalized_body = (
        {k: str(v).lower().strip() if isinstance(v, str) else v
         for k, v in (json_body or data or {}).items()
         if v is not None}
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


@asynccontextmanager
async def lifespan(app: FastAPI):
    cache = Cache(settings.cache_path)
    await cache.connect()
    limiter = RateLimiter(cache)
    upstream = UpstreamClient()

    app.state.cache = cache
    app.state.rate_limiter = limiter
    app.state.upstream = upstream

    # Periodically prune expired cache entries.
    import asyncio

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
    return await _handle_request(service, "GET", path, params=dict(request.query_params))


@app.post("/proxy/{service}/{path:path}")
async def proxy_post(
    service: str,
    path: str,
    request: Request,
):
    try:
        body = await request.json()
    except Exception:
        body = None
    return await _handle_request(
        service, "POST", path, params=dict(request.query_params), json_body=body
    )


async def _handle_request(
    service: str,
    method: str,
    path: str,
    params: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
) -> Response:
    if service not in settings.services:
        return JSONResponse(
            {"error": f"Unknown service: {service}"},
            status_code=404,
        )

    cache = _get_cache(request := None)  # type: ignore[arg-type]  # replaced below
    # Re-fetch from app state via the request's app.
    # (The request object is passed via closure; see _handle_request_with_request.)
    return await _handle_request_with_request(
        service=service,
        method=method,
        path=path,
        params=params,
        json_body=json_body,
        request=request,  # type: ignore[arg-type]
    )


async def _handle_request_with_request(
    service: str,
    method: str,
    path: str,
    params: dict[str, str] | None,
    json_body: dict[str, Any] | None,
    request: Request,
) -> Response:
    cache = _get_cache(request)
    limiter = _get_limiter(request)
    upstream = _get_upstream(request)

    # Build query key
    if method == "GET":
        query_key = make_query_key(method, path, params=params)
    else:
        query_key = make_query_key(method, path, json_body=json_body)

    # Cache lookup
    cached = await cache.get(service, query_key)
    if cached is not None:
        logger.debug("Cache hit: %s %s", service, query_key[:16])
        return JSONResponse(cached)

    # Rate limiting
    await limiter.wait_and_record(service)

    # Forward to upstream
    try:
        upstream_response = await upstream.forward(
            service=service,
            method=method,
            path=path,
            params=params,
            json_body=json_body,
        )
    except httpx.RequestError as exc:
        logger.error("Upstream request failed: %s", exc)
        return JSONResponse(
            {"error": "upstream_request_failed", "detail": str(exc)},
            status_code=502,
        )

    if upstream_response.status_code == 429:
        # Parse Retry-After if present
        retry_after = upstream_response.headers.get("retry-after")
        try:
            retry_seconds = float(retry_after) if retry_after else 60.0
        except ValueError:
            retry_seconds = 60.0
        limiter.record_backoff(service, retry_seconds)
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
    except Exception:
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
    stats = await cache.stats()
    return JSONResponse(stats)


@app.get("/health")
async def health() -> Response:
    return JSONResponse({"status": "ok"})
