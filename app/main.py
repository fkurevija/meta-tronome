"""meta-tronome: a forward proxy for music metadata services with caching
and per-service rate limiting."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from .cache import Cache
from .config import settings
from .proxy_core import Stats, _log_rejection, _preview, _response_body_preview, make_query_key
from .rate_limiter import RateLimiter
from .transparent import TransparentProxy
from .upstream import UpstreamClient

logger = logging.getLogger(__name__)

MAX_POST_BODY_BYTES = 1024 * 1024


@asynccontextmanager
async def lifespan(app: FastAPI):
    cache = Cache(
        settings.cache_path,
        max_entries=settings.cache_max_entries,
        max_bytes=settings.cache_max_bytes,
    )
    await cache.connect()
    limiter = RateLimiter(cache)
    upstream = UpstreamClient()

    app.state.cache = cache
    app.state.rate_limiter = limiter
    app.state.upstream = upstream
    app.state.stats = Stats()

    transparent_proxy: TransparentProxy | None = None
    if settings.transparent_enabled:
        transparent_proxy = TransparentProxy(settings, cache, limiter, app.state.stats, upstream)
        await transparent_proxy.start()
        app.state.transparent_proxy = transparent_proxy

    # Periodically prune expired cache entries.
    async def prune_loop() -> None:
        while True:
            try:
                await asyncio.sleep(300)  # every 5 minutes
                await cache.prune()
            except Exception:
                logger.exception("Cache prune failed")

    prune_task = asyncio.create_task(prune_loop())
    if not settings.api_key:
        logger.warning(
            "META_TRONOME_API_KEY is not set; /proxy and /admin/stats are "
            "unauthenticated. Set it and deploy clients that send the key to "
            "require authentication."
        )
    try:
        yield
    finally:
        prune_task.cancel()
        if transparent_proxy is not None:
            await transparent_proxy.stop()
        await upstream.close()
        limiter.close()
        await cache.close()


app = FastAPI(
    title="meta-tronome",
    description="Forward proxy for music metadata services with caching and rate limiting",
    version="0.1.0",
    lifespan=lifespan,
)


@app.middleware("http")
async def _api_key_middleware(request: Request, call_next):
    """Require the API key on /proxy and /admin when one is configured."""
    path = request.url.path
    if settings.api_key and (path == "/proxy" or path.startswith(("/proxy/", "/admin/"))):
        provided = request.headers.get("x-api-key") or ""
        auth = request.headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            provided = auth[7:]
        if not provided or not secrets.compare_digest(provided, settings.api_key):
            return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
    return await call_next(request)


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
        return path[len(prefix) + 1 :]
    return path


@app.get("/proxy/{service}/{path:path}")
async def proxy_get(
    service: str,
    path: str,
    request: Request,
):
    return await _handle_request(service, "GET", path, request, params=dict(request.query_params))


async def _read_json_object(request: Request) -> dict[str, Any] | JSONResponse:
    """Read a capped JSON object body, returning an error response if invalid."""
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            length = int(content_length)
        except ValueError:
            return JSONResponse({"error": "invalid_content_length"}, status_code=400)
        if length > MAX_POST_BODY_BYTES:
            return JSONResponse(
                {"error": "payload_too_large", "max_bytes": MAX_POST_BODY_BYTES},
                status_code=413,
            )

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_POST_BODY_BYTES:
            return JSONResponse(
                {"error": "payload_too_large", "max_bytes": MAX_POST_BODY_BYTES},
                status_code=413,
            )
        chunks.append(chunk)

    try:
        body = json.loads(b"".join(chunks))
    except json.JSONDecodeError:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(
            {"error": "invalid_json_body", "detail": "Expected a JSON object"},
            status_code=400,
        )
    return body


@app.post("/proxy/{service}/{path:path}")
async def proxy_post(
    service: str,
    path: str,
    request: Request,
):
    body = await _read_json_object(request)
    if isinstance(body, JSONResponse):
        return body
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

    query_key = make_query_key(
        method,
        path,
        params=params,
        json_body=json_body,
        base_url=settings.services[service].base_url,
    )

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
            level=logging.ERROR if upstream_response.status_code >= 500 else logging.WARNING,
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
