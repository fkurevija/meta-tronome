# Metadata Proxy Network Stack — Design

- **Status:** Design — decisions settled (D1–D6); Piece A (meta-tronome: reverse/forward + transparent HTTPS MITM) is implemented; Blissful/UMM integration (Piece B) is implemented in those repos (auto mode + D2 fallback); community distribution (Piece D) remains separate
- **Date:** 2026-12-05
- **Repo:** meta-tronome (proxy core); clients: Blissful, ultimate-music-manager (UMM)
- **Related code:** `app/main.py`, `app/upstream.py`, `app/rate_limiter.py`, `app/transparent.py`, `app/transparent_ca.py`, `app/proxy_core.py`, Blissful `extend/shared_rate_limiter.py` + `extend/acoustid_client.py` + `extend/discogs_client.py`, UMM `shared_rate_limiter.py` / `04I_polish_and_enrich_v6.py` (`NoOpWhenProxied`)

## 1. Overview

meta-tronome is a standalone caching + rate-limiting reverse/forward proxy for music metadata services (MusicBrainz, Discogs, AcoustID, iTunes, LrcLib, Shazam). Today only Blissful and UMM are explicitly wired to it. This design makes meta-tronome **ship standalone** and lets any app route its metadata through it with minimal or no app changes, via a dedicated, opt-in **network stack**. Blissful and UMM treat it as **optional** with a clear, user-aware fallback.

### Goals
- meta-tronome runs standalone (no dependency on Blissful/UMM).
- A dedicated, opt-in network stack for metadata proxying.
- Multiple access modes; **CA-free by default**, with CA/transparent-TLS as an opt-in.
- Blissful/UMM: auto-proxy when on the stack; explicit via UI/`.env`; else direct + shared rate limiter.
- Documentation so adopting the transparent/CA options is an informed choice (no misconceptions).

### Non-goals
- Not a general HTTP cache for arbitrary traffic — scoped to the known metadata services (+ configurable hosts).
- Does not defeat certificate pinning or hardcoded/non-configurable endpoints.

## 2. Current state (verified on media-of-moria)

- **meta-tronome (primary + standby)**: two instances — `meta-tronome-primary` (172.28.0.10) and `meta-tronome-backup` (172.28.0.11) — on a dedicated `meta-proxy` network (172.28.0.0/24), each running the transparent listener (443) + the reverse (8090), sharing ONE CA (`mt-ca`) + ONE cache/limiter (`mt-cache`) → single choke point. Published on the host as `127.0.0.1:8090` (primary) / `127.0.0.1:8091` (standby) for the reverse path. Restart policy `unless-stopped`.
- **meta-resolver** (172.28.0.2:53, on `meta-proxy` + `media`): health-aware DNS that hijacks the 6 metadata hosts (musicbrainz, discogs, acoustid, itunes, lrclib, shazam) → primary → standby → **real upstream only when both are down**; forwards everything else (lidarr, external). This is the docker-only transparent redirect (no host DNS hijack). The resolver is versioned at `resolver/dns.py` and serves a `/health` endpoint on `127.0.0.1:8090` so it satisfies the image `HEALTHCHECK` (which probes the app's `/health` on 8090) — without it the container reports unhealthy despite serving DNS correctly.
- **Blissful** (container): in transparent mode via the resolver (`meta_tronome_enabled:false`, real hostnames) with `REQUESTS_CA_BUNDLE` pointing at a **combined CA bundle** (system CAs + the meta-tronome CA) so non-metadata calls (Lidarr/Spotify) keep working; on `media-servers_media` + `meta-proxy`.
- **UMM** (host script, not a container): `META_TRONOME_URLS=http://127.0.0.1:8090,http://127.0.0.1:8091` (primary first); probes `/health`, uses the first reachable, falls back to **direct** only when all are down; same `/proxy/<service>/` convention; `NoOpWhenProxied(SharedRateLimiter())`.
- **Failover semantics**: when both instances are down, clients fall back to **direct/real upstream** — never to a third proxy.
- Practical per-mode how-to (reverse / transparent / forward / HA / direct): [docs/modes.md](modes.md).
- **~40 other containers** on the same network (sonarr, radarr, lidarr, navidrome, kometa, bazarr, audiobookshelf, mixarr, …) — none reference meta-tronome; they call upstreams directly.
- **Egress**: `gluetun` (WireGuard/ProtonVPN) carries some traffic; meta-tronome itself egresses direct from the host (not behind gluetun). No container sets `HTTP(S)_PROXY`/`ALL_PROXY`. Some services use `extra_hosts` for host overrides. All metadata services are **HTTPS**.
- **Deployed**: rejection logging (reason/status/Retry-After/body preview per rejection) + `/admin/stats` `rejections` map (commit 6283dfd) — used for diagnostics.

## 3. Access modes (how an app's traffic reaches meta-tronome)

| Mode | How the app reaches meta-tronome | CA needed? | HTTPS upstream cached? | Notes |
|------|--------------------------------|-----------|----------------------|-------|
| **Reverse** (default) | App sets its metadata base URL to meta-tronome (one base URL; meta-tronome infers the service from Host/path). | No | **Yes** — meta-tronome does the upstream TLS itself | Client↔proxy is plain HTTP on the network. Main no-CA path for HTTPS metadata. |
| **Forward** | App sets `HTTP(S)_PROXY=http://meta-tronome:8090`. | No (proxy hop) | HTTP yes; **HTTPS = CONNECT tunnel (no body cache)** unless MITM | Generic option; not the main HTTPS path without MITM. |
| **Transparent HTTP** | DNS/hosts override sends the metadata hostnames to meta-tronome; app keeps real hostnames, plaintext. | No | n/a (client uses plaintext) | Rare for these HTTPS services. |
| **Transparent HTTPS (MITM)** | DNS/hosts override; app keeps real hostnames over HTTPS; meta-tronome terminates TLS with a per-host cert from a local CA. | **Yes** (client must trust the CA) | **Yes** | Opt-in; build-now piece. Full caching + rate-limit. |

Notes:
- **Reverse** is the primary no-CA path: the proxy re-originates the upstream request, so it sees everything and caches HTTPS fine, while the client↔proxy hop stays plain HTTP (no CA).
- **Forward** without MITM only tunnels HTTPS (no body visibility), so it does not cache HTTPS metadata unless combined with MITM.

## 4. The CA boundary (explicit, documented)

- **Default is CA-free**: reverse mode. Client↔proxy is HTTP; the proxy owns upstream TLS. No client CA, full caching.
- **The CA is only for transparent HTTPS interception** — opt-in, clearly labeled, with install + per-runtime trust instructions.
- **Headline misconception to document**: "no CA" and "zero app config" do not fully coincide for HTTPS metadata. No-CA full caching means the app must use meta-tronome as its metadata endpoint (reverse). Zero-config transparency means MITM + CA. The docs will state this plainly.

## 5. The dedicated network stack

- An opt-in compose stack containing:
  - A dedicated Docker network (e.g. `meta-proxy`).
  - meta-tronome, attached with upstream egress.
  - **Optional** DNS component that resolves the known metadata hostnames to meta-tronome (for transparent mode).
  - **Optional** CA/terminator for HTTPS-transparent (MITM) mode.
- Apps opt in by joining the network and/or being started by the stack. Apps not on it are untouched — **no global redirects**, so unrelated apps cannot break.
- The stack is a convenience over standalone meta-tronome; it is not a requirement.
- **Scoping (decision): transparent DNS is dedicated-network-only.** Do not broadly override hostnames; only opted-in apps on the stack are affected.

## 6. Blissful & UMM integration

A metadata backend with this resolution order, applied to **both** apps:

1. **On the meta-proxy stack** (detected via a stack-set marker/env) → **auto-proxy** through meta-tronome (assume desired; the stack wires it, no user action).
2. **Else, explicitly configured** via UI or `.env` (base URL or proxy URL) → **proxy** through meta-tronome.
3. **Else** → **direct** upstream calls using the existing `SharedRateLimiter` (today's direct path).

- **Auto-mode failure (decision):** if meta-tronome is unreachable in auto mode, **log + surface an error and ask the user whether to fall back to direct + shared limiter** — no silent fallback. UX per app: UMM (CLI) prompts; Blissful (GUI) surfaces a notification/actionable setting. The fallback is a user choice, not automatic.
- When proxied, the local limiter is **skipped / NoOp'd** (the proxy owns limiting) — current behavior preserved.
- **Detection (decision):** a stack-set env var / marker is the signal — predictable and documented, **not** network-membership sniffing.
- **Config surface:** env vars + UI toggle; precedence documented (stack marker > explicit > direct+limiter).
- **Fallback limiter (confirmed):** the existing `SharedRateLimiter` (file-backed/shared state) — the direct-path fallback already implemented, used only when not proxied.

## 7. Adoption tiers

| Tier | Setup | CA | HTTPS metadata cached? | Integration needed |
|------|-------|----|------------------------|--------------------|
| 0 — Direct | none | — | no (calls upstream directly) | none |
| 1 — Reverse (no CA) | point metadata base URL at meta-tronome | no | **yes** | configure base URL (one) |
| 2 — Forward (no CA) | set `HTTP(S)_PROXY` | no | HTTP yes; HTTPS tunnels (no cache) unless MITM | set proxy env |
| 3 — Transparent HTTPS (CA) | DNS override + install CA (stack) | **yes** | **yes** | one-time CA install + DNS/stack; no app config |

## 8. Documentation & onboarding (first-class)

A clear "Metadata proxy" doc containing:
- What it is; an **"I want X → do Y"** guide.
- Per-mode setup: reverse / forward / transparent-HTTP / transparent-HTTPS+CA.
- CA install + per-runtime trust (host system store; container `SSL_CERT_FILE`/`REQUESTS_CA_BUNDLE` or mounted bundle; apps with custom-CA support).
- Network-stack setup; scoping and security.
- **Limitations** section.
- **"What you're choosing" callouts** for: CA/MITM (trust anchor, cert pinning, ops burden), transparent scope (opted-in apps only), single-point-of-failure, and app compatibility (needs a configurable base URL, proxy env, or DNS+trust; pinned/hardcoded endpoints will not transparently work).
- **Misconception guards**: no-CA ≠ zero-config for HTTPS; forward-proxy HTTPS is a tunnel unless MITM; the stack is optional; meta-tronome is standalone.

## 9. Decoupling & shipping

- **meta-tronome**: standalone image; no deps on Blissful/UMM.
- **Blissful / UMM**: optional proxy backend + direct fallback; ship independently.
- Optional **full-stack compose** (meta-tronome + optional DNS/CA + auto-wired Blissful/UMM) — convenience, not a requirement.
- The proxy HTTP API + `/health` + `/admin/stats` is the contract; document compatibility.

## 10. Rate limiting & observability

- **Proxied**: limiting is centralized at meta-tronome. One choke point → one upstream egress → one shared bucket (matches the per-WAN-IP intent; per-service confirmed acceptable).
- **Direct/fallback**: existing `SharedRateLimiter`.
- **Observability**: the deployed rejection logging + `/admin/stats` `rejections` map give per-mode validation and catch DNS/CA/mode issues.

## 11. Security

- The CA (if MITM is used) is a **trust anchor**: protect the key, scope to the metadata hostnames, distribute minimally, document rotation/revocation.
- Transparent scope: dedicated network only; no global redirects.
- Single point of failure: fallback is direct + shared limiter (user-initiated per D2). An active-passive second instance is an optional, configurable (B) deployment -- not the default (A); see §14.
- Egress: meta-tronome is direct (not gluetun); if VPN egress is ever required for metadata, that is a separate concern.

## 12. Build pieces (phased)

- **Piece A — meta-tronome**: forward-proxy mode + single-base-URL reverse (infer service) + optional transparent mode (DNS + CA/SNI MITM) behind flags, scoped to the dedicated network. **Transparent-HTTPS (CA/MITM) is a build-now piece, not deferred.**
- **Piece B — Blissful & UMM**: auto/explicit/direct backend resolution; auto-mode reachability → log/surface/ask fallback (per D2); preserve `NoOpWhenProxied` when proxied. `META_TRONOME_URLS` enables (B) active-passive failover (configurable); the default is (A) fallback-only.
- **Piece C — docs + stack compose**: community doc, CA installer, DNS/stack templates, examples, limitations.
- **Piece D — community distribution/onboarding**: per-runtime trust guide, examples, support/limitations messaging.

### Implementation status (Piece A — meta-tronome, this repo)

The meta-tronome side is implemented (`app/transparent.py`, `app/transparent_ca.py`, `app/proxy_core.py`; wired into `app/main.py`). Transparent HTTPS (MITM) works as designed:

- **Env vars**: `METATRONE_TRANSPARENT=1` enables the MITM listener; `METATRONE_TRANSPARENT_HOST`/`_PORT` set the bind address (default `0.0.0.0:8443`); `METATRONE_TRANSPARENT_CA_DIR` is the CA directory (a CA plus a per-host leaf cert are generated on first start); `METATRONE_TRANSPARENT_HOSTS="host=origin,..."` adds explicit host→origin routes alongside the configured services.
- **Cert model**: one CA issues a single leaf cert with a multi-SAN subject covering every routed hostname, so one listener port serves all of them. The hostnames are a **fixed set known at startup** — adding a host requires updating `METATRONE_TRANSPARENT_HOSTS` (or the service config) and restarting, since the cert is rebuilt with the new SAN. There is no dynamic/hostname-discovery cert; this keeps trust simple and matches the known-hostnames constraint.
- **Routing**: each connection is parsed (HTTP/1.1, origin-form), the `Host` header selects the origin, the request is forwarded with the service's auth, rate-limited per service, cached (JSON), and returned. One request per connection (simple and correct for these metadata APIs).
- **Trust**: clients must trust the generated CA (install the CA cert per runtime) — the documented "zero-config transparency ⇒ MITM + CA" consequence.
- **Verified by**: integration tests (`tests/test_transparent.py`) that run a real HTTPS upstream through the MITM proxy and assert caching (a second identical request is served from cache without hitting upstream), per-service rate limiting, unknown-host 404, and that a different path is a fresh upstream call.

## 13. Decisions (settled)

- **D1** — "On the stack" detection: stack-set env/marker (not network sniffing).
- **D2** — Auto-mode unreachable: log + surface error and **ask the user** whether to fall back to direct + shared limiter (no silent fallback).
- **D3** — Transparent HTTPS (CA/MITM) is **in scope, build now**.
- **D4** — Transparent DNS scope: **dedicated network only**.
- **D5** — Fallback limiter: existing `SharedRateLimiter` (confirmed).
- **D6** — Default CA-free (reverse); CA opt-in for transparent HTTPS.

## 14. Decisions (open items resolved)

Resolved by implementation:
- Transparent HTTPS host set is **fixed at startup** (known hostnames); adding a host = update `METATRONE_TRANSPARENT_HOSTS`/service config + restart (cert rebuilt with the new SAN). No dynamic host list.
- CA/route env-var names: `METATRONE_TRANSPARENT`, `METATRONE_TRANSPARENT_HOST`, `METATRONE_TRANSPARENT_PORT`, `METATRONE_TRANSPARENT_CA_DIR`, `METATRONE_TRANSPARENT_HOSTS`.

Resolved (by decision/implementation):
- Exact UX of the "ask the user" per app and whether the fallback is per-session or until re-enabled -- **resolved by implementation (Piece B)**: UMM prompts interactively (`04I._prompt_fallback`, default = fall back, cached per run); Blissful surfaces a notification (notifier hook) + the actionable meta-tronome toggle and falls back per-session (process lifetime).
- CA distribution specifics per runtime/container -- **resolved**: `docs/ca-install-and-onboarding.md` (per-runtime trust, containers, per-app, rotation/revocation) + `scripts/install-ca.sh` / `scripts/install-ca.ps1` convenience installers (dry-run by default).
- The stack-detection marker key -- **resolved**: `META_TRONOME_AUTO` (truthy = auto-proxy). Auto mode probes the proxy and falls back to direct + shared limiter on failure.
- Second meta-tronome instance / active-passive for HA -- **resolved (decision)**: (A) fallback-only is the **default**; (B) active-passive is a **configurable opt-in**, not the default. The apps (UMM, Blissful) support `META_TRONOME_URLS` (comma-separated, primary first): they probe endpoints in order, use the first reachable, and fall back to direct + shared limiter only when all are unreachable. Deploy (B) by running a standby instance and setting `META_TRONOME_URLS=<primary>,<standby>` on the apps; the software default stays single-endpoint (A).
- Precedence documented and implemented: stack marker > explicit config > direct+limiter.

### HA (B) deployment (optional, not the default)

Run a standby meta-tronome instance alongside the primary (same image; no
cross-instance coordination is needed for active-passive). Point each app at both
endpoints, primary first:

    META_TRONOME_URLS=http://meta-tronome:8080,http://meta-tronome-2:8080

The app probes the primary, then the standby, and uses the first reachable,
falling back to direct + shared limiter only when both are down. Only one proxy
is active per app at a time, so the single-choke-point rate-limit bucket is
preserved. The software default is (A) fallback-only; (B) is enabled by setting
this variable.
