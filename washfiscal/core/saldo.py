"""Wallet-balance residual: recharges no feed ever reported.

**This module never emits anything, and never will.** It is a detector, and the
distinction is the whole design (`docs/saldo-carteira.md`, CONTRACT §4.6c).

The gap it closes. A wallet top-up reaches us two ways and neither is reliable
alone: VendPago's recargas report serves *today only* (its date filter is broken
server-side), so a recharge landing while the daemon is down across midnight is
invisible to it forever. Stone's conciliation file was the backstop that had
been carrying most of the load, and it is gone twice over: 403 on an explicit
deny in Stone's own IAM policy since 2026-08-13, and then the whole integration
removed on 2026-08-18 (§4.6). So this module is now the ONLY observer of a
recharge the totem report missed. A recharge missed today is otherwise
undeclared *silently*: `nao_declarado` reports money whose nota failed, not
money no feed ever reported.

The third observer costs nothing to collect. `ingest/clients.fetch_registry`
already POSTs the registry listing on every sync and parsed only the first three
columns; the response also carries `Saldo`, `Cashback` and `Total`, with
`Total == Saldo + Cashback` in 796 of 796 rows measured. So we snapshot what we
were already fetching and discarding.

The arithmetic, per wallet, between two sweeps:

    Δsaldo = recargas + créditos manuais − consumo

Three terms, one observable. Rearranged with the two terms we *do* know —
consumption is in `transactions` (wallet washes backfill through `poll_days`,
which is why `verificar` recomputes recent windows) and the recharges we saw are
in `recharge_events`:

    residual = Δsaldo + consumo_conhecido − recargas_vistas

A positive residual is credit that entered a wallet we cannot account for. It is
either a recharge the feed missed — undeclared tax — or credit the laundromat
owner added by hand, which is not a sale and must never be invoiced. Nothing in
`Saldo` distinguishes them, which is exactly why this reports instead of
emitting: guessing money into existence is the failure §4.4 exists to prevent,
applied to recharges.

Cashback is the discriminator (operator, 2026-08-14): *client recharges generate
cashback, credit added by hand does not.* Confirmed 8 of 8 in `recharge_events`,
at a rate tiered by amount (5% / 10% / 15% at R$50 / 100 / 200) — so the tier
corroborates the amount too. **The tiers are deliberately not encoded here**:
three samples of three tiers is an inferred table, not a documented one, and the
rates are promotional. Cashback moving *upward* is the signal; the tier is
corroboration a human can read off the numbers we store.

The classification stays asymmetric, because the two errors do not cost the
same:

  - residual > 0 with cashback also unexplained → a recharge happened. Only
    recharges add cashback, so this direction is reliable.
  - residual > 0 with cashback flat → still flagged, and loudly. Most likely a
    recharge whose cashback was spent inside the window; possibly a hand-added
    credit or a zero-rate group. A wrongly-ignored recharge is undeclared tax; a
    wrongly-flagged credit costs a human a glance at a list.
  - residual < 0 → consumption we have no wash for. Lower priority, still worth
    surfacing: it means the ledger is missing a sale, not that one was invented.

One shape of the flat-or-falling-cashback branch decides itself: cashback that
paid part of a wash we saw leaves a credit and an equal cashback drop, to the
cent (`explicar_cashback`, tier 1). Tier 2 asks the portal about the rest.

Excluded wallets are skipped (§4.5). That is not a convenience — it inverts the
reading of the ambiguous branch. Hand-crediting is essentially confined to the
laundromat owner's own account, and exactly one client row carries
`excluded = 1` out of 795 with a wallet id. So on a *non-excluded* wallet,
"balance up, cashback flat" is not "probably a manual credit, flag gently" — it
is probably undeclared tax. That branch is the alarm, not the noise.

What this does NOT do, and must not be extended to do: declare the money. There
is no remedy path here on purpose. A flagged recharge is issued by hand and then
cleared with `washfiscal saldo --resolver`, the same shape `/cancelar` settled —
recording what a human did, never doing it for them.
"""
from __future__ import annotations

import logging
import re
import sqlite3
from datetime import datetime, timedelta

from . import wallet

log = logging.getLogger("washfiscal.saldo")

# A residual smaller than this is not worth a human's attention. Zero: the
# registry reports exact cents and both sides of the subtraction are integers,
# so there is no rounding to absorb. A boundary artefact (a wash paid in the
# same second as the sweep) is possible and lands on the negative branch, which
# is the reported-but-not-alarming one.
TOLERANCIA_CENTS = 0

# How far back `verificar` recomputes. Wallet washes backfill for `poll_days`
# (default 2) while recharges never do, so a window computed the moment it
# closes understates consumption — and understated consumption understates the
# residual, which is the *under*-flagging direction. Recomputing covers it.
RECOMPUTA_DIAS = 4

# The two wallet systems. They are separate registries with separate id spaces
# and separate balances (a VendTEF `upid` asked of PayBlu answers HTTP 500), so
# every finding names which one it is about — a residual is only meaningful
# against the balance series it was computed from.
VENDTEF = "vendtef"
PAYBLU = "payblu"

RECARGA_NAO_DECLARADA = "recarga_nao_declarada"
CREDITO_NAO_EXPLICADO = "credito_nao_explicado"
CONSUMO_NAO_EXPLICADO = "consumo_nao_explicado"

# Ranked by what each one costs if ignored, worst first.
CLASSIFICACOES = (RECARGA_NAO_DECLARADA, CREDITO_NAO_EXPLICADO,
                  CONSUMO_NAO_EXPLICADO)

# The minus sits either side of the symbol depending on who rendered it
# ("-R$ 5,00" and "R$ -5,00" both occur), so both are accepted.
_MOEDA_RE = re.compile(r"^\s*(-?)\s*R?\$?\s*(-?)\s*([\d.,]+)\s*$")


def parse_moeda_cents(texto: str | None) -> int | None:
    """Brazilian currency text → cents, or None when it is not a number.

    Returns None rather than 0 for anything unparseable: a wallet we failed to
    read must not be recorded as a wallet holding nothing, because the next
    sweep would then read the real balance and report the whole of it as an
    unexplained credit.
    """
    m = _MOEDA_RE.match(texto or "")
    if not m:
        return None
    antes, depois, corpo = m.groups()
    sinal = antes or depois
    if not re.search(r"\d", corpo):
        return None
    # Which separator is the decimal one: the last, and only when it leaves two
    # digits behind it. "1.135,70" and "1,135.70" both work; "1.135" is a
    # thousands separator and means 113500 cents, not 113 and a half.
    ultimo = max(corpo.rfind(","), corpo.rfind("."))
    if ultimo >= 0 and len(corpo) - ultimo - 1 == 2:
        inteiro, decimal = corpo[:ultimo], corpo[ultimo + 1:]
    else:
        inteiro, decimal = corpo, "00"
    digitos = re.sub(r"\D", "", inteiro) or "0"
    try:
        cents = int(digitos) * 100 + int(decimal)
    except ValueError:
        return None
    return -cents if sinal else cents


# --- sweeps -----------------------------------------------------------------

def agora(tzname: str) -> str:
    """The sweep clock, in the SAME timezone the sale timestamps are built in.

    Window membership is a string comparison against `transactions.paid_at`,
    which `ingest.models._parse_dt` writes in `cfg.timezone` — so this must not
    be a bare `datetime.now()`. On the box the two coincide, because the
    container sets `TZ=America/Sao_Paulo`; on a fleet container that does not,
    the sweep boundaries would sit three hours off the sales they are dividing,
    which silently shifts a band of consumption into the neighbouring window and
    makes one side over-flag while the other under-flags. Coinciding by
    deployment configuration is not the same as being correct.

    The offset suffix does not disturb the comparison: every timestamp shares
    the `YYYY-MM-DDTHH:MM:SS` prefix, so ordering is decided before it is
    reached.
    """
    from ..ingest.models import _tz  # local: ingest.clients imports this module
    return datetime.now(_tz(tzname)).isoformat(timespec="seconds")


def registrar_varredura(conn: sqlite3.Connection,
                        leituras: list[tuple[int, int, int]],
                        observed_at: str) -> int | None:
    """Record one registry sweep. `leituras` is (client_id, saldo, cashback).

    `observed_at` is required rather than defaulted, because the only correct
    value comes from `agora(cfg.timezone)` and a naive `datetime.now()` default
    would be wrong exactly where it is hardest to notice (see `agora`).

    Only wallets whose numbers **moved** since their last stored value get a
    row. A full sweep is 796 wallets several times a day, of which about 49 are
    live at all — storing every reading would grow the database by two orders of
    magnitude for no information. `saldo_em` reads the last row at or before a
    sweep, so a wallet that did not move is still correctly valued at every
    later sweep.

    Returns the sweep id, or None when there was nothing to read (no portals
    configured, or the fetch came back empty) — an empty sweep must not be
    recorded, because the next comparison would read every balance as having
    dropped to zero and then reappeared.
    """
    if not leituras:
        return None
    quando = observed_at
    anteriores = _ultimos_valores(conn)
    cur = conn.execute(
        "INSERT INTO wallet_sweeps (observed_at, wallets, alterados) "
        "VALUES (?, ?, 0)", (quando, len(leituras)))
    sweep_id = int(cur.lastrowid)
    alterados = 0
    for client_id, saldo, cashback in leituras:
        if anteriores.get(client_id) == (saldo, cashback):
            continue
        conn.execute(
            "INSERT OR REPLACE INTO wallet_snapshots "
            "(sweep_id, client_id, saldo_cents, cashback_cents) VALUES (?, ?, ?, ?)",
            (sweep_id, client_id, saldo, cashback))
        alterados += 1
    conn.execute("UPDATE wallet_sweeps SET alterados = ? WHERE id = ?",
                 (alterados, sweep_id))
    return sweep_id


def _ultimos_valores(conn: sqlite3.Connection) -> dict[int, tuple[int, int]]:
    """Each wallet's most recently stored (saldo, cashback)."""
    return {r["client_id"]: (r["saldo_cents"], r["cashback_cents"])
            for r in conn.execute(
                "SELECT client_id, saldo_cents, cashback_cents FROM wallet_snapshots "
                "ORDER BY sweep_id")}


def registrar_payblu(conn: sqlite3.Connection,
                     leituras: list[tuple[str, int]], sweep_id: int) -> int:
    """Record the PayBlu balances of one sweep. `leituras` is (uplid, saldo).

    Rides the sweep id the VendTEF pass already opened rather than opening its
    own, so both series are read "at the same moment" and a window computed on
    one is comparable with the other. Change-only, same as `registrar_varredura`
    and for the same reason.

    PayBlu publishes no cashback column, so there is none here — and that is a
    real loss, not a simplification: cashback moving upward is §4.6c's
    discriminator between a client's recharge and credit the owner added by
    hand. On this series that discriminator does not exist, which is why a
    PayBlu finding leans harder on the extrato (`explicar`).
    """
    if not leituras:
        return 0
    anteriores = {
        r["uplid"]: r["saldo_cents"] for r in conn.execute(
            "SELECT uplid, saldo_cents FROM payblu_snapshots ORDER BY sweep_id")
    }
    alterados = 0
    for uplid, saldo in leituras:
        if anteriores.get(uplid) == saldo:
            continue
        conn.execute(
            "INSERT OR REPLACE INTO payblu_snapshots "
            "(sweep_id, uplid, saldo_cents) VALUES (?, ?, ?)",
            (sweep_id, uplid, saldo))
        alterados += 1
    return alterados


def _payblu_em(conn: sqlite3.Connection, sweep_id: int) -> dict[str, int]:
    """Every PayBlu wallet's saldo as of `sweep_id`, folding change-only rows."""
    valores: dict[str, int] = {}
    for r in conn.execute(
        "SELECT uplid, saldo_cents FROM payblu_snapshots "
        "WHERE sweep_id <= ? ORDER BY sweep_id", (sweep_id,)
    ):
        valores[r["uplid"]] = int(r["saldo_cents"])
    return valores


def _valores_em(conn: sqlite3.Connection, sweep_id: int) -> dict[int, tuple[int, int]]:
    """Every wallet's (saldo, cashback) as of `sweep_id`, folding change-only rows."""
    valores: dict[int, tuple[int, int]] = {}
    for r in conn.execute(
        "SELECT client_id, saldo_cents, cashback_cents FROM wallet_snapshots "
        "WHERE sweep_id <= ? ORDER BY sweep_id", (sweep_id,)
    ):
        valores[r["client_id"]] = (r["saldo_cents"], r["cashback_cents"])
    return valores


# --- the residual -----------------------------------------------------------

def _consumo(conn: sqlite3.Connection, inicio: str, fim: str,
             payblu: bool = False) -> dict[int, int]:
    """Wallet spend per CLIENT, over (inicio, fim].

    **Split by wallet system, and the split is the whole point.** PayBlu is a
    second private-label system with its own balances (`payblu_snapshots`), so
    a wash paid from a PayBlu wallet must be netted against the PayBlu balance
    and never against the VendTEF one. Until 2026-08-16 every Private Label row
    was summed into one figure per client and scored against the VendTEF
    balance alone: the operator's two PayBlu washes on 15/08 therefore appeared
    as R$35,80 of consumption on a wallet whose balance is permanently R$0,00,
    and the residual reported a credit that never existed. Nothing was ever at
    risk of being emitted — but the flag was pure noise, and §4.6c is explicit
    that a worklist which cries wolf stops being read.

    Only Private Label rows: those are the washes paid out of the balance, the
    ones that emit nothing because the recharge already declared them. A wash
    paid by Pix or card never touches the wallet and must not be netted here.

    **The binding is by email first, not by `wallet_user_id`.** Measured on the
    box 2026-08-14, `wallet_user_id` was NULL on **every** transaction, all 569
    of them, while all 16 wallet washes carried an email that names a client.
    (The reason given at the time — that the feed never sends `user_pl` — was
    wrong, corrected 2026-08-16: it sends it on wallet sales, and those were
    precisely the rows being dropped before they reached the table. The
    conclusion survives the correction; email is still the stable key, and it
    keeps working for the rows that carry no `user_pl` either.) Keying on the
    id netted nothing, which does
    not fail loudly: it silently reports every wallet wash as consumption we
    cannot explain, and quietly loses the recharge-masking case (recharge R$50 +
    wash R$50) this module exists to recover. `wallet.bind_wallet` and
    `find_bound_client` both say email is the stable key; this now agrees.

    Falling back to the account name last mirrors `pending_legal_names` and
    rests on the same premise as §4.4.3 — `usuario_pl_nome` *is* the wallet
    account's display name — and inherits `find_client`'s refusal to resolve a
    name shared by several people. A wash we cannot attribute is simply not
    netted, which leaves its wallet looking unexplained: a flag, never a wrong
    invoice.
    """
    por_email: dict[str, int] = {}
    por_upid: dict[str, int] = {}
    for c in conn.execute("SELECT id, email, wallet_user_id FROM clients"):
        if c["email"]:
            por_email.setdefault(c["email"], int(c["id"]))
        if c["wallet_user_id"]:
            por_upid.setdefault(c["wallet_user_id"], int(c["id"]))

    por_cliente: dict[int, int] = {}
    # `system` is the feed the row came from — the same discriminator the dedup
    # key is namespaced on (§4.3). Written as an equality/inequality pair rather
    # than a set so a third portal appearing one day lands on the VendTEF side,
    # where it is merely mis-scored, instead of vanishing from both.
    filtro = "= 'payblu'" if payblu else "IS NOT 'payblu'"
    for r in conn.execute(
        "SELECT wallet_user_email, wallet_user_id, wallet_user_name, amount_cents "
        "FROM transactions WHERE payment_brand = 'Private Label' "
        f"AND system {filtro} "
        "AND COALESCE(paid_at, day) > ? AND COALESCE(paid_at, day) <= ?",
        (inicio, fim)
    ):
        client_id = por_email.get(r["wallet_user_email"] or "")
        if client_id is None:
            client_id = por_upid.get(r["wallet_user_id"] or "")
        if client_id is None:
            pelo_nome = wallet.find_client(conn, r["wallet_user_name"])
            client_id = int(pelo_nome["id"]) if pelo_nome is not None else None
        if client_id is None:
            continue
        por_cliente[client_id] = por_cliente.get(client_id, 0) + int(r["amount_cents"])
    return por_cliente


def _recargas_vistas(conn: sqlite3.Connection, inicio: str,
                     fim: str) -> dict[int, tuple[int, int]]:
    """(valor, cashback) of the recharges we DID see, per client id.

    Bound by account name through `wallet.find_client`, which is the one
    sanctioned name-based binding (§4.4.3) and refuses a name that belongs to
    more than one person. A recharge we cannot attribute is simply not netted
    out of anybody's residual — it will make its own wallet look unexplained,
    which is a flag, not a wrong invoice.
    """
    por_cliente: dict[int, tuple[int, int]] = {}
    for r in conn.execute(
        "SELECT customer, amount_cents, cashback_cents FROM recharge_events "
        "WHERE COALESCE(paid_at, day) > ? AND COALESCE(paid_at, day) <= ?",
        (inicio, fim)
    ):
        cliente = wallet.find_client(conn, r["customer"])
        if cliente is None:
            continue
        valor, cash = por_cliente.get(cliente["id"], (0, 0))
        por_cliente[cliente["id"]] = (valor + int(r["amount_cents"]),
                                      cash + int(r["cashback_cents"]))
    return por_cliente


def analisar(conn: sqlite3.Connection, antes: sqlite3.Row,
             depois: sqlite3.Row) -> list[dict]:
    """The residual for every wallet between two sweeps, worst first.

    Pure computation: reads, classifies, returns. It writes nothing and emits
    nothing, so it is safe to call from a CLI, a test or the daemon alike.
    """
    v_antes = _valores_em(conn, antes["id"])
    v_depois = _valores_em(conn, depois["id"])
    inicio, fim = antes["observed_at"], depois["observed_at"]
    consumo_por_cliente = _consumo(conn, inicio, fim)
    recargas = _recargas_vistas(conn, inicio, fim)
    clientes = {r["id"]: r for r in conn.execute(
        "SELECT id, name, excluded FROM clients")}

    achados: list[dict] = []
    for client_id in set(v_antes) | set(v_depois):
        cliente = clientes.get(client_id)
        # §4.5: nothing of an excluded identity is ever invoiced, so an
        # unexplained credit on that wallet is not a question about tax.
        if cliente is None or cliente["excluded"]:
            continue
        saldo_antes, cash_antes = v_antes.get(client_id, (0, 0))
        saldo_depois, cash_depois = v_depois.get(client_id, (0, 0))
        consumo = consumo_por_cliente.get(client_id, 0)
        recarga_vista, cashback_visto = recargas.get(client_id, (0, 0))

        residual = (saldo_depois - saldo_antes) + consumo - recarga_vista
        residual_cashback = (cash_depois - cash_antes) - cashback_visto
        if abs(residual) <= TOLERANCIA_CENTS:
            continue
        if residual < 0:
            classificacao = CONSUMO_NAO_EXPLICADO
        elif residual_cashback > 0:
            classificacao = RECARGA_NAO_DECLARADA
        else:
            classificacao = CREDITO_NAO_EXPLICADO
        achados.append({
            "client_id": client_id,
            "nome": cliente["name"],
            "janela_inicio": inicio,
            "janela_fim": fim,
            "saldo_antes_cents": saldo_antes,
            "saldo_depois_cents": saldo_depois,
            "consumo_cents": consumo,
            "recargas_vistas_cents": recarga_vista,
            "nao_explicado_cents": residual,
            "cashback_nao_explicado_cents": residual_cashback,
            "classificacao": classificacao,
        })
    achados.extend(_analisar_payblu(conn, antes, depois, clientes))
    for a in achados:
        a.setdefault("carteira", VENDTEF)
    achados.sort(key=lambda a: (CLASSIFICACOES.index(a["classificacao"]),
                                -abs(a["nao_explicado_cents"])))
    return achados


def _analisar_payblu(conn: sqlite3.Connection, antes: sqlite3.Row,
                     depois: sqlite3.Row, clientes: dict) -> list[dict]:
    """The same residual over the PayBlu series (§4.6c, added 2026-08-16).

    Deliberately a second pass rather than a generalised one. The two series
    differ in what they can observe, not merely in where they are stored:
    PayBlu publishes **no cashback column**, so `RECARGA_NAO_DECLARADA` — whose
    entire discriminator is cashback moving upward — is not reachable here, and
    an unexplained credit is classified as `CREDITO_NAO_EXPLICADO` whatever its
    cause. Folding the two into one loop would have meant a cashback term that
    is silently always zero on half the wallets, which reads as "cashback flat,
    therefore a hand-added credit" — the wrong branch, chosen by an absence of
    data rather than by evidence. That is precisely the failure §4.6c names.
    """
    v_antes = _payblu_em(conn, antes["id"])
    v_depois = _payblu_em(conn, depois["id"])
    if not v_antes and not v_depois:
        return []
    inicio, fim = antes["observed_at"], depois["observed_at"]
    consumo_por_cliente = _consumo(conn, inicio, fim, payblu=True)

    por_uplid: dict[str, int] = {}
    for r in conn.execute(
            "SELECT id, payblu_uplid FROM clients WHERE payblu_uplid IS NOT NULL"):
        por_uplid[str(r["payblu_uplid"])] = int(r["id"])

    achados: list[dict] = []
    for uplid in set(v_antes) | set(v_depois):
        # A wallet we had never seen at the START of the window has no baseline,
        # so there is no Δsaldo to measure — only a balance that already
        # existed. Scored against an assumed zero it reports its entire balance
        # as credit that appeared inside the window, which is both false and
        # unboundedly large: deploying this detector flagged R$281,20 across two
        # wallets on its first sweep, none of it movement. This is the same rule
        # `registrar_varredura` states for an empty read, arrived at from the
        # other direction — an unobserved wallet must never read as a wallet at
        # zero. The cost is one missed window at a wallet's first appearance,
        # which is the safe direction: a credit that lands in that window is
        # still visible in the next one's balance.
        if uplid not in v_antes:
            continue
        client_id = por_uplid.get(uplid)
        cliente = clientes.get(client_id) if client_id is not None else None
        # An unlinked PayBlu wallet is skipped, not scored against nobody: with
        # no client we cannot check §4.5 exclusion, cannot net its consumption
        # and cannot name it on the worklist. It is a gap that under-reports,
        # and the honest place for it is the sync that failed to link it.
        if cliente is None or cliente["excluded"]:
            continue
        saldo_antes = v_antes.get(uplid, 0)
        saldo_depois = v_depois.get(uplid, 0)
        consumo = consumo_por_cliente.get(client_id, 0)
        residual = (saldo_depois - saldo_antes) + consumo
        if abs(residual) <= TOLERANCIA_CENTS:
            continue
        achados.append({
            "carteira": PAYBLU,
            "client_id": client_id,
            "nome": cliente["name"],
            "janela_inicio": inicio,
            "janela_fim": fim,
            "saldo_antes_cents": saldo_antes,
            "saldo_depois_cents": saldo_depois,
            "consumo_cents": consumo,
            # No recargas feed and no cashback column on this side; stored as
            # zero rather than NULL so the arithmetic on the row still reads.
            "recargas_vistas_cents": 0,
            "nao_explicado_cents": residual,
            "cashback_nao_explicado_cents": 0,
            "classificacao": (CONSUMO_NAO_EXPLICADO if residual < 0
                              else CREDITO_NAO_EXPLICADO),
        })
    return achados


# --- the worklist -----------------------------------------------------------

def verificar(conn: sqlite3.Connection, dias: int = RECOMPUTA_DIAS) -> dict:
    """Recompute every recent window and reconcile the alert list against it.

    Recomputation rather than compute-once, because wallet washes backfill for
    `poll_days` after the fact: a window scored the moment it closed sees less
    consumption than really happened, and missing consumption *understates* the
    residual. That is the under-flagging direction, which is the one that costs
    tax.

    A window that no longer shows a residual has its **unresolved** alert
    deleted — the finding was an artefact of incomplete backfill and saying so
    is the point. A resolved one is never touched: it records what a human did.
    """
    corte = (datetime.now() - timedelta(days=dias)).isoformat(timespec="seconds")
    sweeps = conn.execute(
        "SELECT * FROM wallet_sweeps WHERE observed_at >= ? ORDER BY id",
        (corte,)).fetchall()
    # One sweep before the cutoff, so the oldest window inside it has a left
    # edge to be measured from.
    anterior = conn.execute(
        "SELECT * FROM wallet_sweeps WHERE observed_at < ? ORDER BY id DESC LIMIT 1",
        (corte,)).fetchone()
    if anterior is not None:
        sweeps = [anterior] + sweeps
    if len(sweeps) < 2:
        return {"janelas": 0, "alertas": 0, "novos": 0, "resolvidos_intactos": 0}

    novos = vivos = 0
    for antes, depois in zip(sweeps, sweeps[1:]):
        achados = analisar(conn, antes, depois)
        # (client, wallet), for the reason `_gravar_alerta` is keyed that way:
        # on the client alone, a window that still holds a VendTEF finding but
        # no PayBlu one would retract the VendTEF alert as unsupported.
        encontrados = {(a["client_id"], a.get("carteira", VENDTEF))
                       for a in achados}
        for a in achados:
            novos += _gravar_alerta(conn, a)
            vivos += 1
        # Drop unresolved alerts this window no longer supports.
        for r in conn.execute(
            "SELECT id, client_id, carteira FROM alertas_saldo "
            "WHERE janela_inicio = ? AND janela_fim = ? AND resolvido_em IS NULL",
            (antes["observed_at"], depois["observed_at"])
        ).fetchall():
            if (r["client_id"], r["carteira"]) not in encontrados:
                conn.execute("DELETE FROM alertas_saldo WHERE id = ?", (r["id"],))
    intactos = conn.execute(
        "SELECT COUNT(*) AS n FROM alertas_saldo WHERE resolvido_em IS NOT NULL"
    ).fetchone()["n"]
    return {"janelas": len(sweeps) - 1, "alertas": vivos, "novos": novos,
            "resolvidos_intactos": int(intactos)}


def _gravar_alerta(conn: sqlite3.Connection, a: dict) -> int:
    """Upsert one finding. Returns 1 when it is new, 0 when it already existed.

    Idempotent on (client, **wallet**, window): recomputation must refresh the
    numbers, not stack a second copy of the same question. A resolved alert
    keeps its resolution — the human already answered this one.

    The wallet is in the key because one person holds one wallet in each system
    and both can carry a residual for the same window. Keyed on the client
    alone, the PayBlu finding would overwrite the VendTEF one — the two
    questions would silently become one, and whichever was scored second would
    be the only one anybody was asked.
    """
    carteira = a.get("carteira", VENDTEF)
    existente = conn.execute(
        "SELECT id, resolvido_em, nao_explicado_cents, "
        "cashback_nao_explicado_cents, classificacao FROM alertas_saldo "
        "WHERE client_id = ? AND carteira = ? AND janela_inicio = ? "
        "AND janela_fim = ?",
        (a["client_id"], carteira, a["janela_inicio"], a["janela_fim"])
    ).fetchone()
    if existente is not None:
        if existente["resolvido_em"] is None:
            # A refreshed number invalidates an automatic explanation: it was
            # accepted because the manual credits (tier 2) or the cashback
            # drop (tier 1) matched the residual *to the cent*, and a residual
            # that has since moved is no longer that sum. Tier 1 reads the
            # cashback residual too, so a move there counts the same. Clearing
            # it sends the row back through both tiers, which re-accept it if
            # it still matches. Never touches a human's `resolucao`: that
            # records a fact about the world, not a calculation.
            mudou = (existente["nao_explicado_cents"] != a["nao_explicado_cents"]
                     or existente["cashback_nao_explicado_cents"]
                     != a["cashback_nao_explicado_cents"]
                     or existente["classificacao"] != a["classificacao"])
            conn.execute(
                "UPDATE alertas_saldo SET nao_explicado_cents = ?, "
                "cashback_nao_explicado_cents = ?, consumo_cents = ?, "
                "recargas_vistas_cents = ?, classificacao = ?"
                + (", explicado_em = NULL, explicacao = NULL, "
                   "explicado_por = NULL" if mudou else "")
                + " WHERE id = ?",
                (a["nao_explicado_cents"], a["cashback_nao_explicado_cents"],
                 a["consumo_cents"], a["recargas_vistas_cents"],
                 a["classificacao"], existente["id"]))
        return 0
    conn.execute(
        "INSERT INTO alertas_saldo (client_id, carteira, janela_inicio, "
        "janela_fim, saldo_antes_cents, saldo_depois_cents, consumo_cents, "
        "recargas_vistas_cents, nao_explicado_cents, "
        "cashback_nao_explicado_cents, classificacao) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (a["client_id"], carteira, a["janela_inicio"], a["janela_fim"],
         a["saldo_antes_cents"], a["saldo_depois_cents"], a["consumo_cents"],
         a["recargas_vistas_cents"], a["nao_explicado_cents"],
         a["cashback_nao_explicado_cents"], a["classificacao"]))
    return 1


def alertas(conn: sqlite3.Connection, abertos: bool = True,
            limite: int = 200) -> list[dict]:
    """The worklist, worst first."""
    where = ("WHERE a.resolvido_em IS NULL AND a.explicado_em IS NULL"
             if abertos else "")
    rows = conn.execute(
        f"SELECT a.*, c.name AS nome FROM alertas_saldo a "
        f"JOIN clients c ON c.id = a.client_id {where} "
        "ORDER BY a.janela_fim DESC LIMIT ?", (limite,)).fetchall()
    saida = [dict(r) for r in rows]
    saida.sort(key=lambda a: (a["resolvido_em"] is not None
                              or a["explicado_em"] is not None,
                              CLASSIFICACOES.index(a["classificacao"]),
                              -abs(a["nao_explicado_cents"])))
    return saida


def resolver(conn: sqlite3.Connection, alerta_id: int, nota: str) -> bool:
    """Record that a human dealt with one finding. Returns False if unknown.

    This is the *whole* remedy this module offers, and deliberately so. It
    records what the operator did — issued the nota by hand at the Emissor
    Nacional, or established that the credit was added by hand and is not a
    sale. It does not, and must not, declare anything itself.
    """
    if not (nota or "").strip():
        raise ValueError("a resolução precisa dizer o que foi feito")
    cur = conn.execute(
        "UPDATE alertas_saldo SET resolvido_em = datetime('now'), resolucao = ? "
        "WHERE id = ? AND resolvido_em IS NULL", (nota.strip(), alerta_id))
    return cur.rowcount > 0


# --- tier 1: cashback that paid part of a wash we saw -----------------------

def _reais(cents: int) -> str:
    return f"R$ {cents / 100:.2f}".replace(".", ",")


def explicar_cashback(conn: sqlite3.Connection) -> int:
    """Dismiss the credits that are really cashback paying part of a wash.

    VendTEF pays a wallet wash from `Saldo` first and takes the shortfall from
    `Cashback`. The residual is computed on `Saldo` alone, as if every wash we
    saw had been paid from it, so a R$17,90 wash on a R$17,30 balance reads as
    R$0,60 of credit nobody explained while the cashback column shows the same
    R$0,60 leaving. All three `credito_nao_explicado` findings up to 2026-09-25
    were this, each closed by hand as "nada a declarar" (operator, 2026-09-26:
    let the machine say it).

    The two residuals cancelling is the evidence, and three refusals bound it:

    * **Only an exact cancellation.** The cashback that left must equal the
      credit to the cent. A recharge the feeds missed only ever adds, to
      `Saldo` and (through its cashback) to `Cashback`, so it breaks the
      cancellation by its own amount. The one thing that can restore it is
      consumption we never saw, worth exactly that recharge plus its cashback,
      in the same window.
    * **Never more than the consumption we saw.** Cashback can only have paid
      for a wash we saw, so a larger credit is something else and stays open.
    * **Only VendTEF, only `credito_nao_explicado`.** PayBlu publishes no
      cashback column, so there is nothing to read there, and
      `recarga_nao_declarada` means cashback went *up*, which only a recharge
      does.

    Recorded in the `explicado_*` columns like tier 2, never in `resolvido_em`,
    and retracted by `_gravar_alerta` when a recomputation moves either
    residual. Returns how many it explained. Emits nothing: it writes three
    text columns on a worklist row.
    """
    pendentes = conn.execute(
        "SELECT a.*, c.name AS nome FROM alertas_saldo a "
        "JOIN clients c ON c.id = a.client_id "
        "WHERE a.resolvido_em IS NULL AND a.explicado_em IS NULL "
        "AND a.classificacao = ? AND a.carteira = ? "
        "AND a.nao_explicado_cents > 0 "
        "AND a.cashback_nao_explicado_cents = -a.nao_explicado_cents "
        "AND a.nao_explicado_cents <= a.consumo_cents",
        (CREDITO_NAO_EXPLICADO, VENDTEF)).fetchall()
    for a in pendentes:
        conn.execute(
            "UPDATE alertas_saldo SET explicado_em = datetime('now'), "
            "explicacao = ?, explicado_por = NULL WHERE id = ?",
            (f"cashback pagou parte da lavagem: saldo "
             f"{_reais(a['saldo_antes_cents'])} → "
             f"{_reais(a['saldo_depois_cents'])} com consumo de "
             f"{_reais(a['consumo_cents'])}, e o cashback caiu os mesmos "
             f"{_reais(a['nao_explicado_cents'])}", a["id"]))
        log.info("Alerta %d (%s, %d cents) explicado: cashback gasto em "
                 "lavagem", a["id"], a["nome"], a["nao_explicado_cents"])
    return len(pendentes)


# --- tier 2: ask the portal what it already knows ---------------------------

# The literal `descricao` the portal writes for a credit added by hand, seen
# live 2026-08-15. Compared case- and accent-folded, because it is a label
# rendered for humans and nobody promised it is stable to the byte.
DESCRICAO_CREDITO_MANUAL = "adicao manual de saldo"

_ACENTOS = str.maketrans("áàâãäéèêëíìîïóòôõöúùûüçÁÀÂÃÄÉÈÊËÍÌÎÏÓÒÔÕÖÚÙÛÜÇ",
                         "aaaaaeeeeiiiiooooouuuucAAAAAEEEEIIIIOOOOOUUUUC")


def _dobrar(texto: str | None) -> str:
    return (texto or "").translate(_ACENTOS).casefold().strip()


def _quando(texto: str | None) -> datetime | None:
    """The extrato's `"15/08/2026 07:36:02"` → naive local datetime.

    Naive on purpose. Sweep timestamps are stamped with the box's local offset,
    so dropping the offset from both sides compares like with like; inventing a
    timezone for a string that carries none would be the only way to get this
    wrong.
    """
    for formato in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y"):
        try:
            return datetime.strptime((texto or "").strip(), formato)
        except ValueError:
            continue
    return None


def _local_naive(iso: str) -> datetime | None:
    try:
        return datetime.fromisoformat(iso).replace(tzinfo=None)
    except ValueError:
        return None


def creditos_manuais(historico: list[dict], inicio: str,
                     fim: str) -> list[dict]:
    """Hand-added credits inside (inicio, fim] — pure, no I/O.

    Half-open on the same side as `_consumo`, so a credit cannot be counted
    into two adjacent windows or fall between them.

    An entry has to satisfy **both** discriminators to count: the manual label
    *and* a null `venda`. Either alone would be enough to explain a credit if
    the portal were trustworthy about it, and requiring both is the cheap way
    of not betting the tax on that.
    """
    esquerda, direita = _local_naive(inicio), _local_naive(fim)
    achados: list[dict] = []
    for entrada in historico or []:
        if not isinstance(entrada, dict):
            continue
        if _dobrar(entrada.get("descricao")) != DESCRICAO_CREDITO_MANUAL:
            continue
        if entrada.get("venda") is not None:
            continue          # carries a sale: not a hand-added credit
        quando = _quando(entrada.get("data"))
        if quando is None or esquerda is None or direita is None:
            continue
        if not (esquerda < quando <= direita):
            continue
        try:
            cents = int(entrada.get("valor"))
        except (TypeError, ValueError):
            continue
        if cents <= 0:
            continue
        achados.append({"cents": cents, "quando": entrada.get("data"),
                        "por": (entrada.get("usuario") or "").strip()})
    return achados


def explicar(conn: sqlite3.Connection, buscar_extrato, limite: int = 50) -> dict:
    """Dismiss the alerts the portal's own extrato accounts for.

    `buscar_extrato(id, carteira) -> dict` is injected rather than imported,
    which keeps this module free of any network dependency and lets the tests
    describe a portal instead of mocking one. It is passed the wallet system
    along with the id because the two portals need different calls entirely
    (VendTEF: GET, `upid`, fifteen days — PayBlu: POST, `uplid`, yesterday
    only), and the id spaces do not overlap: a VendTEF `upid` asked of PayBlu
    answers HTTP 500.

    Three refusals define this function, and all three are deliberate:

    * **Only `credito_nao_explicado`.** `recarga_nao_declarada` means cashback
      moved, and only a real recharge moves cashback — a manual credit must
      never be allowed to talk us out of that one. `consumo_nao_explicado` is a
      different question (a missing sale) that this evidence says nothing about.
    * **Only an exact match.** The hand-added credits in the window have to sum
      to the residual *to the cent*. A partial match means something else moved
      that balance too, and the something else is the part that might be tax.
      Partial evidence leaves the alert open, which is the safe direction.
    * **Never `resolvido_em`.** An automatic dismissal is recorded in its own
      columns, so "a machine explained this" stays legible as something other
      than "a human dealt with it".

    Returns counts only. Emits nothing, and cannot: it writes three text columns
    on a worklist row.
    """
    pendentes = conn.execute(
        "SELECT a.*, c.name AS nome, c.wallet_user_id AS upid, "
        "c.payblu_uplid AS uplid "
        "FROM alertas_saldo a JOIN clients c ON c.id = a.client_id "
        "WHERE a.resolvido_em IS NULL AND a.explicado_em IS NULL "
        "AND a.classificacao = ? ORDER BY a.janela_fim DESC LIMIT ?",
        (CREDITO_NAO_EXPLICADO, limite)).fetchall()

    resultado = {"consultados": 0, "explicados": 0, "sem_upid": 0,
                 "parciais": 0, "sem_credito": 0, "falhas": 0}
    for alerta in pendentes:
        carteira = alerta["carteira"] or VENDTEF
        # Each wallet system is asked with its own id. Crossing them is not a
        # near-miss that returns nothing useful — it is a 500 from PayBlu and a
        # statement about the wrong person's wallet from VendTEF.
        portal_id = alerta["uplid"] if carteira == PAYBLU else alerta["upid"]
        if not portal_id:
            # No portal id, no statement to ask for. Stays on the worklist.
            resultado["sem_upid"] += 1
            continue
        try:
            payload = buscar_extrato(portal_id, carteira)
            resultado["consultados"] += 1
        except Exception as exc:                        # noqa: BLE001
            # A detector must not break the cycle it rides on (§7). An
            # unreachable portal means we simply do not know yet.
            log.warning("Extrato de %s (%s %s) indisponível: %s",
                        alerta["nome"], carteira, portal_id, exc)
            resultado["falhas"] += 1
            continue

        creditos = creditos_manuais(payload.get("historico") or [],
                                    alerta["janela_inicio"], alerta["janela_fim"])
        if not creditos:
            resultado["sem_credito"] += 1
            continue
        soma = sum(c["cents"] for c in creditos)
        if soma != alerta["nao_explicado_cents"]:
            log.info("Extrato de %s explica %d de %d cents — alerta mantido",
                     alerta["nome"], soma, alerta["nao_explicado_cents"])
            resultado["parciais"] += 1
            continue

        quem = sorted({c["por"] for c in creditos if c["por"]})
        detalhe = "; ".join(
            f"{c['quando']} R$ {c['cents'] / 100:.2f}".replace(".", ",")
            for c in creditos)
        conn.execute(
            "UPDATE alertas_saldo SET explicado_em = datetime('now'), "
            "explicacao = ?, explicado_por = ? WHERE id = ?",
            (f"{len(creditos)} adição(ões) manual(is) de saldo no extrato "
             f"do portal: {detalhe}", ", ".join(quem) or None, alerta["id"]))
        log.info("Alerta %d (%s, %d cents) explicado por adição manual de "
                 "saldo feita por %s", alerta["id"], alerta["nome"],
                 alerta["nao_explicado_cents"], ", ".join(quem) or "?")
        resultado["explicados"] += 1
    return resultado


def health(conn: sqlite3.Connection) -> dict:
    """The `status` block: is anything unexplained, and are we still looking?

    `ultima_varredura` matters as much as the counts. Zero open alerts on a
    detector that stopped sweeping is the same reading as zero on a healthy one,
    and that confusion is precisely what this whole module exists to end.
    """
    ultima = conn.execute(
        "SELECT observed_at, wallets FROM wallet_sweeps ORDER BY id DESC LIMIT 1"
    ).fetchone()
    # An alert explained automatically (by the portal's extrato, or by cashback
    # that paid a wash) is not open work, but it is also not invisible: `explicados` keeps the count on the health block, so
    # a machine quietly dismissing a lot of money is something the operator can
    # see happening rather than infer from a silence.
    por_classe = {r["classificacao"]: r["n"] for r in conn.execute(
        "SELECT classificacao, COUNT(*) AS n FROM alertas_saldo "
        "WHERE resolvido_em IS NULL AND explicado_em IS NULL "
        "GROUP BY classificacao")}
    total_cents = conn.execute(
        "SELECT COALESCE(SUM(nao_explicado_cents), 0) AS c FROM alertas_saldo "
        "WHERE resolvido_em IS NULL AND explicado_em IS NULL "
        "AND nao_explicado_cents > 0").fetchone()["c"]
    explicados = conn.execute(
        "SELECT COUNT(*) AS n FROM alertas_saldo WHERE explicado_em IS NOT NULL"
    ).fetchone()["n"]
    return {
        "ultima_varredura": ultima["observed_at"] if ultima else None,
        "carteiras_lidas": int(ultima["wallets"]) if ultima else 0,
        "abertos": {c: int(por_classe.get(c, 0)) for c in CLASSIFICACOES},
        "explicados": int(explicados),
        "nao_explicado_cents": int(total_cents),
        "ok": not any(por_classe.get(c) for c in
                      (RECARGA_NAO_DECLARADA, CREDITO_NAO_EXPLICADO)),
    }
