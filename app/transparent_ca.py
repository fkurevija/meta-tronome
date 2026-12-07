"""Local CA for transparent HTTPS (MITM) mode.

Issues ONE leaf certificate whose Subject Alternative Name list covers every
intercepted hostname. Because the client verifies only that the hostname it
connected to is in the SAN (and that the chain leads to a CA it trusts), a
single multi-SAN cert served by a plain asyncio TLS server is sufficient —
no per-SNI dynamic certificate selection is required.

Security: the CA private key is a trust anchor once MITM is enabled. It is
written with owner-only permissions; protect the CA directory (rotate/revoke
by regenerating). When METATRONE_CA_KEY_PASSPHRASE is set, the key is encrypted
at rest (and any existing plaintext key is re-encrypted on first start);
otherwise it stays unencrypted for backward compatibility.
"""

from __future__ import annotations

import datetime as dt
import logging
import ssl
import threading
from collections.abc import Iterable
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

logger = logging.getLogger(__name__)

_ROOT_VALIDITY = dt.timedelta(days=3650)
_LEAF_VALIDITY = dt.timedelta(days=365)

# Magic prefix marking a CA private key encrypted at rest (the payload is a
# PKCS#8 PEM block wrapped with BestAvailableEncryption(passphrase)). Keys
# written without this prefix are the legacy unencrypted format.
_KEY_HEADER = b"MTRONE-CA1\n"


class TransparentCA:
    """Local root CA that issues a multi-SAN leaf certificate for intercepted hosts."""

    def __init__(self, directory: str | Path, passphrase: str | None = None) -> None:
        self._dir = Path(directory)
        self._passphrase: bytes | None = passphrase.encode() if passphrase else None
        self._dir.mkdir(parents=True, exist_ok=True)
        try:
            self._dir.chmod(0o700)
        except OSError:
            pass
        self._cert_path = self._dir / "ca.crt"
        self._key_path = self._dir / "ca.key"
        self._lock = threading.Lock()
        self._root_cert: x509.Certificate | None = None
        self._root_key: rsa.RSAPrivateKey | None = None
        self._leaf_cache: dict[tuple[str, ...], tuple[bytes, bytes]] = {}
        self._load_or_create_root()

    def _encrypt_key(self, key: rsa.RSAPrivateKey) -> bytes:
        assert self._passphrase is not None
        return _KEY_HEADER + key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(self._passphrase),
        )

    def _load_private_key(self) -> rsa.RSAPrivateKey:
        raw = self._key_path.read_bytes()
        if raw.startswith(_KEY_HEADER):
            if self._passphrase is None:
                raise RuntimeError(
                    "The transparent CA key is encrypted at rest but no passphrase "
                    "(METATRONE_CA_KEY_PASSPHRASE) is configured; refusing to start."
                )
            key = serialization.load_pem_private_key(
                raw[len(_KEY_HEADER) :], password=self._passphrase
            )
        else:
            key = serialization.load_pem_private_key(raw, password=None)
        assert isinstance(key, rsa.RSAPrivateKey)
        return key

    def _load_or_create_root(self) -> None:
        if self._cert_path.exists() and self._key_path.exists():
            self._root_cert = x509.load_pem_x509_certificate(self._cert_path.read_bytes())
            self._root_key = self._load_private_key()
            assert self._root_key is not None
            if self._passphrase is not None and not self._key_path.read_bytes().startswith(
                _KEY_HEADER
            ):
                # Migrate a legacy unencrypted key to the encrypted-at-rest format.
                self._key_path.write_bytes(self._encrypt_key(self._root_key))
                self._key_path.chmod(0o600)
                logger.warning(
                    "Re-encrypted the transparent CA key at rest using the configured passphrase."
                )
            return
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "meta-tronome transparent CA")])
        now = dt.datetime.now(dt.UTC)
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=1))
            .not_valid_after(now + _ROOT_VALIDITY)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
            )
            .sign(key, hashes.SHA256())
        )
        self._root_key = key
        self._root_cert = cert
        self._cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        if self._passphrase is not None:
            self._key_path.write_bytes(self._encrypt_key(key))
        else:
            self._key_path.write_bytes(
                key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
            )
        try:
            self._key_path.chmod(0o600)
        except OSError:
            pass
        logger.warning(
            "Generated a new transparent CA at %s. Its key is a trust anchor once "
            "MITM is enabled — protect the directory (and rotate/revoke by regenerating).",
            self._dir,
        )

    @property
    def ca_pem(self) -> bytes:
        """The root CA certificate in PEM, for distribution to clients."""
        assert self._root_cert is not None
        return self._root_cert.public_bytes(serialization.Encoding.PEM)

    def leaf_for(self, hosts: Iterable[str]) -> tuple[bytes, bytes]:
        """Return (cert_pem, key_pem) for a leaf covering all ``hosts`` (cached)."""
        key_set = tuple(sorted({h.lower().lstrip(".") for h in hosts if h}))
        with self._lock:
            cached = self._leaf_cache.get(key_set)
            if cached is not None:
                return cached
            leaf = self._issue_leaf(key_set)
            self._leaf_cache[key_set] = leaf
            return leaf

    def _issue_leaf(self, hosts: tuple[str, ...]) -> tuple[bytes, bytes]:
        assert self._root_key is not None and self._root_cert is not None
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        now = dt.datetime.now(dt.UTC)
        cn = hosts[0] if hosts else "meta-tronome"
        builder = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
            .issuer_name(self._root_cert.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=1))
            .not_valid_after(now + _LEAF_VALIDITY)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(self._root_key.public_key()),
                critical=False,
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=True,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=False,
                    crl_sign=False,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
        )
        if hosts:
            builder = builder.add_extension(
                x509.SubjectAlternativeName([x509.DNSName(h) for h in hosts]), critical=False
            )
        cert = builder.sign(self._root_key, hashes.SHA256())
        cert_pem = cert.public_bytes(serialization.Encoding.PEM)
        key_pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        return cert_pem, key_pem

    def ssl_context(self, hosts: Iterable[str]) -> ssl.SSLContext:
        """A TLS server context presenting the multi-SAN leaf for ``hosts``."""
        cert_pem, key_pem = self.leaf_for(hosts)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            cert_path = Path(td) / "leaf.crt"
            key_path = Path(td) / "leaf.key"
            cert_path.write_bytes(cert_pem)
            key_path.write_bytes(key_pem)
            ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
        return ctx
