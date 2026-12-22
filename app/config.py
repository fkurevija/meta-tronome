"""Configuration for meta-tronome."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field, fields

logger = logging.getLogger(__name__)

MIN_API_KEY_LENGTH = 32


def _env_float(key: str, default: float) -> float:
    value = os.environ.get(key)
    if value and value.strip():
        try:
            return float(value.strip())
        except ValueError:
            return default
    return default


def _env_int(key: str, default: int) -> int:
    value = os.environ.get(key)
    if value and value.strip():
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def _env_cache_limit(key: str, default: int | None) -> tuple[int | None, bool]:
    """Read a cache cap as ``(limit_or_None, is_unbounded)``.

    Unset or ``0`` falls back to ``default``. Note that ``0`` means "use the
    default", NOT "unbounded" — that keeps a stray ``0`` from silently turning
    the cache into an unbounded disk consumer. A negative value explicitly
    disables the cap (returns ``None``); callers should treat that as opt-in.
    """
    raw = os.environ.get(key)
    if raw is None or not raw.strip():
        return default, False
    try:
        value = int(raw.strip())
    except ValueError:
        return default, False
    if value == 0:
        return default, False
    if value < 0:
        return None, True
    return value, False


def _env_bool(key: str, default: bool) -> bool:
    value = os.environ.get(key)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _env_extra_hosts(raw: str) -> dict[str, str]:
    """Parse `host=origin,host2=origin2` into a mapping."""
    hosts: dict[str, str] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part or "=" not in part:
            continue
        host, _, origin = part.partition("=")
        if host.strip() and origin.strip():
            hosts[host.strip()] = origin.strip()
    return hosts


@dataclass
class ServiceConfig:
    """Configuration for a single upstream metadata service."""

    name: str
    base_url: str
    default_rate_limit: float  # seconds between requests
    default_ttl_days: int
    timeout: float = 15.0
    auth_header: str | None = None
    auth_env_var: str | None = None
    auth_query_param: str | None = None


def default_service_config(service: str) -> ServiceConfig:
    """Return a default ServiceConfig for unknown/unconfigured services.

    This provides a safe fallback when a service name is not found in
    the configured services mapping. Both RateLimiter and UpstreamClient
    use this for unknown service names.
    """
    return ServiceConfig(
        name=service,
        base_url="",
        default_rate_limit=1.0,
        default_ttl_days=90,
    )


@dataclass
class Settings:
    """Application settings, loaded from environment variables."""

    host: str = "127.0.0.1"
    port: int = 8090
    cache_path: str = "/data/cache.db"
    transparent_enabled: bool = False
    transparent_host: str = "0.0.0.0"
    transparent_port: int = 8443
    transparent_ca_dir: str = "/data/transparent-ca"
    transparent_extra_hosts: dict[str, str] = field(default_factory=dict)
    services: dict[str, ServiceConfig] = field(default_factory=dict)
    api_key: str | None = None
    cache_max_entries: int | None = 100_000
    cache_max_bytes: int | None = 1 << 30  # 1 GiB byte cap
    ca_key_passphrase: str | None = None

    def __post_init__(self) -> None:
        self.host = os.environ.get("META_TRONOME_HOST", self.host)
        self.port = _env_int("META_TRONOME_PORT", self.port)
        self.cache_path = os.environ.get("META_TRONOME_CACHE_PATH", self.cache_path)
        self.transparent_enabled = _env_bool("METATRONE_TRANSPARENT", self.transparent_enabled)
        self.transparent_host = os.environ.get("METATRONE_TRANSPARENT_HOST", self.transparent_host)
        self.transparent_port = _env_int("METATRONE_TRANSPARENT_PORT", self.transparent_port)
        self.transparent_ca_dir = os.environ.get(
            "METATRONE_TRANSPARENT_CA_DIR", self.transparent_ca_dir
        )
        self.transparent_extra_hosts = _env_extra_hosts(
            os.environ.get("METATRONE_TRANSPARENT_HOSTS", "")
        )
        self.api_key = os.environ.get("META_TRONOME_API_KEY", self.api_key)
        self.cache_max_entries, entries_unbounded = _env_cache_limit(
            "META_TRONOME_CACHE_MAX_ENTRIES", self.cache_max_entries
        )
        self.cache_max_bytes, bytes_unbounded = _env_cache_limit(
            "META_TRONOME_CACHE_MAX_BYTES", self.cache_max_bytes
        )
        if entries_unbounded or bytes_unbounded:
            logger.warning(
                "A cache cap is unbounded (negative value): "
                "max_entries=%s max_bytes=%s. The cache is not disk-bounded.",
                self.cache_max_entries,
                self.cache_max_bytes,
            )
        self.ca_key_passphrase = os.environ.get(
            "METATRONE_CA_KEY_PASSPHRASE", self.ca_key_passphrase
        )
        if self.api_key and len(self.api_key) < MIN_API_KEY_LENGTH:
            raise ValueError(
                f"META_TRONOME_API_KEY must be at least {MIN_API_KEY_LENGTH} characters; "
                "generate a long random value."
            )

    @classmethod
    def from_env(cls) -> Settings:
        """Build Settings from environment variables."""
        services: dict[str, ServiceConfig] = {}

        # Built-in service defaults; override via env vars.
        defaults: dict[str, dict] = {
            "musicbrainz": {
                "base_url": "https://musicbrainz.org/ws/2",
                "default_rate_limit": 1.1,
                "default_ttl_days": 90,
            },
            "discogs": {
                "base_url": "https://api.discogs.com",
                "default_rate_limit": 1.0,
                "default_ttl_days": 90,
            },
            "acoustid": {
                "base_url": "https://api.acoustid.org",
                "default_rate_limit": 0.4,
                "default_ttl_days": 365,
            },
            "itunes": {
                "base_url": "https://itunes.apple.com",
                "default_rate_limit": 1.0,
                "default_ttl_days": 90,
            },
            "lrclib": {
                "base_url": "https://lrclib.net",
                "default_rate_limit": 1.0,
                "default_ttl_days": 30,
            },
            "shazam": {
                "base_url": "https://api.shazam.com",
                "default_rate_limit": 1.0,
                "default_ttl_days": 365,
            },
        }

        for service, defaults_for_service in defaults.items():
            base_url = (
                os.environ.get(
                    f"{service.upper()}_BASE_URL",
                    defaults_for_service["base_url"],
                )
                or defaults_for_service["base_url"]
            )
            rate_limit = _env_float(
                f"RATE_LIMIT_{service.upper()}",
                defaults_for_service["default_rate_limit"],
            )
            ttl_days = _env_int(
                f"CACHE_TTL_{service.upper()}",
                defaults_for_service["default_ttl_days"],
            )
            # Optional per-service upstream auth: <SERVICE>_AUTH_TOKEN enables it.
            # Header mode: <SERVICE>_AUTH_HEADER overrides the header name
            # (default Authorization). Query mode: <SERVICE>_AUTH_QUERY_PARAM names
            # the query parameter (e.g. AcoustID api_key). Query mode wins if set.
            auth_token_var = f"{service.upper()}_AUTH_TOKEN"
            auth_header: str | None = None
            auth_query_param: str | None = None
            auth_env_var: str | None = None
            if os.environ.get(auth_token_var):
                auth_env_var = auth_token_var
                query_param_var = f"{service.upper()}_AUTH_QUERY_PARAM"
                if os.environ.get(query_param_var):
                    auth_query_param = os.environ[query_param_var]
                else:
                    auth_header = os.environ.get(f"{service.upper()}_AUTH_HEADER", "Authorization")
            services[service] = ServiceConfig(
                name=service,
                base_url=base_url,
                default_rate_limit=rate_limit,
                default_ttl_days=ttl_days,
                auth_header=auth_header,
                auth_env_var=auth_env_var,
                auth_query_param=auth_query_param,
            )

        return cls(services=services)


# Module-level singleton, initialized at import time. Modules import this
# object by name, so it is refreshed in place by ``reset_settings()`` rather
# than replaced.
settings = Settings.from_env()


def reset_settings() -> Settings:
    """Re-read the environment into the shared ``settings`` object, in place.

    Modules hold a reference to the singleton (``from .config import settings``),
    so replacing the object would leave them stale. Copying the fresh field
    values into the existing instance keeps every reference valid. Intended
    for tests and for code that changes environment variables at runtime.
    """
    fresh = Settings.from_env()
    for f in fields(Settings):
        setattr(settings, f.name, getattr(fresh, f.name))
    return settings
