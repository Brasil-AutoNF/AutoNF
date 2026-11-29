"""Only produção transmits a DPS, and only under `policy=per_transaction`
(CONTRACT §4.2c).

Written after the incident of 2026-08-24. The pilot VPS ran in homologação with
`WASHFISCAL_POLICY=off`, reported `policy: off`, and declared a real R$50,00
recharge to SEFIN anyway: both gates lived on the wash path alone, and the
recharge path asked neither. It had been invisible for the four days the pilot
had a feed, because the wash gate worked and no recharge had happened yet.

So every test here comes in a pair — the deployment that must emit, and the one
that must not — and each must-not case asserts the *whole* refusal, not just an
empty `invoices` table: no número spent, no XML archived, nothing transmitted,
and the sale still owed. A guard that discharged the obligation while declining
to declare it would be the worse bug (§4.2).
"""
from __future__ import annotations

import sqlite3

import pytest

from washfiscal.core import db, ledger
from washfiscal.core.emission import Emitter
from washfiscal.core.runner import Runner

from .test_core import FakeSefin, make_cfg, wash


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "test.db")


def emitter_for(cfg, conn, cert, sefin=None) -> Emitter:
    return Emitter(cfg, conn, cert, sefin or FakeSefin())


def record_recharge(conn, dedup_key="k1", cents=5000) -> None:
    """The 24/08 event, in the shape `recharge_cycle` selects."""
    conn.execute(
        "INSERT INTO recharge_events (dedup_key, day, paid_at, terminal, "
        "customer, amount_cents, cashback_cents, excluded, raw) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 0, '{}')",
        (dedup_key, "2026-08-24", "2026-08-24T11:53:53-03:00", "totem smart",
         "Marcos Zanon", cents, 250),
    )
    conn.commit()


def conn_ambiente(conn) -> list:
    """The §4.2c stamp on every transaction row, in insertion order."""
    return [r[0] for r in conn.execute("SELECT ambiente FROM transactions")]


def assert_nothing_was_declared(conn, cfg, sefin) -> None:
    """The full shape of a refusal: no document, no número, nothing sent."""
    assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 0
    assert db.last_dps_number(conn, cfg.ambiente, cfg.serie_dps) == 0
    assert sefin.sent == []
    assert not list((cfg.data_dir / "dps").rglob("*.xml"))


class _Runner(Runner):
    """A real Runner's methods over hand-built state, as in test_ancora: the
    gates call each other, so a duck-typed stub would be a second
    implementation of the thing under test."""

    def __init__(self, cfg, conn, cert, sefin):
        self.cfg = cfg
        self.conn = conn
        self.emitter = Emitter(cfg, conn, cert, sefin)
        self.vendpago = None            # the poll fails; recording still runs
        self._ancora_sefin = sefin
        self._ancora = None
        self._ancora_probe_at = None
        self._ancora_logged_at = None
        self._adopt_backlog = False
        self._t = 0.0
        self._clock = lambda: self._t


# --- the emitter: §4.2c at the only invoice creator --------------------------

def test_a_homologacao_wash_is_not_emitted(tmp_path, conn, throwaway_cert):
    """The must-NOT case. This is the door the pilot went through."""
    cfg = make_cfg(tmp_path)                       # homologação
    sefin = FakeSefin()
    em = emitter_for(cfg, conn, throwaway_cert, sefin)
    ledger.record(conn, wash(), excluded=False)

    assert em.emit_wash(ledger.pending_emission(conn)[0]) is None
    assert_nothing_was_declared(conn, cfg, sefin)
    # and the sale is still owed, never silently discharged (§4.2)
    assert len(ledger.pending_emission(conn)) == 1


def test_a_homologacao_recharge_is_not_emitted(tmp_path, conn, throwaway_cert):
    """The other door, and the one that was actually open on 24/08."""
    cfg = make_cfg(tmp_path)
    sefin = FakeSefin()
    em = emitter_for(cfg, conn, throwaway_cert, sefin)
    record_recharge(conn)

    ev = ledger.pending_recharge_invoices(conn)[0]
    assert em.emit_wallet_recharge(ev) is None
    assert_nothing_was_declared(conn, cfg, sefin)
    assert len(ledger.pending_recharge_invoices(conn)) == 1


@pytest.mark.parametrize("kind", ["wash", "recharge"])
def test_producao_still_emits_both_kinds(tmp_path, conn, throwaway_cert, kind):
    """The positive control. A guard that blocked produção too would pass every
    must-NOT test above and stop the business declaring anything."""
    cfg = make_cfg(tmp_path, ambiente="producao")
    sefin = FakeSefin()
    em = emitter_for(cfg, conn, throwaway_cert, sefin)

    if kind == "wash":
        ledger.record(conn, wash(), excluded=False)
        invoice_id = em.emit_wash(ledger.pending_emission(conn)[0])
    else:
        record_recharge(conn)
        invoice_id = em.emit_wallet_recharge(
            ledger.pending_recharge_invoices(conn)[0])

    assert invoice_id is not None
    row = conn.execute("SELECT * FROM invoices WHERE id = ?",
                       (invoice_id,)).fetchone()
    assert row["ambiente"] == "producao"
    assert row["status"] == "emitted"
    assert len(sefin.sent) == 1


# --- the runner: ambiente and policy, both doors ------------------------------

@pytest.mark.parametrize("ambiente,policy,esperado", [
    ("producao",    "per_transaction", True),
    ("producao",    "off",             False),
    ("homologacao", "per_transaction", False),   # the operator's rule, 24/08
    ("homologacao", "off",             False),   # what the pilot claimed to be
])
def test_pode_emitir_truth_table(tmp_path, conn, throwaway_cert,
                                 ambiente, policy, esperado):
    from dataclasses import replace
    cfg = replace(make_cfg(tmp_path, ambiente=ambiente), policy=policy)
    r = _Runner(cfg, conn, throwaway_cert, FakeSefin())
    assert Runner.pode_emitir(r) is esperado


def test_policy_off_stops_recharges_not_only_washes(tmp_path, conn, throwaway_cert):
    """The regression, stated exactly: produção, `policy=off`, a recharge that
    would otherwise be declared in real time. Before 2026-08-24 this emitted."""
    from dataclasses import replace
    cfg = replace(make_cfg(tmp_path, ambiente="producao"), policy="off")
    sefin = FakeSefin()
    r = _Runner(cfg, conn, throwaway_cert, sefin)
    record_recharge(conn)

    Runner.recharge_cycle(r)

    assert_nothing_was_declared(conn, cfg, sefin)
    assert len(ledger.pending_recharge_invoices(conn)) == 1


def test_the_recharge_cycle_still_records_what_it_may_not_declare(
        tmp_path, conn, throwaway_cert):
    """`policy=off` is "ingest + record, emit nothing" — the recording half has
    to keep working, or the pilot stops being a shadow of the box."""
    cfg = make_cfg(tmp_path)                       # homologação, emits nothing
    r = _Runner(cfg, conn, throwaway_cert, FakeSefin())
    record_recharge(conn)

    Runner.recharge_cycle(r)

    assert conn.execute("SELECT COUNT(*) FROM recharge_events").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 0


def test_a_homologacao_runner_emits_neither_kind(tmp_path, conn, throwaway_cert):
    """Both runner doors, in the pilot's own configuration except for the one
    setting that was supposed to be enough on its own."""
    from dataclasses import replace
    cfg = replace(make_cfg(tmp_path), policy="per_transaction")
    sefin = FakeSefin()
    r = _Runner(cfg, conn, throwaway_cert, sefin)
    ledger.record(conn, wash(), excluded=False)
    record_recharge(conn)

    assert Runner.emit_pending(r) == 0
    Runner.recharge_cycle(r)

    assert_nothing_was_declared(conn, cfg, sefin)
    assert len(ledger.pending_emission(conn)) == 1
    assert len(ledger.pending_recharge_invoices(conn)) == 1


# --- recovery: read, but never retransmit, outside produção -------------------

class SefinSaysAuthorized:
    """SEFIN already holds the document the crash left `pending`."""

    def __init__(self):
        self.sent = []

    def emit_dps(self, xml: bytes):                # pragma: no cover - must not run
        raise AssertionError("§4.2c: nothing is transmitted in homologação")

    def get_dps(self, dps_id: str):
        return 200, {"chaveAcesso": "9" * 50}


class SefinSaysMissing:
    def __init__(self):
        self.sent = []

    def emit_dps(self, xml: bytes):                # pragma: no cover - must not run
        raise AssertionError("§4.2c: nothing is transmitted in homologação")

    def get_dps(self, dps_id: str):
        return 404, {"erro": "nao encontrado"}


def _stranded_pending(conn, tmp_path, ambiente="homologacao") -> str:
    """A `pending` row of a pre-§4.2c homologação deployment, with its signed
    XML still on disk — the only way `resolve_pending` can now meet one."""
    dps_id = "DPS" + "5" * 42
    conn.execute(
        "INSERT INTO invoices (ambiente, serie, n_dps, dps_id, kind, descricao, "
        "total_cents, status) VALUES (?, '1', 1, ?, 'wash', 'd', 1790, 'pending')",
        (ambiente, dps_id),
    )
    conn.commit()
    arquivo = tmp_path / "dps" / ambiente / f"{dps_id}.xml"
    arquivo.parent.mkdir(parents=True, exist_ok=True)
    arquivo.write_bytes(b"<DPS><tpAmb>2</tpAmb></DPS>")
    return dps_id


def test_recovery_settles_a_homologacao_row_sefin_already_authorized(
        tmp_path, conn, throwaway_cert):
    """The probe is a read and creates nothing, so it still runs: leaving a row
    stuck at `pending` would hide it from every health signal for no gain."""
    cfg = make_cfg(tmp_path)
    _stranded_pending(conn, tmp_path)
    em = emitter_for(cfg, conn, throwaway_cert, SefinSaysAuthorized())

    em.resolve_pending()

    row = conn.execute("SELECT status, chave_acesso FROM invoices").fetchone()
    assert row["status"] == "emitted"
    assert row["chave_acesso"] == "9" * 50


def test_recovery_never_retransmits_in_homologacao(tmp_path, conn, throwaway_cert):
    """The must-NOT case: SEFIN does not have it and the signed XML is right
    there, which is exactly when produção would retransmit. `emit_dps` raising
    is the assertion — reaching it at all is the bug."""
    cfg = make_cfg(tmp_path)
    _stranded_pending(conn, tmp_path)
    em = emitter_for(cfg, conn, throwaway_cert, SefinSaysMissing())

    em.resolve_pending()                            # must not raise

    assert conn.execute("SELECT status FROM invoices").fetchone()[0] == "pending"


# --- what was READ in homologação is never an obligation (§4.2c) -------------
#
# The operator's rule, 2026-08-24: sales queued while in homologação "must
# never be invoiced, those are only there to cross check the system is
# functional". The danger is not the homologação period itself — nothing emits
# there — it is the cutover, where `emit_pending` would otherwise select weeks
# of sales the tenant was invoicing by hand the whole time.

def test_a_wash_read_in_homologacao_is_never_selectable(tmp_path):
    """Even once this install is produção. The stamp is on the row, not on the
    config, precisely so that flipping the config cannot revive it."""
    conn = db.connect(tmp_path / "t.db", "homologacao")
    ledger.record(conn, wash(), excluded=False, ambiente="homologacao")
    conn.commit()

    assert ledger.pending_emission(conn) == []
    # …and the row is still there to cross-check the feed with.
    assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 1


def test_a_recharge_read_in_homologacao_is_never_selectable(tmp_path):
    conn = db.connect(tmp_path / "t.db", "homologacao")
    record_recharge(conn)
    conn.execute("UPDATE recharge_events SET ambiente = 'homologacao'")
    conn.commit()

    assert ledger.pending_recharge_invoices(conn) == []


def test_the_cutover_declares_nothing_that_homologacao_recorded(
        tmp_path, conn, throwaway_cert):
    """The scenario this rule exists for, end to end.

    A tenant lives in homologação for weeks, hand-issuing their own notas, then
    flips WASHFISCAL_AMBIENTE=producao with EMIT_SINCE still at its onboarding
    value. Before the stamp, the first produção cycle declared every one of
    those sales — money the tenant had already declared by hand.
    """
    from dataclasses import replace
    homolog = make_cfg(tmp_path)
    for i in (1, 2, 3):
        ledger.record(conn, wash(id_=i), excluded=False,
                      ambiente=homolog.ambiente)
    conn.commit()

    # The cutover: same database, same EMIT_SINCE, produção from now on.
    producao = replace(homolog, ambiente="producao", emit_since="2026-07-01")
    sefin = FakeSefin()
    r = _Runner(producao, conn, throwaway_cert, sefin)

    assert Runner.pode_emitir(r) is True        # it may emit — and still must not
    assert Runner.emit_pending(r) == 0
    assert_nothing_was_declared(conn, producao, sefin)


def test_a_sale_read_after_the_cutover_still_emits(tmp_path, conn, throwaway_cert):
    """The positive control for the test above: the stamp must not be a switch
    that turns the tenant off permanently."""
    from dataclasses import replace
    producao = replace(make_cfg(tmp_path, ambiente="producao"),
                       emit_since="2026-07-01")
    ledger.record(conn, wash(id_=9), excluded=False, ambiente="producao")
    conn.commit()
    sefin = FakeSefin()
    r = _Runner(producao, conn, throwaway_cert, sefin)

    assert Runner.emit_pending(r) == 1
    assert len(sefin.sent) == 1


# --- the backfill, on both shapes a real database comes in --------------------

def test_the_backfill_stamps_a_tenant_that_never_switched(tmp_path):
    """A homologação tenant's existing rows: written before the column existed,
    so the migration has to claim them or the cutover still declares them."""
    caminho = tmp_path / "t.db"
    velho = db.connect(caminho)                   # no ambiente: rows land NULL
    ledger.record(velho, wash(), excluded=False)
    velho.commit()
    assert conn_ambiente(velho) == [None]
    velho.close()

    conn = db.connect(caminho, "homologacao")
    assert conn_ambiente(conn) == ["homologacao"]
    assert ledger.pending_emission(conn) == []


def test_the_backfill_leaves_the_box_selecting_exactly_what_it_did(tmp_path):
    """The other shape: a produção box whose rows predate the column. Stamping
    them `producao` must change the selection of nothing at all."""
    caminho = tmp_path / "t.db"
    velho = db.connect(caminho)
    ledger.record(velho, wash(), excluded=False)
    velho.commit()
    antes = [r["dedup_key"] for r in ledger.pending_emission(velho)]
    velho.close()

    conn = db.connect(caminho, "producao")
    assert conn_ambiente(conn) == ["producao"]
    assert [r["dedup_key"] for r in ledger.pending_emission(conn)] == antes


def test_the_backfill_never_reclassifies_a_stamped_row(tmp_path):
    """Idempotence, and the thing idempotence is protecting: a box that once
    ran homologação must not have those rows relabelled `producao` by a later
    connect. Only NULLs are claimed."""
    caminho = tmp_path / "t.db"
    conn = db.connect(caminho, "homologacao")
    ledger.record(conn, wash(), excluded=False, ambiente="homologacao")
    conn.commit()
    conn.close()

    depois = db.connect(caminho, "producao")      # the cutover reopens the DB
    assert conn_ambiente(depois) == ["homologacao"]
    assert ledger.pending_emission(depois) == []


def test_an_unstamped_row_stays_selectable(tmp_path):
    """The deliberate direction of the NULL. `IS NOT 'homologacao'` lets a NULL
    through, so a row nothing has claimed behaves as it always did. The other
    reading — not knowing means homologação — would stop declaring a produção
    sale with no report anywhere, which is the failure this system exists to
    prevent. The backfill means real deployments hold no such rows."""
    conn = db.connect(tmp_path / "t.db")          # no ambiente anywhere
    ledger.record(conn, wash(), excluded=False)
    conn.commit()

    assert conn_ambiente(conn) == [None]
    assert len(ledger.pending_emission(conn)) == 1


# --- the backfill must not fight the daemon for the write lock ---------------

def test_connecting_while_the_daemon_holds_the_lock_does_not_crash(tmp_path):
    """Regression, 2026-08-24, found in produção within the hour.

    `connect` runs in every process, not just the daemon: `status`, `saldo` and
    `cancelada` all open the same database while the daemon is writing to it.
    The backfill was an unconditional UPDATE, and an UPDATE that matches
    nothing still takes the write lock — so `washfiscal status` died with
    `sqlite3.OperationalError: database is locked` on a box whose rows had all
    been stamped hours earlier. `status` is the health-check runbook's one
    command; losing it intermittently is losing the ability to ask whether tax
    is being declared.
    """
    caminho = tmp_path / "t.db"
    daemon = db.connect(caminho, "producao")
    ledger.record(daemon, wash(), excluded=False, ambiente="producao")
    daemon.commit()

    # The daemon, mid-write: an open transaction holding the write lock.
    daemon.execute("BEGIN IMMEDIATE")
    daemon.execute("UPDATE transactions SET customer = 'x'")
    try:
        segundo = db.connect(caminho, "producao")     # must not raise
        assert segundo.execute(
            "SELECT COUNT(*) FROM transactions").fetchone()[0] == 1
    finally:
        daemon.rollback()


def test_a_backfill_that_loses_the_lock_is_retried_not_fatal(tmp_path, caplog):
    """The other half: when there IS something to stamp and the lock is held,
    the process still starts. The rows stay NULL, which every selector treats
    as it did before the column existed, and the next connect tries again."""
    import logging
    caminho = tmp_path / "t.db"
    primeiro = db.connect(caminho)                    # no ambiente: rows NULL
    ledger.record(primeiro, wash(), excluded=False)
    primeiro.commit()
    primeiro.execute("BEGIN IMMEDIATE")               # hold the write lock
    primeiro.execute("UPDATE transactions SET customer = 'x'")

    with caplog.at_level(logging.WARNING):
        segundo = db.connect(caminho, "producao")     # must not raise
    assert "Could not stamp" in caplog.text
    assert conn_ambiente(segundo) == [None]
    # NULL still behaves as it always did, so nothing stops being declared.
    assert len(ledger.pending_emission(segundo)) == 1

    primeiro.rollback()
    terceiro = db.connect(caminho, "producao")        # the retry wins
    assert conn_ambiente(terceiro) == ["producao"]
