"""Cache accounting: byte caps must use UTF-8 bytes, not characters."""

from __future__ import annotations

import json
import sqlite3
import time

import pytest

from app.cache import Cache


@pytest.mark.asyncio
async def test_response_bytes_are_utf8_bytes(tmp_path) -> None:
    cache = Cache(str(tmp_path / "cache.db"))
    await cache.connect()
    try:
        payload = {"text": "é" * 100}
        await cache.put("musicbrainz", "key", payload, ttl_days=1)
        stats = await cache.stats()
        assert stats["size_bytes"] == len(json.dumps(payload).encode("utf-8"))
    finally:
        await cache.close()


@pytest.mark.asyncio
async def test_legacy_character_counts_are_recomputed(tmp_path) -> None:
    db = str(tmp_path / "legacy.db")
    payload = {"text": "é" * 100}
    raw = json.dumps(payload)
    conn = sqlite3.connect(db)
    conn.execute(
        """
        CREATE TABLE lookup (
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
    conn.execute(
        "INSERT INTO lookup VALUES (?, ?, ?, ?, ?, ?)",
        ("musicbrainz", "key", raw, 0, int(time.time()) + 86400, len(raw)),
    )
    conn.execute("PRAGMA user_version = 0")
    conn.commit()
    conn.close()

    cache = Cache(db)
    await cache.connect()
    try:
        async with cache._conn.execute(
            "SELECT response_bytes FROM lookup WHERE query_key = 'key'"
        ) as cursor:
            row = await cursor.fetchone()
        assert row["response_bytes"] == len(raw.encode("utf-8"))
    finally:
        await cache.close()
