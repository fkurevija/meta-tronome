"""SQLite cache for metadata lookups."""

from __future__ import annotations

import json
import time
from typing import Any

import aiosqlite


class Cache:
    """SQLite-backed cache for metadata responses."""

    def __init__(self, path: str, max_entries: int | None = None) -> None:
        self.path = path
        # Cap on cached entries; None/<=0 disables the cap.
        self.max_entries: int | None = max_entries if max_entries and max_entries > 0 else None
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        """Open the database and create the table if needed."""
        import pathlib

        pathlib.Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row
        assert self._conn is not None
        # Enable WAL mode for concurrent reads while writing (as documented
        # in DESIGN.md). WAL is persistent per-database-file.
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS lookup (
                service TEXT NOT NULL,
                query_key TEXT NOT NULL,
                response_json TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                PRIMARY KEY (service, query_key)
            )
            """
        )
        await self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_lookup_expires ON lookup(expires_at)"
        )
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    def _require(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Cache not connected; call connect() first")
        return self._conn

    async def get(self, service: str, query_key: str) -> dict[str, Any] | None:
        """Return cached response if present and not expired, else None."""
        conn = self._require()
        now = int(time.time())
        cursor = await conn.execute(
            "SELECT response_json FROM lookup WHERE service = ? AND query_key = ? "
            "AND expires_at > ?",
            (service, query_key, now),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return None
        return json.loads(row["response_json"])

    async def put(
        self,
        service: str,
        query_key: str,
        response: dict[str, Any],
        ttl_days: int,
    ) -> None:
        """Store a response in the cache with the given TTL."""
        conn = self._require()
        now = int(time.time())
        expires_at = now + (ttl_days * 86400)
        await conn.execute(
            """
            INSERT OR REPLACE INTO lookup
                (service, query_key, response_json, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (service, query_key, json.dumps(response), now, expires_at),
        )
        await conn.commit()
        await self._enforce_max()

    async def _enforce_max(self) -> None:
        """Evict oldest entries once the cache exceeds the configured cap."""
        if self.max_entries is None:
            return
        conn = self._require()
        cursor = await conn.execute("SELECT COUNT(*) AS c FROM lookup")
        total = (await cursor.fetchone())["c"]
        await cursor.close()
        if total > self.max_entries:
            await conn.execute(
                "DELETE FROM lookup WHERE (service, query_key) NOT IN ("
                "SELECT service, query_key FROM lookup "
                "ORDER BY created_at DESC, expires_at DESC LIMIT ?)",
                (self.max_entries,),
            )
            await conn.commit()

    async def prune(self) -> int:
        """Remove expired entries. Returns the number of rows deleted."""
        conn = self._require()
        cursor = await conn.execute(
            "DELETE FROM lookup WHERE expires_at <= ?",
            (int(time.time()),),
        )
        deleted = cursor.rowcount
        await conn.commit()
        return deleted

    async def stats(self) -> dict[str, int]:
        """Return cache statistics: total entries and expired entries."""
        conn = self._require()
        now = int(time.time())
        cursor = await conn.execute("SELECT COUNT(*) AS total FROM lookup")
        total = (await cursor.fetchone())["total"]
        await cursor.close()
        cursor = await conn.execute(
            "SELECT COUNT(*) AS expired FROM lookup WHERE expires_at <= ?",
            (now,),
        )
        expired = (await cursor.fetchone())["expired"]
        await cursor.close()
        return {"total": total, "expired": expired}

    async def get_journal_mode(self) -> str:
        """Return the SQLite journal mode (e.g. 'wal', 'delete')."""
        conn = self._require()
        cursor = await conn.execute("PRAGMA journal_mode")
        row = await cursor.fetchone()
        await cursor.close()
        return row[0] if row else ""
