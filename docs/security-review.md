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
| F-3 | Low/Medium | Fixed | `make_query_key` lowercased/trimmed all string query/body values and stripped trailing slashes, conflating distinct case-sensitive values such as IDs or API keys. Cache keys are now exact/case-sensitive. |
| F-4 | Low | Fixed | `META_TRONOME_API_KEY` had no minimum-length check. Startup now refuses values shorter than 32 characters. |
| F-5 | Low | Fixed | `docker-compose.yml` deployed mutable `:latest`. Both services are pinned to the `d80e92f` image digest; the publish workflow also provides `:sha-<commit>` tags. |
| F-6 | Low | Fixed | `SECURITY.md` linked to a missing `docs/security-review.md`. This document supplies the review record and follow-ups. |
| F-7 | Low | Fixed | POST JSON bodies had no explicit size limit, and non-object JSON could cause a 500. POST bodies are capped at 1 MiB and must be JSON objects; oversized requests return 413 and non-object/invalid JSON returns 400. |

## Fixes in this branch

- **F-1:** `UpstreamClient` now uses `follow_redirects=False` and follows redirects manually. Only same-origin redirects (same scheme/host/port) are followed, up to 3 hops. Cross-origin redirects raise `UpstreamRedirectBlocked` and surface as HTTP 502 without contacting the target. Tests cover cross-origin blocking, same-origin redirects with auth preserved, redirect-loop bounding, and the transparent `forward_url` path.
- **F-2:** `Cache.put` stores UTF-8 byte lengths. Existing databases are backfilled once via a `PRAGMA user_version` migration. Tests cover non-ASCII accounting and legacy row migration.
- **F-3:** `make_query_key` no longer lowercases/trims values or strips trailing slashes. Keys are exact/case-sensitive; tests assert case, whitespace, and trailing-slash variants produce different keys.
- **F-4:** `Settings` requires `META_TRONOME_API_KEY` to be at least 32 characters and fails startup with a clear error otherwise.
- **F-5:** Compose pins both services to the `d80e92f` image digest. Future updates use the `media-of-moria-docker` skill's re-pin-before-pull procedure (resolve the digest, update every `image:` pin, validate, pull/up, verify).
- **F-7:** POST requests are capped at 1 MiB and must be JSON objects; oversized requests return 413 and invalid/non-object JSON returns 400. Tests cover both.

## Verification

- `ruff check` passes; all changed files are `ruff format`-clean.
- `pytest`: 87 passed (including redirect, cache-byte, case-sensitive-key, API-key-length, and POST-limit tests).
- `pip-audit -r requirements.txt`: no known vulnerabilities.
- Docker build (`meta-tronome:review`) and smoke: `/health` 200, unauthenticated `/proxy` 401, keyed `/admin/stats` 200, keyed `/proxy` 200.

## Residual risk / follow-ups

- No unresolved code findings from this review. The compose pin currently points at `d80e92f`; update it after the next release using the skill's re-pin-before-pull procedure.
- Exact cache keys can reduce hit rate for APIs that treat identifiers case-insensitively; that is the intentional correctness tradeoff.
- The 1 MiB POST cap and 32-character API-key minimum may need tuning for unusual deployments, but both fail closed rather than weaken security.
- Keep `META_TRONOME_API_KEY` unset only on loopback/trusted networks; otherwise set a long random value.
- The MITM CA remains a long-lived trust anchor when transparent mode is enabled; protect `/data/transparent-ca` and use a passphrase.
