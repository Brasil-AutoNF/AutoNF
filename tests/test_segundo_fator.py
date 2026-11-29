"""Optional 2FA, gated by ambiente (`auth.exige_segundo_fator`).

Enrolling an authenticator used to be the *first* step of onboarding: the
fleet operator ran `admin-senha`, and a base32 seed had to travel from their
terminal to the tenant's phone before the panel would serve at all — the
hardest step, demanded of a deployment that at that moment holds nothing.

So the second factor became optional where there is nothing to steal and
mandatory where there is. Three things carry that, and each is tested here:

- **produção refuses to serve the panel** on a password alone — and refuses
  *only* the panel, never emission;
- the checklist keeps saying so from day one, in both ambientes;
- the banner is shown to someone already logged in and **never** to an
  anonymous visitor, who must not learn that this deployment is one factor
  away.
"""
from __future__ import annotations

from dataclasses import replace

import pytest

from washfiscal import __main__ as cli
from washfiscal.admin import audit_view, auth, pronto
from washfiscal.core import db

from .test_core import make_cfg

SENHA = "senha muito comprida"
SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"


@pytest.fixture
def env(monkeypatch):
    """Set the login env vars; `totp=None` means no second factor enrolled."""
    def _set(totp: str | None = SECRET, senha: str | None = SENHA):
        monkeypatch.setenv("WASHFISCAL_ADMIN_USER", "operador")
        if senha is None:
            monkeypatch.delenv("WASHFISCAL_ADMIN_PASSWORD_HASH", raising=False)
        else:
            monkeypatch.setenv("WASHFISCAL_ADMIN_PASSWORD_HASH",
                               auth.hash_password(senha))
        if totp is None:
            monkeypatch.setenv("WASHFISCAL_ADMIN_TOTP_SECRET", "")
        else:
            monkeypatch.setenv("WASHFISCAL_ADMIN_TOTP_SECRET", totp)
    return _set


@pytest.fixture
def cfg(tmp_path):
    audit_view._cert_cache.clear()
    return make_cfg(tmp_path)


# --- the produção gate ------------------------------------------------------

def _audit_serve(cfg, monkeypatch, sem_login=False):
    """Run the `audit-serve` branch, recording whether the server ever started."""
    started = []
    monkeypatch.setattr(audit_view, "serve",
                        lambda *a, **kw: started.append(a))
    args = type("A", (), {"command": "audit-serve", "host": "0.0.0.0",
                          "port": 8393, "sem_login": sem_login})()
    rc = cli._serve_audit(cfg, args)
    return rc, started


def test_producao_refuses_to_serve_the_panel_on_a_password_alone(
        cfg, env, monkeypatch, capsys):
    env(totp=None)
    rc, started = _audit_serve(replace(cfg, ambiente="producao"), monkeypatch)
    assert rc == 2
    assert started == []                      # nothing was ever bound
    saida = capsys.readouterr().err
    assert "segundo fator" in saida
    # The refusal must say what it did NOT stop, or the operator reads a dead
    # panel as a dead deployment and starts pulling on the emission path.
    assert "emissão NÃO foi afetada" in saida


def test_homologacao_serves_the_panel_on_a_password_alone(
        cfg, env, monkeypatch):
    """The friction this whole change exists to remove."""
    env(totp=None)
    rc, started = _audit_serve(replace(cfg, ambiente="homologacao"), monkeypatch)
    assert rc == 0
    assert started


def test_producao_serves_once_the_authenticator_is_enrolled(
        cfg, env, monkeypatch):
    env(totp=SECRET)
    rc, started = _audit_serve(replace(cfg, ambiente="producao"), monkeypatch)
    assert rc == 0
    assert started


def test_a_deployment_with_no_login_at_all_is_not_the_gate_s_business(
        cfg, env, monkeypatch):
    """No password means no login to serve; that is `run.sh`'s check and the
    unconfigured path, not a second-factor refusal — and it must not produce
    the produção error, which would send the operator hunting for an
    authenticator they never needed."""
    env(totp=None, senha=None)
    rc, _ = _audit_serve(replace(cfg, ambiente="producao"), monkeypatch)
    assert rc == 0


# --- the checklist item -----------------------------------------------------

def test_the_checklist_flags_a_password_only_login_in_both_ambientes(cfg, env):
    env(totp=None)
    conn = db.connect(cfg.data_dir / "washfiscal.db")

    homolog = pronto.checklist(replace(cfg, ambiente="homologacao"),
                               conn)["itens"]["login"]
    assert homolog["ok"] is False
    assert "apenas senha" in homolog["detalhe"]
    assert "antes de ir para produção" in homolog["detalhe"]

    prod = pronto.checklist(replace(cfg, ambiente="producao"),
                            conn)["itens"]["login"]
    assert prod["ok"] is False
    assert "não abre sem o aplicativo autenticador" in prod["detalhe"]


def test_the_checklist_passes_once_both_factors_are_set(cfg, env):
    env(totp=SECRET)
    conn = db.connect(cfg.data_dir / "washfiscal.db")
    item = pronto.checklist(cfg, conn)["itens"]["login"]
    assert item["ok"] is True
    assert "autenticador" in item["detalhe"]


def test_password_only_keeps_the_deployment_from_reading_as_ready(cfg, env):
    """`ok` is the conjunction, so this alone holds the /comecar banner up."""
    env(totp=None)
    conn = db.connect(cfg.data_dir / "washfiscal.db")
    assert pronto.checklist(cfg, conn)["ok"] is False


# --- the banner -------------------------------------------------------------

def _dados(cfg, conn):
    return audit_view.collect(conn, cfg, 7)


def test_the_banner_is_never_shown_to_an_anonymous_visitor(cfg, env):
    """The security half of the warning. Telling someone who has not logged in
    that this panel is one password away is an invitation, so the banner is
    behind the session and `render_login` never carries it."""
    env(totp=None)
    conn = db.connect(cfg.data_dir / "washfiscal.db")
    d = _dados(cfg, conn)
    assert d["sem_segundo_fator"] is True

    anonimo = audit_view.render(d, logged_in=False)
    assert "Ative o autenticador" not in anonimo
    assert "Ative o autenticador" not in audit_view.render_login()
    assert "Ative o autenticador" not in audit_view.render_login("erro")


def test_the_banner_is_shown_once_logged_in(cfg, env):
    env(totp=None)
    conn = db.connect(cfg.data_dir / "washfiscal.db")
    pagina = audit_view.render(_dados(cfg, conn), logged_in=True)
    assert "Ative o autenticador" in pagina
    # It has to say what the panel reaches, or "ative" is just nagging.
    assert "certificado digital" in pagina
    assert "produção esta página não" in pagina


def test_no_banner_once_the_authenticator_is_enrolled(cfg, env):
    env(totp=SECRET)
    conn = db.connect(cfg.data_dir / "washfiscal.db")
    d = _dados(cfg, conn)
    assert d["sem_segundo_fator"] is False
    assert "Ative o autenticador" not in audit_view.render(d, logged_in=True)


def test_no_banner_when_there_is_no_login_at_all(cfg, env):
    """Not "missing the second factor" — unreachable. The checklist says the
    useful thing instead, and a banner here would be advice for the wrong
    problem."""
    env(totp=None, senha=None)
    conn = db.connect(cfg.data_dir / "washfiscal.db")
    d = _dados(cfg, conn)
    assert d["sem_segundo_fator"] is False
    assert "Ative o autenticador" not in audit_view.render(d, logged_in=True)


# --- what `status` reports --------------------------------------------------

def test_status_names_the_deployments_whose_panel_will_refuse(cfg, env):
    env(totp=None)
    prod = cli._login_health(replace(cfg, ambiente="producao"))
    assert prod == {"configurado": True, "dois_fatores": False,
                    "exige_dois_fatores": True, "bloqueia_painel": True}

    homolog = cli._login_health(replace(cfg, ambiente="homologacao"))
    assert homolog["bloqueia_painel"] is False

    env(totp=SECRET)
    assert cli._login_health(replace(cfg, ambiente="producao")) == {
        "configurado": True, "dois_fatores": True,
        "exige_dois_fatores": True, "bloqueia_painel": False}
