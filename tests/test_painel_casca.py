"""The 0.1.5 panel: one frame on every page, and Início (plano-0.1.5 §2.2).

What a page *says* is tested where it always was (test_audit_view keeps the
old first page, now `/saude`). These are about the frame and the new page:
every logged-in page wears the menu and the ambiente strip, the anonymous
pages wear neither, the company's colours reach the panel without ever
replacing a warning colour, and Início never claims what is not true.
"""
from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime

import pytest

from washfiscal import explicacoes, perfil
from washfiscal.admin import audit_view, auth, casca, inicio
from washfiscal.admin import importar
from washfiscal.core import db

from .test_admin_auth import SECRET, get, post, server  # noqa: F401 - fixture
from .test_core import make_cfg

PAGINAS = ("/", "/vendas", "/pendencias", "/saude", "/ajuda", "/extrato",
           "/conferencia", "/retidas", "/identificar", "/cancelar",
           "/configuracao", "/credenciais", "/certificado", "/aliquota",
           "/emissao", "/comecar", "/termo")


def _entrar(base) -> str:
    _, _, resp = post(base, "/entrar", {
        "usuario": "operador", "senha": "senha muito comprida",
        "codigo": auth.totp_now(SECRET)})
    return resp.headers["Set-Cookie"].split("=", 1)[1].split(";")[0]


@pytest.mark.parametrize("pagina", PAGINAS)
def test_every_logged_in_page_wears_the_menu_and_the_strip(server, pagina):
    token = _entrar(server)
    status, body, _ = get(server, pagina, token=token)
    assert status == 200, body[:300]
    assert body.count('<nav class="menu"') == 1
    assert body.count('<div class="faixa') == 1
    assert "HOMOLOGAÇÃO" in body           # make_cfg is homologação
    # The open section is marked, so the owner sees where they are.
    assert 'class="on" aria-current="page"' in body


@pytest.mark.parametrize("pagina", ("/entrar",))
def test_the_anonymous_pages_say_neither_ambiente_nor_whose(server, pagina):
    _, body, _ = get(server, pagina)
    texto = re.sub(r"<style>.*?</style>", "", body, flags=re.S)
    assert '<nav class="menu"' not in texto
    assert "faixa" not in texto and "HOMOLOGA" not in texto


def test_the_font_is_served_and_allowed(server):
    import urllib.request
    resp = urllib.request.urlopen(server + "/fonte")
    assert resp.status == 200 and resp.headers["Content-Type"] == "font/woff2"
    assert resp.read()[:4] == b"wOF2"
    _, _, resp = get(server, "/entrar")
    assert "font-src 'self'" in resp.headers["Content-Security-Policy"]
    # Still no script beyond the pinned one, still nothing from outside.
    assert "unsafe-inline" not in resp.headers["Content-Security-Policy"].split(
        "script-src")[1].split(";")[0]


def test_the_companys_colours_dress_the_panel(tmp_path, monkeypatch):
    monkeypatch.setenv("WASHFISCAL_COR_PRIMARIA", "#041e52")
    cfg = make_cfg(tmp_path)
    pagina = casca.vestir("<html><head></head><body><main>x</main></body></html>",
                          cfg, "/")
    assert "--cor-primaria: #041e52" in pagina


def test_the_strip_never_takes_the_themes_colours():
    """A red brand must not make "sem valor fiscal" look like decoration
    (§4.7): the strip's rules carry literal colours, never a theme variable."""
    for regra in re.findall(r"\.faixa[^{]*\{[^}]*\}", casca.CSS):
        assert "var(" not in regra, regra


def test_a_menu_link_for_every_page_that_exists(server):
    """On the box and the VPS the AutoNF-only pages are neither linked nor
    served (`casca.SO_LOCAIS`, `auth.painel_local`)."""
    token = _entrar(server)
    for _rotulo, href, _caminhos, sub in casca.SECOES:
        for h in (href, *(h for _r, h in sub)):
            status, _, _ = get(server, h, token=token)
            assert status == (404 if h in casca.SO_LOCAIS else 200), h
    _, corpo, _ = get(server, "/configuracao", token=token)
    assert not any(f'href="{h}"' in corpo for h in casca.SO_LOCAIS)


# --- Início ------------------------------------------------------------------

def _dados(tmp_path, ambiente="producao", **muda):
    conn = db.connect(tmp_path / "washfiscal.db")
    cfg = replace(make_cfg(tmp_path), ambiente=ambiente)
    d = audit_view.collect(conn, cfg, 7)
    d.update(cert_days=200, ingest_age=30, aliquota=None, pronto=None,
             sem_segundo_fator=False)
    d.update(muda)
    return d


def _inicio(d):
    return inicio.render(d, audit_view.CSS, 30, 7, 900,
                         agora=datetime(2026, 12, 7, 9, 0))


def test_all_well_in_producao_says_so_and_asks_nothing(tmp_path):
    pagina = _inicio(_dados(tmp_path))
    assert "Tudo certo. Toda venda de hoje já tem nota." in pagina
    assert "Nada pendente." in pagina
    assert "Bom dia" in pagina and "Segunda-feira, 7 de dezembro" in pagina


def test_homologacao_never_claims_a_nota(tmp_path):
    """Nothing is emitted outside produção (§4.2c)."""
    pagina = _inicio(_dados(tmp_path, ambiente="homologacao"))
    assert "Toda venda de hoje já tem nota" not in pagina
    assert "não emite nenhuma nota" in pagina


def test_the_month_is_three_lines_never_one_number(tmp_path):
    pagina = _inicio(_dados(tmp_path))
    for linha in ("Autorizadas (", "Canceladas (", "Declarado no mês"):
        assert linha in pagina


def test_cycles_are_called_cycles(tmp_path):
    pagina = _inicio(_dados(tmp_path))
    assert ">Ciclos<" in pagina and "lavagens e secagens" in pagina


@pytest.mark.parametrize("muda,frase,destino", [
    ({"retidas": 3}, "3 venda(s) esperando sua conferência", "/retidas"),
    ({"cert_days": 12}, "vence em 12 dias", "/certificado"),
    ({"cert_days": None}, "Nenhum certificado", "/certificado"),
    ({"ingest_age": 5000}, "parou de receber as vendas", "/saude"),
    ({"ingest_age": None}, "ainda não leu nenhuma venda", "/saude"),
    ({"aliquota": {"valor": "6.00", "stale": True}}, "Confirme a alíquota",
     "/aliquota"),
    ({"sem_segundo_fator": True}, "Ative o autenticador", "/comecar"),
    ({"suspeitas": [{"n_dps": 1}]}, "em duplicidade", "/saude"),
])
def test_each_thing_that_needs_the_owner_has_one_button(tmp_path, muda, frase,
                                                        destino):
    pagina = _inicio(_dados(tmp_path, **muda))
    assert frase in pagina
    assert "precisa" in pagina.split("</b>")[0] or "precisam" in pagina
    assert f'href="{destino}"' in pagina
    assert "Nada pendente." not in pagina


def test_an_unemitted_sale_from_an_earlier_day_is_a_task_in_producao(tmp_path):
    d = _dados(tmp_path)
    ontem = d["rows"][1]["day"]
    d["pendencias"] = [{"day": ontem, "kind": "lavagem", "key": "k",
                        "cents": 1790, "status": "sem nota"}]
    pagina = _inicio(d)
    assert "1 venda(s) de dias anteriores sem nota" in pagina
    assert "R$ 17,90" in pagina


def test_todays_sale_on_its_way_is_not_a_task(tmp_path):
    d = _dados(tmp_path)
    d["pendencias"] = [{"day": d["rows"][0]["day"], "kind": "lavagem",
                        "key": "k", "cents": 1790, "status": "sem nota"}]
    pagina = _inicio(d)
    assert "a caminho da nota" in pagina and "Nada pendente." in pagina


def test_inicio_never_writes_the_database(tmp_path):
    db.connect(tmp_path / "washfiscal.db").close()
    import sqlite3
    ro = sqlite3.connect(f"file:{tmp_path / 'washfiscal.db'}?mode=ro", uri=True)
    ro.row_factory = sqlite3.Row
    cfg = make_cfg(tmp_path)
    d = audit_view.collect(ro, cfg, 30)          # must not raise
    _inicio(d)
    inicio.render_pendencias(d, audit_view.CSS)


# --- the explanations ------------------------------------------------------

def test_every_fiscal_field_the_wizard_asks_has_an_explanation():
    nomes = set(dict(importar.CAMPOS)) | {"descricao_servico",
                                          "descricao_recarga"}
    nomes &= {c.nome for c in perfil.FISCAL.campos}
    faltando = {n for n in nomes | {"aliquota_sn", "serie"}
                if explicacoes.de(n) is None}
    assert not faltando


def test_each_explanation_has_its_four_parts_and_no_em_dash():
    for nome, e in explicacoes.EXPLICACOES.items():
        for parte in ("titulo", "o_que_e", "onde_achar", "comum", "se_errado"):
            assert e[parte].strip(), (nome, parte)
        assert "—" not in "".join(e.values()), nome


def test_a_draft_says_it_is_a_draft_wherever_it_is_shown():
    assert explicacoes.RASCUNHO
    assert "Rascunho" in explicacoes.texto("reg_ap_trib_sn")
    pagina = inicio.render_ajuda(audit_view.CSS,
                                 list(explicacoes.EXPLICACOES.items()))
    assert "Rascunho, a confirmar com o contador" in pagina
    for e in explicacoes.EXPLICACOES.values():
        assert e["titulo"] in pagina


@pytest.mark.parametrize("pagina", ("/saude", "/extrato", "/conferencia",
                                    "/emissao", "/configuracao"))
def test_the_ambiente_is_said_once_per_page(server, pagina):
    """The strip says it; the page's own box would only repeat it."""
    token = _entrar(server)
    _, body, _ = get(server, pagina, token=token)
    texto = re.sub(r"<style>.*?</style>", "", body, flags=re.S)
    assert texto.count("HOMOLOGAÇÃO") == 1, pagina


def test_a_box_that_says_more_than_the_strip_is_kept(tmp_path):
    cfg = replace(make_cfg(tmp_path), ambiente="producao")
    pagina = ('<html><head></head><body><main>'
              '<div class="amb producao manter">PRODUÇÃO — o que for salvo '
              'aqui vale</div><div class="amb producao">PRODUÇÃO — repete'
              '</div></main></body></html>')
    out = casca.vestir(pagina, cfg, "/configuracao")
    assert "o que for salvo aqui vale" in out
    assert "PRODUÇÃO — repete" not in out


def test_the_panel_writes_numbers_as_a_person_reads_them():
    from washfiscal.admin import formato
    assert formato.data("2026-12-09") == "09/12/2026"
    assert formato.data("2026-12-09 18:30:00") == "09/12/2026"
    assert formato.data("") == ""
    assert formato.documento("12345678000195") == "12.345.678/0001-95"
    assert formato.percentual("6.00") == "6,00%"
    assert audit_view.brl(1234567) == "12.345,67"
    assert formato.plural(1, "item pendente", "itens pendentes") == "1 item pendente"
