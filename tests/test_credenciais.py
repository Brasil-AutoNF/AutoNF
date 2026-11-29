"""The credentials page (§4.4d): the merge rule for secrets, what never leaves
the process, and a test button that cannot become a probing page."""
from __future__ import annotations

import os

import json
import re
import stat
import urllib.error
from dataclasses import replace

import pytest

from washfiscal import perfil
from washfiscal.admin import conexao, credenciais
from washfiscal.config import Config

from .test_core import make_cfg

SENHA_VP = "senha-do-portal"


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """No stray WASHFISCAL_* from the developer's shell decides these."""
    for campo in perfil.CAMPOS_CREDENCIAIS:
        monkeypatch.delenv(campo.env, raising=False)
    return make_cfg(tmp_path)


def _guardar(cfg, **campos):
    base = {c.nome: "" for c in perfil.CAMPOS_CREDENCIAIS}
    base.update(campos)
    return perfil.CREDENCIAIS.gravar(cfg.data_dir, base, "op", cfg.ambiente)


# --- the merge rule ----------------------------------------------------------

def test_a_blank_secret_keeps_the_stored_one(cfg):
    """The operator changing their SERPRO key must not have to retype their
    VendPago password — a rule where forgetting to would silently stop
    ingestion tomorrow is one a browser will eventually trigger by autofilling
    nothing."""
    _guardar(cfg, vendpago_password=SENHA_VP, serpro_key="antiga")
    saida = credenciais.do_formulario(
        {"vendpago_password": "", "serpro_key": "nova"}, cfg)
    assert saida["vendpago_password"] == SENHA_VP
    assert saida["serpro_key"] == "nova"


def test_clearing_a_secret_is_an_explicit_act(cfg):
    """An empty box cannot mean both "leave it alone" and "clear it", so
    clearing is its own checkbox. This is how a tenant turns SERPRO off."""
    _guardar(cfg, serpro_key="k", serpro_secret="s")
    saida = credenciais.do_formulario(
        {"serpro_key": "", "limpar_serpro_key": "1", "serpro_secret": ""}, cfg)
    assert saida["serpro_key"] == ""
    assert saida["serpro_secret"] == "s"      # untouched


def test_a_cleared_non_secret_field_is_cleared(cfg):
    """Non-secret fields keep the ordinary rule: absent means empty.

    The example is the username rather than `banco`, which stopped being an
    ordinary field on 2026-08-19: the shop is not an input at all, so "absent"
    there means "the chooser was not on screen" rather than "cleared", and
    applying this rule to it erased a chosen shop on every save that did not
    include a fresh test (`CAMPOS_UNIDADE`)."""
    _guardar(cfg, vendpago_username="antigo")
    assert credenciais.do_formulario(
        {"vendpago_username": "novo"}, cfg)["vendpago_username"] == "novo"
    assert credenciais.do_formulario({}, cfg)["vendpago_username"] == ""


def test_the_portal_list_is_no_longer_a_question_for_the_tenant(cfg):
    """It left the panel on 2026-08-19: the system reads every portal a
    laundromat has, so asking was a question with exactly one right answer and
    a wrong answer that silently stops half the sales being read.

    It survives as an installer-only env var for a deployment that genuinely
    has no feed, which is why the field is gone rather than the concept."""
    assert "portals" not in perfil.CREDENCIAIS.por_nome
    html_ = credenciais.render(cfg, "", credenciais.valores_atuais(cfg))
    assert "Portais que este sistema lê" not in html_
    assert 'name="portals"' not in html_


# --- what must never leave the process --------------------------------------

def test_a_stored_secret_is_never_rendered_back(cfg):
    _guardar(cfg, vendpago_password=SENHA_VP, serpro_key="chave-secreta",
             serpro_secret="segredo-serpro")
    assert credenciais.valores_atuais(cfg)["vendpago_password"] == ""
    pagina = credenciais.render(cfg, "", credenciais.valores_atuais(cfg))
    for segredo in (SENHA_VP, "chave-secreta", "segredo-serpro"):
        assert segredo not in pagina
    # ...but the operator is told there IS one, or they will paste a new key
    # over a working install.
    assert "definido" in pagina


def test_a_rerender_after_a_refusal_still_hides_the_secrets(cfg):
    """The re-render path merges stored secrets into the values it is handed —
    which would be the one place a stored password could reach the browser."""
    _guardar(cfg, vendpago_password=SENHA_VP)
    valores = credenciais.do_formulario({"banco": "nao-e-cnpj"}, cfg)
    assert valores["vendpago_password"] == SENHA_VP      # merged in memory
    pagina = credenciais.render(cfg, "", valores,
                                erros={"banco": "errado"})
    assert SENHA_VP not in pagina


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits; Windows ACLs are tested in test_segredo")
def test_the_marker_is_not_world_readable(cfg):
    _guardar(cfg, serpro_key="chave")
    caminho = cfg.data_dir / perfil.CREDENCIAIS_MARKER
    assert stat.S_IMODE(caminho.stat().st_mode) == perfil.MODO_SEGREDO


def test_the_log_line_names_the_fields_and_never_the_values(cfg, caplog):
    """That log is capped, rotated and shipped (§7). A credential in it is a
    credential somewhere nobody thinks of as holding credentials."""
    with caplog.at_level("INFO"):
        _guardar(cfg, serpro_key="chave-secreta", serpro_secret="")
    assert "chave-secreta" not in caplog.text
    assert "serpro_key=definido" in caplog.text
    assert "serpro_secret=vazio" in caplog.text


def test_a_refusal_message_never_quotes_a_secret(cfg):
    with pytest.raises(credenciais.Recusado) as exc:
        credenciais.salvar(cfg, {"serpro_key": "x" * 500}, "op")
    assert "x" * 500 not in str(exc.value)


# --- reaching Config ---------------------------------------------------------

def _env_minimo(monkeypatch, tmp_path):
    """Returns a .env path that does not exist.

    `Config.from_env` loads the repo's own .env with `setdefault`, so on a dev
    machine a `monkeypatch.delenv` is undone the moment `from_env` runs — the
    same trap as `env -u` not clearing repo .env values. Every call below has
    to name a file that is not there, or these tests read the developer's real
    credentials.
    """
    for var, val in [
        ("WASHFISCAL_CNPJ", "12345678000195"),
        ("WASHFISCAL_COD_MUNICIPIO", "3205309"),
        ("WASHFISCAL_COD_TRIB_NACIONAL", "141001"),
        ("WASHFISCAL_PFX_PATH", "certificado.pfx"),
        ("WASHFISCAL_PFX_PASSWORD", "x"),
        ("WASHFISCAL_AMBIENTE", "homologacao"),
        ("WASHFISCAL_DATA_DIR", str(tmp_path)),
    ]:
        monkeypatch.setenv(var, val)
    for campo in perfil.CAMPOS_CREDENCIAIS:
        monkeypatch.delenv(campo.env, raising=False)
    return tmp_path / "sem-dotenv"


def test_the_marker_credentials_reach_config(tmp_path, monkeypatch):
    sem = _env_minimo(monkeypatch, tmp_path)
    monkeypatch.setenv("WASHFISCAL_VENDPAGO_USERNAME", "do-env")
    monkeypatch.setenv("WASHFISCAL_VENDPAGO_PASSWORD", "p")
    monkeypatch.setenv("WASHFISCAL_PORTALS", "vendtef")
    assert Config.from_env(sem).vendpago_username == "do-env"

    perfil.CREDENCIAIS.gravar(
        tmp_path, {"vendpago_username": "do-painel", "vendpago_password": "q",
                   "banco": "op_norte", "oid": "12", "serpro_key": "k"},
        "op", "homologacao")
    cfg = Config.from_env(sem)
    assert cfg.vendpago_username == "do-painel"
    assert (cfg.banco, cfg.oid) == ("op_norte", "12")
    assert cfg.serpro_key == "k"
    # `portals` is no longer a panel field, so it keeps coming from the .env.
    assert cfg.portals == ("vendtef",)


def test_a_cleared_serpro_key_is_not_taken_back_from_the_env(tmp_path,
                                                             monkeypatch):
    """Turning CPF lookup off is a fiscal decision (§4.4b): every nota then
    goes sem tomador informado. Falling back to the .env would turn it back
    on, and nothing would look wrong."""
    sem = _env_minimo(monkeypatch, tmp_path)
    monkeypatch.setenv("WASHFISCAL_SERPRO_KEY", "antiga")
    monkeypatch.setenv("WASHFISCAL_SERPRO_SECRET", "antigo")
    monkeypatch.setenv("WASHFISCAL_PORTALS", "")
    assert Config.from_env(sem).serpro_key == "antiga"

    perfil.CREDENCIAIS.gravar(tmp_path, {"serpro_key": "", "serpro_secret": ""},
                              "op", "homologacao")
    assert Config.from_env(sem).serpro_key is None


def test_no_portals_means_no_vendpago_credentials_are_needed(tmp_path,
                                                             monkeypatch):
    """A self-hosted tenant may have no VendPago at all. They used to have to
    invent a username to make the program start, and an invented credential is
    indistinguishable from a wrong one on the day somebody reads the logs."""
    sem = _env_minimo(monkeypatch, tmp_path)
    monkeypatch.setenv("WASHFISCAL_PORTALS", "")
    assert Config.from_env(sem).portals == ()


def test_portals_without_credentials_starts_but_reads_nothing(tmp_path,
                                                              monkeypatch):
    """This was a SystemExit until 2026-08-19, and the reason it stopped being
    one is the reason `/inscrever` exists: credentials now arrive from the
    panel *after* boot, so refusing to boot makes the page that sets them
    unreachable.

    The must-NOT survives intact and is what is asserted here — with half a
    feed nothing may reach the ERP. `ensure_authenticated` running on a
    schedule with no password is a failed VendPago login from this IP every
    cycle, against the account a produção box depends on.
    """
    sem = _env_minimo(monkeypatch, tmp_path)
    monkeypatch.setenv("WASHFISCAL_PORTALS", "vendtef")
    cfg = Config.from_env(sem)          # boots
    assert cfg.portals == ("vendtef",)  # and remembers what it would read
    assert cfg.feed_configurado is False


def test_no_unit_chosen_means_no_feed_and_no_fallback_to_another_shop(tmp_path,
                                                                 monkeypatch):
    """`banco` defaulted to the first deployment's own slug until 2026-11-27. A
    franchise-owner login reaches every unit, so a tenant with credentials who
    never chose a shop would have ingested another shop's sales and customers and
    declared them under their own CNPJ. Unset is now empty, and empty is no
    feed: the ERP is not touched for sales until a unit is chosen."""
    sem = _env_minimo(monkeypatch, tmp_path)
    monkeypatch.setenv("WASHFISCAL_VENDPAGO_USERNAME", "u")
    monkeypatch.setenv("WASHFISCAL_VENDPAGO_PASSWORD", "p")
    monkeypatch.setenv("WASHFISCAL_PORTALS", "vendtef")
    cfg = Config.from_env(sem)
    assert cfg.banco == ""
    assert cfg.feed_configurado is False


def test_a_chosen_unit_completes_the_feed(tmp_path, monkeypatch):
    """The positive half: the box sets WASHFISCAL_BANCO explicitly, and with it
    the feed is exactly as configured as before the default went away."""
    sem = _env_minimo(monkeypatch, tmp_path)
    monkeypatch.setenv("WASHFISCAL_VENDPAGO_USERNAME", "u")
    monkeypatch.setenv("WASHFISCAL_VENDPAGO_PASSWORD", "p")
    monkeypatch.setenv("WASHFISCAL_PORTALS", "vendtef")
    monkeypatch.setenv("WASHFISCAL_BANCO", "op_lavanderia_x__centro")
    cfg = Config.from_env(sem)
    assert cfg.feed_configurado is True


def test_without_a_unit_the_runner_never_reaches_the_erp(tmp_path):
    """The must-NOT, at the place it matters: both ingest doors return before
    the client is touched. A client that raises on any attribute proves it."""
    from washfiscal.core.runner import Runner

    class _Intocavel:
        def __getattr__(self, nome):
            raise AssertionError(f"ERP touched without a unit: {nome}")

    r = object.__new__(Runner)
    r.cfg = replace(make_cfg(tmp_path), vendpago_username="u",
                    vendpago_password="p", portals=("vendtef",),
                    banco="", oid="")
    r.vendpago = _Intocavel()
    assert r.ingest_cycle() == 0
    assert r.recharge_cycle() == 0


def test_a_changed_credential_asks_the_daemon_to_restart(tmp_path):
    """Same argument as the fiscal profile: the client is built once at
    startup, so a daemon left running keeps polling with the old password —
    and what that looks like is ingestion quietly stopping."""
    from washfiscal.core.runner import Runner

    from .test_perfil import _FakeRunner

    running = replace(make_cfg(tmp_path), banco="op_norte", oid="12")
    perfil.CREDENCIAIS.gravar(running.data_dir,
                              {"banco": "op_norte", "oid": "12"},
                              "op", running.ambiente)
    assert Runner.perfil_changed(_FakeRunner(running)) is False

    # A shop change is exactly the case that must restart: the daemon holds a
    # client built for the old unit and would keep reading the old laundromat.
    perfil.CREDENCIAIS.gravar(running.data_dir,
                              {"banco": "op_sul", "oid": "13"},
                              "op", running.ambiente)
    assert Runner.perfil_changed(_FakeRunner(running)) is True


def test_an_unchanged_credential_does_not_restart_forever(tmp_path):
    """A marker that matches the running config must compare equal every time.
    The trap was `portals`, a tuple on Config and a string in the marker, which
    reported a difference on every cycle — a restart loop that stops emission
    for as long as it lasts. `portals` left the panel on 2026-08-19; the
    comparison it taught us to make is still the one under test."""
    from washfiscal.core.runner import Runner

    from .test_perfil import _FakeRunner

    running = replace(make_cfg(tmp_path), banco="op_norte", oid="12",
                      serpro_key=None)
    perfil.CREDENCIAIS.gravar(running.data_dir,
                              {"banco": "op_norte", "oid": "12",
                               "serpro_key": ""},
                              "op", running.ambiente)
    for _ in range(3):
        assert Runner.perfil_changed(_FakeRunner(running)) is False


# --- the test button ---------------------------------------------------------

def test_an_unknown_service_is_refused_rather_than_dispatched(cfg):
    with pytest.raises(ValueError):
        conexao.testar(cfg, "http://algum-lugar")


def test_the_same_service_cannot_be_hammered(cfg):
    """Not protecting us from the operator — protecting the operator's account
    from a page with a button on it. A VendPago login is a real authentication
    attempt against a portal whose lockout policy we do not know."""
    limite = conexao._Limite()
    limite.checar("vendpago", agora=1000.0)
    with pytest.raises(conexao.Espere):
        limite.checar("vendpago", agora=1001.0)
    # A different service is not blocked by it...
    limite.checar("serpro", agora=1001.0)
    # ...and the wait does end.
    limite.checar("vendpago", agora=1000.0 + conexao.INTERVALO + 1)
def test_a_test_writes_nothing(cfg, monkeypatch):
    from washfiscal.fiscal import serpro as serpro_mod

    monkeypatch.setattr(serpro_mod.SerproCpf, "_access_token",
                        lambda self: "token")
    antes = sorted(p.name for p in cfg.data_dir.iterdir())
    conexao.testar(replace(cfg, serpro_key="k", serpro_secret="s"), "serpro")
    assert sorted(p.name for p in cfg.data_dir.iterdir()) == antes


def test_the_pending_config_is_what_gets_tested(cfg):
    """Testing before saving is the point: the operator finds out a key is
    wrong while the old one is still working."""
    _guardar(cfg, serpro_key="antiga", banco="b")
    limpos, erros = credenciais.conferir(
        credenciais.do_formulario({"serpro_key": "nova",
                                   "banco": "b"}, cfg),
        cfg.ambiente)
    assert not erros
    assert credenciais.cfg_pendente(cfg, limpos).serpro_key == "nova"
    # ...and the stored one is untouched.
    assert perfil.CREDENCIAIS.ler(cfg.data_dir)["serpro_key"] == "antiga"




def test_the_marker_survives_a_hand_written_unknown_field(cfg):
    (cfg.data_dir / perfil.CREDENCIAIS_MARKER).write_text(
        json.dumps({"campos": {"serpro_key": "k",
                               "pfx_password": "nao-deve-existir"}}),
        encoding="utf-8")
    guardado = perfil.CREDENCIAIS.ler(cfg.data_dir)
    assert guardado == {"serpro_key": "k"}






# --- choosing the laundromat, instead of typing a slug ----------------------

def _unidades():
    from washfiscal.ingest.client import Unidade
    return (Unidade("LAVANDERIA X - CENTRO", "op_lavanderia_x__centro", "1234"),
            Unidade("LAVA BEM NORTE", "op_norte", "12", True))


def test_the_chooser_lists_the_shops_by_name(cfg):
    """A tenant has never seen a `banco` slug and does not know what one is.
    They know the name of their own shop."""
    from washfiscal.admin.conexao import Resultado
    html_ = credenciais.render(
        cfg, "", credenciais.valores_atuais(cfg),
        testes={"vendpago": Resultado(True, "ok", unidades=_unidades())})
    assert "LAVANDERIA X - CENTRO" in html_
    assert "LAVA BEM NORTE" in html_
    assert html_.count('name="unidade"') == 2
    assert "suspensa na VendPago" in html_


def test_no_chooser_when_the_test_could_not_ask(cfg):
    from washfiscal.admin.conexao import Resultado
    html_ = credenciais.render(
        cfg, "", credenciais.valores_atuais(cfg),
        testes={"vendpago": Resultado(False, "senha errada")})
    assert 'name="unidade"' not in html_


def test_choosing_a_shop_writes_both_halves_together(cfg):
    """The pair is the unit. A `banco` that has drifted from its `oid`
    addresses either nothing or somebody else's laundromat (§6)."""
    valores = credenciais.do_formulario(
        {"unidade": "op_norte|12", "banco": "digitado-a-mao", "oid": "999"},
        cfg)
    assert valores["banco"] == "op_norte"
    assert valores["oid"] == "12"


@pytest.mark.parametrize("bruto", ["op_norte|", "|12", "op_norte", "",
                                   "op_norte|nao-e-numero"])
def test_half_a_unit_is_not_a_unit(cfg, bruto):
    """The must-NOT: a hand-edited form carrying one half must not set one
    half. That is exactly the drift the pair exists to prevent.

    What a rejected chooser value falls back to is now the *stored* shop rather
    than anything the form said: `banco` and `oid` are not inputs on this page,
    so a form claiming to carry them has been edited by hand and is ignored
    outright."""
    _guardar(cfg, banco="op_guardado", oid="12")
    valores = credenciais.do_formulario(
        {"unidade": bruto, "banco": "op_typed", "oid": "77"}, cfg)
    assert valores["banco"] == "op_guardado" and valores["oid"] == "12"


def test_the_oid_is_stored_beside_its_banco(cfg):
    _guardar(cfg, banco="op_norte", oid="12")
    guardado = perfil.CREDENCIAIS.aplicar(cfg.data_dir, cfg.ambiente)
    assert guardado["banco"] == "op_norte" and guardado["oid"] == "12"


# --- a half-saved VendPago login (found on the pilot, 2026-08-19) -----------

def test_a_username_without_a_password_is_refused(cfg):
    """The trap: secrets are never echoed back, and "Testar conexão"
    re-renders the page — so after a successful test the password box is empty
    again. Picking a shop and saving then merged blank-means-keep with
    nothing-to-keep: username and unit stored, password stored empty, page said
    *"Credenciais salvas"*, and the deployment could never read a sale."""
    _, erros = credenciais.conferir(
        {"vendpago_username": "dono", "vendpago_password": ""},
        cfg.ambiente)
    assert "vendpago_password" in erros
    assert "Testar a conexão não guarda a senha" in erros["vendpago_password"]


def test_a_password_without_a_username_is_refused_too(cfg):
    _, erros = credenciais.conferir(
        {"vendpago_username": "", "vendpago_password": "x"}, cfg.ambiente)
    assert "vendpago_username" in erros


def test_neither_half_is_a_legitimate_state(cfg):
    """A deployment that has not reached this step yet is not an error — it is
    what every tenant looks like right after enrolling."""
    _, erros = credenciais.conferir(
        {"vendpago_username": "", "vendpago_password": ""}, cfg.ambiente)
    assert not erros


def test_the_half_is_refused_through_salvar_and_writes_nothing(cfg):
    """The must-NOT, at the layer that writes: no marker, so the page cannot
    report success over a feed that will never read."""
    with pytest.raises(credenciais.Recusado):
        credenciais.salvar(cfg, {"vendpago_username": "dono",
                                 "vendpago_password": ""}, "teste")
    assert not (cfg.data_dir / perfil.CREDENCIAIS.marker).exists()


def test_a_stored_password_still_survives_a_blank_box(cfg):
    """The refusal must not break the rule it sits next to: changing the
    username alone, leaving the password blank, keeps the stored one."""
    credenciais.salvar(cfg, {"vendpago_username": "antigo",
                             "vendpago_password": "segredo"}, "teste")
    valores = credenciais.do_formulario(
        {"vendpago_username": "novo", "vendpago_password": ""}, cfg)
    _, erros = credenciais.conferir(valores, cfg.ambiente)
    assert not erros
    assert valores["vendpago_password"] == "segredo"


# --- what a round trip must not destroy (pilot, 2026-08-19) -----------------

def test_testing_the_connection_keeps_the_typed_password(cfg):
    """The trap's root cause. Secrets are never echoed back, so testing wiped
    the box; the tenant then picked a shop, saved, and blank-means-keep met
    nothing-to-keep. Refusing that half-save made the failure loud; this is
    what stops it happening."""
    form = {"vendpago_username": "dono", "vendpago_password": "segredo",
            "servico": "vendpago"}
    rascunho = credenciais.rascunho_do_form(form)
    assert rascunho["vendpago_password"] == "segredo"
    pagina = credenciais.render(cfg, "", credenciais.valores_atuais(cfg),
                                rascunho=rascunho)
    assert 'value="segredo"' in pagina


def test_a_stored_password_is_still_never_echoed_back(cfg):
    """The rule the draft must not weaken: what is on disk stays on disk. Only
    a value this same request carried goes back into the form."""
    credenciais.salvar(cfg, {"vendpago_username": "u",
                             "vendpago_password": "xyzzy-no-disco"}, "teste")
    pagina = credenciais.render(cfg, "", credenciais.valores_atuais(cfg))
    assert "xyzzy-no-disco" not in pagina
    # …and an empty box produces no draft to echo either.
    assert credenciais.rascunho_do_form({"vendpago_password": ""}) == {}


def test_saving_without_testing_keeps_the_chosen_shop(cfg):
    """What put the pilot back on "falta escolher a lavanderia" after it had
    already chosen one: the shop is not an input, so the browser never posts it
    unless the chooser happens to be on screen, and the ordinary non-secret
    rule erased it while reporting success."""
    credenciais.salvar(cfg, {"vendpago_username": "u", "vendpago_password": "p",
                             "banco": "op_x", "oid": "1234",
                             "unidade_nome": "LAVANDERIA X"}, "teste")
    valores = credenciais.do_formulario(
        {"vendpago_username": "u"}, cfg)          # a save with no chooser
    assert valores["banco"] == "op_x"
    assert valores["oid"] == "1234"
    assert valores["unidade_nome"] == "LAVANDERIA X"


def test_the_chooser_still_wins_when_it_is_used(cfg):
    """Preserving the shop must not make it unchangeable."""
    credenciais.salvar(cfg, {"vendpago_username": "u", "vendpago_password": "p",
                             "banco": "op_x", "oid": "1234",
                             "unidade_nome": "ANTIGA"}, "teste")
    valores = credenciais.do_formulario(
        {"unidade": "op_y|9999|NOVA LOJA"}, cfg)
    assert valores["banco"] == "op_y"
    assert valores["oid"] == "9999"
    assert valores["unidade_nome"] == "NOVA LOJA"


def test_the_first_save_needs_no_password_and_later_ones_do(cfg):
    """Operator's decision 2026-08-19: nothing exists for a stolen cookie to
    rewrite on the first save, and the confirmation was landing on the step
    that decides whether the install works at all."""
    assert credenciais.primeira_vez(cfg) is True
    credenciais.salvar(cfg, {"vendpago_username": "u",
                             "vendpago_password": "p"}, "teste")
    assert credenciais.primeira_vez(cfg) is False


def test_the_secret_placeholder_stays_short_enough_to_read(cfg):
    """A placeholder is truncated to the width of its input. The old one
    arrived on a phone as "•••••••• (deixe em branco p…", a sentence cut
    mid-word, which reads as breakage rather than instruction."""
    credenciais.salvar(cfg, {"vendpago_username": "u",
                             "vendpago_password": "p"}, "teste")
    pagina = credenciais.render(cfg, "", credenciais.valores_atuais(cfg))
    for ph in re.findall(r'placeholder="([^"]*)"', pagina):
        assert len(ph) <= 20, ph
    # The sentence it was trying to be now has room to be one.
    assert "deixe em branco para manter" in pagina
