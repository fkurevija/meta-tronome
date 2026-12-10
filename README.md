# meta-tronome

A single Docker container that sits between your apps and music metadata services, caching lookups and enforcing per-service rate limits so duplicate queries never hit the same API twice.

![Docker Pulls](https://img.shields.io/docker/pulls/fkurevija/meta-tronome.svg?style=for-the-badge)
![Docker Stars](https://img.shields.io/docker/stars/fkurevija/meta-tronome.svg?style=for-the-badge)

## What it does

- **Caching**: stores responses from MusicBrainz, Discogs, AcoustID, iTunes, LrcLib, and Shazam, keyed by a normalized query (artist + title + optional album/year/duration). Duplicate queries — even from different applications — are served from the cache without hitting the upstream API.
- **Rate limiting**: enforces per-service minimum intervals so a burst of lookups across multiple applications is spread out. Configurable per service via environment variables.
- **Single source of truth**: one process owns both the cache and the rate limiter, so there's no shared-file locking or cross-process coordination needed.
- **Optional transparent HTTPS (MITM)**: opt-in mode that intercepts TLS with a local CA, so apps keep their real hostnames and HTTPS metadata is cached end-to-end. Requires trusting the generated CA; the default remains CA-free reverse proxying.

## Architecture

```
┌──────────────┐      ┌──────────────┐
│   Blissful   │      │ ultimate-music-│
│  (Python)    │      │    manager     │
└──────┬───────┘      └──────┬───────┘
       │                    │
       │  HTTP (localhost)  │
       └────────┬───────────┘
                │
        ┌───────▼────────┐
        │  meta-tronome  │
        │   (Docker)     │
        └───────┬────────┘
                │
    ┌───────────┼───────────┬───────────┐
    │           │           │           │
MusicBrainz  Discogs   AcoustID    iTunes/LrcLib
```

Requests flow through the proxy: cache lookup first (hit returns immediately, no rate-limit budget consumed), miss → acquire rate-limit slot → forward to upstream → cache response → return.

The diagram above is the default **reverse** path (CA-free: the proxy re-originates upstream TLS, so the client↔proxy hop stays plain HTTP). An opt-in **transparent HTTPS** mode instead intercepts TLS with a local CA while apps keep their real hostnames.

## Modes

meta-tronome serves apps several ways: **reverse** (default, CA-free), **transparent HTTPS / MITM** (opt-in, docker-only), **forward** (no CA), and **direct** (the fallback when the proxy is down). For redundancy you can run a **primary + standby pair**; when **both** are down, clients fall back to **direct** (never to a third proxy). Per-mode setup, the docker-only network stack (resolver + shared CA/cache), the HA failover, and "what you're choosing" callouts are in the full **[Modes guide](docs/modes.md)**. Design rationale: [docs/metadata-proxy-network-stack.md](docs/metadata-proxy-network-stack.md); CA-trust steps: [docs/ca-install-and-onboarding.md](docs/ca-install-and-onboarding.md).

## Quick Start

Pull the published image from Docker Hub and run it:

```bash
docker pull fkurevija/meta-tronome:latest
docker run -d --name meta-tronome -p 127.0.0.1:8090:8090 fkurevija/meta-tronome:latest
```

Or build from source instead (a local option — handy for unreleased changes):

```bash
docker build -t meta-tronome .
docker run -d --name meta-tronome -p 127.0.0.1:8090:8090 meta-tronome
```

With Docker Compose, `docker compose up -d` pulls `fkurevija/meta-tronome:latest`
(uncomment the `build:` line to build locally instead).

Then point your apps' metadata API base URLs at `http://127.0.0.1:8090/proxy/<service>/...`.
Blissful and UMM take the base URL `http://127.0.0.1:8090` and append the
`/proxy/<service>/` path themselves.

## Transparent HTTPS (opt-in)

Intercepts TLS so apps keep their real hostnames and HTTPS metadata is cached end-to-end. On first start the proxy generates a local CA and a multi-SAN leaf cert for the configured host names; clients must trust that CA. This is **docker-only** (the redirect is the stack's network + DNS resolver, never a host DNS hijack) and additive to the default CA-free reverse mode. In a primary + standby deployment the pair shares one CA + cache; when **both** are down, clients fall back to **direct** (real upstream), not to a third proxy.

Enable it (environment variables — see [Configuration](#configuration) and `.env.example`):

```bash
METATRONE_TRANSPARENT=1
METATRONE_TRANSPARENT_HOST=0.0.0.0
METATRONE_TRANSPARENT_PORT=443        # 443 on the pair; 8443 is the standalone default
METATRONE_TRANSPARENT_CA_DIR=/data/transparent-ca
# host=origin pairs for services not covered by a configured service (comma-separated):
METATRONE_TRANSPARENT_HOSTS=musicbrainz.org=https://musicbrainz.org,api.discogs.com=https://api.discogs.com
```

Then:

1. **Trust the CA** — install the generated `$METATRONE_TRANSPARENT_CA_DIR/ca.crt` into each client's trust store (or point `SSL_CERT_FILE` / `REQUESTS_CA_BUNDLE` at it). Containers need the CA mounted/trusted; a client that doesn't trust it will reject the intercepted cert. For clients that also make non-metadata calls (Lidarr, Spotify, GitHub), point them at a **combined bundle** (meta-tronome CA + your existing roots) so those keep working un-intercepted — see [docs/ca-install-and-onboarding.md](docs/ca-install-and-onboarding.md).
2. **Redirect DNS/hosts via the stack's resolver** — on the dedicated network, a health-aware resolver points the metadata hostnames at the proxy (primary → standby → real upstream only when both are down) while leaving the apps' base URLs and HTTPS untouched; the proxy terminates and re-originates TLS. Only opted-in apps on the network are affected (no global redirects).
3. **Persist + share the CA** — mount `METATRONE_TRANSPARENT_CA_DIR` as a volume so the CA/cert survives restarts, and share the same CA/cache across a primary + standby (one choke point).
4. **Install the CA per runtime** — full per-runtime host/container/per-app guide: [docs/ca-install-and-onboarding.md](docs/ca-install-and-onboarding.md) (convenience installers: `scripts/install-ca.sh`, `scripts/install-ca.ps1`).

```
App (real hostname, HTTPS)
   │  DNS/hosts → meta-tronome:8443
   ▼
┌───────────────────┐  TLS terminated with local CA  ┌──────────────────┐
│   meta-tronome    │───────────────────────────────│  upstream (real   │
│  (MITM, cached,   │                               │  TLS)            │
│   rate-limited)   │                               │                  │
└───────────────────┘                               └──────────────────┘
```

Notes:

- Hostnames are a **fixed set known at startup** — add one by updating `METATRONE_TRANSPARENT_HOSTS`/service config and restarting (the cert is rebuilt with the new SAN). There is no dynamic/discovery cert.
- The generated CA is a **trust anchor** — protect `METATRONE_TRANSPARENT_CA_DIR` (it can intercept the routed hosts while the mode is on).
- **HA + failover:** run a primary + standby (shared CA/cache) or point apps at both (`META_TRONOME_URLS`); when **both** are down, clients fall back to **direct**. The pair publishes reverse host ports `127.0.0.1:8090` (primary) / `8091` (standby) for the no-CA/reverse path.
- **Docker-only:** the redirect is network-scoped (docker), not a host DNS hijack — unrelated host processes are unaffected.
- Design: [docs/metadata-proxy-network-stack.md](docs/metadata-proxy-network-stack.md) · [Modes guide](docs/modes.md)

## Configuration

All configuration via environment variables (copy from `.env.example`):

| Variable | Default | Purpose |
|----------|---------|---------|
| `META_TRONOME_HOST` | `127.0.0.1` | Bind address |
| `META_TRONOME_PORT` | `8090` | Bind port |
| `META_TRONOME_CACHE_PATH` | `/data/cache.db` | SQLite cache path |
| `META_TRONOME_API_KEY` | (empty) | When set, `/proxy/*` and `/admin/stats` require `Authorization: Bearer <key>` or `X-API-Key: <key>`; must be 32+ characters (shorter values fail startup); leave empty only on loopback/trusted networks |
| `META_TRONOME_CACHE_MAX_ENTRIES` | 100000 | Max cached rows (oldest evicted when exceeded). 0 = use default; negative = no cap (unbounded) |
| `META_TRONOME_CACHE_MAX_BYTES` | 1073741824 (1 GiB) | Hard cap on total cached response bytes (predictable disk ceiling); oldest evicted when exceeded. 0 = use default; negative = no cap (unbounded) |
| `METATRONE_CA_KEY_PASSPHRASE` | (empty) | When set, encrypt the transparent CA key at rest (and re-encrypt an existing plaintext key on first start) |
| `META_TRONOME_URLS` | (empty) | HA: comma-separated endpoints, primary first; the app probes `/health` and falls back to direct when all are down |
| `METATRONE_TRANSPARENT` | `false` | Enable the transparent HTTPS (MITM) listener |
| `METATRONE_TRANSPARENT_HOST` | `0.0.0.0` | Transparent listener bind address |
| `METATRONE_TRANSPARENT_PORT` | `8443` (443 on the pair) | Transparent listener port |
| `METATRONE_TRANSPARENT_CA_DIR` | `/data/transparent-ca` | CA directory (CA + cert generated on first start) |
| `METATRONE_TRANSPARENT_HOSTS` | (empty) | Extra `host=origin` routes, comma-separated |
| `RATE_LIMIT_<SERVICE>` | service-specific | Min seconds between requests per service |

Example service rate limits: `RATE_LIMIT_MUSICBRAINZ=1.1`, `RATE_LIMIT_DISCOGS=1.0`, `RATE_LIMIT_ACOUSTID=0.4`, `RATE_LIMIT_ITUNES=1.0`, `RATE_LIMIT_LRCLIB=1.0`.

### Caching
The cache is a single SQLite DB (`META_TRONOME_CACHE_PATH`, WAL mode) shared by all instances. Two caps evict the oldest entries (by insertion time) when exceeded: a row cap (`META_TRONOME_CACHE_MAX_ENTRIES`, default 100000) and a byte cap (`META_TRONOME_CACHE_MAX_BYTES`, default 1 GiB). The byte cap is the hard disk ceiling; for typical response sizes the row cap binds first (~500 MB), so set the row cap to `-1` (unbounded) if you want the byte cap to be the active limit up to 1 GiB. On-disk usage runs somewhat above the cached-byte total due to SQLite overhead (WAL, indexes, page size). `0` means "use the default"; a negative value means unbounded (no disk bound — not recommended). `GET /admin/stats` reports current size, utilization and eviction counts. Cache keys are exact/case-sensitive, and `response_bytes` is UTF-8 size.

## Observability

Rejections are logged with their upstream reason and counted per reason.

- `GET /admin/stats` returns the cache plus upstream counters, including a `rejections` map keyed by reason, e.g. `{"upstream_503": 2, "upstream_rate_limited": 1, "upstream_request_failed": 1}`.
- Each final rejection is logged at WARNING (4xx/429) or ERROR (5xx/502) with `service`, `method`, `path`, `reason`, `status`, `retry_after`, a truncated upstream body preview (`upstream_body`), and the exception (`exc`), e.g.:
  `rejected service=musicbrainz method=GET path=/ws/2/recording/mbdiff_792468 reason=upstream_503 status=503 retry_after=None upstream_body='...' exc=None`
- Transient failures that are retried (5xx or request errors) are logged at INFO before the retry; only the final outcome is counted as a rejection.

## Security

- Binds to localhost by default; set `META_TRONOME_API_KEY` (32+ random characters) and deploy clients that send it to require authentication on `/proxy/*` and `/admin/stats` (`/health` stays open)
- The cache is bounded by `META_TRONOME_CACHE_MAX_ENTRIES` (rows) and `META_TRONOME_CACHE_MAX_BYTES` (bytes, the disk ceiling); oldest evicted when exceeded. `0` = default, negative = unbounded (see Caching)
- Cache keys are exact/case-sensitive (no lowercasing/trimming), and `response_bytes` counts UTF-8 bytes
- POST JSON bodies are capped at 1 MiB and must be objects; oversized or non-object requests return 413/400
- Upstream credentials are read from `<SERVICE>_AUTH_TOKEN` at request time and are not logged or cached. Caller `Authorization`/`Cookie` headers are stripped, so configure upstream credentials at the proxy rather than passing them per request.
- Cache contains only public metadata; treat the DB as private (contains query patterns)
- If transparent HTTPS (MITM) is enabled, the generated CA is a **trust anchor** — protect the CA directory (it can intercept the routed hostnames while the mode is on)
- See [SECURITY.md](SECURITY.md) for details

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). This follows the [AGENTS.md](AGENTS.md) open standard.

## 🤖 AI Disclosure

Portions of this codebase, documentation, or tests were generated or refactored with the assistance of AI tools (e.g. GitHub Copilot, Claude, ChatGPT). All AI-generated outputs have been reviewed, tested, and verified by human maintainers.
