"""Configuration for meta-tronome."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict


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


@dataclass
class Settings:
    """Application settings, loaded from environment variables."""

    host: str = "127.0.0.1"
    port: int = 8080
    cache_path: str = "/data/cache.db"
    services: Dict[str, ServiceConfig] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.host = os.environ.get("META_TRONOME_HOST", self.host)
        self.port = _env_int("META_TRONOME_PORT", self.port)
        self.cache_path = os.environ.get("META_TRONOME_CACHE_PATH", self.cache_path)

    @classmethod
    def from_env(cls) -> "Settings":
        """Build Settings from environment variables."""
        services: Dict[str, ServiceConfig] = {}

        # Built-in service defaults; override via env vars.
        defaults: Dict[str, dict] = {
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
            base_url = os.environ.get(
                f"{service.upper()}_BASE_URL",
                defaults_for_service["base_url"],
            ) or defaults_for_service["base_url"]
            rate_limit = _env_float(
                f"RATE_LIMIT_{service.upper()}",
                defaults_for_service["default_rate_limit"],
            )
            ttl_days = _env_int(
                f"CACHE_TTL_{service.upper()}",
                defaults_for_service["default_ttl_days"],
            )
            services[service] = ServiceConfig(
                name=service,
                base_url=base_url,
                default_rate_limit=rate_limit,
                default_ttl_days=ttl_days,
            )

        return cls(services=services)


# Module-level singleton, initialized at import time.
settings = Settings.from_env()
