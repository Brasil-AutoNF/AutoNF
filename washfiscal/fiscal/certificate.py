"""Load the ICP-Brasil A1 (.pfx) certificate for mTLS and XML signing."""

import atexit
import datetime
import os
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.serialization import pkcs12


@dataclass
class Certificate:
    key_pem: bytes
    cert_pem: bytes
    ca_pems: list[bytes]
    # Temp PEM files for requests' mTLS (it only accepts file paths)
    cert_file: str
    key_file: str


def load_pfx(pfx_path: Path, password: str) -> Certificate:
    raw = pfx_path.read_bytes()
    key, cert, extra_certs = pkcs12.load_key_and_certificates(
        raw, password.encode() if password else None
    )
    if key is None or cert is None:
        raise RuntimeError(f"Could not extract key/certificate from {pfx_path}")

    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    ca_pems = [c.public_bytes(serialization.Encoding.PEM) for c in (extra_certs or [])]

    cert_file = _write_secure_temp(cert_pem + b"".join(ca_pems), suffix="-cert.pem")
    key_file = _write_secure_temp(key_pem, suffix="-key.pem")

    return Certificate(
        key_pem=key_pem,
        cert_pem=cert_pem,
        ca_pems=ca_pems,
        cert_file=cert_file,
        key_file=key_file,
    )


def expires_at(cert: Certificate) -> datetime.datetime | None:
    """When the leaf certificate stops being valid (UTC).

    Returns None rather than raising if it cannot be read: this feeds a health
    warning, and a certificate we cannot introspect must never stop the daemon
    that is still successfully signing with it.
    """
    try:
        leaf = x509.load_pem_x509_certificate(cert.cert_pem)
    except Exception:
        return None
    try:
        return leaf.not_valid_after_utc
    except AttributeError:  # cryptography < 42
        return leaf.not_valid_after.replace(tzinfo=datetime.timezone.utc)


def expira_no_arquivo(pfx_path: Path, password: str) -> datetime.datetime | None:
    """When the .pfx on disk stops being valid (UTC), read without `load_pfx`.

    `load_pfx` writes the decrypted key to two temp PEM files for requests'
    mTLS, cleaned up only by `atexit`. That is the price of signing; a reader
    that only wants a date must not pay it, least of all one that runs every
    few minutes (`washfiscal vigia`). Same contract as `expires_at`: None, never
    an exception, because this only ever feeds a health report.
    """
    try:
        _, cert, _ = pkcs12.load_key_and_certificates(
            Path(pfx_path).read_bytes(), password.encode() if password else None)
    except Exception:
        return None
    if cert is None:
        return None
    try:
        return cert.not_valid_after_utc
    except AttributeError:  # cryptography < 42
        return cert.not_valid_after.replace(tzinfo=datetime.timezone.utc)


def vigente(cert: Certificate, agora: datetime.datetime | None = None) -> bool | None:
    """Whether the leaf certificate is inside its validity window right now.

    `None` when it cannot be read, which callers must not read as `False`: the
    only caller decides whether a SEFIN rejection is about our certificate or
    about SEFIN's inability to check it, and "we do not know" has to fall on
    the retryable side (§4.2). Same reasoning as `expires_at` — a certificate
    we cannot introspect must never change what happens to money.
    """
    try:
        leaf = x509.load_pem_x509_certificate(cert.cert_pem)
    except Exception:
        return None
    agora = agora or datetime.datetime.now(datetime.timezone.utc)
    fim = expires_at(cert)
    if fim is None:
        return None
    try:
        inicio = leaf.not_valid_before_utc
    except AttributeError:  # cryptography < 42
        inicio = leaf.not_valid_before.replace(tzinfo=datetime.timezone.utc)
    return inicio <= agora <= fim


def _write_secure_temp(content: bytes, suffix: str) -> str:
    from .. import segredo
    path = segredo.temporario_privado(content, suffix)
    atexit.register(_silent_unlink, path)
    return path


def _silent_unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass
