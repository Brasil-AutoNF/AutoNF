"""No panel form may ask a password-only tenant for a code (`auth.sem_segundo_fator`).

The defect this pins was not cosmetic and was found on the pilot. Homologação
lets a tenant defer the authenticator, and `/inscrever` offers exactly that.
Every confirmation form on the panel then rendered a *código do aplicativo*
field anyway — including `/credenciais`, the step that connects the sales feed
and therefore the step that makes a homologação deployment do anything at all.
The save had worked on the password alone the whole time; the tenant could not
know that, and read the field as a wall on the one page they had to get past.

Two halves, both asserted here:

- **the field is gone** wherever no authenticator is enrolled, and
- **the check is unchanged** — `Credentials.check` branches on whether a secret
  is enrolled, never on whether a code was submitted (§4.9), so a deployment
  that *does* have one is unaffected no matter what the form shows.
"""
from __future__ import annotations

import pytest

from washfiscal.admin import (audit_view, auth, configuracao, credenciais,
                              solicitar, termo)
from washfiscal.config import aliquota_estado

from .test_core import make_cfg

SENHA = "uma senha bem comprida"


@pytest.fixture
def so_senha(tmp_path, monkeypatch):
    """A login exactly as `/inscrever` writes it when the tenant defers."""
    for v in ("WASHFISCAL_ADMIN_USER", "WASHFISCAL_ADMIN_PASSWORD_HASH",
              "WASHFISCAL_ADMIN_TOTP_SECRET"):
        monkeypatch.delenv(v, raising=False)
    from washfiscal.admin import inscricao
    d = tmp_path / "so-senha"
    d.mkdir()
    inscricao.gravar(d, "dona", auth.hash_password(SENHA), None)
    return make_cfg(d)


@pytest.fixture
def com_fator(tmp_path, monkeypatch):
    from .test_admin_auth import SECRET
    for v in ("WASHFISCAL_ADMIN_USER", "WASHFISCAL_ADMIN_PASSWORD_HASH",
              "WASHFISCAL_ADMIN_TOTP_SECRET"):
        monkeypatch.delenv(v, raising=False)
    from washfiscal.admin import inscricao
    d = tmp_path / "com-fator"
    d.mkdir()
    inscricao.gravar(d, "dona", auth.hash_password(SENHA), SECRET)
    return make_cfg(d)


def _paginas(cfg) -> dict[str, str]:
    """Every panel form that asks to be confirmed."""
    return {
        "/credenciais": credenciais.render(
            cfg, audit_view.CSS, credenciais.valores_atuais(cfg)),
        "/configuracao": configuracao.render(
            cfg, audit_view.CSS, configuracao.valores_atuais(cfg)),
        "/aliquota": audit_view.render_aliquota(cfg, aliquota_estado(cfg)),
        "/certificado": audit_view.render_certificado(
            cfg, {"cert_days": 90, "cert_titular": "x",
                  "cert_expira": "2027-08-05", "janela": 0}),
        "/termo": termo.render_pagina(audit_view.CSS, cfg, None),
        "/identificar": solicitar.render_identificar(cfg),
        "/cancelar": solicitar.render_cancelar(cfg),
    }


def test_no_form_asks_for_a_code_nobody_can_produce(so_senha):
    for rota, pagina in _paginas(so_senha).items():
        assert 'name="codigo"' not in pagina, rota
        # …and each one says why, rather than silently dropping a field the
        # tenant may have been told to expect.
        assert "não tem aplicativo autenticador" in pagina, rota
        assert 'name="senha"' in pagina, rota


def test_every_form_still_asks_where_a_factor_exists(com_fator):
    """The must-NOT: hiding the field must be keyed on the enrolled secret, not
    on anything the visitor controls."""
    for rota, pagina in _paginas(com_fator).items():
        assert 'name="codigo"' in pagina, rota
        assert "não tem aplicativo autenticador" not in pagina, rota


def test_the_check_ignores_the_form_either_way(so_senha, com_fator):
    """Rendering and checking are decided separately on purpose, so this is
    where they are held together: an omitted code must not become a way past an
    authenticator that exists."""
    sem = auth.Credentials.load(so_senha.data_dir)
    assert sem.check("dona", SENHA, "") == auth.SEM_SEGUNDO_FATOR
    assert sem.check("dona", "errada", "") is None

    com = auth.Credentials.load(com_fator.data_dir)
    assert com.check("dona", SENHA, "") is None          # the guard
    assert com.check("dona", SENHA, "000000") is None


def test_the_feed_page_is_the_one_this_was_found_on(so_senha):
    """Named separately because it is the step whose blockage has a cost: no
    VendPago credentials means no sales read, nothing on the client portal and
    no nota emitted."""
    pagina = credenciais.render(so_senha, audit_view.CSS,
                                credenciais.valores_atuais(so_senha))
    assert 'name="codigo"' not in pagina
    assert "vendpago_username" in pagina
    assert "Testar conexão" in pagina
