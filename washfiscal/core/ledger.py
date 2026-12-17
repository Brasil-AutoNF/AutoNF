"""Transaction ledger: idempotent recording of ingested transactions.

The `transactions` table IS the seen-set (replaces VendPagoFetch's
SeenStore): an upsert on dedup_key makes at-least-once delivery harmless.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta

from ..fiscal.dps import TZ as _COMPETENCIA_TZ
from ..ingest.models import RechargeEvent, Transaction


def _local(col: str, fmt: str = "%Y-%m-%d") -> str:
    """SQL for `col` (a UTC `datetime('now')` stamp) in the competência's
    clock, formatted with `fmt`.

    `invoices.created_at` is UTC, but `dCompet` is the emission instant in
    `fiscal.dps.TZ` (§4.2). Bucketing by `date(created_at)` put every nota
    issued from 21:00 to 23:59 local on the next day: the audit view, the
    extrato and the MCP said "3 notas today" on 2026-12-09 with one issued,
    and September 2026 read R$ 7.942,70 for a competência of R$ 7.996,40.

    SQLite has no time zones, so the zone's current offset becomes a modifier.
    America/Sao_Paulo has had one offset since 2019; if daylight saving ever
    returns, a nota stamped across a transition shifts by that hour, and a
    test pins the offset so that is noticed rather than silent.
    """
    minutos = int(datetime.now(_COMPETENCIA_TZ).utcoffset().total_seconds() // 60)
    return f"strftime('{fmt}', {col}, '{minutos:+d} minutes')"


def _sale_day(txn: Transaction) -> str:
    """YYYY-MM-DD of the sale in local time (falls back to date_raw dd/mm/yyyy)."""
    if txn.paid_at:
        return txn.paid_at[:10]
    try:
        return datetime.strptime(txn.date_raw, "%d/%m/%Y").strftime("%Y-%m-%d")
    except ValueError:
        return "0000-00-00"


def record(conn: sqlite3.Connection, txn: Transaction, excluded: bool,
           adopted: bool = False, ambiente: str | None = None) -> bool:
    """Insert the transaction if unseen. Returns True if it is NEW.

    `ambiente` is stamped now and read at emission time (§4.2c): a sale seen in
    homologação is a cross-check of the feed and never becomes an obligation,
    however long this install later runs in produção."""
    cur = conn.execute(
        """
        INSERT INTO transactions (
          dedup_key, system, id_transacao, day, paid_at, amount_cents,
          discount_cents, payment_brand, payment_network, nsu, authorization,
          customer, wallet_user_id, wallet_user_name, wallet_user_email,
          excluded, adopted, raw, ambiente
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(dedup_key) DO NOTHING
        """,
        (
            txn.dedup_key, txn.system, txn.id_transacao, _sale_day(txn),
            txn.paid_at, txn.amount_cents, txn.discount_cents,
            txn.payment_brand, txn.payment_network, txn.nsu, txn.authorization,
            txn.customer, txn.wallet_user_id, txn.wallet_user_name,
            txn.wallet_user_email, int(excluded), int(adopted),
            json.dumps(txn.raw, ensure_ascii=False), ambiente,
        ),
    )
    return cur.rowcount == 1


def pending_emission(conn: sqlite3.Connection, day: str | None = None,
                     since: str | None = None) -> list[sqlite3.Row]:
    """Transactions awaiting a per-wash NFS-e.

    Private Label (wallet) washes are NEVER selected: their money entered as
    an app recharge (invoiced in full when the recharge is read) or as a manual
    credit edit (no money — nothing to declare). `since` is the produção
    cutover (Config.emit_since): earlier sales are the operator's to invoice.

    Sales READ in homologação are never selected either, whatever this install
    is set to now (§4.2c): they were recorded to cross-check that the feed
    works, and the tenant was issuing their own notas by hand throughout, so
    declaring them at the cutover declares that money twice.

    Both stamps use `IS NOT`, so a NULL passes — and here the two NULLs point
    in opposite directions, which is worth being deliberate about. A NULL
    `payment_brand` passing is the hazard that dropped 27 wallet rows in
    August: it would select a wash whose money was already declared. A NULL
    `ambiente` passing is the safe direction, because it only means "recorded
    before this column existed", and the alternative — treating not-knowing as
    homologação — would silently stop declaring a produção sale, which nothing
    downstream would report. `_stamp_ambiente_on_the_money_tables` backfills on
    connect, so a real deployment holds no NULLs to rely on it."""
    sql = (
        "SELECT * FROM transactions WHERE invoice_id IS NULL AND excluded = 0 "
        "AND adopted = 0 AND payment_brand IS NOT 'Private Label' "
        "AND ambiente IS NOT 'homologacao'"
    )
    params: list = []
    if day:
        sql += " AND day = ?"
        params.append(day)
    if since:
        sql += " AND day >= ?"
        params.append(since)
    return conn.execute(sql + " ORDER BY paid_at", params).fetchall()


def undeclared(conn: sqlite3.Connection, ambiente: str) -> list[sqlite3.Row]:
    """Sales whose invoice exists but was never authorized by SEFIN.

    The complement of `pending_emission`, and the half nothing was watching.
    `pending_emission` finds money with *no* invoice; this finds money whose
    invoice is `rejected` or `unknown` — which is money in exactly the same
    position (undeclared) while looking like money that has been dealt with,
    because phase 1 already linked the source row (§4.2).

    All three source tables are queried, not just `transactions`. A check that
    covered one of them would relocate the blind spot rather than close it:
    recharge remainders and recharge events are invoiced by different
    paths and can strand in exactly the same way.

    `unknown` is included even though `resolve_pending` heals it, because the
    guarantee is "it retries", not "it succeeded" — nº 161 retried for six days
    and stayed undeclared. Scoped to `ambiente`: a homologação rejection
    declares nothing and owes nothing.
    """
    sql = """
        SELECT i.n_dps, i.status, i.sefin_response AS erro, src.day, src.amount_cents
          FROM invoices i JOIN (
              SELECT invoice_id, day, amount_cents FROM transactions
               WHERE invoice_id IS NOT NULL
              UNION ALL
              SELECT invoice_id, day, amount_cents FROM recharge_events
               WHERE invoice_id IS NOT NULL
              UNION ALL
              -- `stone_transactions` stopped receiving writes on 2026-08-18
              -- with the rest of the Stone integration (§4.6), and this union
              -- deliberately stays: the table keeps its historical rows, and
              -- an invoice from that era whose only money link is one of them
              -- would otherwise drop out of the one query that answers "is it
              -- all declared?". A read of a dormant table costs nothing; a
              -- silent hole in `nao_declarado` is what §4.2 exists to prevent.
              SELECT recharge_invoice_id, reference_date, amount_cents
                FROM stone_transactions WHERE recharge_invoice_id IS NOT NULL
          ) src ON src.invoice_id = i.id
         WHERE i.ambiente = ? AND i.status != 'emitted'
         ORDER BY src.day, i.n_dps
    """
    return conn.execute(sql, (ambiente,)).fetchall()


def record_recharge_event(conn: sqlite3.Connection, ev: RechargeEvent,
                          excluded: bool = False,
                          ambiente: str | None = None) -> bool:
    """Insert the totem recharge event if unseen. Returns True if it is NEW.

    `ambiente` for the same reason as `record`: this is the table the §4.2c
    incident actually came through."""
    cur = conn.execute(
        """
        INSERT INTO recharge_events (
          dedup_key, day, paid_at, amount_cents, cashback_cents, payment_brand,
          card_type, payment_network, terminal, customer, excluded, raw, ambiente
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(dedup_key) DO NOTHING
        """,
        (
            ev.dedup_key, ev.day, ev.paid_at, ev.amount_cents, ev.cashback_cents,
            ev.payment_brand, ev.card_type, ev.payment_network, ev.terminal,
            ev.customer, int(excluded), json.dumps(ev.raw, ensure_ascii=False),
            ambiente,
        ),
    )
    return cur.rowcount == 1


def pending_recharge_invoices(conn: sqlite3.Connection,
                              since: str | None = None) -> list[sqlite3.Row]:
    """Recharge events awaiting their same-day NFS-e (emission failures stay
    selectable and are retried next cycle, like washes). `since` is the
    produção cutover: earlier events are the operator's to invoice."""
    sql = ("SELECT * FROM recharge_events WHERE invoice_id IS NULL "
           "AND excluded = 0 AND ambiente IS NOT 'homologacao'")
    params: list = []
    if since:
        sql += " AND day >= ?"
        params.append(since)
    return conn.execute(sql + " ORDER BY paid_at", params).fetchall()


def audit_day(conn: sqlite3.Connection, day: str) -> dict:
    """Sales vs invoices for one day — the operator's progress check.

    Washes count only rows that owe a per-transaction NFS-e (Private Label /
    excluded / adopted rows never do); recharges are the totem events. `ok`
    means the linked invoice reached status 'emitted'; `problema` means an
    invoice exists but is pending/unknown/rejected; `sem_nota` means no
    invoice at all (pre-cutover backlog or emission not yet retried)."""
    wash = conn.execute(
        """
        SELECT COUNT(*) AS n, COALESCE(SUM(t.amount_cents), 0) AS cents,
          SUM(CASE WHEN i.status = 'emitted' THEN 1 ELSE 0 END) AS ok,
          SUM(CASE WHEN i.id IS NOT NULL AND i.status != 'emitted'
              THEN 1 ELSE 0 END) AS problema,
          SUM(CASE WHEN i.id IS NULL THEN 1 ELSE 0 END) AS sem_nota
        FROM transactions t LEFT JOIN invoices i ON i.id = t.invoice_id
        WHERE t.day = ? AND t.excluded = 0 AND t.adopted = 0
          AND t.payment_brand IS NOT 'Private Label'
        """,
        (day,),
    ).fetchone()
    recarga = conn.execute(
        """
        SELECT COUNT(*) AS n, COALESCE(SUM(e.amount_cents), 0) AS cents,
          SUM(CASE WHEN i.status = 'emitted' THEN 1 ELSE 0 END) AS ok,
          SUM(CASE WHEN i.id IS NOT NULL AND i.status != 'emitted'
              THEN 1 ELSE 0 END) AS problema,
          SUM(CASE WHEN i.id IS NULL THEN 1 ELSE 0 END) AS sem_nota
        FROM recharge_events e LEFT JOIN invoices i ON i.id = e.invoice_id
        WHERE e.day = ? AND e.excluded = 0
        """,
        (day,),
    ).fetchone()
    return {
        "day": day,
        "washes": {k: wash[k] or 0 for k in ("n", "cents", "ok", "problema",
                                             "sem_nota")},
        "recharges": {k: recarga[k] or 0 for k in ("n", "cents", "ok", "problema",
                                                   "sem_nota")},
    }


def pendencias_dia(conn: sqlite3.Connection, day: str) -> list[dict]:
    """The day's sales that owe a nota and do not have an authorized one.

    The same predicates as `audit_day`, row by row. One function because two
    readers show it (the panel's pendências and the MCP `pendencias` tool), and
    two copies of a money predicate are two predicates that will drift.
    `key` is the dedup key: a recharge's carries the customer's name, so a
    reader that leaves this machine must not pass it on (§4.9b)."""
    pend: list[dict] = []
    for kind, sql in (
        ("lavagem",
         "SELECT t.dedup_key AS k, t.amount_cents AS c, i.status AS s "
         "FROM transactions t LEFT JOIN invoices i ON i.id = t.invoice_id "
         "WHERE t.day = ? AND t.excluded = 0 AND t.adopted = 0 "
         "AND t.payment_brand IS NOT 'Private Label' "
         "AND (i.id IS NULL OR i.status != 'emitted')"),
        ("recarga",
         "SELECT e.dedup_key AS k, e.amount_cents AS c, i.status AS s "
         "FROM recharge_events e LEFT JOIN invoices i ON i.id = e.invoice_id "
         "WHERE e.day = ? AND e.excluded = 0 "
         "AND (i.id IS NULL OR i.status != 'emitted')"),
    ):
        for row in conn.execute(sql, (day,)):
            pend.append({"day": day, "kind": kind, "key": row["k"],
                         "cents": row["c"], "status": row["s"] or "sem nota"})
    return pend


def day_totals(conn: sqlite3.Connection, day: str) -> dict:
    """The day's money, split by how it was paid.

    `stone_acquired` is VendPago's own `rede` field, not anything fetched from
    Stone: it survives the removal of that integration untouched, and the name
    means "settled on the Stone network as the ERP reports it".
    """
    row = conn.execute(
        """
        SELECT
          COALESCE(SUM(amount_cents), 0)                              AS total,
          COALESCE(SUM(CASE WHEN payment_network = 'Stone'
                            THEN amount_cents ELSE 0 END), 0)         AS stone_acquired,
          COALESCE(SUM(CASE WHEN payment_brand = 'Private Label'
                            THEN amount_cents ELSE 0 END), 0)         AS wallet,
          COALESCE(SUM(covered_cents), 0)                             AS covered_by_credit,
          COALESCE(SUM(CASE WHEN excluded = 1 THEN amount_cents ELSE 0 END), 0) AS excluded
        FROM transactions WHERE day = ?
        """,
        (day,),
    ).fetchone()
    return dict(row)


# --- what the operator did to a nota after we issued it (nota_eventos) -------

EVENTO_TIPOS = ("cancelamento", "substituicao")


class EventoConflitante(Exception):
    """This nota is already recorded under the other tipo.

    Raised instead of quietly keeping either version, because the two answers
    move different amounts of money (§4.9) and the operator is the only one who
    knows which one happened. Pass `corrigir=True` to replace the record.
    """

    def __init__(self, chave: str, gravado: str, pedido: str):
        self.chave, self.gravado, self.pedido = chave, gravado, pedido
        super().__init__(
            f"nota {chave[-6:]} já está registrada como {gravado}, e "
            f"{pedido} move o dinheiro de outra forma; use --corrigir para trocar")


def record_nota_evento(conn: sqlite3.Connection, ambiente: str, chave: str,
                       tipo: str, *, ocorrido_em: str | None = None,
                       motivo: str | None = None,
                       substituta: str | None = None,
                       registrado_por: str | None = None,
                       corrigir: bool = False) -> bool:
    """Record a hand-made cancelamento/substituição. True if anything changed.

    Idempotent on (ambiente, chave) — running the import twice must not subtract
    the money twice. Nothing in `invoices` is touched (§4.2).

    A nota carries **one** event: cancelada and substituída are mutually
    exclusive outcomes, and only one of them subtracts. Re-recording the same
    tipo is the no-op an idempotent import needs; asking for the *other* tipo
    raises `EventoConflitante` unless `corrigir=True`, because silently keeping
    the first answer would leave the declared total contradicting the record
    beside it, and silently taking the second would move money on a typo.
    """
    if tipo not in EVENTO_TIPOS:
        raise ValueError(f"tipo must be one of {EVENTO_TIPOS}, got {tipo!r}")
    gravado = conn.execute(
        "SELECT tipo FROM nota_eventos WHERE ambiente = ? AND chave_acesso = ?",
        (ambiente, chave)).fetchone()
    if gravado is not None and gravado[0] != tipo and not corrigir:
        raise EventoConflitante(chave, gravado[0], tipo)
    cur = conn.execute(
        "INSERT INTO nota_eventos (ambiente, chave_acesso, tipo, ocorrido_em, "
        "motivo, substituta, registrado_por) VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (ambiente, chave_acesso) DO UPDATE SET "
        "  tipo = excluded.tipo, ocorrido_em = excluded.ocorrido_em, "
        "  motivo = excluded.motivo, substituta = excluded.substituta, "
        "  registrado_em = datetime('now'), registrado_por = excluded.registrado_por "
        "WHERE nota_eventos.tipo != excluded.tipo",
        (ambiente, chave, tipo, ocorrido_em, motivo, substituta, registrado_por),
    )
    return cur.rowcount > 0


def declared_totals(conn: sqlite3.Connection, ambiente: str,
                    since: str | None = None, until: str | None = None) -> dict:
    """Authorized, cancelled, substituted and net-declared money.

    `since`/`until` bound the local date of `created_at` inclusively (`_local`:
    the column is UTC), which for every automated path is the nota's `dCompet` — emission is same-day (§4.2), so
    the window is a fiscal competência and not merely a report filter. The
    monthly extrato passes both; every other caller passes at most `since`.

    Kept as four numbers rather than one, because a single "declared" figure
    cannot be checked: the operator has no way to tell a smaller total that
    means "we sold less" from one that means "we cancelled some" — or from one
    that means the cancellations were never recorded (§4.9).

    A `substituicao` is deliberately NOT subtracted: the original is void but a
    replacement nota, issued by hand at the Emissor Nacional and unknown to
    this database, declares the same money. Subtracting it would under-report.

    The events are collapsed to one row per nota *before* the join. Joining the
    table directly made every invoice as many rows as it had events, so a nota
    recorded under both tipos counted twice in `autorizadas` — inflating it by
    exactly what `canceladas` removed, which left `liquidas` unchanged and the
    cancellation invisible. `idx_nota_eventos_nota` now makes that state
    unreachable; this keeps the arithmetic right even if one ever arrives from a
    restored database or a later schema change, because a wrong total here is
    silent and this is the number the operator checks the business against.
    """
    where = "WHERE i.ambiente = ? AND i.status = 'emitted'"
    params: list = [ambiente]
    if since:
        where += f" AND {_local('i.created_at')} >= ?"
        params.append(since)
    if until:
        where += f" AND {_local('i.created_at')} <= ?"
        params.append(until)
    row = conn.execute(
        f"""
        SELECT COUNT(*) AS n,
               COALESCE(SUM(i.total_cents), 0) AS autorizadas,
               COALESCE(SUM(CASE WHEN ev.cancelada
                                 THEN i.total_cents ELSE 0 END), 0) AS canceladas,
               COALESCE(SUM(CASE WHEN ev.substituida
                                 THEN i.total_cents ELSE 0 END), 0) AS substituidas,
               COALESCE(SUM(CASE WHEN ev.cancelada THEN 1 ELSE 0 END), 0)
                   AS n_canceladas,
               COALESCE(SUM(CASE WHEN ev.substituida THEN 1 ELSE 0 END), 0)
                   AS n_substituidas
        FROM invoices i
        LEFT JOIN (SELECT ambiente, chave_acesso,
                          MAX(tipo = 'cancelamento') AS cancelada,
                          MAX(tipo = 'substituicao') AS substituida
                     FROM nota_eventos
                    GROUP BY ambiente, chave_acesso) ev
               ON ev.ambiente = i.ambiente AND ev.chave_acesso = i.chave_acesso
        {where}
        """,
        params,
    ).fetchone()
    out = dict(row)
    out["liquidas"] = out["autorizadas"] - out["canceladas"]
    return out


def nota_eventos(conn: sqlite3.Connection, ambiente: str) -> list[sqlite3.Row]:
    """Recorded cancelamentos/substituições, newest occurrence first."""
    return conn.execute(
        "SELECT ev.*, i.n_dps, i.total_cents, i.descricao FROM nota_eventos ev "
        "LEFT JOIN invoices i ON i.ambiente = ev.ambiente "
        "                    AND i.chave_acesso = ev.chave_acesso "
        "WHERE ev.ambiente = ? ORDER BY COALESCE(ev.ocorrido_em, ev.registrado_em) "
        "DESC, ev.id DESC", (ambiente,)).fetchall()


def suspected_duplicates(conn: sqlite3.Connection, ambiente: str,
                         since: str | None = None) -> list[sqlite3.Row]:
    """Recharge notas that look like an already-invoiced wash and carry no
    cancellation — the worklist that keeps hand-recording from being a hope.

    Same shape as the §4.6b tripwire, computed over invoices instead of Stone
    rows: a `recharge` nota for the exact amount of a `wash` nota issued the
    same day is what the 2026-07-28 incident produced eighty times. It reports,
    it never acts, and a genuine same-amount recharge is a false positive the
    operator can dismiss — that is the right trade for a list nobody is
    obliged to act on.
    """
    params: list = [ambiente]
    extra = ""
    if since:
        extra = f" AND {_local('r.created_at')} >= ?"
        params.append(since)
    return conn.execute(
        f"""
        SELECT r.n_dps, r.chave_acesso, r.total_cents, r.created_at, r.descricao
        FROM invoices r
        WHERE r.ambiente = ? AND r.kind = 'recharge' AND r.status = 'emitted'
          AND EXISTS (SELECT 1 FROM invoices w
                       WHERE w.ambiente = r.ambiente AND w.kind = 'wash'
                         AND w.status = 'emitted'
                         AND w.total_cents = r.total_cents
                         AND {_local('w.created_at')} = {_local('r.created_at')})
          AND NOT EXISTS (SELECT 1 FROM nota_eventos ev
                           WHERE ev.ambiente = r.ambiente
                             AND ev.chave_acesso = r.chave_acesso)
          {extra}
        ORDER BY r.n_dps
        """,
        params,
    ).fetchall()


# --- the monthly statement (admin/extrato.py) --------------------------------
#
# The one artefact of this system the tenant keeps for themselves. Everything
# else here answers "is the deployment healthy"; this answers "what did I
# declare, and what do I still owe" — the question their accountant asks and
# the only one that has to survive us.
#
# It is built from two halves that are NOT symmetric, and the asymmetry is the
# point. SEFIN is the authority on what was declared: those notas can always be
# re-fetched. What only this database holds is the other half — money that came
# in and has no authorized nota. Part of that half is unrecoverable by any
# other means: VendPago's `relatorioRecargasTotensGeral` serves *today* only
# (ingest/models.py), so once the day turns, a recharge we ingested exists
# nowhere else.


def _mes_bounds(mes: str) -> tuple[str, str]:
    """First and last day of a 'YYYY-MM'. Raises ValueError on anything else.

    Written out rather than taken from calendar.monthrange so the caller's
    validation and this function cannot disagree about what a month is: the
    string reaches here from a query parameter.
    """
    ano, _, m = mes.partition("-")
    if not (len(mes) == 7 and mes[4] == "-" and ano.isdigit() and m.isdigit()):
        raise ValueError(f"mês inválido: {mes!r}")
    ano_i, m_i = int(ano), int(m)
    if not (2000 <= ano_i <= 2999 and 1 <= m_i <= 12):
        raise ValueError(f"mês inválido: {mes!r}")
    if m_i == 12:
        prox = date(ano_i + 1, 1, 1)
    else:
        prox = date(ano_i, m_i + 1, 1)
    return f"{mes}-01", (prox - timedelta(days=1)).isoformat()


def extrato_mes(conn: sqlite3.Connection, ambiente: str, mes: str,
                since: str | None = None) -> dict:
    """One month, in the two halves above. Pure reads, one ambiente.

    Money is never summed across ambientes (§4.9) and neither half here is an
    exception: a homologação nota declares nothing, and a homologação sale owes
    nothing.

    **The two halves are keyed on different dates, deliberately.** Declared
    notas are grouped by their own competência (`created_at` in local time,
    `_local`); undeclared
    money is grouped by the day of the *sale*. Forcing both onto one date would
    make one of them lie — a sale on the 31st invoiced after midnight belongs
    to the tenant's takings for the old month and to the fiscal period of the
    new one, and the page says so rather than picking a winner.

    `since` is the produção cutover (`Config.emit_since`). Sales before it were
    declared by hand (§3) and are not owed by this system; without that bound
    the statement would report the entire pre-automation backlog as money the
    tenant still owes, which is both false and alarming.
    """
    primeiro, ultimo = _mes_bounds(mes)
    # The cutover can fall inside the requested month, so the floor for the
    # undeclared half is whichever is later. Declared notas need no such floor:
    # a nota that exists was emitted by this system, whenever that was.
    piso = max(primeiro, since) if since else primeiro

    declaradas = conn.execute(
        f"""
        SELECT i.n_dps, i.kind, i.total_cents, i.chave_acesso, i.descricao,
               {_local('i.created_at')} AS dia, i.tomador_cpf, i.tomador_cnpj,
               ev.tipo AS evento
          FROM invoices i
          LEFT JOIN (SELECT ambiente, chave_acesso, MIN(tipo) AS tipo
                       FROM nota_eventos GROUP BY ambiente, chave_acesso) ev
                 ON ev.ambiente = i.ambiente AND ev.chave_acesso = i.chave_acesso
         WHERE i.ambiente = ? AND i.status = 'emitted'
           AND {_local('i.created_at')} BETWEEN ? AND ?
         ORDER BY i.n_dps
        """,
        (ambiente, primeiro, ultimo),
    ).fetchall()

    # Half two, in the two shapes money can be undeclared in. They are asked
    # separately because they need different things done about them, and a
    # statement that merged them would tell the tenant an amount without
    # telling them whether anyone has to act.
    #
    # `sem_nota` mirrors pending_emission + pending_recharge_invoices exactly —
    # the same excluded/adopted/Private Label predicates. Reinventing them here
    # would put money on this page that the daemon is right never to invoice:
    # wallet washes paid from pre-invoiced credit, and rows the operator has
    # excluded by hand (the five day-1 PayBlu credits, for instance).
    sem_nota = conn.execute(
        """
        SELECT day AS dia, 'lavagem' AS origem, amount_cents AS cents,
               dedup_key AS referencia
          FROM transactions
         WHERE invoice_id IS NULL AND excluded = 0 AND adopted = 0
           AND payment_brand IS NOT 'Private Label'
           AND day BETWEEN ? AND ?
        UNION ALL
        SELECT day AS dia, 'recarga' AS origem, amount_cents AS cents,
               dedup_key AS referencia
          FROM recharge_events
         WHERE invoice_id IS NULL AND excluded = 0
           AND day BETWEEN ? AND ?
         ORDER BY dia, referencia
        """,
        (piso, ultimo, piso, ultimo),
    ).fetchall()

    # `nota_falhou` is the §4.2 blind spot: phase 1 linked the source row, so
    # the money has vanished from `sem_nota` above while still being undeclared.
    # All three source tables, for the reason `undeclared` gives — covering one
    # would relocate the blind spot rather than close it.
    nota_falhou = conn.execute(
        """
        SELECT src.day AS dia, src.origem, src.amount_cents AS cents,
               i.n_dps, i.status, i.sefin_response AS erro
          FROM invoices i JOIN (
              SELECT invoice_id, day, amount_cents, 'lavagem' AS origem
                FROM transactions WHERE invoice_id IS NOT NULL
              UNION ALL
              SELECT invoice_id, day, amount_cents, 'recarga' AS origem
                FROM recharge_events WHERE invoice_id IS NOT NULL
              UNION ALL
              SELECT recharge_invoice_id, reference_date, amount_cents,
                     'recarga (Stone)' AS origem
                FROM stone_transactions WHERE recharge_invoice_id IS NOT NULL
          ) src ON src.invoice_id = i.id
         WHERE i.ambiente = ? AND i.status != 'emitted'
           AND src.day BETWEEN ? AND ?
         ORDER BY src.day, i.n_dps
        """,
        (ambiente, piso, ultimo),
    ).fetchall()

    devido = (sum(r["cents"] for r in sem_nota)
              + sum(r["cents"] for r in nota_falhou))
    return {
        "mes": mes,
        "ambiente": ambiente,
        "primeiro": primeiro,
        "ultimo": ultimo,
        # Surfaced so the page can say the window was clipped rather than
        # quietly reporting a partial month as a whole one.
        "piso": piso,
        "cutover_no_mes": piso != primeiro,
        "declaradas": declaradas,
        "totais": declared_totals(conn, ambiente, primeiro, ultimo),
        "sem_nota": sem_nota,
        "nota_falhou": nota_falhou,
        "devido_cents": devido,
    }


def meses_com_movimento(conn: sqlite3.Connection, ambiente: str) -> list[str]:
    """Months this ambiente has anything to say about, newest first.

    Both halves again: a month with no nota but with money still owed is
    exactly the month the tenant most needs offered to them.
    """
    linhas = conn.execute(
        f"""
        SELECT DISTINCT {_local('created_at', '%Y-%m')} AS mes
          FROM invoices WHERE ambiente = ? AND status = 'emitted'
        UNION
        SELECT DISTINCT substr(day, 1, 7) FROM transactions
         WHERE invoice_id IS NULL AND excluded = 0 AND adopted = 0
           AND payment_brand IS NOT 'Private Label'
        UNION
        SELECT DISTINCT substr(day, 1, 7) FROM recharge_events
         WHERE invoice_id IS NULL AND excluded = 0
         ORDER BY mes DESC
        """,
        (ambiente,),
    ).fetchall()
    return [r["mes"] for r in linhas if r["mes"]]


def conferencia_diaria(conn: sqlite3.Connection, ambiente: str,
                       inicio: str, fim: str) -> list[dict]:
    """Daily takings in the shape the acquirer's own portal reports them, so a
    human can diff the two columns and find money that never reached us.

    This exists because the acquirer and the ERP are not the same observer, and
    the difference is invisible from inside this database. A card or Pix charge
    the acquirer approved but the totem never turned into a sale leaves NO row
    here at all: `pending_emission` cannot see it (nothing to select),
    `nao_declarado` cannot see it (no invoice failed), and the wallet detector
    cannot see it (no wallet moved). It surfaced twice in August 2026 only
    because the operator happened to compare one day by hand — R$17,90 on the
    5th, returned before it settled, and R$17,90 on the 24th, kept, a machine
    released by hand, and undeclared until it was found eight days later.

    `adquirente_cents` is the ONE number to compare against the portal:

      - Wallet washes are excluded. Their money reached the acquirer earlier,
        as the recharge, so counting them here would inflate our side by an
        amount the portal never saw (§2).
      - Recharges ARE included. They are card/Pix at the totem, so the acquirer
        very much sees them, and a day holding one is exactly where a naive
        wash-only comparison invents a discrepancy.
      - `excluded` and `adopted` rows are out, and homologação-read rows are
        out (§4.2c), matching `pending_emission` predicate for predicate. A
        comparison built on a different set than the emitter's would disagree
        with the emitter rather than with the acquirer.

    `carteira_cents` is reported beside it precisely because it must NOT be
    added in: naming the money the portal cannot show is cheaper than letting
    someone rediscover the asymmetry mid-reconciliation.

    `declarado_cents` is our own internal check and is not part of the
    comparison. It should equal `adquirente_cents` once a day is fully emitted;
    where it does not, the money is pending or its nota failed, which is a
    different problem with a different remedy (`status`, `audit`).

    Pure reads. Never emits, and there is deliberately no remedy path here: the
    difference this surfaces is a question for a human (sale? refund? failed
    dispense?), and every answer we gave those two August charges came from the
    operator, not from any rule this could encode.
    """
    movimento = conn.execute(
        """
        SELECT dia,
               SUM(lav_n) AS lavagens_n, SUM(lav_c) AS lavagens_cents,
               SUM(rec_n) AS recargas_n, SUM(rec_c) AS recargas_cents,
               SUM(car_n) AS carteira_n, SUM(car_c) AS carteira_cents
          FROM (
            SELECT day AS dia, COUNT(*) AS lav_n, SUM(amount_cents) AS lav_c,
                   0 AS rec_n, 0 AS rec_c, 0 AS car_n, 0 AS car_c
              FROM transactions
             WHERE excluded = 0 AND adopted = 0
               AND payment_brand IS NOT 'Private Label'
               AND ambiente IS NOT 'homologacao'
               AND day BETWEEN ? AND ?
             GROUP BY day
            UNION ALL
            SELECT day, 0, 0, COUNT(*), SUM(amount_cents), 0, 0
              FROM recharge_events
             WHERE excluded = 0 AND ambiente IS NOT 'homologacao'
               AND day BETWEEN ? AND ?
             GROUP BY day
            UNION ALL
            SELECT day, 0, 0, 0, 0, COUNT(*), SUM(amount_cents)
              FROM transactions
             WHERE payment_brand IS 'Private Label'
               AND ambiente IS NOT 'homologacao'
               AND day BETWEEN ? AND ?
             GROUP BY day
          )
         GROUP BY dia ORDER BY dia
        """,
        (inicio, fim, inicio, fim, inicio, fim),
    ).fetchall()

    # Declared money is keyed on the SALE's day, not on the nota's own date, so
    # the two columns of one row describe the same sales. A nota minted after
    # midnight for a sale on the 31st belongs beside that sale here; the
    # monthly `extrato` keys the same notas on competência instead, for the
    # different question it answers (see extrato_mes).
    declarado = {
        r["dia"]: r for r in conn.execute(
            """
            SELECT src.day AS dia, COUNT(*) AS n,
                   COALESCE(SUM(i.total_cents), 0) AS cents
              FROM invoices i
              JOIN (SELECT invoice_id, day FROM transactions
                     WHERE invoice_id IS NOT NULL
                    UNION ALL
                    SELECT invoice_id, day FROM recharge_events
                     WHERE invoice_id IS NOT NULL) src
                ON src.invoice_id = i.id
             WHERE i.ambiente = ? AND i.status = 'emitted'
               AND src.day BETWEEN ? AND ?
             GROUP BY src.day
            """,
            (ambiente, inicio, fim),
        ).fetchall()
    }

    dias = []
    for m in movimento:
        d = {k: (m[k] or 0) for k in
             ("lavagens_n", "lavagens_cents", "recargas_n", "recargas_cents",
              "carteira_n", "carteira_cents")}
        d["dia"] = m["dia"]
        d["adquirente_cents"] = d["lavagens_cents"] + d["recargas_cents"]
        d["adquirente_n"] = d["lavagens_n"] + d["recargas_n"]
        linha = declarado.get(m["dia"])
        d["declarado_cents"] = linha["cents"] if linha else 0
        d["declarado_n"] = linha["n"] if linha else 0
        d["confere"] = d["declarado_cents"] == d["adquirente_cents"]
        dias.append(d)
    return dias
