# meta-tronome

A single Docker container that sits between your apps and music metadata services, caching lookups and enforcing per-service rate limits so duplicate queries never hit the same API twice.

![Docker Pulls](https://img.shields.io/docker/pulls/fkurevija/meta-tronome.svg?style=for-the-badge)
![Docker Stars](https://img.shields.io/docker/stars/fkurevija/meta-tronome.svg?style=for-the-badge)

## What it does

- **Caching**: stores responses from MusicBrainz, Discogs, AcoustID, iTunes, LrcLib, and Shazam, keyed by a normalized query (artist + title + optional album/year/duration). Duplicate queries — even from different applications — are served from the cache without hitting the upstream API.
- **Rate limiting**: enforces per-service minimum intervals so a burst of lookups across multiple applications is spread out. Configurable per service via environment variables.
- **Single source of truth**: one process owns both the cache and the rate limiter, so there's no shared-file locking or cross-process coordination needed.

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

## Configuration

All configuration via environment variables (copy from `.env.example`):

| Variable | Default | Purpose |
|----------|---------|---------|
| `META_TRONOME_HOST` | `127.0.0.1` | Bind address |
| `META_TRONOME_PORT` | `8090` | Bind port |
| `META_TRONOME_CACHE_PATH` | `/data/cache.db` | SQLite cache path |
| `RATE_LIMIT_<SERVICE>` | service-specific | Min seconds between requests per service |

Example service rate limits: `RATE_LIMIT_MUSICBRAINZ=1.1`, `RATE_LIMIT_DISCOGS=1.0`, `RATE_LIMIT_ACOUSTID=0.4`, `RATE_LIMIT_ITUNES=1.0`, `RATE_LIMIT_LRCLIB=1.0`.

## Security

- Binds to localhost by default; do not expose to a network without authentication
- No secrets stored in the proxy — it forwards requests using your credentials
- Cache contains only public metadata; treat the DB as private (contains query patterns)
- See [SECURITY.md](SECURITY.md) for details

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). This follows the [AGENTS.md](AGENTS.md) open standard.
