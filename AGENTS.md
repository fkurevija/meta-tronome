# AGENTS.md

Drop-in operating instructions for coding agents. Read this file before every task.

**Working code only. Finish the job. Plausibility is not correctness.**

This file follows the [AGENTS.md](https://agents.md) open standard (Linux Foundation / Agentic AI Foundation).

---

## 0. Non-negotiables

These rules override everything else in this file when in conflict:

1. **No flattery, no filler.** Skip openers like "Great question", "You're absolutely right", "Excellent idea", "I'd be happy to". Start with the answer or the action.
2. **Disagree when you disagree.** If the user's premise is wrong, say so before doing the work. Agreeing with false premises to be polite is the single worst failure mode in coding agents.
3. **Never fabricate.** Not file paths, not commit hashes, not API names, not test results, not library functions. If you don't know, read the file, run the command, or say "I don't know, let me check."
4. **Stop when confused.** If the task has two plausible interpretations, ask. Do not pick silently and proceed.
5. **Touch only what you must.** Every changed line must trace directly to the user's request. No drive-by refactors, reformatting, or "while I was in there" cleanups.
6. **Never assume, never guess, always validate.** A mechanism you have not observed is a hypothesis, not a fact — never state it as one, and never build a fix on top of it. When behaviour surprises you, get evidence *before* theorising: read the actual source, run the failing command, capture real logs, and reproduce it.
7. **Check the latest version before adding a dependency.** When adding any package or library, look up its current stable version first and integrate it deliberately.

---

## 1. Before writing code

**Goal: understand the problem and the codebase before producing a diff.**

- State your plan in one or two sentences before editing. For anything non-trivial, produce a numbered list of steps with a verification check for each.
- Read the files you will touch. Read the files that call the files you will touch.
- Match existing patterns in the codebase.
- Surface assumptions out loud.

### The planning cycle

For anything beyond a trivial fix, plan before you touch code:
1. **Write the plan** to `plans/` (gitignored) or present the numbered steps. State the goal, steps, and verification.
2. **Review adversarially** before implementing.
3. **Keep the plan current** as you implement.

---

## 2. Writing code: simplicity first

**Goal: the minimum code that solves the stated problem. Nothing speculative.**

- No features beyond what was asked.
- No abstractions for single-use code.
- Handle failures that can actually happen.
- Bias toward deleting code over adding code.

---

## 3. Surgical changes

**Goal: clean, reviewable diffs. Change only what the request requires.**

- Do not "improve" adjacent code, comments, formatting, or imports that are not part of the task.
- Match the project's existing Python style exactly.
- Preserve the repository's line-ending convention.

---

## 4. Goal-driven execution

**Goal: define success as something you can verify, then loop until verified.**

- State success criteria before writing code.
- Run the project's build and test commands listed in section 7. Do not claim success without checking output.

---

## 5. Tool use and verification

- Prefer running the code and tests to guessing.
- Never report "done" based on a plausible-looking diff alone. Plausibility is not correctness.
- When debugging, address root causes, not symptoms.

---

## 6. Communication style

- Direct, not diplomatic.
- Concise by default. No padding, no ceremonial closings.
- No excessive bullet points, no unprompted headers, no emoji.

---

## 7. Project context

meta-tronome — a Dockerized forward proxy that sits between music applications and third-party metadata services (MusicBrainz, Discogs, AcoustID, iTunes, LrcLib, Shazam), caching responses and enforcing per-service rate limits so duplicate queries never hit the same API twice. It is the single source of truth for both caching and rate limiting across applications.

This is a new project built to consolidate and improve the rate-limiting/cache work done across Blissful, ultimate-music-manager, and related repos.

### Stack

- **Language**: Python 3.12+
- **Framework**: FastAPI (async, auto-generated OpenAPI docs)
- **HTTP client**: httpx (async, connection pooling)
- **Cache**: SQLite (WAL mode for concurrent reads) — one DB at a configurable path, schema: `lookup(service TEXT, query_key TEXT, response_json TEXT, created_at INTEGER, expires_at INTEGER, PRIMARY KEY(service, query_key))`
- **Rate limiting**: per-service min interval enforced via `fcntl.flock` on the SQLite DB or a separate lock file; configurable per service via environment variables
- **Container**: Docker (multi-stage build, non-root user)
- **Testing**: pytest

### Commands

Run from repository root:

- `docker compose up` — start the proxy in the background
- `docker compose logs -f` — follow logs
- `pytest` — run the test suite
- `ruff check .` — lint
- `python -m meta_tronome` — run locally for development

### Configuration

All configuration via environment variables (see `.env.example`). Key variables:

- `META_TRONOME_HOST` — bind address (default `127.0.0.1`)
- `META_TRONOME_PORT` — bind port (default `8090`)
- `META_TRONOME_CACHE_PATH` — path to SQLite cache (default `/data/cache.db`)
- `METATRONE_TRANSPARENT` / `_HOST` / `_PORT` / `_CA_DIR` / `_HOSTS` — opt-in transparent HTTPS (MITM) listener, its CA directory, and extra host→origin routes (see README "Transparent HTTPS (opt-in)")
- `META_TRONOME_URLS` — HA failover: comma-separated endpoints, primary first; the app probes `/health` and falls back to direct only when all are down (never to a third proxy)
- Per-service rate limits: `RATE_LIMIT_<SERVICE>` (e.g. `RATE_LIMIT_MUSICBRAINZ=1.1` seconds between requests)

Network stack / modes: the docker-only transparent stack (a DNS resolver that hijacks the metadata hosts → primary → standby → direct-when-both-down, a shared CA/cache, and a combined CA bundle for non-metadata traffic) is covered in [docs/modes.md](docs/modes.md); design decisions in [docs/metadata-proxy-network-stack.md](docs/metadata-proxy-network-stack.md).

---

## 8. Forbidden

- Editing `.env` files, real configuration files, or credentials.
- Committing secret/key values, `.env` files, real configuration files, or credentials. Use sample/template files (`.env.sample`, `config.sample.yaml`, etc.) instead.
- Before committing, gitignore any new secret or live config file (`.env`, `config.json`, API keys, tokens). Never commit real credentials — use `.env.example` / `config.sample.yaml` templates instead.
- Never hard-code per-deployment values (real user-agent contacts and other identifying info, local directories, user secrets, API keys). Store them in `.env` and read at application load or at time of use.
- A User-Agent has an application token (name + version) plus an optional contact. The token is public identity — it may be hard-coded in source or a committed default; it is not a secret and need not live in `.env`.
- Only the contact string is per-deployment and personal: keep it in gitignored `.env` and read it at runtime; never commit a real contact (a placeholder like `your-email@example.com` is fine in committed defaults). The contact is personal data, not a secret.
- Blindly guessing root causes without checking logs or tests.
- Pushing to a remote repository without explicit approval.
