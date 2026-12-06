# Security notes for meta-tronome

meta-tronome is a forward proxy that caches third-party metadata API responses and enforces per-service rate limits. It handles credentials, tokens, and cached data, so these rules apply:

## Security principles

- **No runtime git clones** — all code is pre-cloned; setup never executes git commands
- **No environment dumping** — only explicitly-named environment variables are read
- **Localhost binding by default** — the proxy binds to `127.0.0.1` unless `META_TRONOME_HOST` is explicitly set to a non-loopback address
- **No secrets in source** — API keys and tokens come from environment variables (`.env` or container secrets), never committed
- **Atomic cache writes** — SQLite writes are atomic; a crash cannot corrupt the cache
- **Cache is non-sensitive metadata** — third-party metadata responses are public-ish data, but the cache DB should still be treated as private (contains query patterns)
- **Rate limiting is fail-closed** — if the rate limiter cannot acquire a slot, requests wait or fail rather than bypassing
- **Transparent CA is a trust anchor** — when transparent HTTPS (MITM) is enabled, the generated CA can intercept the routed hostnames; protect the CA directory and rotate/regenerate it if compromised

## Security model

- The proxy listens on a configurable host/port. Default `127.0.0.1:8090` — localhost only.
- When deployed in Docker, bind to an internal Docker network, not published to the host unless explicitly needed.
- The proxy forwards requests to third-party APIs using their public endpoints. It does not store API keys for third-party services (the caller passes its own credentials in the request).
- Cached responses may include metadata from third-party services; treat the cache database as private data.

## Hardening pass (as applied)

- SQLite cache in WAL mode for concurrent read/write safety
- Atomic cache writes via temp file + rename
- Per-service rate limiting with configurable intervals via environment variables
- Upstream 429 handling: record backoff and return `Retry-After` to the caller
- No secrets in source; all configuration via environment variables

## Residual risk

- If the proxy is exposed to a network without authentication, any client can consume rate-limit budget. Bind to localhost or an internal network by default.
- Cached responses may become stale. TTLs mitigate this; long TTLs mean updates to upstream metadata may not propagate.
- AcoustID lookup caching is based on fingerprints (immutable), so it is effectively permanent; be aware of database growth over time.
