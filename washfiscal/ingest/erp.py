"""The seam between this program and the ERP a laundromat sells through.

Every module outside `ingest/` that reaches an ERP gets its client from
`cliente(cfg)` and talks to it through `ClienteERP` — never by constructing
`VendPagoClient` itself. Today there is one ERP; a second one is announced for
2027 (AutoNF spec §9), and the point of this module is that adding it
is a new class registered in `ERPS`, not a hunt through the runner, DR and the
panel for every place that assumed VendPago.

What this seam deliberately is **not**: a reshaping of the ingest loops around
an API nobody has seen. The protocol below is exactly the surface the rest of
the code calls today, named so it can be checked. When the second ERP's API is
known, this surface is revised against it — with the dedup-key rule of
CONTRACT §4.3 as the fixed point: an adapter's rows must carry keys that never
change format, and **changing the ERP of an installation that has issued notas
is a new installation**, because keys from two ERPs are not comparable. That is
why `WASHFISCAL_ERP` is installer-only and never on the panel.

Two parts stay VendPago-shaped for now and are named here so nobody mistakes
them for generic. Both run on every installation today, through the client
this module returns, using methods that are **not** in `ClienteERP`:

- the registry sync (`ingest/clients.py` `sync`, from `Runner.sync_registry`
  and `dr.run`), which reads the VendTEF/PayBlu private-label listings — and is
  where the tomador's CPF comes from;
- the wallet extratos behind `core/saldo.py`'s tier-2 explanations
  (`fetch_extrato` / `fetch_extrato_payblu`, from `Runner` and
  `washfiscal saldo --explicar`).

So a second ERP is not done when it satisfies the protocol: it must provide
equivalents of both, or those call sites must be redesigned for it. What it
does without a registry is a fiscal decision (whose CPF goes on the nota), to
be made by the operator then — not defaulted here now.

The exceptions are re-exported here so callers can catch ERP failures without
importing a particular ERP's module.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from ..config import ERPS_CONHECIDOS, Config
from .client import (AuthError, PortalUnreachable, SessionExpired,
                     Unidade, UnidadeDesconhecida, VendPagoClient)

__all__ = [
    "AuthError", "ClienteERP", "ERPS", "PortalUnreachable", "SessionExpired",
    "Unidade", "UnidadeDesconhecida", "cliente",
]


@runtime_checkable
class ClienteERP(Protocol):
    """What the runner, DR and the panel ask of an ERP client."""

    def listar_unidades(self) -> list[Unidade]:
        """Every unit this login reaches. Refuses rather than guesses (§6)."""

    def login(self) -> None: ...

    def ensure_authenticated(self) -> None: ...

    def fetch_day(self, portal: str, day: str) -> list[dict[str, Any]]:
        """One day of sales from one of `cfg.portals`, raw rows for
        `models.normalize`."""

    def fetch_recharges(self, portal: str = ...) -> list[dict[str, Any]]:
        """Today's wallet recharges, raw rows for `models.normalize_recharge`."""


# Name → client class. Kept in step with `config.ERPS_CONHECIDOS`, which is
# what `Config` validates against (config cannot import this module: ingest
# imports config). A test holds the two together.
ERPS: dict[str, type] = {
    "vendpago": VendPagoClient,
}


def cliente(cfg: Config) -> ClienteERP:
    """The ERP client for this installation."""
    try:
        classe = ERPS[cfg.erp]
    except KeyError:
        # `Config` already refuses an unknown name at startup; reaching this
        # means a hand-built Config, and guessing an ERP is how one reads
        # somebody else's sales.
        raise ValueError(f"ERP desconhecido: {cfg.erp!r} "
                         f"(conhecidos: {', '.join(ERPS_CONHECIDOS)})") from None
    return classe(cfg)
