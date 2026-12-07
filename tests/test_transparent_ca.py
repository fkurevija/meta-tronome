"""Unit tests for the transparent-mode CA: multi-SAN leaf issuance + serving/verification."""

from __future__ import annotations

import os
import socket
import ssl
import threading

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization

from app.transparent_ca import _KEY_HEADER, TransparentCA


def _dns_sans(cert) -> set[str]:
    ext = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    return set(ext.get_values_for_type(x509.DNSName))


def test_root_ca_generated_with_expected_properties(tmp_path):
    ca = TransparentCA(tmp_path / "ca")
    assert (tmp_path / "ca" / "ca.crt").exists()
    assert (tmp_path / "ca" / "ca.key").exists()

    root = x509.load_pem_x509_certificate(ca.ca_pem)
    bc = root.extensions.get_extension_for_class(x509.BasicConstraints).value
    assert bc.ca is True
    # The CA key is owner-only (POSIX enforces this; Windows does not model it).
    if os.name != "nt":
        mode = os.stat(tmp_path / "ca" / "ca.key").st_mode & 0o777
        assert mode & 0o077 == 0, f"CA key is group/world accessible: {oct(mode)}"


def test_leaf_covers_all_hosts_and_is_signed_by_root(tmp_path):
    ca = TransparentCA(tmp_path / "ca")
    root = x509.load_pem_x509_certificate(ca.ca_pem)
    cert_pem, key_pem = ca.leaf_for(["a.test", "b.test", "c.test"])
    cert = x509.load_pem_x509_certificate(cert_pem)
    assert _dns_sans(cert) == {"a.test", "b.test", "c.test"}
    assert cert.issuer == root.subject
    # Private key matches the certificate public key.
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    loaded_key = serialization.load_pem_private_key(key_pem, password=None)
    assert isinstance(loaded_key, rsa.RSAPrivateKey)
    assert isinstance(cert.public_key(), rsa.RSAPublicKey)
    assert loaded_key.public_key().public_numbers() == cert.public_key().public_numbers()


def test_leaf_is_cached_per_host_set(tmp_path):
    ca = TransparentCA(tmp_path / "ca")
    cert1, key1 = ca.leaf_for(["a.test", "b.test"])
    cert2, key2 = ca.leaf_for(["b.test", "a.test"])  # same set, different order
    assert cert1 == cert2 and key1 == key2
    cert3, _ = ca.leaf_for(["a.test", "c.test"])  # different set
    assert cert3 != cert1


def test_ssl_context_serves_verifiable_multi_san_cert(tmp_path):
    """The presented cert covers all hosts and verifies against the local CA."""
    ca = TransparentCA(tmp_path / "ca")
    ctx = ca.ssl_context(["a.test", "b.test"])

    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    result: dict = {}

    def serve():
        try:
            conn, _ = srv.accept()
            tls = ctx.wrap_socket(conn, server_side=True)
            try:
                tls.recv(1024)
                tls.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            finally:
                tls.close()
        except Exception as e:  # noqa: BLE001
            result["error"] = repr(e)
        finally:
            srv.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()

    client_ctx = ssl.create_default_context()
    import tempfile

    with tempfile.NamedTemporaryFile("wb", suffix=".crt", delete=False) as ca_file:
        ca_file.write(ca.ca_pem)
        ca_path = ca_file.name
    try:
        client_ctx.load_verify_locations(cafile=ca_path)
    finally:
        os.unlink(ca_path)
    with (
        socket.create_connection(("127.0.0.1", port), timeout=5) as raw,
        client_ctx.wrap_socket(raw, server_hostname="a.test") as s,
    ):
        cert = s.getpeercert()
        assert cert is not None
        sans = {v for typ, v in cert.get("subjectAltName", []) if typ == "DNS"}
        assert {"a.test", "b.test"} <= sans
        s.sendall(b"GET / HTTP/1.1\r\nHost: a.test\r\n\r\n")
        assert b"200 OK" in s.recv(1024)

    t.join(5)
    assert "error" not in result, result.get("error")


def test_ca_key_encrypted_with_passphrase(tmp_path):
    TransparentCA(tmp_path / "ca", passphrase="s3cret")
    raw = (tmp_path / "ca" / "ca.key").read_bytes()
    assert raw.startswith(_KEY_HEADER)
    # The key material is not readable without the passphrase.
    with pytest.raises((ValueError, TypeError)):
        serialization.load_pem_private_key(raw[len(_KEY_HEADER) :], password=None)
    # Reloading with the passphrase works and can still issue leaves.
    ca2 = TransparentCA(tmp_path / "ca", passphrase="s3cret")
    cert_pem, key_pem = ca2.leaf_for(["a.test"])
    assert cert_pem and key_pem


def test_ca_key_wrong_passphrase_raises(tmp_path):
    TransparentCA(tmp_path / "ca", passphrase="right")
    with pytest.raises((ValueError, TypeError)):
        TransparentCA(tmp_path / "ca", passphrase="wrong")


def test_ca_migrates_plaintext_to_encrypted(tmp_path):
    ca_dir = tmp_path / "ca"
    TransparentCA(ca_dir)  # plaintext, no passphrase
    assert not (ca_dir / "ca.key").read_bytes().startswith(_KEY_HEADER)
    TransparentCA(ca_dir, passphrase="s3cret")  # migrate on load
    assert (ca_dir / "ca.key").read_bytes().startswith(_KEY_HEADER)
    # It still loads and issues leaves with the passphrase.
    ca = TransparentCA(ca_dir, passphrase="s3cret")
    assert ca.ca_pem
    cert_pem, _ = ca.leaf_for(["b.test"])
    assert cert_pem


def test_ca_without_passphrase_stays_plaintext(tmp_path):
    ca = TransparentCA(tmp_path / "ca")
    assert not (tmp_path / "ca" / "ca.key").read_bytes().startswith(_KEY_HEADER)
    TransparentCA(tmp_path / "ca")  # reloads without a passphrase
    assert ca.ca_pem
