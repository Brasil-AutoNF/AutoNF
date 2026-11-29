"""The normalized transaction/recharge models and the raw-record mapping.

A "transaction" is a single wash/dry/pulse consumption row from a portal's
``relatorioVendasGeral`` ``consumos[]`` array. Wallet top-ups turned out to be
exposed after all (contra the original FINDINGS.md): VendTEF's
``relatorioRecargasTotensGeral`` lists today's totem recharges — a
RechargeEvent here — identified by the wallet account name.
"""
from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

log = logging.getLogger("washfiscal.models")

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python < 3.9
    ZoneInfo = None  # type: ignore[assignment]


@dataclass(frozen=True)
class Transaction:
    # Identity
    system: str            # "vendtef" | "payblu"
    id_transacao: int      # globally-unique within a system -> dedup key
    # What was sold
    product: str
    selection: str
    # Money (BRL)
    amount_cents: int
    amount_brl: float
    discount_cents: int
    # When
    paid_at: str | None    # ISO-8601 with tz, or None if unparseable
    date_raw: str
    time_raw: str
    # How it was paid
    payment_brand: str | None   # bandeira: Pix / MASTERCARD / VISA / ELO / Private Label
    payment_network: str | None  # rede: Stone / Private Label
    card_type: str | None
    nsu: str | None
    authorization: str | None
    logical_number: str | None
    # Where / who
    terminal_serial: str | None
    terminal_mac: str | None
    customer: str | None
    account: str | None
    # Registered wallet user (PayBlu rows only; None elsewhere)
    wallet_user_id: str | None     # user_pl
    wallet_user_name: str | None   # usuario_pl_nome
    wallet_user_email: str | None  # usuario_pl_email
    # Set only on wallet sales, which have no TEF transaction and therefore no
    # `idTransacao`: this is the feed's `vid`, a *different* series. It exists
    # to keep the dedup key namespaced — `vid 15059` and `idTransacao 15059`
    # can both be real, and a bare reuse would collide two unrelated sales.
    wallet_sale_id: int | None = None
    # Escape hatch
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def dedup_key(self) -> str:
        """`{system}:{id}` for card sales, `{system}:pl:{vid}` for wallet ones.

        A new shape for a new class of row, not a change to the existing one —
        every key ever written stays byte-identical (CONTRACT §8.5).
        """
        if self.wallet_sale_id is not None:
            return f"{self.system}:pl:{self.wallet_sale_id}"
        return f"{self.system}:{self.id_transacao}"

    def to_event(self) -> dict[str, Any]:
        """Serializable payload for emitters (raw omitted for brevity)."""
        d = asdict(self)
        d.pop("raw", None)
        d["dedup_key"] = self.dedup_key
        return d


@dataclass(frozen=True)
class RechargeEvent:
    """One wallet top-up from ``relatorioRecargasTotensGeral`` ``recargas[]``.

    The report carries no id/NSU/CPF; `customer` is the wallet ACCOUNT name
    (the registry's Nome column), which is what binds the CPF. `amount_cents`
    is what the client paid — `cashback_cents` is bonus credit, never money."""
    day: str               # YYYY-MM-DD (local)
    paid_at: str | None    # ISO-8601 with tz, or None if unparseable
    amount_cents: int
    cashback_cents: int
    payment_brand: str | None   # bandeira
    card_type: str | None       # tipo_cartao: Crédito / Débito / ...
    payment_network: str | None  # rede
    terminal: str | None        # tef_nome
    customer: str               # wallet account name
    raw: dict[str, Any]

    @property
    def dedup_key(self) -> str:
        # No portal-side id exists; the timestamp is second-precision and one
        # account cannot complete two equal recharges in the same second.
        return (f"{self.paid_at or self.raw.get('data', '')}|{self.terminal or ''}"
                f"|{self.customer}|{self.amount_cents}")


def _tz(name: str):
    if ZoneInfo is not None:
        try:
            return ZoneInfo(name)
        except Exception:
            pass
    from datetime import timedelta
    return timezone(timedelta(hours=-3))


def _amount_cents(rec: dict[str, Any]) -> int:
    # PayBlu uses valor_pago; VendTEF uses preco (valor_pago null). See FINDINGS.md.
    for key in ("valor_pago", "preco"):
        val = rec.get(key)
        if val not in (None, ""):
            try:
                return int(val)
            except (TypeError, ValueError):
                continue
    return 0


def _parse_dt(date_raw: str, time_raw: str, tzname: str) -> str | None:
    date_raw = (date_raw or "").strip()
    time_raw = (time_raw or "").strip() or "00:00:00"
    if not date_raw:
        return None
    for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M"):
        try:
            dt = datetime.strptime(f"{date_raw} {time_raw}", fmt)
            return dt.replace(tzinfo=_tz(tzname)).isoformat()
        except ValueError:
            continue
    return None


def _s(rec: dict[str, Any], key: str) -> str | None:
    val = rec.get(key)
    if val in (None, ""):
        return None
    return str(val)


def normalize(system: str, rec: dict[str, Any], tzname: str) -> Transaction | None:
    """Map a raw consumos[] record to a Transaction, or None if unidentifiable.

    **A wallet sale has no `idTransacao`** and used to be dropped here in
    silence. It is paid from the balance, so there is no TEF transaction and no
    TEF id; the feed identifies it with `vid` (its own series) and `user_pl`
    (the wallet). Measured 2026-08-16: 7 such rows in 7 days, R$125,30, none of
    them ever reaching the database — which is why wallet consumption looked
    missing to §4.6c and why `user_pl` looked like it was never populated (the
    rows carrying it were exactly the ones being discarded).

    They are stamped `payment_brand = "Private Label"` deliberately, and that is
    the load-bearing line in this function. Every guard that keeps wallet washes
    out of emission — `ledger.py` selector and totals, `dr.py`, and
    `emission.py`'s defence in depth — is written `payment_brand IS NOT
    'Private Label'`, and SQLite lets a **NULL** brand through that test. The
    raw `bandeira` on these rows is null, so ingesting them as they come would
    hand washes already invoiced at recharge time straight to the emitter and
    double-declare them (§2, §4.6b). Stamping the brand makes all six existing
    guards work unchanged instead of needing a seventh.
    """
    id_raw = rec.get("idTransacao")
    venda_raw = rec.get("vid")
    carteira = rec.get("user_pl")
    wallet_sale_id = None

    if id_raw in (None, ""):
        if venda_raw in (None, "") or carteira in (None, ""):
            # No TEF id and no wallet sale either: nothing to key on.
            log.warning("Consumo sem idTransacao e sem vid/user_pl, ignorado: "
                        "%s %s %s", rec.get("data"), rec.get("hora"),
                        rec.get("usuario"))
            return None
        try:
            wallet_sale_id = int(venda_raw)
        except (TypeError, ValueError):
            return None
        id_transacao = wallet_sale_id
    else:
        try:
            id_transacao = int(id_raw)
        except (TypeError, ValueError):
            return None

    cents = _amount_cents(rec)
    try:
        discount = int(rec.get("desconto") or 0)
    except (TypeError, ValueError):
        discount = 0

    return Transaction(
        system=system,
        id_transacao=id_transacao,
        product=_s(rec, "produto") or _s(rec, "cod_produto") or "",
        selection=_s(rec, "cod_produto") or "",
        amount_cents=cents,
        amount_brl=round(cents / 100, 2),
        discount_cents=discount,
        paid_at=_parse_dt(rec.get("data", ""), rec.get("hora", ""), tzname),
        date_raw=_s(rec, "data") or "",
        time_raw=_s(rec, "hora") or "",
        # See the docstring: the stamp is what keeps a NULL `bandeira` from
        # slipping past `payment_brand IS NOT 'Private Label'` into the emitter.
        payment_brand=("Private Label" if wallet_sale_id is not None
                       else _s(rec, "bandeira")),
        payment_network=("Private Label" if wallet_sale_id is not None
                         else _s(rec, "rede")),
        card_type=_s(rec, "tipo_cartao"),
        nsu=_s(rec, "nsu"),
        authorization=_s(rec, "autorizacao"),
        logical_number=_s(rec, "numero_logico"),
        terminal_serial=_s(rec, "nserial"),
        terminal_mac=_s(rec, "mac_address"),
        customer=_s(rec, "usuario"),
        account=_s(rec, "cliente"),
        wallet_user_id=_s(rec, "user_pl"),
        wallet_user_name=_s(rec, "usuario_pl_nome"),
        wallet_user_email=_s(rec, "usuario_pl_email"),
        wallet_sale_id=wallet_sale_id,
        raw=rec,
    )


def normalize_recharge(rec: dict[str, Any], tzname: str) -> RechargeEvent | None:
    """Map a raw recargas[] record to a RechargeEvent. Returns None if it has
    no account name or no paid amount (nothing to invoice / no one to bind)."""
    customer = _s(rec, "usuario")
    try:
        cents = int(rec.get("preco") or 0)
    except (TypeError, ValueError):
        cents = 0
    if not customer or cents <= 0:
        return None
    try:
        cashback = int(rec.get("cashback") or 0)
    except (TypeError, ValueError):
        cashback = 0

    # `data` is a single "dd/mm/YYYY HH:MM:SS" field (unlike consumos' split pair).
    stamp = (_s(rec, "data") or "").strip()
    date_raw, _, time_raw = stamp.partition(" ")
    paid_at = _parse_dt(date_raw, time_raw, tzname)
    try:
        day = datetime.strptime(date_raw, "%d/%m/%Y").strftime("%Y-%m-%d")
    except ValueError:
        day = "0000-00-00"

    return RechargeEvent(
        day=day,
        paid_at=paid_at,
        amount_cents=cents,
        cashback_cents=cashback,
        payment_brand=_s(rec, "bandeira"),
        card_type=_s(rec, "tipo_cartao"),
        payment_network=_s(rec, "rede"),
        terminal=_s(rec, "tef_nome"),
        customer=customer,
        raw=rec,
    )
