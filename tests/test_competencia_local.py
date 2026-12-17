"""Notas are counted on their local competência, never the UTC date of
`created_at` (§4.9). On 2026-12-09 the MCP reported 3 notas "today" with one
issued: nº 2492 and 2493 went out at 21:00 and 21:46 local on the 8th, which is
00:00 and 00:46 UTC on the 9th."""
from __future__ import annotations

from datetime import datetime

import pytest

from washfiscal.core import db, ledger
from washfiscal.fiscal import dps


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "washfiscal.db")


def nota(conn, n, created, *, kind="wash", cents=1790):
    conn.execute(
        "INSERT INTO invoices (ambiente, serie, n_dps, dps_id, kind, descricao, "
        "total_cents, status, chave_acesso, created_at) "
        "VALUES ('producao', '1', ?, ?, ?, 'x', ?, 'emitted', ?, ?)",
        (n, f"producao-{n}", kind, cents, f"{n:050d}", created))
    conn.commit()


def dezembro(conn):
    nota(conn, 2491, "2026-12-08 23:58:10")   # 20:58 local, 08/12
    nota(conn, 2492, "2026-12-09 00:00:10")   # 21:00 local, 08/12
    nota(conn, 2493, "2026-12-09 00:46:12")   # 21:46 local, 08/12
    nota(conn, 2494, "2026-12-09 11:48:33")   # 08:48 local, 09/12


def test_evening_notas_stay_on_their_own_day(conn):
    dezembro(conn)
    assert ledger.declared_totals(conn, "producao", "2026-12-09")["n"] == 1
    ontem = ledger.declared_totals(conn, "producao", "2026-12-08", "2026-12-08")
    assert ontem["n"] == 3 and ontem["autorizadas"] == 3 * 1790


def test_after_local_midnight_counts_on_the_new_day(conn):
    """The must-not side: 03:00 UTC is 00:00 local, already the next day."""
    nota(conn, 1, "2026-12-09 02:59:59")      # 23:59:59 local, 08/12
    nota(conn, 2, "2026-12-09 03:00:00")      # 00:00:00 local, 09/12
    assert ledger.declared_totals(conn, "producao", "2026-12-09")["n"] == 1
    assert ledger.declared_totals(
        conn, "producao", "2026-12-08", "2026-12-08")["n"] == 1


def test_extrato_puts_the_last_evening_in_the_old_month(conn):
    nota(conn, 1, "2026-10-01 01:30:00")      # 30/09 22:30 local
    nota(conn, 2, "2026-10-01 03:30:00")      # 01/10 00:30 local
    set_ = ledger.extrato_mes(conn, "producao", "2026-09")
    assert [r["n_dps"] for r in set_["declaradas"]] == [1]
    assert set_["declaradas"][0]["dia"] == "2026-09-30"
    assert set_["totais"]["n"] == 1
    out = ledger.extrato_mes(conn, "producao", "2026-10")
    assert [r["n_dps"] for r in out["declaradas"]] == [2]
    assert ledger.meses_com_movimento(conn, "producao") == ["2026-10", "2026-09"]


def test_duplicate_worklist_matches_on_the_local_day(conn):
    # Same local day (20/07), different UTC days: a real suspect.
    nota(conn, 1, "2026-07-20 23:30:00", kind="wash")      # 20:30 local
    nota(conn, 2, "2026-07-21 01:00:00", kind="recharge")  # 22:00 local
    # Same UTC day, different local days: not a suspect.
    nota(conn, 3, "2026-07-22 02:00:00", kind="wash", cents=500)      # 21/07 23:00
    nota(conn, 4, "2026-07-22 04:00:00", kind="recharge", cents=500)  # 22/07 01:00
    assert [r["n_dps"] for r in ledger.suspected_duplicates(conn, "producao")] == [2]


@pytest.mark.parametrize("quando", ["2026-01-15", "2026-07-15", "2027-01-15",
                                    "2027-10-15"])
def test_competencia_zone_has_one_offset(quando):
    """`ledger._local` uses the zone's current offset. If tzdata ever brings
    daylight saving back to America/Sao_Paulo, this fails before notas drift."""
    d = datetime.fromisoformat(quando).replace(tzinfo=dps.TZ)
    assert d.utcoffset().total_seconds() == -3 * 3600
