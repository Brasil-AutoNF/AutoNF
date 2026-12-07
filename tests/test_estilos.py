"""Every class a page uses has a rule on that page (`admin/formulario.py`).

The defect this generalises, found on the pilot 2026-08-19: `/credenciais` was
written against `.campo`, `.bloco`, `.dupla`, `.acoes`, `.prim` and `.opt`, and
included none of them. **Nothing failed** — an unknown class is not an error in
CSS — so the page shipped with every input, block and button unstyled. On a
desktop that reads as plain; on a phone it is the difference between a form and
a mess, and it is also why the *"already stored"* marker sat flush against its
label and was reported as the single word "Senha VendPagodefinido".

A page cannot be checked by looking at it, because the failure is silent and
looks like a design choice. So it is checked here, for every page, by taking
the classes the HTML actually emits and asking whether the page's own `<style>`
says anything about them.
"""
from __future__ import annotations

import pathlib
import re

import pytest

from washfiscal.admin import (audit_view, configuracao, credenciais, inscricao,
                              nota_preview, solicitar, termo)
from washfiscal.config import aliquota_estado

from .test_core import make_cfg

# Emitted by the script at runtime rather than by the renderer, so it is not in
# the HTML this test reads and would otherwise look like a rule with no user.
DINAMICAS = {"testando"}


def _paginas(cfg) -> dict[str, str]:
    return {
        "/credenciais": credenciais.render(
            cfg, audit_view.CSS, credenciais.valores_atuais(cfg)),
        "/configuracao": configuracao.render(
            cfg, audit_view.CSS, configuracao.valores_atuais(cfg)),
        "/emissao": nota_preview.render(cfg, audit_view.CSS),
        "/aliquota": audit_view.render_aliquota(cfg, aliquota_estado(cfg)),
        "/certificado": audit_view.render_certificado(
            cfg, {"cert_days": 90, "cert_titular": "x",
                  "cert_expira": "2027-08-05", "janela": 0}),
        "/termo": termo.render_pagina(audit_view.CSS, cfg, None),
        "/identificar": solicitar.render_identificar(cfg),
        "/cancelar": solicitar.render_cancelar(cfg),
        "/entrar": audit_view.render_login(),
        "/inscrever": inscricao.render_inicio(audit_view.CSS),
        "/inscrever/termo": inscricao.render_termo(audit_view.CSS, cfg, "x"),
    }


@pytest.fixture
def cfg(tmp_path):
    """With a secret stored, so the "já guardada" marker actually renders —
    the state the original report came from, and the one a fixture with an
    empty deployment silently skips."""
    c = make_cfg(tmp_path)
    credenciais.salvar(c, {"vendpago_username": "u",
                           "vendpago_password": "p"}, "teste")
    return c


def _sem_regra(pagina: str) -> list[str]:
    estilo = " ".join(re.findall(r"<style>(.*?)</style>", pagina, re.S))
    usadas: set[str] = set()
    for m in re.findall(r'class="([^"]+)"', pagina):
        usadas.update(m.split())
    return sorted(c for c in usadas - DINAMICAS if f".{c}" not in estilo)


def test_no_page_ships_a_class_it_never_styles(cfg):
    faltando = {rota: _sem_regra(p) for rota, p in _paginas(cfg).items()}
    assert not {r: c for r, c in faltando.items() if c}


def test_the_shared_form_sheet_reaches_both_pages_that_use_it(cfg):
    """`/credenciais` and `/configuracao` are written against the same classes,
    and only one of them used to include them."""
    from washfiscal.admin import formulario
    for rota in ("/credenciais", "/configuracao"):
        pagina = _paginas(cfg)[rota]
        assert ".campo input" in pagina, rota
        assert formulario.CSS.strip().splitlines()[0] in pagina, rota


def test_the_form_sheet_has_one_home(cfg):
    """A second copy is how the two drift apart, which is the failure one step
    removed: both pages styled, differently."""
    raiz = pathlib.Path(credenciais.__file__).parent
    donos = [p.name for p in raiz.glob("*.py")
             if ".campo input,.campo select{" in p.read_text(encoding="utf-8")]
    assert donos == ["formulario.py"], donos


def test_every_page_answers_a_phone(cfg):
    """The panel is the tenant's whole view of the deployment and the surface
    most likely to be opened on a phone, so the breakpoint lives in the base
    stylesheet rather than on the three pages that needed it first."""
    for rota, pagina in _paginas(cfg).items():
        assert "@media (max-width: 34rem)" in pagina, rota


def test_nothing_is_hidden_on_a_phone(cfg):
    """Only spacing and type scale change. A checklist item a tenant cannot see
    is a step they will not take, so `display:none` is not how this narrows."""
    for rota, pagina in _paginas(cfg).items():
        estreito = "".join(
            re.findall(r"@media \(max-width: 34rem\)\{(.*?)\n\}",
                       pagina, re.S))
        assert "display:none" not in estreito.replace(" ", ""), rota


def test_the_new_panel_pages_and_their_frame_style_every_class(cfg):
    """The 0.1.5 pages (admin/inicio.py) and the frame `casca.vestir` puts
    around every page, checked the same way: as the browser receives them."""
    import sqlite3
    from datetime import datetime

    from washfiscal import explicacoes
    from washfiscal.admin import casca, inicio
    from washfiscal.core import db

    db.connect(cfg.data_dir / "washfiscal.db").close()
    ro = sqlite3.connect(f"file:{cfg.data_dir / 'washfiscal.db'}?mode=ro",
                         uri=True)
    ro.row_factory = sqlite3.Row
    d = audit_view.collect(ro, cfg, 30)
    d.update(retidas=2, cert_days=5, ingest_age=None,
             suspeitas=[{"n_dps": 1}], sem_segundo_fator=True)
    css = audit_view.CSS
    paginas = {
        "/": inicio.render(d, css, 30, 7, 900, agora=datetime(2026, 12, 7, 15)),
        "/pendencias": inicio.render_pendencias(d, css),
        "/vendas": inicio.render_vendas(
            d, css, audit_view._day_table(d), audit_view._pendencias(d),
            '<a class="on" href="?dias=7">7 dias</a>', audit_view._money(d)),
        "/ajuda": inicio.render_ajuda(css,
                                      list(explicacoes.EXPLICACOES.items())),
    }
    for rota, p in list(paginas.items()) + list(_paginas(cfg).items()):
        vestida = casca.vestir(p, cfg, rota, pendentes=2)
        assert not _sem_regra(vestida), (rota, _sem_regra(vestida))
