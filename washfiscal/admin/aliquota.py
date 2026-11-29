"""The disclosed tax rate, set by the operator on their own panel (§4.4c).

`pTotTribSN` is the approximate total tax burden every NFS-e must state (Lei
12.741/2012). For a Simples Nacional ME/EPP it is the *only* disclosure, and
it **moves with the 12-month revenue bracket** — so unlike a CNPJ or a
município it is not set once at install. It goes stale on a calendar nobody is
watching, and a stale one is wrong on every nota while everything looks
healthy: the document is authorized, the portal serves it, the audit balances.
Produção notas nº 1–18 disclosed `0.00` for exactly this class of reason.

Which is why this is a page and not an SSH edit. The number belongs to the
tenant's accountant, changes on their schedule, and on a multi-tenant install
the person who knows it is not the person with the shell. Three properties
make that safe to hand over:

- **It writes one file, and that file is neither `.env` nor the database.**
  §4.9 forbids the admin surface touching either — `.env` also holds
  `EMIT_SINCE`, and "no admin path writes `washfiscal.db`" is the invariant
  that keeps §4.1's single writer true. Same marker precedent as
  `DR_TAKEOVER`.
- **It cannot store a value `Config` would refuse.** Validation is
  `config.parse_aliquota`, the same call the environment goes through, so
  there is no rate the page accepts and the next boot rejects.
- **It is bounded by construction.** `(0, 100]` excludes the one value that
  actually breaks a document — `0.00` declares the service untaxed — and
  there is no input here that can reach a dedup key, a DPS número, the
  ambiente or the cutover.

What it deliberately does *not* do is decide the number. No precheck can know
a business's Simples bracket; the page records a decision and timestamps it,
so that "nobody has revisited this" becomes a thing the system can say out
loud rather than a thing everyone assumes someone else did.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ..config import (ALIQUOTA_MARKER, ALIQUOTA_STALE_DAYS, Config,
                      parse_aliquota, read_aliquota_marker)

log = logging.getLogger(__name__)

STALE_DAYS = ALIQUOTA_STALE_DAYS


class AliquotaInvalida(ValueError):
    """Refused — the message is shown to the operator verbatim."""


@dataclass(frozen=True)
class Marcador:
    valor: str
    confirmado_em: str
    confirmado_por: str


def marker_path(cfg: Config) -> Path:
    return cfg.data_dir / ALIQUOTA_MARKER


def validar(valor: str) -> str:
    """The rate, normalised — or `AliquotaInvalida` with a readable message.

    Split out from `confirmar` so the caller can reject a bad value *before*
    spending the operator's authenticator code. Codes are single-use here
    (§4.9), so validating after the claim meant a typo cost a 30-second wait
    on the retry — the certificate path avoids that only because its claim
    opens a 15-minute window that survives retries, and this one has no
    equivalent.
    """
    try:
        return parse_aliquota(valor, "A alíquota")
    except ValueError as exc:
        raise AliquotaInvalida(_mensagem(str(exc), valor)) from exc


def anterior(cfg: Config) -> str | None:
    """The rate the marker holds right now, before this write replaces it.

    Read from disk rather than from `cfg`, because the process asking is the
    long-lived admin server: its `Config` was built at startup and is never
    reloaded, so after the first change `cfg.aliquota_sn` is frozen at a value
    nothing uses any more. Comparing against it told an operator re-confirming
    an unchanged 8% that it had "changed from 6% to 8%", and the "sem
    alteração" branch — the entire point of re-confirmation being a
    first-class act — could never fire again.
    """
    marcador = read_aliquota_marker(cfg.data_dir)
    return marcador[0] if marcador else None


def confirmar(cfg: Config, valor: str, quem: str) -> Marcador:
    """Validate and record `valor` as this deployment's disclosed rate.

    Re-submitting the current value is a supported, meaningful act: it moves
    `confirmado_em` and nothing else, which is how an operator says "I checked
    with my accountant and it is still 6%". That is the whole reason the
    staleness signal can be cleared without inventing a change.
    """
    normalizado = validar(valor)

    marcador = Marcador(
        valor=normalizado,
        confirmado_em=datetime.now(timezone.utc).replace(
            microsecond=0).isoformat(),
        confirmado_por=quem,
    )
    _write(marker_path(cfg), marcador)
    # `cfg.aliquota_sn` is what the *serving process* loaded at startup, which
    # is exactly the number this write supersedes — worth naming in the log,
    # because between here and the daemon's restart the two disagree.
    log.info("Alíquota confirmada em %s%% por %s (o processo atual usa %s%%)",
             marcador.valor, quem, cfg.aliquota_sn)
    return marcador


def _mensagem(erro: str, bruto: str) -> str:
    """The operator reads this, not the traceback."""
    try:
        pct = float(bruto.strip().replace(",", "."))
    except ValueError:
        return ("Digite a alíquota como um número — por exemplo 6,00 — sem o "
                "símbolo de porcentagem.")
    if pct <= 0:
        return ("A alíquota não pode ser zero: uma nota com 0,00% declara o "
                "serviço como isento de tributos. Use a alíquota efetiva do "
                "seu Simples Nacional (a mesma do seu contador).")
    if pct > 100:
        return f"{pct:.2f}% não é uma alíquota possível."
    return erro


def _write(path: Path, marcador: Marcador) -> None:
    """Atomic replace, so no reader ever sees half a marker.

    `Config.from_env` reads this file on every start, including the restart
    the daemon performs seconds after it changes — a torn write would be a
    deployment that falls back to the environment's rate without anyone
    touching anything.
    """
    payload = json.dumps(
        {"valor": marcador.valor,
         "confirmado_em": marcador.confirmado_em,
         "confirmado_por": marcador.confirmado_por},
        ensure_ascii=False, indent=2) + "\n"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, path)
