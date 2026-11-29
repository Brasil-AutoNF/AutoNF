"""Installing a renewed A1 certificate from the admin page (CONTRACT §4.9).

The A1 expires every year, and when it lapses emission does not degrade — it
stops, because the same certificate signs the DPS and opens the mTLS
connection. Until now the only way to replace it was `washfiscal-cert` over
SSH, which does not survive an operator who is not the author, and does not
scale to a laundromat per container.

Three decisions carry this module:

- **The uploaded .pfx is re-encrypted with the password already in the .env,
  and the operator's export password is discarded.** It is the difference
  between writing one file and writing two: were the password stored beside
  the certificate, every install would have a window in which the pair on disk
  did not match, and landing in that window means nothing can be signed at
  all. It also keeps this surface away from .env entirely — the file that
  holds `EMIT_SINCE` (§3) is not one a web form may touch, ever.
- **The CNPJ inside the certificate must match the one we invoice under.** A
  renewed A1 for the wrong company is the plausible mistake — an operator with
  two businesses, two .pfx files in one downloads folder — and it does not
  fail loudly: SEFIN would authorize documents signed by the wrong legal
  entity, under our DPS numbering, and the first sign of trouble would be an
  accountant's question months later.
- **Nothing is replaced until the new file has been parsed, dated and matched.**
  The previous certificate is kept, so an install that turns out to be wrong is
  a file rename away from being undone.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .. import segredo
from ..config import Config

log = logging.getLogger("washfiscal.certificado")

# How long the upload stays possible after the operator asks for it. Long
# enough to find the file, short enough that the write-capable path does not
# sit open on a public page for the rest of the year.
JANELA_SEGUNDOS = 15 * 60

MAX_PFX_BYTES = 512 * 1024   # real A1 files are 2–8 KB
BACKUPS_KEPT = 3

# ICP-Brasil puts the CNPJ in the subject CN as "RAZAO SOCIAL:00000000000000",
# and again in a SAN otherName under this OID. Both are read: a certificate
# that carries it in only one of the two is still one we can check.
OID_CNPJ = "2.16.76.1.3.3"


class CertificadoInvalido(Exception):
    """Rejected before anything on disk changed. The message is shown to the
    operator, so it is written in Portuguese and says what to do next."""


@dataclass(frozen=True)
class Info:
    titular: str
    cnpj: str | None
    expires: datetime
    days_left: int
    starts: datetime | None = None


def _digits(value: str) -> list[str]:
    return re.findall(r"\d{14}", re.sub(r"[^\d]", "", value) or "")


def _cnpj_of(leaf) -> str | None:
    """The CNPJ this certificate belongs to, from the CN or the SAN."""
    from cryptography import x509
    from cryptography.x509.oid import NameOID

    found: list[str] = []
    for attr in leaf.subject.get_attributes_for_oid(NameOID.COMMON_NAME):
        found += _digits(str(attr.value))
    try:
        san = leaf.extensions.get_extension_for_class(
            x509.SubjectAlternativeName).value
        for name in san:
            if isinstance(name, x509.OtherName) and name.type_id.dotted_string == OID_CNPJ:
                # The value is DER-wrapped; the digits are what matter and the
                # wrapper varies between CAs, so it is scanned rather than parsed.
                found += _digits(name.value.decode("latin-1", "ignore"))
    except Exception:  # no SAN, or one we cannot read — the CN may still have it
        pass
    return found[0] if found else None


def inspect(raw: bytes, password: str) -> Info:
    """Parse an uploaded .pfx. Every failure here is the operator's to fix."""
    from cryptography.hazmat.primitives.serialization import pkcs12

    if not raw:
        raise CertificadoInvalido("Nenhum arquivo foi enviado.")
    if len(raw) > MAX_PFX_BYTES:
        raise CertificadoInvalido(
            "Arquivo grande demais para ser um certificado A1.")
    try:
        key, cert, _ = pkcs12.load_key_and_certificates(
            raw, password.encode() if password else None)
    except Exception:
        # One message for a wrong password and a corrupt file alike: we cannot
        # reliably tell them apart, and guessing wrong sends the operator
        # looking for the wrong problem.
        raise CertificadoInvalido(
            "Não foi possível abrir o arquivo. Confira se é o .pfx/.p12 "
            "correto e se a senha está certa.")
    if key is None or cert is None:
        raise CertificadoInvalido(
            "O arquivo não contém um par chave/certificado utilizável.")

    leaf = cert   # pkcs12 hands back an x509.Certificate already
    try:
        expires, starts = leaf.not_valid_after_utc, leaf.not_valid_before_utc
    except AttributeError:  # cryptography < 42
        expires = leaf.not_valid_after.replace(tzinfo=timezone.utc)
        starts = leaf.not_valid_before.replace(tzinfo=timezone.utc)
    titular = ""
    from cryptography.x509.oid import NameOID
    for attr in leaf.subject.get_attributes_for_oid(NameOID.COMMON_NAME):
        titular = str(attr.value)
    return Info(titular=titular, cnpj=_cnpj_of(leaf), expires=expires,
                days_left=(expires - datetime.now(timezone.utc)).days,
                starts=starts)


def installed(cfg: Config) -> Info | None:
    """The certificate currently on disk, or None if it cannot be read.

    None is deliberately not an error: an unreadable or missing installed
    certificate is *precisely* the situation an upload exists to fix, and a
    comparison that cannot be made must never be the thing standing between
    the operator and a working A1.
    """
    try:
        return inspect(Path(cfg.pfx_path).read_bytes(), cfg.pfx_password)
    except Exception:   # deliberately everything — see above
        log.info("Could not read the installed certificate to compare against")
        return None


def validate(raw: bytes, password: str, cfg: Config) -> Info:
    """`inspect` plus the questions only this deployment can answer.

    The order is by blast radius: signing as another company outlives every
    other mistake here, and a file that cannot sign at all is the next worst.
    """
    info = inspect(raw, password)
    now = datetime.now(timezone.utc)

    ours = re.sub(r"\D", "", cfg.cnpj or "")
    if info.cnpj and ours and info.cnpj != ours:
        raise CertificadoInvalido(
            f"Este certificado é do CNPJ {info.cnpj}, e as notas deste sistema "
            f"são emitidas pelo CNPJ {ours}. Nada foi alterado.")
    if info.days_left < 0:
        raise CertificadoInvalido(
            f"Este certificado venceu em {info.expires.date().isoformat()}. "
            "Instalá-lo pararia a emissão imediatamente.")
    if info.starts and info.starts > now:
        # Valid, matching, and useless until its start date: SEFIN rejects
        # every signature made before it, so this stops emission just as
        # thoroughly as an expired file — and much less obviously.
        raise CertificadoInvalido(
            f"Este certificado só passa a valer em "
            f"{info.starts.date().isoformat()}. Até lá a SEFIN recusaria toda "
            "nota assinada com ele. Nada foi alterado.")

    atual = installed(cfg)
    if atual and info.expires < atual.expires:
        # The realistic operator error, and the one the CNPJ check cannot see:
        # two .pfx files in one downloads folder and last year's is the one
        # that gets picked. It installs cleanly, works today, and stops
        # emission on the date the renewal was supposed to move.
        raise CertificadoInvalido(
            f"Este certificado vence em {info.expires.date().isoformat()}, "
            f"antes do que já está instalado "
            f"({atual.expires.date().isoformat()}) — parece ser o arquivo "
            "antigo, e não a renovação. Nada foi alterado.")
    return info


def install(cfg: Config, raw: bytes, password: str) -> Info:
    """Validate, keep the old one, and swap the new in atomically.

    The file is re-encrypted with the password already configured, so the
    .pfx and the password it takes can never disagree on disk — and so
    nothing here has to write .env.
    """
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.serialization import pkcs12

    info = validate(raw, password, cfg)
    key, cert, cas = pkcs12.load_key_and_certificates(
        raw, password.encode() if password else None)

    keep = cfg.pfx_password
    encryption = (serialization.BestAvailableEncryption(keep.encode()) if keep
                  else serialization.NoEncryption())
    reencrypted = pkcs12.serialize_key_and_certificates(
        name=b"washfiscal", key=key, cert=cert, cas=cas or None,
        encryption_algorithm=encryption)

    # Open the bytes we are about to install, with the password the daemon will
    # use, before anything on disk moves. The whole design rests on the file and
    # the password never disagreeing; this is what proves it per install rather
    # than per code review. Getting it wrong is not a bad page — `Runner` loads
    # the .pfx in __init__, so an unreadable one is a 15-second crash loop with
    # emission stopped.
    try:
        pkcs12.load_key_and_certificates(reencrypted, keep.encode() if keep else None)
    except Exception:
        log.exception("Re-encrypted certificate could not be reopened")
        raise CertificadoInvalido(
            "O certificado foi lido, mas não foi possível gravá-lo neste "
            "servidor. Nada foi alterado. Avise quem instalou o sistema.")

    destination = Path(cfg.pfx_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        backup = destination.with_name(
            destination.name + time.strftime(".bak-%Y%m%d-%H%M%S"))
        segredo.gravar(backup, destination.read_bytes())
        _prune_backups(destination)

    # Atomic, and private before the bytes go in: no reader ever sees a
    # partial file, and no account but this installation's sees any of it.
    segredo.gravar(destination, reencrypted)

    log.warning("A1 certificate replaced via the admin page: %s, CNPJ %s, "
                "valid until %s (%d days)", info.titular, info.cnpj,
                info.expires.date().isoformat(), info.days_left)
    return info


def _prune_backups(destination: Path) -> None:
    backups = sorted(destination.parent.glob(destination.name + ".bak-*"))
    for old in backups[:-BACKUPS_KEPT]:
        try:
            old.unlink()
        except OSError:
            log.warning("Could not remove old certificate backup %s", old)


def parse_multipart(body: bytes, content_type: str) -> dict[str, bytes]:
    """Minimal multipart/form-data reader — the only file upload in the whole
    program, and `cgi` is gone from the stdlib.

    Deliberately small: it returns the last value for each name and knows
    nothing about nested parts or transfer encodings, because the form has two
    fields and is served by the page that reads it.
    """
    marker = "boundary="
    if marker not in (content_type or ""):
        return {}
    boundary = content_type.split(marker, 1)[1].split(";")[0].strip().strip('"')
    if not boundary:
        return {}
    fields: dict[str, bytes] = {}
    for part in body.split(b"--" + boundary.encode()):
        head, sep, value = part.partition(b"\r\n\r\n")
        if not sep:
            continue
        disposition = ""
        for line in head.split(b"\r\n"):
            if line.lower().startswith(b"content-disposition:"):
                disposition = line.decode("latin-1", "replace")
        match = re.search(r'name="([^"]*)"', disposition)
        if match:
            # Exactly the one CRLF the format puts before the next boundary —
            # not `rstrip`, which would eat trailing 0x0A/0x0D bytes belonging
            # to the file itself and hand `inspect` a truncated .pfx. That
            # reads as "wrong password", which is the one diagnosis guaranteed
            # to send the operator after the wrong problem.
            fields[match.group(1)] = (value[:-2] if value.endswith(b"\r\n")
                                      else value)
    return fields


class Janela:
    """The upload window: shut, unless the operator just asked for it.

    An endpoint that can replace the signing certificate is the most valuable
    thing on this server, and it needs to exist for about a minute a year. So
    it does not exist the rest of the time: opening it takes the password and
    a fresh authenticator code *again*, which also means a stolen session
    cookie on its own cannot reach it.
    """

    def __init__(self, seconds: float = JANELA_SEGUNDOS):
        self.seconds = seconds
        self._until = 0.0
        self._lock = threading.Lock()

    def open(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self._lock:
            self._until = now + self.seconds
        log.warning("Certificate upload window opened for %d minutes",
                    self.seconds // 60)

    def close(self) -> None:
        with self._lock:
            self._until = 0.0

    def seconds_left(self, now: float | None = None) -> int:
        now = time.time() if now is None else now
        with self._lock:
            return max(0, int(self._until - now))

    def is_open(self, now: float | None = None) -> bool:
        return self.seconds_left(now) > 0
