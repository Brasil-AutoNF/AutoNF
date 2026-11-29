"""Anchor the local DPS sequence to SEFIN before minting a número (§4.2, §4.3).

`dps_sequence` is a counter in a SQLite file and nothing else. Two situations
make that counter lie, and both end the same way — this installation mints
números SEFIN has already authorized:

- **A restored volume.** The dedup keys for the missing window are gone, so the
  daemon re-emits money already declared, and the number rewinds onto números
  SEFIN issued. The collisions are rejected noisily, the code takes the legal
  gap and increments, and once it walks *past* the collision zone it declares
  the whole window again under fresh numbers. The noisy phase is harmless; the
  quiet phase after it is the incident, and it is undone by hand at the
  prefeitura.
- **Two installations sharing one `(CNPJ, série)`.** Two laundromats of one
  taxpayer, deployed one container each, both defaulting to
  `WASHFISCAL_SERIE_DPS=1`: the `dps_id` is `município + CNPJ + série + número`
  (§4.3), so from their first nota each mints ids the other owns.

Neither is detectable from inside one database — that is the whole difficulty.
But the `dps_id` is deterministic, so SEFIN can be *asked*, and `core/dr.py`
already asks in exactly this shape when it rebuilds from scratch. This module
is that question reduced to its cheapest form: **is the next número we would
mint already taken?**

Three rules, all load-bearing:

- **It reads and refuses; it never writes.** No `invoices`, no `dps_sequence`,
  no emitter — `db.last_dps_number` exists so that looking cannot advance the
  counter (§4.2 leaves reserving to `Emitter._emit` alone). A structural test
  asserts the module holds no emission path, the same way `saldo.py` is held.
- **Only `livre` permits emission.** `indeterminado` blocks too, and that costs
  nothing real: the probe rides the same mTLS session as emission, so a SEFIN
  we cannot ask is a SEFIN we cannot emit to either. What blocking buys is that
  phase 1 stops minting numbers and archiving XML into a sequence nobody has
  vouched for — those rows would later be *resolved* against SEFIN and linked
  to whatever document happens to hold their id, which is the silent half of
  the incident above.
- **It re-probes until it is `livre`, then stops.** A block clears on its own
  once SEFIN answers, or once the operator runs `dr-rebuild --apply` and the
  sequence moves past the collision — neither needs a restart. After `livre`
  the sequence is ours and further probes would only add load; a *later*
  installation colliding with us is caught by its own check, from its side.
"""
from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass

from ..config import Config
from ..fiscal.dps import make_dps_id
from . import db

log = logging.getLogger("washfiscal.ancora")

LIVRE = "livre"
TOMADO = "tomado"
INDETERMINADO = "indeterminado"

# How many consecutive free números confirm the sequence is ours. One probe
# answers the common case; a rejected número leaves a legal gap at SEFIN (§4.2),
# so a stale sequence can land *in* a gap and read free while the números just
# past it are taken. Three is enough to step over the gaps this system actually
# produces (one rejection in 671 notas) and is bounded work, once per process.
CONFIRMACOES = 3


@dataclass(frozen=True)
class Ancora:
    """What SEFIN says about the números this installation is about to use."""

    estado: str
    numero: int
    dps_id: str
    detalhe: str
    chave: str | None = None

    @property
    def pode_emitir(self) -> bool:
        return self.estado == LIVRE


def verificar(cfg: Config, conn: sqlite3.Connection, sefin) -> Ancora:
    """Ask SEFIN whether the next números of `(ambiente, série)` are free.

    Never raises: a transport failure is `indeterminado`, which blocks emission
    without turning a probe into a crash the supervisor loops on.
    """
    proximo = db.last_dps_number(conn, cfg.ambiente, cfg.serie_dps) + 1
    dps_id = ""
    for offset in range(CONFIRMACOES):
        numero = proximo + offset
        dps_id = make_dps_id(cfg.cod_municipio, cfg.cnpj, cfg.serie_dps, numero)
        try:
            status, body = sefin.get_dps(dps_id)
        except Exception as exc:  # transport, TLS, timeout — all the same answer
            return Ancora(
                INDETERMINADO, numero, dps_id,
                f"não consegui perguntar ao SEFIN sobre o nº {numero} ({exc})",
            )
        if status == 404:
            continue
        if status == 200 and isinstance(body, dict) and body.get("chaveAcesso"):
            return Ancora(
                TOMADO, numero, dps_id,
                f"o SEFIN já autorizou o nº {numero} da série "
                f"{cfg.serie_dps} deste CNPJ — esta instalação emitiria "
                f"documentos que já existem",
                chave=str(body["chaveAcesso"]),
            )
        # A 200 without a chave, a 5xx, an HTML error page: SEFIN answered and
        # we cannot read the answer as either "free" or "taken". Not knowing is
        # not permission (contrast §4.2, where not knowing about *our own*
        # document falls on the retryable side — there the document exists
        # either way; here the question is whether to create one).
        return Ancora(
            INDETERMINADO, numero, dps_id,
            f"o SEFIN respondeu {status} para o nº {numero}, que não é nem "
            f"«existe» nem «não existe»",
        )
    return Ancora(
        LIVRE, proximo, dps_id,
        f"o nº {proximo} e os {CONFIRMACOES - 1} seguintes estão livres no "
        f"SEFIN para a série {cfg.serie_dps}",
    )
