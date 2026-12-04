# Design

## Goal

A single Docker container that mediates all metadata lookups between multiple applications and third-party services, providing:

1. **Caching** — avoid duplicate upstream requests for the same query
2. **Rate limiting** — enforce per-service minimum intervals across all applications
3. **Single source of truth** — one process owns both cache and rate limiting

## Architecture

### Components

- **HTTP server** (FastAPI): receives requests from applications, routes by service
- **Cache layer**: SQLite with WAL mode, keyed by `(service, query_key)`
- **Rate limiter**: per-service minimum intervals. State lives in a `rate_limit_state` table in the shared database; a per-service lock file (`fcntl.flock`) serializes the read-check-write. If `fcntl` is unavailable, SQLite `BEGIN IMMEDIATE` provides cross-process serialization.
- **Upstream client**: httpx async client, per-service configuration (base URL, auth, timeouts)
- **Config loader**: reads `.env` / environment variables

### Request flow

```
1. Receive request: GET/POST /proxy/{service}/<path>
2. Normalize query → query_key
3. Cache lookup: (service, query_key)
   → HIT: return cached response (no rate limit consumed)
   → MISS: continue
4. Acquire rate-limit slot for service (blocks until available)
5. Forward to upstream
6. On 429: record backoff, return 429 with Retry-After
7. On success: cache response (with TTL), return to caller
```

### Cache schema

```sql
CREATE TABLE lookup (
    service TEXT NOT NULL,
    query_key TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    PRIMARY KEY (service, query_key)
);
```

### Query key normalization

- `artist` and `title` required (lowercased, Unicode-normalized)
- Optional: `album`, `year`, `duration_ms`, `fingerprint`
- Sorted key components, joined with a delimiter

### TTL strategy

| Service | TTL | Rationale |
|---------|-----|-----------|
| MusicBrainz | 90 days | Metadata is relatively stable |
| Discogs | 90 days | Same |
| iTunes | 90 days | Same |
| LrcLib | 30 days | Lyrics can be updated |
| AcoustID | 365 days | Fingerprint-based, effectively immutable |

### Rate limiting

Per-service minimum intervals (configurable via `RATE_LIMIT_<SERVICE>` env vars):

- MusicBrainz: 1.1s
- Discogs: 1.0s
- AcoustID: 0.4s
- iTunes: 1.0s
- LrcLib: 1.0s

Enforced with a shared `rate_limit_state` table in the cache database. The last-request timestamp is read and written under a per-service `fcntl.flock` lock file, so multiple processes sharing the database enforce a single coordinated interval (no per-process in-memory state). If `fcntl` is unavailable (e.g. Windows without it), the limiter falls back to a SQLite `BEGIN IMMEDIATE` transaction for cross-process serialization. Timestamps use wall-clock time (`time.time`) because monotonic clocks are not comparable across processes.

### Upstream configuration

Per-service configuration (base URL, auth headers, timeouts) defined in a single config module, extensible via environment variables or a config file.

### Configuration extension

To add a new service:
1. Add an entry to the upstream config (base URL, auth, timeout)
2. Add a default rate limit
3. Optionally add a cache TTL
4. No code changes needed if the service supports the same request/response pattern

## Security

- Binds to `127.0.0.1` by default
- No secrets in the proxy; forwards caller-provided credentials
- Cache DB contains only public metadata (treat as private)
- SQLite WAL mode, atomic writes

## Scalability

- **Horizontal**: run multiple proxy instances behind a load balancer if needed (SQLite would need to move to PostgreSQL/Redis)
- **Vertical**: SQLite handles the expected load for 2 apps easily
- **Service additions**: config-only, no code changes
