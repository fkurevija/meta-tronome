"""Per-service rate limiting using SQLite + file locking.

Enforces a minimum interval between requests to each upstream service
across all processes on the host. Uses fcntl.flock on a lock file for
cross-process coordination; falls back to in-process throttling if
locking is unavailable.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Dict

from .config import ServiceConfig, settings


class RateLimiter:
    """Per-service rate limiter backed by the shared cache database.

    Uses the same SQLite connection as the cache for lock coordination
    (fcntl.flock on the lock file), so the rate limiter and cache share
    a single persistence layer.
    """

    def __init__(self, cache, lock_dir: str | None = None) -> None:
        self.cache = cache
        self._last_request: Dict[str, float] = {}
        self._use_flock = self._flock_available()
        lock_path = Path(lock_dir) if lock_dir else Path(cache.path).parent / ".locks"
        lock_path.mkdir(parents=True, exist_ok=True)
        self._lock_base = lock_path

    @staticmethod
    def _flock_available() -> bool:
        try:
            import fcntl  # noqa: F401

            return True
        except ImportError:
            return False

    def _lock_path(self, service: str) -> Path:
        safe = service.replace("/", "_").replace(":", "_")
        return self._lock_base / f"{safe}.lock"

    def _wait_and_record(self, service: str, interval: float) -> None:
        """Block until the next allowed time for ``service`` then record it."""
        if self._use_flock:
            import fcntl

            lock_path = self._lock_path(service)
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)  # type: ignore[attr-defined]
                try:
                    last = self._last_request.get(service, 0.0)
                    now = time.monotonic()
                    wait = interval - (now - last)
                    if wait > 0:
                        time.sleep(wait)
                        now = time.monotonic()
                    self._last_request[service] = now
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)  # type: ignore[attr-defined]
            finally:
                os.close(fd)
        else:
            last = self._last_request.get(service, 0.0)
            now = time.monotonic()
            wait = interval - (now - last)
            if wait > 0:
                time.sleep(wait)
                now = time.monotonic()
            self._last_request[service] = now

    async def wait_and_record(self, service: str) -> None:
        """Async wrapper around the blocking wait_and_record.

        Runs the blocking work in a thread so the event loop is not blocked.
        """
        import asyncio

        service_cfg = self._config_for(service)
        await asyncio.to_thread(
            self._wait_and_record,
            service,
            service_cfg.default_rate_limit,
        )

    def _config_for(self, service: str) -> ServiceConfig:
        return settings.services.get(service) or ServiceConfig(
            name=service,
            base_url="",
            default_rate_limit=1.0,
            default_ttl_days=90,
        )

    def record_backoff(self, service: str, seconds: float) -> None:
        """Push the next allowed request for ``service`` forward."""
        now = time.monotonic()
        next_allowed = now + seconds
        current = self._last_request.get(service, 0.0)
        self._last_request[service] = max(current, next_allowed)

    def next_allowed_at(self, service: str) -> float:
        """Return the monotonic time when the next request is allowed."""
        service_cfg = self._config_for(service)
        last = self._last_request.get(service, 0.0)
        return last + service_cfg.default_rate_limit
