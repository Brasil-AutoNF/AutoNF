"""The operator audit view: what it counts, what it refuses to count, and the
two things it must never do — mix ambientes, or subtract silently (§4.9)."""
from __future__ import annotations

import re
import sqlite3
from dataclasses import replace
from datetime import date, timedelta

import pytest

from washfiscal.admin import audit_view
from washfiscal.core import db, ledger

from .test_core import make_cfg


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "washfiscal.db")


# Anchored to today rather than pinned: the money block reads a 30-day window
# (`window_start = today - 29`), so a literal date walks out of it and the test
# starts failing on a calendar boundary rather than on a change to the code.
# `2026-07-20` did exactly that overnight on 2026-08-19.
RECENTE = (date.today() - timedelta(days=3)).isoformat() + " 10:00:00"


def nota(conn, n, cents, *, ambiente="producao", kind="wash", chave=None,
         created=RECENTE, status="emitted"):
    chave = chave or f"{n:050d}"
    conn.execute(
        "INSERT INTO invoices (ambiente, serie, n_dps, dps_id, kind, descricao, "
        "total_cents, status, chave_acesso, created_at) "
        "VALUES (?, '1', ?, ?, ?, 'x', ?, ?, ?, ?)",
        (ambiente, n, f"{ambiente}-{n}", kind, cents, status, chave, created))
    conn.commit()
    return chave


# --- the money -------------------------------------------------------------

def test_cancelling_removes_the_money_from_the_declared_total(conn):
    a = nota(conn, 1, 1790)
    nota(conn, 2, 1790)
    assert ledger.declared_totals(conn, "producao")["liquidas"] == 3580

    ledger.record_nota_evento(conn, "producao", a, "cancelamento", motivo="dup")
    conn.commit()
    t = ledger.declared_totals(conn, "producao")
    assert (t["autorizadas"], t["canceladas"], t["liquidas"]) == (3580, 1790, 1790)
    assert t["n_canceladas"] == 1


def test_substituting_keeps_the_money_declared(conn):
    """The must-NOT: a substituição voids OUR nota, but a replacement issued by
    hand at the Emissor declares the same money. Subtracting it under-reports."""
    a = nota(conn, 1, 1790)
    ledger.record_nota_evento(conn, "producao", a, "substituicao",
                              substituta="9" * 50)
    conn.commit()
    t = ledger.declared_totals(conn, "producao")
    assert t["substituidas"] == 1790
    assert t["canceladas"] == 0
    assert t["liquidas"] == 1790  # unchanged — the money is still declared


def test_recording_the_same_event_twice_subtracts_once(conn):
    a = nota(conn, 1, 1790)
    assert ledger.record_nota_evento(conn, "producao", a, "cancelamento") is True
    assert ledger.record_nota_evento(conn, "producao", a, "cancelamento") is False
    conn.commit()
    assert ledger.declared_totals(conn, "producao")["canceladas"] == 1790


def test_a_cancellation_never_crosses_ambientes(conn):
    """Cancelling a void homologação nota must not move produção's money."""
    nota(conn, 1, 1790, ambiente="producao", chave="1" * 50)
    void = nota(conn, 1, 1790, ambiente="homologacao", chave="2" * 50)
    ledger.record_nota_evento(conn, "homologacao", void, "cancelamento")
    conn.commit()
    assert ledger.declared_totals(conn, "producao")["canceladas"] == 0
    assert ledger.declared_totals(conn, "producao")["liquidas"] == 1790
    assert ledger.declared_totals(conn, "homologacao")["canceladas"] == 1790


def test_totals_never_mix_ambientes(conn):
    nota(conn, 1, 1790, ambiente="producao")
    nota(conn, 2, 5000, ambiente="homologacao")
    assert ledger.declared_totals(conn, "producao")["autorizadas"] == 1790
    assert ledger.declared_totals(conn, "homologacao")["autorizadas"] == 5000


def test_only_emitted_notas_count(conn):
    nota(conn, 1, 1790)
    nota(conn, 2, 1790, status="rejected")
    nota(conn, 3, 1790, status="pending")
    assert ledger.declared_totals(conn, "producao")["autorizadas"] == 1790


# --- the duplicate worklist -------------------------------------------------

def test_a_recharge_matching_a_same_day_wash_is_flagged(conn):
    nota(conn, 1, 1790, kind="wash", created=RECENTE.replace("10:00:00", "10:00:00"))
    nota(conn, 2, 1790, kind="recharge", created=RECENTE.replace("10:00:00", "05:00:00"))
    flagged = ledger.suspected_duplicates(conn, "producao")
    assert [r["n_dps"] for r in flagged] == [2]


def test_a_flagged_nota_drops_off_once_its_cancellation_is_recorded(conn):
    nota(conn, 1, 1790, kind="wash")
    chave = nota(conn, 2, 1790, kind="recharge")
    ledger.record_nota_evento(conn, "producao", chave, "cancelamento")
    conn.commit()
    assert ledger.suspected_duplicates(conn, "producao") == []


def test_an_ordinary_recharge_is_not_flagged(conn):
    nota(conn, 1, 1790, kind="wash", created=RECENTE.replace("10:00:00", "10:00:00"))
    nota(conn, 2, 10000, kind="recharge", created=RECENTE.replace("10:00:00", "11:00:00"))
    assert ledger.suspected_duplicates(conn, "producao") == []


# --- the page ---------------------------------------------------------------

def collect(conn, tmp_path, ambiente="producao", days=30):
    cfg = replace(make_cfg(tmp_path), ambiente=ambiente)
    return cfg, audit_view.collect(conn, cfg, days)


def card(page, label):
    """(level, value) of one health card.

    Assertions read the card rather than the whole page on purpose: "nunca" also
    appears in the EMIT_SINCE note further down, so a substring check over the
    document passes or fails for reasons that have nothing to do with the card.
    """
    m = re.search(r'<div class="card ([a-z]*)"><div class="k">'
                  + re.escape(label) + r'</div><div class="v">(.*?)</div>', page)
    assert m is not None, f"no card labelled {label!r} on the page"
    return m.group(1), m.group(2)


def test_page_states_its_ambiente_and_marks_homologacao_void(conn, tmp_path):
    nota(conn, 1, 1790, ambiente="homologacao")
    _, data = collect(conn, tmp_path, "homologacao")
    page = audit_view.render(data)
    assert "HOMOLOGAÇÃO" in page
    assert "sem valor fiscal" in page
    assert "PRODUÇÃO — notas com valor fiscal real" not in page


def test_page_shows_authorized_cancelled_and_net_separately(conn, tmp_path):
    """Never a single "declared" number: the operator cannot tell a smaller
    total that means "we sold less" from one that means "we cancelled some"."""
    a = nota(conn, 1, 1790)
    nota(conn, 2, 1790)
    ledger.record_nota_evento(conn, "producao", a, "cancelamento")
    conn.commit()
    _, data = collect(conn, tmp_path)
    page = audit_view.render(data)
    assert "autorizadas" in page and "canceladas" in page
    assert "35,80" in page and "17,90" in page


def test_the_cancellations_section_is_absent_when_there_is_no_work(conn, tmp_path):
    """An empty worklist is not a finding, and the advice it used to carry —
    run `washfiscal cancelada` — is unreachable for an operator whose whole
    access to this deployment is a browser (§4.9)."""
    nota(conn, 1, 1790)
    page = audit_view.render(collect(conn, tmp_path)[1])
    assert "Cancelamentos e substituições" not in page
    assert "washfiscal cancelada" not in page
    # The concept is not gone — it stays where it is checkable.
    assert "canceladas" in page


def test_the_cancellations_section_appears_once_an_event_is_recorded(conn, tmp_path):
    a = nota(conn, 1, 1790)
    ledger.record_nota_evento(conn, "producao", a, "cancelamento", motivo="dup")
    conn.commit()
    page = audit_view.render(collect(conn, tmp_path)[1])
    assert "Cancelamentos e substituições" in page
    assert "cancelamento" in page


def test_the_duplicates_worklist_is_never_hidden(conn, tmp_path):
    """The must-NOT of this change: `suspeitas` is the §4.6b tripwire computed
    over invoices — it found all 80 duplicate notas — so it renders even with
    no event recorded, which is exactly the state the incident was found in."""
    nota(conn, 1, 1790, kind="wash")
    nota(conn, 2, 1790, kind="recharge")
    data = collect(conn, tmp_path)[1]
    assert len(data["suspeitas"]) == 1
    page = audit_view.render(data)
    assert "Cancelamentos e substituições" in page
    assert "Pode ser duplicata" in page


def test_page_renders_with_an_empty_database(conn, tmp_path):
    _, data = collect(conn, tmp_path)
    page = audit_view.render(data)
    assert "Detalhes técnicos" in page
    assert "Nenhuma" in page  # no pendências


def test_the_view_never_writes_the_database(conn, tmp_path):
    """§4.1 must survive the admin area: only the daemon writes."""
    nota(conn, 1, 1790)
    cfg = make_cfg(tmp_path)
    ro = sqlite3.connect(f"file:{tmp_path / 'washfiscal.db'}?mode=ro", uri=True)
    ro.row_factory = sqlite3.Row
    audit_view.render(audit_view.collect(ro, cfg, 30))  # must not raise
    ro.close()


def test_it_never_serves_the_ledger_without_a_login(tmp_path, monkeypatch):
    """It shows the whole ledger, and behind cloudflared the bind address says
    nothing about who can reach it — so the guard is on the login, not on the
    host.

    This was a `SystemExit` until 2026-08-18. Refusing to start was how the
    guard was implemented, not what it protected: with `/inscrever` the server
    comes up and serves enrolment instead, and the ledger is exactly as
    unreachable. The rest of it lives in test_admin_auth.py and
    test_inscricao.py.
    """
    for var in ("WASHFISCAL_ADMIN_PASSWORD_HASH", "WASHFISCAL_ADMIN_TOTP_SECRET"):
        monkeypatch.delenv(var, raising=False)
    httpd = audit_view.build(make_cfg(tmp_path), "0.0.0.0", 0)
    try:
        assert httpd.RequestHandlerClass.inscricao is not None
        assert not httpd.RequestHandlerClass.creds.configured
    finally:
        httpd.server_close()


# --- one event per nota -----------------------------------------------------

def test_a_nota_cannot_be_recorded_as_both_cancelled_and_substituted(conn):
    """The must-NOT: the two tipos move different money, so a nota carrying
    both is a state the declared total cannot represent."""
    a = nota(conn, 1, 1790)
    ledger.record_nota_evento(conn, "producao", a, "cancelamento")
    conn.commit()

    with pytest.raises(ledger.EventoConflitante, match="já está registrada"):
        ledger.record_nota_evento(conn, "producao", a, "substituicao")

    t = ledger.declared_totals(conn, "producao")
    assert (t["n"], t["autorizadas"], t["canceladas"], t["liquidas"]) == \
        (1, 1790, 1790, 0)
    assert t["substituidas"] == 0


def test_correcting_a_tipo_replaces_the_record_and_moves_the_money(conn):
    """The contador reclassifies a cancelamento as a substituição: the money
    comes back into the declared total, because a replacement nota declares it."""
    a = nota(conn, 1, 1790)
    ledger.record_nota_evento(conn, "producao", a, "cancelamento")
    conn.commit()
    assert ledger.declared_totals(conn, "producao")["liquidas"] == 0

    assert ledger.record_nota_evento(conn, "producao", a, "substituicao",
                                     substituta="9" * 50, corrigir=True) is True
    conn.commit()
    t = ledger.declared_totals(conn, "producao")
    assert (t["canceladas"], t["substituidas"], t["liquidas"]) == (0, 1790, 1790)
    assert t["n_canceladas"] == 0 and t["n_substituidas"] == 1
    # Still one row, not two — otherwise the invoice is counted twice below.
    assert conn.execute("SELECT COUNT(*) FROM nota_eventos").fetchone()[0] == 1


def test_correcting_is_not_needed_to_repeat_the_same_tipo(conn):
    """An idempotent import must not need the correction flag."""
    a = nota(conn, 1, 1790)
    assert ledger.record_nota_evento(conn, "producao", a, "cancelamento") is True
    assert ledger.record_nota_evento(conn, "producao", a, "cancelamento") is False
    conn.commit()
    assert ledger.declared_totals(conn, "producao")["canceladas"] == 1790


def test_the_totals_survive_a_duplicated_event_row(conn):
    """Defence in depth for the number the operator checks the business against.

    `idx_nota_eventos_nota` makes two events for one nota unreachable, so this
    drops it to stand in for a database restored from before that fix. Joining
    `nota_eventos` directly used to fan the invoice into two rows: `autorizadas`
    doubled by exactly what `canceladas` removed, so `liquidas` did not move and
    the cancellation vanished silently.
    """
    a = nota(conn, 1, 1790)
    nota(conn, 2, 1790)
    conn.execute("DROP INDEX idx_nota_eventos_nota")
    for tipo in ("cancelamento", "substituicao"):
        conn.execute("INSERT INTO nota_eventos (ambiente, chave_acesso, tipo) "
                     "VALUES ('producao', ?, ?)", (a, tipo))
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM nota_eventos").fetchone()[0] == 2

    t = ledger.declared_totals(conn, "producao")
    assert t["n"] == 2, "the invoice must not be counted once per event"
    assert t["autorizadas"] == 3580
    assert t["canceladas"] == 1790
    assert t["liquidas"] == 1790, "the cancellation must still be subtracted"


# --- health cards read the daemon's own stamps ------------------------------

def test_the_ingest_card_reads_the_stamp_the_daemon_actually_writes(conn, tmp_path):
    """`last_ingest_ok` is stamped with NO value — the signal is `updated_at`.

    Reading the `value` column returned NULL on a healthy box, so the card said
    "nunca" in red, permanently. A signal that is wrong every day is one nobody
    reads on the day it is right (§7).
    """
    nota(conn, 1, 1790)
    db.mark_state(conn, db.INGEST_OK_KEY)      # verbatim, as ingest_cycle does
    conn.commit()

    _, data = collect(conn, tmp_path)
    assert data["ingest_age"] is not None, "a fresh poll must not read as never"
    assert data["ingest_age"] < 60
    assert card(audit_view.render(data), "última coleta") == ("good", "0 s")


def test_a_stale_ingest_still_reads_as_stale(conn, tmp_path):
    """The other direction: the card must go red when we really stopped seeing."""
    nota(conn, 1, 1790)
    db.mark_state(conn, db.INGEST_OK_KEY)
    conn.execute("UPDATE runtime_state SET updated_at = "
                 "datetime('now', '-3 hours') WHERE key = ?", (db.INGEST_OK_KEY,))
    conn.commit()

    _, data = collect(conn, tmp_path)
    assert data["ingest_age"] > audit_view.STALE_INGEST_SECONDS
    assert card(audit_view.render(data), "última coleta") == ("bad", "180 min")


def test_never_ingested_is_still_reported_as_never(conn, tmp_path):
    """With no stamp at all the card is honestly red — that is not the bug."""
    nota(conn, 1, 1790)
    _, data = collect(conn, tmp_path)
    assert data["ingest_age"] is None
    assert card(audit_view.render(data), "última coleta") == ("bad", "nunca")


def test_the_danfse_card_follows_the_daemon_streak(conn, tmp_path):
    """The page never probes the ADN: one lucky fetch would report health in the
    middle of an outage (§4.9). It reads the streak the daemon stamped."""
    nota(conn, 1, 1790)
    _, data = collect(conn, tmp_path)
    assert data["danfse_failing_since"] is None

    db.mark_state(conn, db.DANFSE_FAILING_KEY, "HTTP 502, 107 bytes")
    conn.commit()
    _, data = collect(conn, tmp_path)
    assert data["danfse_failing_since"] is not None
    assert "falhando" in audit_view.render(data)

    db.clear_state(conn, db.DANFSE_FAILING_KEY)
    _, data = collect(conn, tmp_path)
    assert data["danfse_failing_since"] is None
