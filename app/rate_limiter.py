"""Per-service rate limiting using a shared SQLite table + file locking.

Enforces a minimum interval between requests to each upstream service
across all processes on the host. The last-request timestamp is stored
in a ``rate_limit_state`` table in the shared cache database, so all
processes observe the same state. A per-service lock file (via
``fcntl.flock``) serializes the read-check-write sequence; if ``fcntl``
is unavailable, SQLite's ``BEGIN IMMEDIATE`` transaction provides the
cross-process serialization instead.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
import time
from pathlib import Path

from .config import ServiceConfig, settings


class RateLimiter:
    """Per-service rate limiter backed by a shared SQLite table.

    State lives in the ``rate_limit_state`` table of the cache's database,
    so multiple processes (or instances) coordinating on the same database
    enforce a shared per-service interval. A per-service lock file
    (via ``fcntl.flock``) serializes the read-check-write sequence so
    only one process can observe and advance a service's slot at a time.
    """

    def __init__(
        self,
        cache,
        lock_dir: str | None = None,
        clock=time.time,
    ) -> None:
        self.cache = cache
        self._clock = clock
        self._use_flock = self._flock_available()
        self._lock_base = (
            Path(lock_dir) if lock_dir else Path(cache.path).parent / ".locks"
        )
        self._lock_base.mkdir(parents=True, exist_ok=True)
        # Sync connection for rate limit state (accessed inside threads).
        # A lock protects it from concurrent use by multiple threads.
        self._db_lock = threading.Lock()
        self._rate_db = sqlite3.connect(cache.path, check_same_thread=False)
        self._rate_db.execute(
            """
            CREATE TABLE IF NOT EXISTS rate_limit_state (
                service TEXT PRIMARY KEY,
                last_request_at REAL NOT NULL
            )
            """
        )
        self._rate_db.commit()

    def close(self) -> None:
        self._rate_db.close()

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

    def _get_last(self, service: str) -> float:
        with self._db_lock:
            cursor = self._rate_db.execute(
                "SELECT last_request_at FROM rate_limit_state WHERE service = ?",
                (service,),
            )
            row = cursor.fetchone()
            cursor.close()
            return row[0] if row else 0.0

    def _set_last(self, service: str, timestamp: float) -> None:
        with self._db_lock:
            self._rate_db.execute(
                "INSERT OR REPLACE INTO rate_limit_state "
                "(service, last_request_at) VALUES (?, ?)",
                (service, timestamp),
            )
            self._rate_db.commit()

    def _wait_and_record(self, service: str, interval: float) -> None:
        """Block until the next allowed time for ``service`` then record it."""
        if self._use_flock:
            import fcntl

            lock_path = self._lock_path(service)
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)  # type: ignore[attr-defined]
                try:
                    last = self._get_last(service)
                    now = self._clock()
                    wait = interval - (now - last)
                    if wait > 0:
                        time.sleep(wait)
                        now = self._clock()
                    self._set_last(service, now)
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)  # type: ignore[attr-defined]
            finally:
                os.close(fd)
        else:
            # Fallback: SQLite BEGIN IMMEDIATE for cross-process serialization.
            self._rate_db.execute("BEGIN IMMEDIATE")
            try:
                last = self._get_last(service)
                now = self._clock()
                wait = interval - (now - last)
                if wait > 0:
                    time.sleep(wait)
                    now = self._clock()
                self._set_last(service, now)
            except BaseException:
                self._rate_db.rollback()
                raise

    async def wait_and_record(self, service: str) -> None:
        """Async wrapper around the blocking wait_and_record.

        Runs the blocking work in a thread so the event loop is not blocked.
        """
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

    async def record_backoff(self, service: str, seconds: float) -> None:
        """Push the next allowed request for ``service`` forward."""
        now = self._clock()

        def _apply() -> None:
            last = self._get_last(service)
            self._set_last(service, max(last, now + seconds))

        await asyncio.to_thread(_apply)

    async def next_allowed_at(self, service: str) -> float:
        """Return the wall-clock time when the next request is allowed."""

        def _compute() -> float:
            last = self._get_last(service)
            return last + self._config_for(service).default_rate_limit

        return await asyncio.to_thread(_compute)
