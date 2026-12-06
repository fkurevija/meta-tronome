# Modes — how apps reach meta-tronome

meta-tronome can serve your apps in several ways. **Reverse (CA-free) is the default**;
**transparent HTTPS (MITM) is opt-in**; when the proxy is unavailable, apps fall back to
**direct** upstream calls. You can run a single instance or a **primary + standby pair** for
failover. This is the practical how-to; the design rationale is in
[docs/metadata-proxy-network-stack.md](metadata-proxy-network-stack.md) and the CA-trust
steps in [docs/ca-install-and-onboarding.md](ca-install-and-onboarding.md).

> **The one thing to internalize:** "no CA" and "zero app config" do not fully coincide for
> HTTPS metadata. No-CA full caching means the app must use meta-tronome as its metadata
> endpoint (**reverse**). Zero-config transparency means **MITM + a CA** the client trusts.
> Both are supported; pick per what you need.

## Pick your mode

| I want to… | Mode | Setup in one line | CA needed? | Details |
|---|---|---|---|---|
| Point apps at meta-tronome as their metadata endpoint (best no-CA path, full HTTPS cache) | **Reverse** (default) | Set the app's metadata base URL to `http://127.0.0.1:8090` (or `http://meta-tronome:8090` on a container network) and use `/proxy/<service>/…` | No | [Reverse](#reverse-default) |
| Keep app hostnames and cache HTTPS end-to-end with no app config | **Transparent HTTPS (MITM)** — opt-in, **docker-only** | Enable the transparent listener + put opted-in apps on the stack network with a DNS/resolver that sends the metadata hosts to the proxy; trust the CA. | **Yes** | [Transparent HTTPS](#transparent-https-opt-in-docker-only) |
| Use meta-tronome as a generic HTTP/HTTPS forward proxy | **Forward** | Set `HTTP(S)_PROXY=http://meta-tronome:8090`. | No (proxy hop) | [Forward](#forward-no-ca) |
| Survive a meta-tronome outage | **HA primary + standby** (failover) | Run a standby sharing the CA/cache; point apps at both (`META_TRONOME_URLS=primary,standby`) or use the stack's health-aware resolver. When **both** are down, apps fall back to **direct**. | Same as the mode above | [HA primary + standby](#ha-primary--standby) |
| Not use the proxy at all | **Direct** | App calls the metadata service directly with its own rate limiter. | — | [Direct](#direct-fallback) |

---

## Reverse (default)

The app sets its metadata base URL to meta-tronome and keeps using the `/proxy/<service>/…`
path. meta-tronome infers the service and re-originates the upstream TLS itself, so the
client↔proxy hop is plain HTTP (no CA) and HTTPS metadata is still cached end-to-end.

Setup:

1. Run meta-tronome (the published image or your build) — see the README Quick Start.
2. Point the app's metadata base URL at `http://127.0.0.1:8090` (host) or
   `http://meta-tronome:8090` (on a shared Docker network), and let it append
   `/proxy/<service>/…`. Blissful and UMM take the base URL and append the path themselves.
3. Done — no CA, no DNS changes. This is UMM's mode and the default.

Notes:
- The app must be configurable to use a base URL / proxy URL. Apps with hardcoded or
  pinned endpoints will not route through reverse mode.
- Per-service rate limits are owned by meta-tronome (one choke point).

## Transparent HTTPS (opt-in, docker-only)

Intercepts TLS so apps keep their real hostnames and HTTPS is cached end-to-end with no app
config. On first start the proxy generates a local CA and a leaf cert for the routed host
names; clients must trust that CA. This is **docker-only**: the redirect is done by the stack's
network + a DNS resolver, never by hijacking the host's DNS (which would affect every process
on the machine).

Setup (the network-stack shape):

1. **Enable the transparent listener** on the instance (off by default):
   ```
   METATRONE_TRANSPARENT=1
   METATRONE_TRANSPARENT_HOST=0.0.0.0
   METATRONE_TRANSPARENT_PORT=443        # 443 on the pair; 8443 is the standalone default
   METATRONE_TRANSPARENT_CA_DIR=/data/transparent-ca   # persist + share across the pair
   # host=origin pairs for services not covered by a configured service (comma-separated):
   METATRONE_TRANSPARENT_HOSTS=musicbrainz.org=https://musicbrainz.org,api.discogs.com=https://api.discogs.com
   ```
2. **Put the routed apps on the dedicated network** (e.g. `meta-proxy`) and start the optional
   **DNS resolver** that resolves the known metadata hostnames to the proxy
   (primary → standby → real upstream only when both are down). Only opted-in apps on the
   network are affected — there are no global redirects.
3. **Trust the CA** — install the generated `$METATRONE_TRANSPARENT_CA_DIR/ca.crt` into each
   client's trust store, or point the client at a **combined bundle** that includes it *plus
   your existing roots* (so non-metadata calls — Lidarr, Spotify, GitHub, etc. — keep working
   without interception). For containers, mount the CA and set `REQUESTS_CA_BUNDLE`/`SSL_CERT_FILE`
   to the combined bundle. Full per-runtime steps: [docs/ca-install-and-onboarding.md](ca-install-and-onboarding.md).
4. **Persist the CA** (volume/bind) so it survives restarts, and **share the same CA** across
   a primary + standby (they load one CA + one cache → single choke point).
5. **Leave the app's base URL/HTTPS untouched** — the proxy terminates and re-originates TLS.

```
App (real hostname, HTTPS)
   │  DNS/resolver → meta-tronome:443
   ▼
┌───────────────────┐  TLS terminated with local CA  ┌──────────────────┐
│   meta-tronome    │───────────────────────────────│  upstream (real   │
│  (MITM, cached,   │                               │  TLS)            │
│   rate-limited)   │                               │                  │
└───────────────────┘                               └──────────────────┘
```

Notes:
- Hostnames are a **fixed set known at startup** — add one by updating
  `METATRONE_TRANSPARENT_HOSTS`/service config and restarting (the cert is rebuilt with the
  new SAN). There is no dynamic/discovery cert.
- The generated CA is a **trust anchor** — protect `METATRONE_TRANSPARENT_CA_DIR` (it can
  intercept the routed hosts while the mode is on).
- Only the configured/routed hostnames are intercepted; everything else on the client keeps
  using its normal trust (which is why the combined bundle matters).

## Forward (no CA)

Set the app's `HTTP(S)_PROXY=http://meta-tronome:8090`. The proxy owns the rate limit/cache
for HTTP; for HTTPS it becomes a CONNECT tunnel (no body visibility/cache) unless combined
with MITM. Generic option — not the main HTTPS path without MITM.

## HA primary + standby (failover)

For redundancy, run a standby alongside the primary. They share the CA and the cache/limiter
(same volumes), so there is one choke point and one CA. Two ways to fail over:

- **Apps point at both endpoints** (primary first): `META_TRONOME_URLS=<primary>,<standby>`.
  The app probes each (`/health`) and uses the first reachable; it falls back to **direct**
  only when **all** are unreachable.
- **The stack's health-aware resolver** (transparent mode): the resolver returns the primary,
  fails over to the standby when the primary is down, and returns the **real upstream IP**
  (direct) only when **both** are down.

```
both up      -> primary
primary down -> standby
both down    -> direct / real upstream (NOT a third proxy)
```

Notes:
- The failover target is **direct**, never another proxy — when the pair is down, clients go
  to the real services.
- Only one proxy is active per app at a time, so the single-choke-point rate-limit bucket is
  preserved.
- HA is an opt-in deployment; the software default is a single instance.

## Direct (fallback)

When the proxy is not configured, unreachable, or both HA instances are down, apps call the
metadata service directly with their own rate limiter (e.g. UMM's `SharedRateLimiter`, or the
app's native limiter). No CA, no proxy. This is always the ultimate fallback.

## What you're choosing

- **CA/MITM (transparent):** you introduce a trust anchor (`ca.key` can intercept the routed
  hosts). Scope it to opted-in apps on the dedicated network; protect the CA dir.
- **Transparent scope:** only opted-in apps on the stack are affected; no global redirects.
- **Single point of failure:** a single instance is a SPOF — use HA (primary + standby) if
  that matters; when both are down, everything falls back to direct.
- **App compatibility:** needs a configurable base URL (reverse), `HTTP(S)_PROXY` (forward), or
  DNS + a trusted CA (transparent). Pinned/hardcoded endpoints will not transparently work.
- **Docker-only transparent:** the transparent redirect is network-scoped (docker), not a host
  DNS hijack, so unrelated host processes are unaffected.

## Limitations

- Forward-proxy HTTPS without MITM is a tunnel (no body cache) — the CA only matters for
  transparent MITM.
- "No CA" ≠ "zero config" for HTTPS metadata (see the intro).
- The transparent host set is fixed at startup (no dynamic discovery).
- CA rotation/revocation is manual (see the CA onboarding doc).
- If VPN egress is required for metadata, that is a separate concern (meta-tronome egresses
  direct unless you route it).

## Verify it works

- Reverse: a proxied request should return the upstream data and `/admin/stats` should show the
  traffic (cache misses → hits). `GET /health` → `{"status":"ok"}`.
- Transparent: after trusting the CA and wiring the resolver, a metadata request through the
  proxy should succeed with no cert warning and appear in `/admin/stats`.
- Failover: stop the primary (and confirm the standby serves), then stop both and confirm the
  app falls back to direct (real upstream) rather than erroring.

## See also

- [README](README.md) — quick start + the transparent opt-in section + configuration.
- [Design: metadata proxy network stack](docs/metadata-proxy-network-stack.md) — decisions (D1–D6),
  adoption tiers, HA (B), decoupling.
- [CA installation & onboarding](docs/ca-install-and-onboarding.md) — per-runtime trust, containers,
  per-app notes, rotation/revocation.
