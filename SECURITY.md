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
- The proxy uses optional per-service upstream credentials from `<SERVICE>_AUTH_TOKEN` (header or query parameter). It does not forward caller `Authorization`/`Cookie` headers, so callers cannot supply their own upstream credentials; configure them at the proxy.
- Cached responses may include metadata from third-party services; treat the cache database as private data.

## Hardening pass (as applied)

- SQLite cache in WAL mode for concurrent read/write safety, with parameterized
  queries (no SQL string interpolation); writes are atomic per-statement inside a
  transaction
- Bounded cache: oldest entries evicted once the table exceeds
  `META_TRONOME_CACHE_MAX_ENTRIES` (default 100,000; 0 = use default, negative = no cap)
- Cache keys are scoped to the upstream `base_url`, so a base-URL change cannot
  serve stale entries; keys are exact and case-sensitive, with no lowercasing or
  trimming, so distinct IDs/API keys cannot collide
- Per-service rate limiting with configurable intervals via environment variables;
  upstream 429 handling records backoff and returns `Retry-After` to the caller
- Optional API-key authentication: when `META_TRONOME_API_KEY` is set, `/proxy/*`
  and `/admin/stats` require `X-API-Key` or `Authorization: Bearer` (constant-time
  compare); `/health` stays open. Without the key set, the proxy is unauthenticated
  (loopback by default)
- Pinned dependencies (exact versions in `pyproject.toml`, `requirements.txt`,
  `uv.lock`); the Docker image installs from the pinned requirements export generated from the lockfile
- Transparent CA key encrypted at rest with `METATRONE_CA_KEY_PASSPHRASE` (legacy
  plaintext keys are re-encrypted on first start; startup refuses if an encrypted
  key has no passphrase). The CA is still a trust anchor — protect
  `/data/transparent-ca`
- MITM mode forwards only an allowlist of headers (Accept, Accept-Language,
  User-Agent); all other client headers (Authorization, Cookie, etc.) are stripped
- Logs redact credential-style values and long opaque tokens before writing
- Upstream redirects are followed only within the same origin (max 3 hops); cross-origin redirects are rejected with 502
- Cache `response_bytes` counts UTF-8 bytes; legacy databases are backfilled once on startup
- Dockerfile runs as non-root (`appuser`) with a `/health` HEALTHCHECK; compose
  drops all Linux capabilities, sets `no-new-privileges`, and mounts a tmpfs `/tmp`
- Optional API keys must be at least 32 characters; shorter configured values
  fail startup rather than weakening authentication
- POST JSON bodies are capped at 1 MiB and must be objects; oversized or
  non-object requests return 413/400
- Compose images are pinned by digest; update the `sha-<commit>` pin after each
  release so deployments do not silently follow `:latest`
- No secrets in source; all configuration via environment variables

## Residual risk / follow-ups

- If the proxy is exposed without `META_TRONOME_API_KEY` set and published beyond
  localhost, any client can consume rate-limit budget and fill the cache. Bind to
  localhost (default) or an internal network, set the API key, and don't publish
  the port beyond loopback.
- Upstream authentication is wired via `<SERVICE>_AUTH_TOKEN` with either a
  header (`<SERVICE>_AUTH_HEADER`, default Authorization) or a query parameter
  (`<SERVICE>_AUTH_QUERY_PARAM`, e.g. AcoustID's `api_key`); query mode takes
  precedence. See `docs/security-review.md`. Avoid embedding tokens in
  `*_BASE_URL`.
- The MITM CA is a long-lived (10-year) root trust anchor; use a passphrase and
  rotate/regenerate if the CA directory is compromised.
- Base image `python:3.12-slim` is pinned by digest in the `Dockerfile`
  (re-pin to pick up base-image security updates); dependency *versions* are pinned.
- The compose file pins the current `d80e92f` release; update those pins after
  the next release (the publish workflow pushes `:sha-<commit>`). Use a
  re-pin-before-pull procedure: resolve the published digest, update every
  `image:` pin, validate, pull/recreate, and verify the running digest.
- AcoustID fingerprint caching is effectively permanent (immutable fingerprints);
  expect slow database growth. Cached responses can go stale within their TTL.

See `docs/security-review.md` for the full findings, severity, method, and remaining follow-ups.
