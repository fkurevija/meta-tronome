"""Tests for the shared unknown-service fallback and in-place settings reset."""

from __future__ import annotations

import pytest

from app import config
from app.config import default_service_config, reset_settings, settings
from app.rate_limiter import RateLimiter
from app.upstream import UpstreamClient


@pytest.fixture
def restore_settings():
    """Re-sync the singleton with the environment after a test mutates it."""
    yield
    reset_settings()


def test_default_service_config_fallback_values():
    cfg = default_service_config("nonexistent")
    assert cfg.name == "nonexistent"
    assert cfg.base_url == ""
    assert cfg.default_rate_limit == 1.0
    assert cfg.default_ttl_days == 90
    assert cfg.auth_env_var is None


def test_rate_limiter_and_upstream_share_unknown_service_fallback(tmp_path):
    cache = type("C", (), {"path": str(tmp_path / "c.db")})()
    limiter = RateLimiter(cache, lock_dir=str(tmp_path / "locks"))
    try:
        client = UpstreamClient()
        assert limiter._config_for("no-such-service") == default_service_config("no-such-service")
        assert client._service_config("no-such-service") == default_service_config(
            "no-such-service"
        )
    finally:
        limiter.close()


def test_known_service_still_uses_configured_entry(tmp_path):
    cache = type("C", (), {"path": str(tmp_path / "c.db")})()
    limiter = RateLimiter(cache, lock_dir=str(tmp_path / "locks"))
    try:
        assert limiter._config_for("musicbrainz") is settings.services["musicbrainz"]
    finally:
        limiter.close()


def test_reset_settings_keeps_singleton_identity(restore_settings, monkeypatch):
    before = config.settings
    monkeypatch.setenv("RATE_LIMIT_MUSICBRAINZ", "7.5")
    returned = reset_settings()
    assert returned is before
    assert config.settings is before
    assert before.services["musicbrainz"].default_rate_limit == 7.5


def test_reset_settings_picks_up_env_removal(restore_settings, monkeypatch):
    monkeypatch.setenv("META_TRONOME_CACHE_MAX_ENTRIES", "42")
    reset_settings()
    assert settings.cache_max_entries == 42
    monkeypatch.delenv("META_TRONOME_CACHE_MAX_ENTRIES")
    reset_settings()
    assert settings.cache_max_entries == 100_000


def test_reset_settings_reflects_in_rate_limiter(restore_settings, monkeypatch, tmp_path):
    cache = type("C", (), {"path": str(tmp_path / "c.db")})()
    limiter = RateLimiter(cache, lock_dir=str(tmp_path / "locks"))
    try:
        monkeypatch.setenv("RATE_LIMIT_DISCOGS", "3.0")
        reset_settings()
        assert limiter._config_for("discogs").default_rate_limit == 3.0
    finally:
        limiter.close()
