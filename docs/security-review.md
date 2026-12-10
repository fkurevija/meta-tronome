# Security review — meta-tronome

Scope: the `main` branch of `fkurevija/meta-tronome` at the review commit. The
review covered the reverse proxy, the optional transparent MITM listener, the
SQLite cache, rate limiting, configuration, container/compose hardening, logs,
and dependency/image provenance.

Method: source review, focused adversarial tests (including local upstream
redirects), `ruff`, `pytest`, `pip-audit`, and a Docker build/smoke check.

## Findings

| ID | Severity | Status | Finding |
|----|----------|--------|---------|
| F-1 | High | Fixed | The upstream client followed redirects without restriction. A configured upstream could redirect the proxy to an arbitrary host; the proxy would fetch that host and return the response to the caller (SSRF). `httpx` 0.29 strips `Authorization`/`Cookie` on cross-origin redirects, so credential replay was not observed, but the follow itself was still an SSRF primitive. |
| F-2 | Medium | Fixed | Cache byte accounting used Python character counts (`len(payload)`) instead of UTF-8 bytes. Non-ASCII metadata could make `response_bytes` undercount the on-disk size, letting responses exceed `META_TRONOME_CACHE_MAX_BYTES`. |
| F-3 | Low/Medium | Residual | `make_query_key` lowercases and trims all string query/body values. This was intentional for case-insensitive metadata lookups, but it can conflate distinct case-sensitive values such as IDs or API keys. Not changed here to preserve hit rate; deployments with case-sensitive identifiers should use exact keys or avoid putting credentials/IDs in cacheable requests. |
| F-4 | Low | Residual | `META_TRONOME_API_KEY` has no minimum-length/entropy check. A short bearer key is easier to guess; document/require a long random value (e.g. 32+ chars) and rotate if exposed. |
| F-5 | Low | Residual | `docker-compose.yml` deploys `fkurevija/meta-tronome:latest`. Pin a version/digest for production supply-chain stability; the Dockerfile base image is already pinned by digest. |
| F-6 | Low | Fixed | `SECURITY.md` linked to a missing `docs/security-review.md`. This document supplies the review record and follow-ups. |
| F-7 | Low | Residual | POST JSON bodies are read without an explicit size limit, and valid non-object JSON (array/scalar) can cause a 500 in the cache-key builder. Add a body-size limit and reject non-object JSON at the route if these become reachable beyond localhost/trusted callers. |

## Fixes in this branch

- **F-1:** `UpstreamClient` now uses `follow_redirects=False` and follows redirects manually. Only same-origin redirects (same scheme/host/port) are followed, up to 3 hops. Cross-origin redirects raise `UpstreamRedirectBlocked` and surface as HTTP 502 without contacting the target. Tests cover cross-origin blocking, same-origin redirects with auth preserved, redirect-loop bounding, and the transparent `forward_url` path.
- **F-2:** `Cache.put` stores UTF-8 byte lengths. Existing databases are backfilled once via a `PRAGMA user_version` migration. Tests cover non-ASCII accounting and legacy row migration.

## Verification

- `ruff check` passes; all changed files are `ruff format`-clean.
- `pytest`: 80 passed (including the new redirect/cache tests).
- `pip-audit -r requirements.txt`: no known vulnerabilities.
- Docker build (`meta-tronome:review`) and smoke: `/health` 200, unauthenticated `/proxy` 401, keyed `/admin/stats` 200, keyed `/proxy` 200.

## Residual risk / follow-ups

- Keep `META_TRONOME_API_KEY` unset only on loopback/trusted networks; otherwise set a long random value.
- Pin the deployed image by digest/version rather than `latest`.
- Consider exact cache keys for deployments where metadata identifiers or credentials are case-sensitive.
- If POST endpoints are exposed beyond localhost, add a maximum request-body size and require object-shaped JSON.
- The MITM CA remains a long-lived trust anchor when transparent mode is enabled; protect `/data/transparent-ca` and use a passphrase.