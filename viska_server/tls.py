"""Self-signed host certificate for the local-network listener (HOST_PROTOCOL.md, 0.9.0).

The certificate is created once, with no IP address in it: the pin is the identity.
The private key is written with exclusive create and mode 0600 and is never logged.
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from .config import STATE, root_path

TLS_SUBDIR = "tls"
HOST_NAME = "viska-host.invalid"
PIN_PREFIX = "cert-sha256:"
# RFC 5280: 9999-12-31 23:59:59 UTC means "no well-defined expiration".
NOT_AFTER = datetime.datetime(9999, 12, 31, 23, 59, 59, tzinfo=datetime.timezone.utc)


class TlsError(RuntimeError):
    """The certificate or key is missing, unreadable or inconsistent."""


@dataclass(frozen=True)
class TlsPaths:
    key: Path
    cert: Path


def tls_dir(state: Path | None = None) -> Path:
    return (state if state is not None else root_path(STATE)) / TLS_SUBDIR


def paths(state: Path | None = None) -> TlsPaths:
    base = tls_dir(state)
    return TlsPaths(key=base / "host.key", cert=base / "host.crt")


def generate() -> tuple[bytes, bytes]:
    """Return (private key PEM, certificate PEM) for a new host identity."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Viska host")])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(NOT_AFTER)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, content_commitment=False, key_encipherment=False, data_encipherment=False,
                key_agreement=False, key_cert_sign=False, crl_sign=False, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(HOST_NAME)]), critical=False)
        .sign(key, hashes.SHA256())
    )
    key_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    return key_pem, certificate.public_bytes(serialization.Encoding.PEM)


def pin(cert_der: bytes) -> str:
    """`cert-sha256:<base64url, no padding, of the SHA-256 of the DER certificate>`."""
    digest = hashlib.sha256(cert_der).digest()
    return PIN_PREFIX + base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def pin_of_file(cert_path: Path) -> str:
    try:
        certificate = x509.load_pem_x509_certificate(cert_path.read_bytes())
    except (OSError, ValueError) as exc:
        raise TlsError(f"Cannot read certificate: {type(exc).__name__}") from exc
    return pin(certificate.public_bytes(serialization.Encoding.DER))


def _write_exclusive(path: Path, data: bytes, mode: int) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    path.chmod(mode)


def _chown(path: Path, owner: tuple[int, int] | None) -> None:
    if owner is not None and hasattr(os, "chown"):
        try:
            os.chown(path, *owner)
        except PermissionError:
            pass


def _write_pair(base: Path, key_pem: bytes, cert_pem: bytes, owner: tuple[int, int] | None, replace: bool) -> TlsPaths:
    target = TlsPaths(key=base / "host.key", cert=base / "host.crt")
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    base.chmod(0o700)
    _chown(base, owner)
    if replace:
        key_new, cert_new = base / "host.key.new", base / "host.crt.new"
        for stale in (key_new, cert_new):
            stale.unlink(missing_ok=True)
        _write_exclusive(key_new, key_pem, 0o600)
        _write_exclusive(cert_new, cert_pem, 0o644)
        _chown(key_new, owner)
        _chown(cert_new, owner)
        os.replace(key_new, target.key)
        os.replace(cert_new, target.cert)
    else:
        _write_exclusive(target.key, key_pem, 0o600)
        _chown(target.key, owner)
        _write_exclusive(target.cert, cert_pem, 0o644)
        _chown(target.cert, owner)
    return target


def check_pair(target: TlsPaths) -> None:
    """Raise TlsError unless the key and certificate are readable and belong together."""
    try:
        certificate = x509.load_pem_x509_certificate(target.cert.read_bytes())
        key = serialization.load_pem_private_key(target.key.read_bytes(), password=None)
    except (OSError, ValueError, TypeError) as exc:
        raise TlsError(f"Cannot read key or certificate: {type(exc).__name__}") from exc
    public = serialization.PublicFormat.SubjectPublicKeyInfo
    if key.public_key().public_bytes(serialization.Encoding.DER, public) != certificate.public_key().public_bytes(serialization.Encoding.DER, public):
        raise TlsError("The key does not match the certificate")


def ensure(state: Path | None = None, owner: tuple[int, int] | None = None) -> TlsPaths:
    """Create the key and certificate when they are missing; never overwrite existing files."""
    target = paths(state)
    if target.key.exists() and target.cert.exists():
        return target
    if target.key.exists() or target.cert.exists():
        raise TlsError("Only one of host.key and host.crt exists; run viska-server tls renew --yes")
    key_pem, cert_pem = generate()
    return _write_pair(tls_dir(state), key_pem, cert_pem, owner, replace=False)


def renew(state: Path | None = None, owner: tuple[int, int] | None = None) -> TlsPaths:
    """Replace the key and certificate with a new identity (every pairing must be redone)."""
    key_pem, cert_pem = generate()
    return _write_pair(tls_dir(state), key_pem, cert_pem, owner, replace=True)
