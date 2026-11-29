"""The disclosed tax rate, and the operator's own control over it (§4.4c).

`pTotTribSN` is the only tax disclosure a Simples Nacional ME/EPP puts on an
NFS-e, it moves with the 12-month revenue bracket, and being wrong about it
has **no symptom** — the nota is authorized, the portal serves it, the audit
balances. Produção nº 1–18 disclosed 0,00% for months on exactly that basis.

So the tests here come in three families, and the middle one is the reason
this file exists:

- it stores what the operator chose, and the daemon actually uses it;
- **must-NOT**: it can never store a rate that would break a document, never
  reach `.env` or the database, and never let a running daemon go on
  disclosing a rate that has been replaced;
- it says out loud when nobody has confirmed the number in a long time,
  because drift is the failure mode and drift is silent.
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from washfiscal import config as config_mod
from washfiscal.admin import aliquota
from washfiscal.config import ALIQUOTA_MARKER, aliquota_estado

from .test_core import make_cfg


@pytest.fixture
def cfg(tmp_path):
    return make_cfg(tmp_path)


def marker(cfg) -> dict:
    return json.loads((cfg.data_dir / ALIQUOTA_MARKER).read_text("utf-8"))


# --- storing a decision -----------------------------------------------------

def test_confirmar_records_value_and_who(cfg):
    m = aliquota.confirmar(cfg, "8,50", "dono")
    assert m.valor == "8.50"
    assert marker(cfg)["valor"] == "8.50"
    assert marker(cfg)["confirmado_por"] == "dono"


@pytest.mark.parametrize("entrada,esperado", [
    ("6", "6.00"), ("6.0", "6.00"), ("6,00", "6.00"), (" 15,75 ", "15.75"),
])
def test_accepts_the_shapes_an_operator_types(cfg, entrada, esperado):
    """Brazilian keyboards produce commas; the stored value is canonical."""
    assert aliquota.confirmar(cfg, entrada, "op").valor == esperado


def test_marker_overrides_the_environment(cfg):
    """The panel is the operator's most recent statement; the env var is the
    install-time default nobody may have revisited."""
    aliquota.confirmar(cfg, "9,00", "op")
    assert config_mod.read_aliquota_marker(cfg.data_dir)[0] == "9.00"
    assert aliquota_estado(cfg)["valor"] == "9.00"
    assert aliquota_estado(cfg)["fonte"] == "marcador"


def test_reconfirming_the_same_value_is_meaningful(cfg):
    """It moves the confirmation date and nothing else — that is how an
    operator says 'I checked, it is still 6%' and clears the warning."""
    first = aliquota.confirmar(cfg, "6,00", "op")
    later = aliquota.confirmar(cfg, "6,00", "op")
    assert first.valor == later.valor == "6.00"
    assert later.confirmado_em >= first.confirmado_em
    assert aliquota_estado(cfg)["stale"] is False


# --- must NOT ---------------------------------------------------------------

@pytest.mark.parametrize("proibido", ["0", "0,00", "0.0", "-1", "-0.01"])
def test_never_stores_a_rate_that_declares_the_service_untaxed(cfg, proibido):
    """The one value that actively breaks a document. 0,00 does not mean
    'unset' on an NFS-e — it declares the service tax-free (§4.4c)."""
    with pytest.raises(aliquota.AliquotaInvalida):
        aliquota.confirmar(cfg, proibido, "op")
    assert not (cfg.data_dir / ALIQUOTA_MARKER).exists()


@pytest.mark.parametrize("proibido", ["0,004", "0.001", "0,0049", "0.00499"])
def test_never_stores_a_rate_that_rounds_down_to_untaxed(cfg, proibido):
    """The bound is on the formatted string, not the float.

    pTotTribSN carries two decimals, so 0,004 passes `0 < pct` and then
    formats to exactly "0.00" — the value §4.4c forbids. Checking before
    rounding made this a guard in appearance only: the marker was written,
    every later read rejected it, and the deployment fell back to the
    environment's rate with a confirmed setting silently discarded.
    """
    with pytest.raises(aliquota.AliquotaInvalida):
        aliquota.confirmar(cfg, proibido, "op")
    assert not (cfg.data_dir / ALIQUOTA_MARKER).exists()


def test_the_smallest_disclosable_rate_is_still_accepted(cfg):
    """The boundary on the good side: 0,005 rounds to 0.01, which discloses
    something. Refusing it would be over-correction."""
    assert aliquota.confirmar(cfg, "0,005", "op").valor == "0.01"


@pytest.mark.parametrize("proibido", ["101", "1000", "abc", "", "  ", "6%"])
def test_never_stores_a_value_config_would_refuse(cfg, proibido):
    """No rate may exist that the page accepts and the next boot rejects —
    a deployment that installs a value and then will not start with it."""
    with pytest.raises(aliquota.AliquotaInvalida):
        aliquota.confirmar(cfg, proibido, "op")
    assert not (cfg.data_dir / ALIQUOTA_MARKER).exists()


def test_a_refusal_leaves_an_existing_marker_untouched(cfg):
    """Nothing moves until the value is valid — the certificate rule (§4.9)."""
    aliquota.confirmar(cfg, "6,00", "op")
    with pytest.raises(aliquota.AliquotaInvalida):
        aliquota.confirmar(cfg, "0", "op")
    assert marker(cfg)["valor"] == "6.00"


def test_never_writes_env_or_the_database(cfg, tmp_path):
    """§4.9: the admin surface writes neither. `.env` also holds EMIT_SINCE,
    and 'no admin path writes washfiscal.db' is what keeps §4.1's single
    writer true. Exactly one file may appear."""
    env = tmp_path / ".env"
    env.write_text("WASHFISCAL_ALIQUOTA_SN=6.00\n", encoding="utf-8")
    before_env = env.read_text("utf-8")
    before = {p.name for p in cfg.data_dir.iterdir()}

    aliquota.confirmar(cfg, "7,25", "op")

    assert env.read_text("utf-8") == before_env
    novos = {p.name for p in cfg.data_dir.iterdir()} - before
    assert novos == {ALIQUOTA_MARKER}
    assert not (cfg.data_dir / "washfiscal.db").exists()


def test_unreadable_marker_falls_back_instead_of_crashing(cfg, caplog):
    """A corrupt marker must not stop a daemon that has a good rate in its
    environment — but it must be loud, because the env value is then NOT the
    number the operator last chose."""
    (cfg.data_dir / ALIQUOTA_MARKER).write_text("{not json", encoding="utf-8")
    assert config_mod.read_aliquota_marker(cfg.data_dir) is None
    estado = aliquota_estado(cfg)
    assert estado["valor"] == cfg.aliquota_sn      # the env value
    assert estado["stale"] is True                 # surfaces somewhere visible


def test_a_marker_holding_a_forbidden_rate_is_refused_on_read(cfg):
    """Hand-edited or restored from a bad backup: `read_aliquota_marker` runs
    the same validation as the page, so 0,00 cannot sneak in through the file."""
    (cfg.data_dir / ALIQUOTA_MARKER).write_text(
        json.dumps({"valor": "0.00", "confirmado_em": "2026-08-04T00:00:00+00:00"}),
        encoding="utf-8")
    assert config_mod.read_aliquota_marker(cfg.data_dir) is None


# --- the daemon must not keep using a replaced rate -------------------------

def test_runner_notices_a_changed_rate(cfg):
    """Same reasoning as `certificate_replaced`: the rate is read once and
    copied into every DpsData, so a daemon left running would disclose the old
    bracket on every nota — silently, since the document still authorizes."""
    from washfiscal.core.runner import Runner

    aliquota.confirmar(cfg, "6,00", "op")
    running = replace(cfg, aliquota_sn="6.00")
    assert Runner.aliquota_changed(_FakeRunner(running)) is False

    aliquota.confirmar(cfg, "8,00", "op")
    assert Runner.aliquota_changed(_FakeRunner(running)) is True


def test_reconfirming_does_not_cost_a_restart(cfg):
    """Compared by value, not mtime. Re-confirming an unchanged rate is how
    the staleness signal is cleared and must not interrupt emission."""
    from washfiscal.core.runner import Runner

    aliquota.confirmar(cfg, "6,00", "op")
    running = replace(cfg, aliquota_sn="6.00")
    aliquota.confirmar(cfg, "6,00", "op")
    assert Runner.aliquota_changed(_FakeRunner(running)) is False


def test_unreadable_marker_does_not_cause_a_restart_loop(cfg):
    """`Config` already logged and fell back; restarting into the same
    fallback would turn a reporting problem into a crash loop."""
    from washfiscal.core.runner import Runner

    (cfg.data_dir / ALIQUOTA_MARKER).write_text("{broken", encoding="utf-8")
    assert Runner.aliquota_changed(_FakeRunner(cfg)) is False


class _FakeRunner:
    """`aliquota_changed` touches only `self.cfg`, so building a real Runner
    (which loads a .pfx and opens a database) would test the fixture, not the
    behaviour."""

    def __init__(self, cfg):
        self.cfg = cfg


# --- staleness: the signal for a number that drifts -------------------------

def test_never_confirmed_reads_as_stale(cfg):
    """An env-only deployment has a rate nobody in this system ever stood
    behind. §7's question — what does this field say when nobody has touched
    it? — answered honestly rather than reassuringly."""
    estado = aliquota_estado(cfg)
    assert estado["fonte"] == "env"
    assert estado["dias"] is None
    assert estado["stale"] is True


def test_a_fresh_confirmation_is_not_stale(cfg):
    aliquota.confirmar(cfg, "6,00", "op")
    estado = aliquota_estado(cfg)
    assert estado["stale"] is False
    assert estado["dias"] == 0


def test_an_old_confirmation_goes_stale(cfg):
    velho = (datetime.now(timezone.utc)
             - timedelta(days=config_mod.ALIQUOTA_STALE_DAYS + 1))
    (cfg.data_dir / ALIQUOTA_MARKER).write_text(
        json.dumps({"valor": "6.00", "confirmado_em": velho.isoformat(),
                    "confirmado_por": "op"}), encoding="utf-8")
    estado = aliquota_estado(cfg)
    assert estado["dias"] > config_mod.ALIQUOTA_STALE_DAYS
    assert estado["stale"] is True


def test_the_daemon_reports_the_gap_before_it_restarts(cfg):
    """Between the write and the restart the daemon still signs with the old
    rate, and only the daemon can say so — `aliquota_estado` deliberately
    does not, because its other caller is the admin server whose Config is
    frozen at startup."""
    from washfiscal.core.runner import Runner

    aliquota.confirmar(cfg, "9,00", "op")
    estado = aliquota_estado(cfg)
    assert "em_uso" not in estado and "pendente_restart" not in estado

    saude = Runner.aliquota_health(_FakeRunner(cfg))   # cfg still carries 6.00
    assert saude["valor"] == "9.00"
    assert saude["em_uso"] == "6.00"
    assert saude["pendente_restart"] is True


def test_a_future_dated_marker_does_not_switch_the_warning_off(cfg):
    """Clock skew between the writing and reading processes, or a hand-edited
    file, would make `dias` negative — neither None nor over the threshold, so
    `stale` would go quietly false. Clamped at zero."""
    futuro = datetime.now(timezone.utc) + timedelta(days=5)
    (cfg.data_dir / ALIQUOTA_MARKER).write_text(
        json.dumps({"valor": "6.00", "confirmado_em": futuro.isoformat(),
                    "confirmado_por": "op"}), encoding="utf-8")
    estado = aliquota_estado(cfg)
    assert estado["dias"] == 0
    assert estado["stale"] is False        # fresh, not silently-not-stale


def test_a_bad_env_rate_is_caught_even_when_a_marker_overrides_it(monkeypatch,
                                                                 tmp_path):
    """The env value is the documented fallback, and a fallback nobody
    validates is not one — it would sit broken until the day the marker went
    bad, then refuse to boot at the worst moment."""
    from washfiscal.config import Config

    for k, v in {
        "WASHFISCAL_VENDPAGO_USERNAME": "u", "WASHFISCAL_VENDPAGO_PASSWORD": "p",
        "WASHFISCAL_PFX_PATH": "x.pfx", "WASHFISCAL_PFX_PASSWORD": "s",
        "WASHFISCAL_CNPJ": "12345678000195", "WASHFISCAL_COD_MUNICIPIO": "3205309",
        "WASHFISCAL_COD_TRIB_NACIONAL": "141001",
        "WASHFISCAL_DATA_DIR": str(tmp_path),
        "WASHFISCAL_ALIQUOTA_SN": "0",          # the broken fallback
    }.items():
        monkeypatch.setenv(k, v)
    # A perfectly good marker that would otherwise mask it.
    (tmp_path / ALIQUOTA_MARKER).write_text(
        json.dumps({"valor": "6.00",
                    "confirmado_em": datetime.now(timezone.utc).isoformat()}),
        encoding="utf-8")
    with pytest.raises(SystemExit):
        Config.from_env(dotenv=tmp_path / "absent.env")


# --- the route, against a real socket ---------------------------------------
#
# The page is the whole point of the feature, so the guard on it is tested
# where it actually stands rather than on the function behind it.

from .test_admin_auth import SECRET, get, post, server  # noqa: E402,F401


def login(base) -> str:
    from washfiscal.admin import auth
    _, _, resp = post(base, "/entrar", {
        "usuario": "operador", "senha": "senha muito comprida",
        "codigo": auth.totp_now(SECRET)})
    cookie = resp.headers["Set-Cookie"]
    return cookie.split("=", 1)[1].split(";")[0]


def test_an_anonymous_visitor_cannot_change_the_rate(server, tmp_path):
    """The must-NOT. No session, no write — and not a 200 either."""
    status, _, _ = post(server, "/aliquota", {"valor": "99,00"})
    assert status in (303, 401, 404)
    assert not (tmp_path / ALIQUOTA_MARKER).exists()


def test_a_session_alone_is_not_enough(server, tmp_path):
    """A stolen cookie must not reach the one field that appears on every
    future nota — the same rule as the certificate window (§4.9)."""
    token = login(server)
    status, body, _ = post(server, "/aliquota",
                           {"valor": "99,00", "senha": "", "codigo": ""},
                           headers={"Cookie": f"wf_admin={token}"})
    assert status == 401
    assert "inválido" in body
    assert not (tmp_path / ALIQUOTA_MARKER).exists()


def test_a_wrong_password_with_a_good_code_is_refused(server, tmp_path):
    from washfiscal.admin import auth
    token = login(server)
    status, _, _ = post(server, "/aliquota",
                        {"valor": "9,00", "senha": "errada",
                         "codigo": auth.totp_now(SECRET)},
                        headers={"Cookie": f"wf_admin={token}"})
    assert status == 401
    assert not (tmp_path / ALIQUOTA_MARKER).exists()


def test_a_zero_rate_is_refused_at_the_route_too(server, tmp_path):
    """Defence in depth: the page must not be able to declare the service
    untaxed even with every credential correct."""
    token = login(server)
    status, body, _ = post(server, "/aliquota",
                           {"valor": "0", "senha": "senha muito comprida",
                            "codigo": _next_code()},
                           headers={"Cookie": f"wf_admin={token}"})
    assert status == 400
    assert "isento" in body
    assert not (tmp_path / ALIQUOTA_MARKER).exists()


def test_a_rejected_value_does_not_burn_the_code(server, tmp_path):
    """Validation runs before the claim. Otherwise a typo cost the operator a
    30-second wait: the retry answered "esse código já foi usado", on the page
    whose whole job is to be easy enough that the rate stays current."""
    token = login(server)
    codigo = _next_code()
    status, body, _ = post(server, "/aliquota",
                           {"valor": "0", "senha": "senha muito comprida",
                            "codigo": codigo},
                           headers={"Cookie": f"wf_admin={token}"})
    assert status == 400
    assert 'value="0"' in body          # the rejected input is preserved

    # The SAME code still works, because it was never spent.
    status, _, _ = post(server, "/aliquota",
                        {"valor": "7,00", "senha": "senha muito comprida",
                         "codigo": codigo},
                        headers={"Cookie": f"wf_admin={token}"})
    assert status == 200
    assert json.loads(
        (tmp_path / ALIQUOTA_MARKER).read_text("utf-8"))["valor"] == "7.00"


def test_reconfirming_says_so_rather_than_inventing_a_change(server, tmp_path):
    """The admin server's Config is frozen at startup, so comparing against it
    told an operator re-confirming an unchanged rate that it had changed — and
    the "sem alteração" branch could never fire again."""
    # Prior state written directly: two round trips would need two distinct
    # TOTP codes, and `verify_totp` only tolerates one step of drift.
    (tmp_path / ALIQUOTA_MARKER).write_text(
        json.dumps({"valor": "8.00", "confirmado_por": "op",
                    "confirmado_em": datetime.now(timezone.utc).isoformat()}),
        encoding="utf-8")
    token = login(server)
    status, body, _ = post(server, "/aliquota",
                           {"valor": "8,00", "senha": "senha muito comprida",
                            "codigo": _next_code()},
                           headers={"Cookie": f"wf_admin={token}"})
    assert status == 200
    assert "sem alteração" in body
    assert "alterada de" not in body


def test_a_valid_rate_goes_through_the_route(server, tmp_path):
    """The positive case beside the must-NOTs: with the session, the password
    and a live unused code, the rate is recorded."""
    token = login(server)
    status, body, _ = post(server, "/aliquota",
                           {"valor": "7,25", "senha": "senha muito comprida",
                            "codigo": _next_code()},
                           headers={"Cookie": f"wf_admin={token}"})
    assert status == 200
    assert "7.25" in body
    assert json.loads(
        (tmp_path / ALIQUOTA_MARKER).read_text("utf-8"))["valor"] == "7.25"


def _next_code() -> str:
    """A code from the *next* TOTP step.

    Logging in spends a code (§4.9 — one read off the operator's phone must
    not log a second person in), so replaying it is refused as already used.
    `verify_totp` accepts ±1 step of drift, so the next step's code is both
    valid and unspent — deterministic, where sleeping for a real 30-second
    boundary is slow and still racy.
    """
    import time as _t
    from washfiscal.admin import auth
    return auth.totp_now(SECRET, _t.time() + auth.TOTP_PERIOD)
