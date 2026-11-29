""""`/termo`" — the tenant's responsibility termo (`admin/termo.py`).

Two properties carry the feature and both are asserted here: that the record is
only ever produced by somebody who proved both factors, and that **nothing
about emission depends on it**. A termo that could stop a laundromat declaring
tax would be a new way for a deployment to go quiet, which is the failure the
checklist exists to prevent, inverted.
"""
from __future__ import annotations

import os

import pytest

from washfiscal.admin import pronto, termo

from .test_admin_auth import get, post, server          # noqa: F401
from .test_aliquota import _next_code, login            # noqa: F401
from .test_core import make_cfg


# --- the record -------------------------------------------------------------

def test_nothing_accepted_is_the_starting_state(tmp_path):
    assert termo.ler(tmp_path) is None
    item = pronto.checklist(make_cfg(tmp_path), None)["itens"]["termo"]
    assert item["ok"] is False
    assert "ainda não aceito" in item["detalhe"]


def test_registering_names_who_and_which_version(tmp_path):
    aceite = termo.registrar(tmp_path, "dona")
    assert aceite.aceito_por == "dona"
    assert aceite.versao == termo.TERMO_VERSAO
    assert termo.ler(tmp_path) == aceite
    if os.name != "nt":   # Windows ACLs are tested in test_segredo
        assert (tmp_path / termo.TERMO_MARKER).stat().st_mode & 0o077 == 0

    item = pronto.checklist(make_cfg(tmp_path), None)["itens"]["termo"]
    assert item["ok"] is True
    assert "dona" in item["detalhe"]


def test_re_accepting_replaces_rather_than_appends(tmp_path):
    """The marker holds the current state of consent; the history is the log."""
    termo.registrar(tmp_path, "dona")
    segundo = termo.registrar(tmp_path, "contador")
    assert termo.ler(tmp_path).aceito_por == "contador" == segundo.aceito_por


# --- the route --------------------------------------------------------------

def test_an_anonymous_visitor_cannot_accept(server, tmp_path):
    """The must-NOT: no session, no record — and nothing readable either."""
    status, _, _ = post(server, "/termo", {"aceite": "1"})
    assert status in (303, 401, 404)
    assert termo.ler(tmp_path) is None
    status, body, _ = get(server, "/termo")
    # urllib follows the 303 to the login page rather than showing the termo
    assert "Registrar o aceite" not in body


def test_a_session_alone_is_not_enough(server, tmp_path):
    """A stolen cookie must not be able to produce a record that a named person
    agreed to something — the same rule as the alíquota (§4.9)."""
    token = login(server)
    status, body, _ = post(server, "/termo",
                           {"aceite": "1", "senha": "", "codigo": ""},
                           headers={"Cookie": f"wf_admin={token}"})
    assert status == 401
    assert "inválido" in body
    assert termo.ler(tmp_path) is None


def test_an_unticked_box_is_refused_before_the_code_is_spent(server, tmp_path):
    """A code is single-use, so refusing after claiming one would make the
    retry wait out the authenticator — on a page whose only job is a tick."""
    token = login(server)
    codigo = _next_code()
    status, body, _ = post(server, "/termo",
                           {"senha": "senha muito comprida", "codigo": codigo},
                           headers={"Cookie": f"wf_admin={token}"})
    assert status == 400
    assert "aceita o termo" in body
    assert termo.ler(tmp_path) is None

    # …and the same code still works, which is the point of checking first.
    status, body, _ = post(server, "/termo",
                           {"aceite": "1", "senha": "senha muito comprida",
                            "codigo": codigo},
                           headers={"Cookie": f"wf_admin={token}"})
    assert status == 200
    assert termo.ler(tmp_path) is not None


def test_both_factors_record_the_acceptance(server, tmp_path):
    token = login(server)
    status, body, _ = post(server, "/termo",
                           {"aceite": "1", "senha": "senha muito comprida",
                            "codigo": _next_code()},
                           headers={"Cookie": f"wf_admin={token}"})
    assert status == 200
    assert "Aceite registrado" in body
    assert termo.ler(tmp_path).aceito_por == "operador"


def test_reading_it_needs_only_the_session(server):
    """A document nobody can re-read without a ceremony is one nobody
    re-reads."""
    token = login(server)
    status, body, _ = get(server, "/termo",
                          headers={"Cookie": f"wf_admin={token}"})
    assert status == 200
    assert "Termo de responsabilidade" in body
    assert "Quem declara" in body


# --- what it must never do --------------------------------------------------

def test_accepting_writes_no_database(server, tmp_path):
    """§4.9: no admin path writes `washfiscal.db`."""
    banco = tmp_path / "washfiscal.db"
    antes = banco.stat().st_mtime_ns if banco.exists() else None
    token = login(server)
    post(server, "/termo",
         {"aceite": "1", "senha": "senha muito comprida",
          "codigo": _next_code()},
         headers={"Cookie": f"wf_admin={token}"})
    depois = banco.stat().st_mtime_ns if banco.exists() else None
    assert depois == antes


@pytest.mark.parametrize("aceito", [True, False])
def test_emission_does_not_depend_on_acceptance(tmp_path, aceito):
    """The whole reason this is a checklist item and nothing else. `ok` is the
    conjunction, so an unaccepted deployment reads as not-ready while every
    other item — and the daemon — carries on unchanged."""
    if aceito:
        termo.registrar(tmp_path, "dona")
    cfg = make_cfg(tmp_path)
    itens = pronto.checklist(cfg, None)["itens"]
    outros = {k: v["ok"] for k, v in itens.items() if k != "termo"}

    outro_dir = tmp_path / "outro"
    outro_dir.mkdir()
    esperado = {k: v["ok"] for k, v in
                pronto.checklist(make_cfg(outro_dir), None)["itens"].items()
                if k != "termo"}
    assert outros == esperado


# --- who the operator is ------------------------------------------------------

def test_the_operator_named_is_the_one_the_deployment_set(tmp_path, monkeypatch):
    """Clauses 6-9 are assertions by the fleet operator, so a deployment that
    has one names them in full, and the code itself names nobody."""
    monkeypatch.setenv(termo.OPERADOR_NOME_ENV, "Fulano De Tal")
    monkeypatch.setenv(termo.OPERADOR_CPF_ENV, "529.982.247-25")
    texto = termo.texto(make_cfg(tmp_path))
    assert texto.count("<strong>Fulano De Tal</strong>, CPF 529.982.247-25") == 3
    assert "servidor administrado por Fulano De Tal, em até" in texto
    assert "quem administra o servidor" not in texto


def test_with_no_operator_set_the_termo_names_nobody(tmp_path, monkeypatch):
    """A self-hosted install has no fleet operator. The clauses must still read
    as sentences, and must not borrow anybody's name or CPF."""
    monkeypatch.delenv(termo.OPERADOR_NOME_ENV, raising=False)
    monkeypatch.delenv(termo.OPERADOR_CPF_ENV, raising=False)
    texto = termo.texto(make_cfg(tmp_path))
    assert "CPF" not in texto.split("<h3>6.")[1]
    assert "administrado por <strong>terceiro</strong>, essa pessoa" in texto
    assert "e <strong>quem administra o servidor</strong> atua como" in texto
    assert "<strong>Quem administra o servidor</strong> não responde" in texto
    assert "servidor administrado por terceiro, em até" in texto
    assert "{" not in texto and "None" not in texto


def test_a_name_alone_is_not_an_identification(tmp_path, monkeypatch):
    """Half an identity is not one: the clauses either name a person in full
    or fall back to the generic wording."""
    monkeypatch.setenv(termo.OPERADOR_NOME_ENV, "Fulano De Tal")
    monkeypatch.delenv(termo.OPERADOR_CPF_ENV, raising=False)
    texto = termo.texto(make_cfg(tmp_path))
    assert "Fulano" not in texto
    assert "quem administra o servidor" in texto
