"""The daily acquirer comparison: what it must count, and what it must not.

This report exists to find money the ERP never recorded, so its only value is
the accuracy of one column. Both directions carry money and both fail quietly:
a total that is too low invents a discrepancy and sends the operator hunting a
charge that is fine, and a total that is too high hides a real one behind a
number that happens to match. The second is the expensive mistake, because the
comparison is the ONLY observer of that gap (§4.6d).
"""
from __future__ import annotations

import pytest

from washfiscal.core import db, ledger


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "washfiscal.db")


def nota(conn, n, cents, *, ambiente="producao", status="emitted"):
    cur = conn.execute(
        "INSERT INTO invoices (ambiente, serie, n_dps, dps_id, kind, descricao, "
        "total_cents, status, chave_acesso) "
        "VALUES (?, '1', ?, ?, 'wash', 'x', ?, ?, ?)",
        (ambiente, n, f"{ambiente}-{n}", cents, status, f"{n:050d}"))
    conn.commit()
    return cur.lastrowid


def venda(conn, key, cents, day, *, brand="Pix", excluded=0, adopted=0,
          ambiente="producao", invoice_id=None):
    conn.execute(
        "INSERT INTO transactions (dedup_key, system, id_transacao, day, "
        "amount_cents, raw, payment_brand, excluded, adopted, ambiente, "
        "invoice_id) VALUES (?, 'vendtef', ?, ?, ?, '{}', ?, ?, ?, ?, ?)",
        (key, abs(hash(key)) % 10**6, day, cents, brand, excluded, adopted,
         ambiente, invoice_id))
    conn.commit()


def recarga(conn, key, cents, day, *, excluded=0, ambiente="producao",
            invoice_id=None):
    conn.execute(
        "INSERT INTO recharge_events (dedup_key, day, amount_cents, customer, "
        "raw, excluded, ambiente, invoice_id) "
        "VALUES (?, ?, ?, 'quem', '{}', ?, ?, ?)",
        (key, day, cents, excluded, ambiente, invoice_id))
    conn.commit()


ZERADO = {"adquirente_cents": 0, "lavagens_cents": 0, "recargas_cents": 0,
          "carteira_cents": 0, "declarado_cents": 0, "lavagens_n": 0,
          "confere": True}


def um_dia(conn, dia="2026-08-24"):
    """A day with nothing left after the filters yields no row at all, which is
    the right answer for a report — there was no movement to show. The tests
    care about the money, so an absent day reads as zeroes here."""
    d = ledger.conferencia_diaria(conn, "producao", dia, dia)
    return d[0] if d else dict(ZERADO)


# --- what the acquirer sees, and must be counted -------------------------

def test_lavagem_de_cartao_conta(conn):
    venda(conn, "vendtef:1", 1790, "2026-08-24", brand="MASTERCARD")
    assert um_dia(conn)["adquirente_cents"] == 1790


def test_recarga_conta_no_adquirente(conn):
    """A totem recharge is card/Pix, so the portal shows it. Leaving it out
    would invent a discrepancy on exactly the days that carry one."""
    recarga(conn, "r:1", 5000, "2026-08-24")
    d = um_dia(conn)
    assert d["recargas_cents"] == 5000
    assert d["adquirente_cents"] == 5000


def test_lavagem_e_recarga_somam(conn):
    venda(conn, "vendtef:1", 1790, "2026-08-24")
    recarga(conn, "r:1", 5000, "2026-08-24")
    assert um_dia(conn)["adquirente_cents"] == 6790


# --- what the acquirer does NOT see, and must never be counted -----------

def test_lavagem_de_carteira_nao_entra(conn):
    """Its money reached the acquirer earlier, as the recharge (§2). Counting
    it here would inflate our side against a portal that never saw it."""
    venda(conn, "vendtef:pl:1", 1790, "2026-08-24", brand="Private Label")
    d = um_dia(conn)
    assert d["adquirente_cents"] == 0
    assert d["carteira_cents"] == 1790, "reported beside it, never inside it"


def test_marca_nula_nao_e_carteira(conn):
    """A NULL brand passes `IS NOT 'Private Label'` — the hazard that dropped
    27 wallet rows in August. Here that direction is the safe one: an unknown
    brand is money we should ask about, not money to hide."""
    venda(conn, "vendtef:1", 1790, "2026-08-24", brand=None)
    assert um_dia(conn)["adquirente_cents"] == 1790


def test_excluido_nao_entra(conn):
    venda(conn, "vendtef:1", 1790, "2026-08-24", excluded=1)
    recarga(conn, "r:1", 5000, "2026-08-24", excluded=1)
    assert um_dia(conn)["adquirente_cents"] == 0


def test_adotado_nao_entra(conn):
    venda(conn, "vendtef:1", 1790, "2026-08-24", adopted=1)
    assert um_dia(conn)["adquirente_cents"] == 0


def test_homologacao_nao_entra(conn):
    """§4.2c: sales READ in homologação are not this install's money."""
    venda(conn, "vendtef:1", 1790, "2026-08-24", ambiente="homologacao")
    recarga(conn, "r:1", 5000, "2026-08-24", ambiente="homologacao")
    assert um_dia(conn)["adquirente_cents"] == 0


def test_predicados_batem_com_pending_emission(conn):
    """The comparison must select the same washes the emitter would owe a nota
    for, or it disagrees with our own books instead of with the acquirer."""
    venda(conn, "vendtef:ok", 1790, "2026-08-24")
    venda(conn, "vendtef:pl", 1790, "2026-08-24", brand="Private Label")
    venda(conn, "vendtef:ex", 1790, "2026-08-24", excluded=1)
    venda(conn, "vendtef:ad", 1790, "2026-08-24", adopted=1)
    venda(conn, "vendtef:ho", 1790, "2026-08-24", ambiente="homologacao")
    pend = sum(r["amount_cents"] for r in
               ledger.pending_emission(conn, day="2026-08-24"))
    assert um_dia(conn)["lavagens_cents"] == pend == 1790


# --- the declared column, and the mismatch flag --------------------------

def test_declarado_segue_o_dia_da_venda(conn):
    inv = nota(conn, 790, 1790)
    venda(conn, "vendtef:1", 1790, "2026-08-24", invoice_id=inv)
    d = um_dia(conn)
    assert d["declarado_cents"] == 1790
    assert d["confere"] is True


def test_nota_nao_emitida_nao_conta_como_declarada(conn):
    inv = nota(conn, 790, 1790, status="rejected")
    venda(conn, "vendtef:1", 1790, "2026-08-24", invoice_id=inv)
    d = um_dia(conn)
    assert d["declarado_cents"] == 0
    assert d["confere"] is False


def test_nota_de_outro_ambiente_nao_conta(conn):
    inv = nota(conn, 5, 1790, ambiente="homologacao")
    venda(conn, "vendtef:1", 1790, "2026-08-24", invoice_id=inv)
    assert um_dia(conn)["declarado_cents"] == 0


def test_recarga_declarada_entra_no_declarado(conn):
    inv = nota(conn, 785, 5000)
    recarga(conn, "r:1", 5000, "2026-08-24", invoice_id=inv)
    d = um_dia(conn)
    assert d["declarado_cents"] == 5000 and d["confere"] is True


# --- the shape of the window ---------------------------------------------

def test_agrupa_por_dia_e_ordena(conn):
    venda(conn, "vendtef:1", 1790, "2026-08-24")
    venda(conn, "vendtef:2", 1790, "2026-08-24")
    venda(conn, "vendtef:3", 1790, "2026-08-26")
    dias = ledger.conferencia_diaria(conn, "producao", "2026-08-01",
                                     "2026-08-31")
    assert [d["dia"] for d in dias] == ["2026-08-24", "2026-08-26"]
    assert dias[0]["adquirente_cents"] == 3580
    assert dias[0]["lavagens_n"] == 2


def test_janela_exclui_fora(conn):
    venda(conn, "vendtef:1", 1790, "2026-07-31")
    venda(conn, "vendtef:2", 1790, "2026-09-01")
    assert ledger.conferencia_diaria(conn, "producao", "2026-08-01",
                                     "2026-08-31") == []


def test_o_caso_de_24_08(conn):
    """The day that started this: 16 washes plus one R$50 recharge is R$336,40
    on our side, against R$354,30 at the acquirer. The report's job is to make
    those two numbers sit next to each other, not to explain the difference."""
    for i in range(16):
        venda(conn, f"vendtef:{i}", 1790, "2026-08-24")
    recarga(conn, "r:1", 5000, "2026-08-24")
    venda(conn, "vendtef:pl:1", 1790, "2026-08-24", brand="Private Label")
    venda(conn, "vendtef:pl:2", 1790, "2026-08-24", brand="Private Label")
    d = um_dia(conn)
    assert d["adquirente_cents"] == 33640
    assert d["carteira_cents"] == 3580


# --- the structural guarantee --------------------------------------------

def test_conferencia_nunca_emite():
    """Held the same way `saldo` and `ancora` are: this is a detector, and the
    difference it reports is a question for a person."""
    import inspect

    fonte = inspect.getsource(ledger.conferencia_diaria)
    corpo = fonte.split('"""')[-1]      # past the docstring, which explains it
    for proibido in ("INSERT", "UPDATE", "DELETE", "commit", "emit_"):
        assert proibido not in corpo, f"conferencia must not {proibido}"


def test_o_cli_monta(monkeypatch, capsys):
    """The whole subcommand parser builds and `conferencia` is in it.

    This exists because the suite passed green while `washfiscal conferencia`
    crashed on every invocation: a `from .core import ledger` inside `main()`
    made the name local for the entire function, and an earlier line that had
    always read the module-level import started raising `UnboundLocalError`.
    Nothing that tests modules directly can see that — only building the parser
    can. It is one import away from happening again to the next subcommand.
    """
    import sys

    import pytest as _pytest

    from washfiscal import __main__ as cli

    monkeypatch.setattr(sys, "argv", ["washfiscal", "conferencia", "--help"])
    with _pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 0
    assert "--mes" in capsys.readouterr().out


# --- the panel page ------------------------------------------------------

def _pagina(conn, tmp_path, mes="2026-08"):
    from washfiscal.admin import conferencia as pag
    from washfiscal.admin.audit_view import CSS

    from .test_core import make_cfg
    cfg = make_cfg(tmp_path)
    inicio, fim = ledger._mes_bounds(mes)
    dias = ledger.conferencia_diaria(conn, "producao", inicio, fim)
    return pag.render(cfg, CSS, dias, mes, [mes]), dias


def test_a_pagina_mostra_a_coluna_do_adquirente(conn, tmp_path):
    """Built as the real 24/08 was — 16 washes and one R$50 recharge — so the
    number the page must show is the number the operator diffed by hand."""
    for i in range(16):
        venda(conn, f"vendtef:{i}", 1790, "2026-08-24")
    recarga(conn, "r:1", 5000, "2026-08-24")
    html, _ = _pagina(conn, tmp_path)
    assert "336,40" in html, "the one column both sides can see"
    assert "no adquirente" in html


def test_a_pagina_diz_para_nao_somar_a_carteira(conn, tmp_path):
    """The asymmetry is the trap: someone reconciling by eye will add every
    column they see unless the page tells them not to."""
    venda(conn, "vendtef:pl", 1790, "2026-08-24", brand="Private Label")
    html, _ = _pagina(conn, tmp_path)
    assert "não entra nessa soma" in html


def test_a_pagina_nunca_diz_que_o_mes_esta_conferido(conn, tmp_path):
    """A clean page here means nothing until a human has read the acquirer's.
    Claiming otherwise would make the one page built to be disagreed with
    sound like a verdict."""
    venda(conn, "vendtef:1", 1790, "2026-08-24")
    html, _ = _pagina(conn, tmp_path)
    for mentira in ("conferido", "tudo certo", "sem divergência",
                    "nenhuma divergência"):
        assert mentira not in html.lower()


def test_o_csv_traz_as_mesmas_somas_da_pagina(conn, tmp_path):
    """They must never disagree: a spreadsheet that totalled differently from
    the page it came from is found months later with no way to tell which was
    right (the rule `extrato` already follows)."""
    from washfiscal.admin import conferencia as pag
    venda(conn, "vendtef:1", 1790, "2026-08-24")
    recarga(conn, "r:1", 5000, "2026-08-24")
    venda(conn, "vendtef:2", 1790, "2026-08-26")
    html, dias = _pagina(conn, tmp_path)
    csv_txt = pag.csv_bytes(dias, "2026-08", "12345678000195").decode("utf-8")
    assert "85,80" in csv_txt and "85,80" in html, "same total, both surfaces"
    assert csv_txt.count(";") >= 6 and "﻿" == csv_txt[0]


def test_a_rota_esta_ligada_e_a_pagina_e_linkada():
    """A page nobody can reach is not a routine. Both halves are asserted
    because they fail independently and neither is visible from the other."""
    import inspect

    from washfiscal.admin import audit_view, casca

    fonte = inspect.getsource(audit_view)
    assert '"/conferencia", "/conferencia.csv"' in fonte, "route not wired"
    # Linked from the menu every logged-in page wears (0.1.5).
    assert 'href="/conferencia"' in casca.menu("/vendas", "x"), \
        "page not linked from the panel"
