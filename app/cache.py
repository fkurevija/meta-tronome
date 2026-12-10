"""SQLite cache for metadata lookups."""

from __future__ import annotations

import json
import time
from typing import Any

import aiosqlite


class Cache:
    """SQLite-backed cache for metadata responses.

    Enforces up to two caps, both evicting the oldest entries first:
    an entry-count cap (``max_entries``) and a byte cap (``max_bytes``, the
    summed serialized size of responses, which bounds on-disk growth
    predictably). Pass ``None``/non-positive to disable a cap. Both are checked
    on every write; the oldest rows are dropped until all active caps hold.
    """

    def __init__(
        self,
        path: str,
        max_entries: int | None = None,
        max_bytes: int | None = None,
    ) -> None:
        self.path = path
        # Caps; None/<=0 disables that cap.
        self.max_entries: int | None = max_entries if max_entries and max_entries > 0 else None
        self.max_bytes: int | None = max_bytes if max_bytes and max_bytes > 0 else None
        self._conn: aiosqlite.Connection | None = None
        self.evictions = 0  # entries evicted by this process (since start)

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
                response_bytes INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (service, query_key)
            )
            """
        )
        # Migration: databases created before response_bytes existed.
        cur = await self._conn.execute("PRAGMA table_info(lookup)")
        columns = {row["name"] for row in await cur.fetchall()}
        if "response_bytes" not in columns:
            await self._conn.execute(
                "ALTER TABLE lookup ADD COLUMN response_bytes INTEGER NOT NULL DEFAULT 0"
            )
        # response_bytes is the UTF-8 byte length, not the character count:
        # non-ASCII metadata would otherwise make the byte cap easier to exceed
        # than configured. Recompute once for databases created before this change.
        cur = await self._conn.execute("PRAGMA user_version")
        version_row = await cur.fetchone()
        await cur.close()
        version = version_row[0]
        if version < 2:
            await self._conn.execute(
                "UPDATE lookup SET response_bytes = LENGTH(CAST(response_json AS BLOB))"
            )
            await self._conn.execute("PRAGMA user_version = 2")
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
        payload = json.dumps(response)
        # Count UTF-8 bytes, not Python characters; SQLite stores TEXT as UTF-8,
        # and the cap is a disk ceiling, not a character ceiling.
        payload_bytes = len(payload.encode("utf-8"))
        await conn.execute(
            """
            INSERT OR REPLACE INTO lookup
                (service, query_key, response_json, created_at, expires_at, response_bytes)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (service, query_key, payload, now, expires_at, payload_bytes),
        )
        await conn.commit()
        await self._enforce_limits()

    async def _enforce_limits(self) -> None:
        """Evict the oldest entries until every active cap is satisfied.

        Enforces both the entry-count cap and the byte cap by dropping the
        oldest rows (by insertion time) until count and cached bytes are within
        their limits. Evictions are tracked per process for /admin/stats.
        """
        if self.max_entries is None and self.max_bytes is None:
            return
        conn = self._require()
        if self.max_bytes is None:
            cursor = await conn.execute("SELECT COUNT(*) AS c FROM lookup")
            count = (await cursor.fetchone())["c"]
            await cursor.close()
            total_bytes = 0
        else:
            cursor = await conn.execute(
                "SELECT COUNT(*) AS c, COALESCE(SUM(response_bytes), 0) AS b FROM lookup"
            )
            row = await cursor.fetchone()
            count, total_bytes = row["c"], row["b"]
            await cursor.close()
        while (self.max_entries is not None and count > self.max_entries) or (
            self.max_bytes is not None and total_bytes > self.max_bytes
        ):
            cursor = await conn.execute(
                "SELECT service, query_key, response_bytes FROM lookup "
                "ORDER BY created_at ASC, expires_at ASC LIMIT 1"
            )
            oldest = await cursor.fetchone()
            await cursor.close()
            if oldest is None:
                break
            await conn.execute(
                "DELETE FROM lookup WHERE service = ? AND query_key = ?",
                (oldest["service"], oldest["query_key"]),
            )
            count -= 1
            total_bytes -= oldest["response_bytes"] or 0
            self.evictions += 1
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

    async def stats(self) -> dict[str, Any]:
        """Return cache statistics: size, caps, utilization and evictions."""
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
        cursor = await conn.execute("SELECT COALESCE(SUM(response_bytes), 0) AS size FROM lookup")
        size_bytes = (await cursor.fetchone())["size"]
        await cursor.close()
        return {
            "total": total,
            "expired": expired,
            "size_bytes": size_bytes,
            "max_bytes": self.max_bytes,
            "bytes_utilization": (size_bytes / self.max_bytes) if self.max_bytes else None,
            "max_entries": self.max_entries,
            "entries_utilization": (total / self.max_entries) if self.max_entries else None,
            "evictions": self.evictions,
        }

    async def get_journal_mode(self) -> str:
        """Return the SQLite journal mode (e.g. 'wal', 'delete')."""
        conn = self._require()
        cursor = await conn.execute("PRAGMA journal_mode")
        row = await cursor.fetchone()
        await cursor.close()
        return row[0] if row else ""
