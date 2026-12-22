"""Integration tests for the transparent TLS-intercepting proxy.

Starts a real HTTP upstream and a real transparent MITM proxy, then speaks
HTTP/1.1 to the proxy over TLS with the generated CA as trust anchor. The client
is async so it shares the proxy's event loop (a blocking client would starve it).
"""

import asyncio
import json
import ssl
import threading
import time
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.cache import Cache
from app.config import ServiceConfig, Settings
from app.proxy_core import Stats
from app.rate_limiter import RateLimiter
from app.transparent import TransparentProxy
from app.upstream import UpstreamClient

HOST = "test.test"


class _Upstream:
    """Threading HTTP upstream that counts requests per path and returns JSON."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.hits: dict[str, int] = {}
        upstream_ref = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                path = self.path.split("?")[0]
                with upstream_ref._lock:
                    upstream_ref.hits[path] = upstream_ref.hits.get(path, 0) + 1
                    n = upstream_ref.hits[path]
                body = json.dumps({"path": path, "n": n}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args) -> None:  # silence test noise
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


class _TextUpstream:
    """Threading HTTP upstream that returns non-JSON (text/plain) bodies."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.hits: dict[str, int] = {}
        upstream_ref = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                path = self.path.split("?")[0]
                with upstream_ref._lock:
                    upstream_ref.hits[path] = upstream_ref.hits.get(path, 0) + 1
                body = b"plain text response for " + path.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args) -> None:  # silence test noise
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def _settings(tmp_path, upstream, rate_limit: float = 0.0) -> Settings:
    return Settings(
        cache_path=str(tmp_path / "cache.db"),
        transparent_enabled=True,
        transparent_host="127.0.0.1",
        transparent_port=0,
        transparent_ca_dir=str(tmp_path / "ca"),
        services={
            "testsvc": ServiceConfig(
                name="testsvc",
                base_url=upstream.url(),
                default_rate_limit=rate_limit,
                default_ttl_days=90,
            )
        },
    )


def _make_proxy(
    settings: Settings,
    cache: Cache,
    limiter: RateLimiter,
    stats: Stats,
    upstream_client: UpstreamClient,
) -> TransparentProxy:
    return TransparentProxy(
        settings,
        cache,
        limiter,
        stats,
        upstream_client,
        host_map={HOST: ("testsvc", settings.services["testsvc"].base_url)},
    )


def _ca_file(tmp_path) -> str:
    path = tmp_path / "ca.crt"
    path.write_bytes((tmp_path / "ca" / "ca.crt").read_bytes())
    return str(path)


async def _fetch(
    port: int, ctx: ssl.SSLContext, method: str, path: str, host: str
) -> tuple[int, dict, bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=ctx, server_hostname=HOST)
    try:
        writer.write(
            f"{method} {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode()
        )
        await writer.drain()
        data = await reader.read()  # until EOF; the proxy closes after responding
    finally:
        writer.close()
        with suppress(Exception):
            await writer.wait_closed()
    head, _, body = data.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].decode()
    status = int(status_line.split()[1])
    headers = {}
    for line in head.split(b"\r\n")[1:]:
        if b":" in line:
            k, _, v = line.partition(b":")
            headers[k.strip().lower().decode()] = v.strip().decode()
    return status, headers, body


async def _get(port: int, ctx: ssl.SSLContext, path: str, host: str = HOST) -> dict:
    _, _, body = await _fetch(port, ctx, "GET", path, host)
    return json.loads(body)


@pytest.mark.asyncio
async def test_transparent_mitm_caches_and_forwards(tmp_path) -> None:
    upstream = _Upstream()
    settings = _settings(tmp_path, upstream)
    cache = Cache(settings.cache_path)
    await cache.connect()
    limiter = RateLimiter(cache)
    stats = Stats()
    upstream_client = UpstreamClient()
    proxy = _make_proxy(settings, cache, limiter, stats, upstream_client)
    await proxy.start()
    try:
        ctx = ssl.create_default_context(cafile=_ca_file(tmp_path))

        body1 = await _get(proxy.bound_port, ctx, "/api/thing")
        assert body1["n"] == 1

        # Second identical request served from cache (upstream not hit again).
        body2 = await _get(proxy.bound_port, ctx, "/api/thing")
        assert body2 == body1
        assert upstream.hits["/api/thing"] == 1

        # A different path is a new upstream call.
        body3 = await _get(proxy.bound_port, ctx, "/api/other")
        assert body3["path"] == "/api/other"
        assert upstream.hits["/api/other"] == 1

        assert stats.misses == 2
        assert stats.hits == 1
    finally:
        await proxy.stop()
        await cache.close()
        await upstream_client.close()


@pytest.mark.asyncio
async def test_transparent_rate_limit_applies(tmp_path) -> None:
    upstream = _Upstream()
    rate_limit = 0.4
    settings = _settings(tmp_path, upstream, rate_limit=rate_limit)
    cache = Cache(settings.cache_path)
    await cache.connect()
    limiter = RateLimiter(cache)
    stats = Stats()
    upstream_client = UpstreamClient()
    proxy = _make_proxy(settings, cache, limiter, stats, upstream_client)
    await proxy.start()
    try:
        ctx = ssl.create_default_context(cafile=_ca_file(tmp_path))

        t0 = time.monotonic()
        await _get(proxy.bound_port, ctx, "/a")
        elapsed_first = time.monotonic() - t0
        assert elapsed_first < rate_limit  # first request is not delayed

        t0 = time.monotonic()
        await _get(proxy.bound_port, ctx, "/b")
        elapsed_second = time.monotonic() - t0
        assert elapsed_second >= rate_limit * 0.8
    finally:
        await proxy.stop()
        await cache.close()
        await upstream_client.close()


@pytest.mark.asyncio
async def test_transparent_unknown_host_returns_404(tmp_path) -> None:
    upstream = _Upstream()
    settings = _settings(tmp_path, upstream)
    cache = Cache(settings.cache_path)
    await cache.connect()
    limiter = RateLimiter(cache)
    stats = Stats()
    upstream_client = UpstreamClient()
    proxy = _make_proxy(settings, cache, limiter, stats, upstream_client)
    await proxy.start()
    try:
        # Client does not verify (host not in the cert) to exercise the 404 path.
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        status, _, _ = await _fetch(proxy.bound_port, ctx, "GET", "/api/x", "other.test")
        assert status == 404
    finally:
        await proxy.stop()
        await cache.close()
        await upstream_client.close()


@pytest.mark.asyncio
async def test_transparent_non_json_200_passes_through_raw(tmp_path) -> None:
    """Non-JSON 200 responses are passed through raw and uncached (no {"raw":} wrap)."""
    upstream = _TextUpstream()
    settings = _settings(tmp_path, upstream)
    cache = Cache(settings.cache_path)
    await cache.connect()
    limiter = RateLimiter(cache)
    stats = Stats()
    upstream_client = UpstreamClient()
    proxy = _make_proxy(settings, cache, limiter, stats, upstream_client)
    await proxy.start()
    try:
        ctx = ssl.create_default_context(cafile=_ca_file(tmp_path))

        status, headers, body = await _fetch(
            proxy.bound_port, ctx, "GET", "/api/thing", HOST
        )
        assert status == 200
        assert headers["content-type"] == "text/plain; charset=utf-8"
        assert body == b"plain text response for /api/thing"

        # Not cached: the repeat request hits the upstream again with the same raw body.
        status2, _headers2, body2 = await _fetch(
            proxy.bound_port, ctx, "GET", "/api/thing", HOST
        )
        assert status2 == 200
        assert body2 == body
        assert upstream.hits["/api/thing"] == 2
    finally:
        await proxy.stop()
        await cache.close()
        await upstream_client.close()
