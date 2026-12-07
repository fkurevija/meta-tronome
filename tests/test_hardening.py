"""Tests for the review hardening: MITM header allowlist, log redaction, cache-key scoping."""

from __future__ import annotations

from app.proxy_core import _redact, make_query_key
from app.transparent import _filter_forward_headers


class TestForwardHeadersAllowlist:
    def test_forwards_only_allowlisted(self):
        headers = {
            "accept": "application/json",
            "accept-language": "en",
            "user-agent": "test-client",
            "authorization": "Bearer secret",
            "cookie": "session=abc",
            "x-api-key": "sekret",
            "x-forwarded-for": "1.2.3.4",
        }
        out = _filter_forward_headers(headers)
        assert out == {
            "accept": "application/json",
            "accept-language": "en",
            "user-agent": "test-client",
        }
        for leaked in ("authorization", "cookie", "x-api-key", "x-forwarded-for"):
            assert leaked not in out

    def test_case_insensitive_keys(self):
        out = _filter_forward_headers({"Accept": "application/json", "Authorization": "Bearer x"})
        assert out == {"accept": "application/json"}


class TestRedaction:
    def test_redacts_query_secret(self):
        out = _redact("https://api.x/y?access_token=supersecretvalue123&ok=1")
        assert "supersecretvalue123" not in out
        assert "ok=1" in out

    def test_redacts_long_opaque_token(self):
        assert "A" * 40 not in _redact("Authorization: Bearer " + "A" * 40)

    def test_preserves_plain_text(self):
        assert _redact("plain upstream message here") == "plain upstream message here"

    def test_preserves_safe_kv(self):
        assert _redact("q=hello&page=2") == "q=hello&page=2"


class TestQueryKeyBaseUrl:
    def test_base_url_scopes_key(self):
        shared = {"a": "1"}
        k1 = make_query_key("GET", "/p", params=shared, base_url="https://a.test")
        k2 = make_query_key("GET", "/p", params=dict(shared), base_url="https://a.test")
        k3 = make_query_key("GET", "/p", params=shared, base_url="https://b.test")
        assert k1 == k2
        assert k1 != k3

    def test_no_base_url_unchanged(self):
        assert make_query_key("GET", "/p", params={"a": "1"}) == make_query_key(
            "GET", "/p", params={"a": "1"}, base_url=None
        )