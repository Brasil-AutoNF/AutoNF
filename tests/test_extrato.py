"""The monthly statement: what it declares, what it says is still owed, and —
mostly — what it must never claim the tenant owes.

Both directions carry money, so both are tested (CLAUDE.md). They fail in
opposite ways and neither is loud: a statement that misses undeclared money
tells the tenant they are square when they are not, and one that invents it
sends them to their accountant with a debt that does not exist. The second is
the likelier bug here, because every predicate that excludes money is a
predicate someone could reasonably forget.
"""
from __future__ import annotations

import csv
import io
import re

import pytest

from washfiscal.admin import extrato
from washfiscal.core import db, ledger

from .test_core import make_cfg


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "washfiscal.db")


def nota(conn, n, cents, *, ambiente="producao", kind="wash", chave=None,
         created="2026-07-20 10:00:00", status="emitted", descricao="x"):
    chave = chave or f"{n:050d}"
    cur = conn.execute(
        "INSERT INTO invoices (ambiente, serie, n_dps, dps_id, kind, descricao, "
        "total_cents, status, chave_acesso, created_at) "
        "VALUES (?, '1', ?, ?, ?, ?, ?, ?, ?, ?)",
        (ambiente, n, f"{ambiente}-{n}", kind, descricao, cents, status, chave,
         created))
    conn.commit()
    return cur.lastrowid, chave


def venda(conn, key, cents, day, *, invoice_id=None, excluded=0, adopted=0,
          brand="Pix"):
    conn.execute(
        "INSERT INTO transactions (dedup_key, system, id_transacao, day, "
        "amount_cents, raw, invoice_id, excluded, adopted, payment_brand) "
        "VALUES (?, 'vendtef', ?, ?, ?, '{}', ?, ?, ?, ?)",
        (key, abs(hash(key)) % 10**6, day, cents, invoice_id, excluded,
         adopted, brand))
    conn.commit()


def recarga(conn, key, cents, day, *, invoice_id=None, excluded=0):
    conn.execute(
        "INSERT INTO recharge_events (dedup_key, day, amount_cents, raw, "
        "customer, invoice_id, excluded) VALUES (?, ?, ?, '{}', 'cliente', ?, ?)",
        (key, day, cents, invoice_id, excluded))
    conn.commit()


def ext(conn, mes="2026-07", ambiente="producao", since=None):
    return ledger.extrato_mes(conn, ambiente, mes, since=since)


# --- the month itself --------------------------------------------------------

@pytest.mark.parametrize("mes,esperado", [
    ("2026-07", ("2026-07-01", "2026-07-31")),
    ("2026-02", ("2026-02-01", "2026-02-28")),
    ("2024-02", ("2024-02-01", "2024-02-29")),   # leap year
    ("2026-12", ("2026-12-01", "2026-12-31")),   # year rollover
    ("2026-01", ("2026-01-01", "2026-01-31")),
])
def test_month_bounds(mes, esperado):
    assert ledger._mes_bounds(mes) == esperado


@pytest.mark.parametrize("ruim", ["2026-13", "2026-00", "26-01", "2026-1",
                                  "2026/07", "", "abc", "2026-07-01", "1999-07"])
def test_a_month_that_is_not_a_month_is_refused(ruim):
    with pytest.raises(ValueError):
        ledger._mes_bounds(ruim)


# --- the declared half -------------------------------------------------------

def test_declared_lists_the_month_and_only_the_month(conn):
    # `created_at` is UTC; the month is local (UTC-3), so its edges are 03:00.
    nota(conn, 1, 1790, created="2026-07-01 03:00:00")   # 01/07 00:00 local
    nota(conn, 2, 2000, created="2026-08-01 02:59:00")   # 31/07 23:59 local
    nota(conn, 3, 500, created="2026-07-01 02:59:00")    # 30/06 23:59 local
    nota(conn, 4, 700, created="2026-08-01 03:01:00")    # 01/08 00:01 local
    d = ext(conn)
    assert [r["n_dps"] for r in d["declaradas"]] == [1, 2]
    assert d["totais"]["autorizadas"] == 3790


def test_money_is_never_summed_across_ambientes(conn):
    """§4.9. A homologação nota declares nothing; putting it on a produção
    statement would tell the tenant they declared money they did not."""
    nota(conn, 1, 1790, ambiente="producao")
    nota(conn, 2, 9999, ambiente="homologacao", chave="8" * 50)
    d = ext(conn, ambiente="producao")
    assert d["totais"]["autorizadas"] == 1790
    assert [r["n_dps"] for r in d["declaradas"]] == [1]


def test_a_nota_that_never_reached_sefin_is_not_declared(conn):
    """`status != 'emitted'` is not a document. It belongs in the other half."""
    nota(conn, 1, 1790, status="rejected")
    d = ext(conn)
    assert d["declaradas"] == []
    assert d["totais"]["autorizadas"] == 0


def test_a_cancelled_nota_is_shown_and_subtracted(conn):
    _, a = nota(conn, 1, 1790)
    nota(conn, 2, 1000)
    ledger.record_nota_evento(conn, "producao", a, "cancelamento", motivo="dup")
    conn.commit()
    d = ext(conn)
    t = d["totais"]
    assert (t["autorizadas"], t["canceladas"], t["liquidas"]) == (2790, 1790, 1000)
    marcada = [r for r in d["declaradas"] if r["n_dps"] == 1][0]
    assert marcada["evento"] == "cancelamento"


def test_a_substituted_nota_is_shown_but_not_subtracted(conn):
    """The must-NOT of the declared half: the replacement was issued by hand and
    declares the same money, so subtracting it under-reports (§4.9)."""
    _, a = nota(conn, 1, 1790)
    ledger.record_nota_evento(conn, "producao", a, "substituicao",
                              substituta="9" * 50)
    conn.commit()
    d = ext(conn)
    t = d["totais"]
    assert (t["liquidas"], t["substituidas"]) == (1790, 1790)
    assert d["declaradas"][0]["evento"] == "substituicao"


# --- the undeclared half: money that IS owed ---------------------------------

def test_a_sale_with_no_nota_is_owed(conn):
    venda(conn, "vendtef:1", 1790, "2026-07-14")
    d = ext(conn)
    assert [(r["dia"], r["cents"], r["origem"])
            for r in d["sem_nota"]] == [("2026-07-14", 1790, "lavagem")]
    assert d["devido_cents"] == 1790


def test_a_recharge_with_no_nota_is_owed(conn):
    recarga(conn, "rec:1", 5000, "2026-07-14")
    d = ext(conn)
    assert [r["origem"] for r in d["sem_nota"]] == ["recarga"]
    assert d["devido_cents"] == 5000


def test_a_linked_but_rejected_nota_still_owes_the_money(conn):
    """The §4.2 blind spot, and the reason this half is two lists. Phase 1
    linked the source row, so the sale has vanished from `sem_nota` while the
    money is exactly as undeclared as before."""
    inv, _ = nota(conn, 1, 1790, status="rejected")
    venda(conn, "vendtef:1", 1790, "2026-07-14", invoice_id=inv)
    d = ext(conn)
    assert d["sem_nota"] == []
    assert [(r["n_dps"], r["cents"], r["status"])
            for r in d["nota_falhou"]] == [(1, 1790, "rejected")]
    assert d["devido_cents"] == 1790


def test_both_shapes_add_into_one_amount_owed(conn):
    inv, _ = nota(conn, 1, 1000, status="unknown")
    venda(conn, "vendtef:1", 1000, "2026-07-10", invoice_id=inv)
    venda(conn, "vendtef:2", 700, "2026-07-11")
    recarga(conn, "rec:1", 300, "2026-07-12")
    assert ext(conn)["devido_cents"] == 2000


# --- the undeclared half: money that is NOT owed ------------------------------

def test_an_excluded_sale_is_never_owed(conn):
    """The operator excluded it by hand — the five day-1 PayBlu credits were
    exactly this. Reporting them would ask the tenant to declare money twice."""
    venda(conn, "vendtef:1", 8950, "2026-07-14", excluded=1)
    d = ext(conn)
    assert d["sem_nota"] == []
    assert d["devido_cents"] == 0


def test_an_adopted_sale_is_never_owed(conn):
    venda(conn, "vendtef:1", 1790, "2026-07-14", adopted=1)
    assert ext(conn)["devido_cents"] == 0


def test_a_wallet_wash_is_never_owed(conn):
    """Private Label money entered as a recharge and was invoiced in full there.
    Owing it again would double-declare it."""
    venda(conn, "vendtef:1", 1790, "2026-07-14", brand="Private Label")
    assert ext(conn)["devido_cents"] == 0


def test_an_excluded_recharge_is_never_owed(conn):
    recarga(conn, "rec:1", 5000, "2026-07-14", excluded=1)
    assert ext(conn)["devido_cents"] == 0


def test_a_sale_before_the_cutover_is_never_owed(conn):
    """§3: it was declared by hand. Without this floor the statement reports the
    entire pre-automation backlog as a debt — false, and alarming."""
    venda(conn, "vendtef:1", 1790, "2026-07-05")
    venda(conn, "vendtef:2", 2000, "2026-07-20")
    d = ext(conn, since="2026-07-13")
    assert [r["dia"] for r in d["sem_nota"]] == ["2026-07-20"]
    assert d["devido_cents"] == 2000
    assert d["piso"] == "2026-07-13"
    assert d["cutover_no_mes"] is True


def test_a_cutover_in_an_earlier_month_does_not_clip_this_one(conn):
    venda(conn, "vendtef:1", 1790, "2026-07-02")
    d = ext(conn, since="2026-05-01")
    assert d["devido_cents"] == 1790
    assert d["piso"] == "2026-07-01"
    assert d["cutover_no_mes"] is False


def test_a_properly_emitted_sale_is_not_owed(conn):
    inv, _ = nota(conn, 1, 1790, status="emitted")
    venda(conn, "vendtef:1", 1790, "2026-07-14", invoice_id=inv)
    d = ext(conn)
    assert d["devido_cents"] == 0
    assert d["totais"]["autorizadas"] == 1790


def test_money_owed_outside_the_month_stays_outside(conn):
    venda(conn, "vendtef:1", 1790, "2026-06-30")
    venda(conn, "vendtef:2", 2000, "2026-08-01")
    assert ext(conn)["devido_cents"] == 0


# --- the months on offer -----------------------------------------------------

def test_months_offered_include_one_with_debt_but_no_notas(conn):
    """The month a tenant most needs is the one where nothing was emitted."""
    nota(conn, 1, 1790, created="2026-07-20 10:00:00")
    venda(conn, "vendtef:1", 500, "2026-05-04")
    meses = ledger.meses_com_movimento(conn, "producao")
    assert meses[0] > meses[-1]              # newest first
    assert {"2026-07", "2026-05"} <= set(meses)


# --- the export --------------------------------------------------------------

def _linhas(blob: bytes) -> list[list[str]]:
    texto = blob.decode("utf-8")
    assert texto[0] == "﻿", "Excel needs the BOM to read this as UTF-8"
    return list(csv.reader(io.StringIO(texto[1:]), delimiter=";"))


def test_the_csv_totals_match_the_page(conn, tmp_path):
    """They are one handler for exactly this reason: a spreadsheet that
    disagreed with the page it came from would be found by an accountant months
    later, with no way to tell which number was wrong."""
    cfg = make_cfg(tmp_path)
    _, a = nota(conn, 1, 1790)
    nota(conn, 2, 1000)
    ledger.record_nota_evento(conn, "producao", a, "cancelamento")
    venda(conn, "vendtef:9", 640, "2026-07-14")
    conn.commit()
    d = ext(conn)

    linhas = _linhas(extrato.csv_bytes(d, cfg.cnpj))
    achado = {r[0]: r for r in linhas if r}
    assert achado["Líquido declarado"][2] == "10,00"
    assert achado["Canceladas"][2] == "17,90"
    assert achado["NÃO DECLARADO"][2] == "6,40"

    pagina = extrato.render(cfg, "", d, ["2026-07"])
    assert "10,00" in pagina and "6,40" in pagina


def test_csv_money_carries_no_thousands_separator(conn, tmp_path):
    """A space or a dot inside the number and the sheet takes the cell as text
    — the accountant's SUM is then wrong rather than absent."""
    cfg = make_cfg(tmp_path)
    nota(conn, 1, 1234567)         # R$ 12.345,67
    d = ext(conn)
    linhas = _linhas(extrato.csv_bytes(d, cfg.cnpj))
    valor = [r for r in linhas if r and r[0] == "Líquido declarado"][0][2]
    assert valor == "12345,67"
    # ...while the page, read by a person, keeps the separator.
    assert "12.345,67" in extrato.render(cfg, "", d, [])


def test_a_homologacao_export_says_it_declares_nothing(conn, tmp_path):
    """A franchise tenant lives here for weeks (§4.9). A statement that looks
    real is one they may hand to an accountant."""
    cfg = make_cfg(tmp_path)
    nota(conn, 1, 1790, ambiente="homologacao")
    d = ext(conn, ambiente="homologacao")
    texto = extrato.csv_bytes(d, cfg.cnpj).decode("utf-8")
    assert "HOMOLOGAÇÃO" in texto and "AVISO" in texto
    assert "sem valor fiscal" in extrato.render(cfg, "", d, [])


def test_the_filename_carries_the_cnpj_and_month(conn, tmp_path):
    cfg = make_cfg(tmp_path)
    d = ext(conn)
    nome = extrato.nome_arquivo(d, cfg.cnpj)
    assert nome == "extrato-12345678000195-2026-07.csv"
    # It lands in a Content-Disposition header, so it must not be able to carry
    # a quote or a newline out of this function.
    assert re.fullmatch(r"[A-Za-z0-9.\-]+", nome)


def test_a_description_cannot_inject_markup(conn, tmp_path):
    cfg = make_cfg(tmp_path)
    nota(conn, 1, 1790, kind="<script>alert(1)</script>")
    pagina = extrato.render(cfg, "", ext(conn), [])
    assert "<script>alert(1)</script>" not in pagina
    assert "&lt;script&gt;" in pagina


def test_an_unknown_kind_prints_raw_rather_than_guessing(conn):
    """Same rule as the DANFSe's enum codes: an unfamiliar label gets
    questioned, a wrong-but-plausible one does not."""
    assert extrato._tipo("wash") == "lavagem"
    assert extrato._tipo("algo_novo") == "algo_novo"
