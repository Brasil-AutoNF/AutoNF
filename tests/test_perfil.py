"""The tenant-editable fiscal profile (§4.4d): what it stores, what it refuses,
and the three ways it must degrade rather than take a deployment down."""
from __future__ import annotations

import json

import pytest

from washfiscal import perfil
from washfiscal.config import Config
from washfiscal.core.runner import Runner
from washfiscal.perfil import PerfilInvalido


# --- validation: the must-NOT half of every field ---------------------------

@pytest.mark.parametrize("nome,bom", [
    ("cod_trib_nacional", "141001"),
    ("cod_nbs", "126019000"),
    ("cod_municipio_prestacao", "3205309"),
    ("reg_ap_trib_sn", "2"),
    ("descricao_servico", "Lavagem - {product} em {paid_at}"),
    ("descricao_recarga", "Credito pre-pago em {date}"),
])
def test_a_good_value_is_accepted_and_normalised(nome, bom):
    assert perfil.FISCAL.validar(nome, f"  {bom}  ", "producao") == bom


@pytest.mark.parametrize("nome,ruim", [
    ("cod_trib_nacional", "14100"),        # five digits
    ("cod_trib_nacional", "14.10.01"),     # punctuated
    ("cod_trib_nacional", ""),             # required
    ("cod_nbs", "12601900"),               # eight digits
    ("cod_municipio_prestacao", "320530"), # six digits
    ("reg_ap_trib_sn", "4"),               # not an option
    ("reg_ap_trib_sn", ""),                # required
    ("descricao_servico", ""),             # printed on every nota
    ("descricao_recarga", "Credito em {paid_at}"),   # wrong placeholder
])
def test_a_bad_value_is_refused(nome, ruim):
    with pytest.raises(PerfilInvalido):
        perfil.FISCAL.validar(nome, ruim, "producao")


def test_an_unknown_placeholder_is_refused_rather_than_stored():
    """The must-NOT that costs money: an unknown placeholder raises KeyError
    inside `emit_wash`, which wedges emission on a template nobody can see."""
    with pytest.raises(PerfilInvalido) as exc:
        perfil.FISCAL.validar("descricao_servico", "Lavagem {maquina}",
                              "producao")
    assert "maquina" in str(exc.value) or "placeholders" in str(exc.value)


def test_the_mockup_marker_is_refused_in_producao_only():
    texto = "Lavagem (MOCKUP) - {product}"
    assert perfil.FISCAL.validar("descricao_servico", texto,
                                 "homologacao") == texto
    with pytest.raises(PerfilInvalido):
        perfil.FISCAL.validar("descricao_servico", texto, "producao")


def test_all_or_nothing_on_save(tmp_path):
    """A partial save would build notas from some values the operator chose and
    some they did not — the one state the preview cannot show them."""
    with pytest.raises(PerfilInvalido):
        perfil.FISCAL.gravar(
            tmp_path, {"cod_trib_nacional": "141001", "cod_nbs": "nope"},
            "dono", "producao")
    assert not (tmp_path / perfil.PERFIL_MARKER).exists()


# --- storage ----------------------------------------------------------------

def test_the_marker_round_trips_and_records_who_and_when(tmp_path):
    perfil.FISCAL.gravar(tmp_path, {"cod_nbs": "126019000"}, "dono",
                         "producao")
    assert perfil.FISCAL.ler(tmp_path) == {"cod_nbs": "126019000"}
    est = perfil.FISCAL.estado(tmp_path)
    assert est["confirmado_por"] == "dono"
    assert est["confirmado_em"].startswith("20")


def test_an_absent_marker_is_the_ordinary_case(tmp_path):
    assert perfil.FISCAL.ler(tmp_path) == {}
    assert perfil.FISCAL.aplicar(tmp_path, "producao") == {}


def test_an_unreadable_marker_falls_back_instead_of_raising(tmp_path, caplog):
    """A corrupt file must not stop a daemon holding a good environment
    profile — but it must not pass silently either, or every nota carries the
    old wording while the page that changed it looked like it worked."""
    (tmp_path / perfil.PERFIL_MARKER).write_text("{not json", encoding="utf-8")
    with caplog.at_level("ERROR"):
        assert perfil.FISCAL.ler(tmp_path) == {}
    assert "falling back to the environment" in caplog.text


def test_one_bad_stored_field_does_not_cost_the_others(tmp_path, caplog):
    """Validation runs again at read time: the file sits on disk between write
    and read, and `Config` is what every emission is built from."""
    (tmp_path / perfil.PERFIL_MARKER).write_text(
        json.dumps({"campos": {"cod_nbs": "126019000",
                               "cod_trib_nacional": "nonsense"}}),
        encoding="utf-8")
    with caplog.at_level("ERROR"):
        aplicado = perfil.FISCAL.aplicar(tmp_path, "producao")
    assert aplicado == {"cod_nbs": "126019000"}
    assert "cod_trib_nacional" in caplog.text


def test_unknown_field_names_in_the_file_are_ignored(tmp_path):
    """A field removed in a later release must not resurrect itself, and a
    hand-edited file must not be able to name something `Config` never reads."""
    (tmp_path / perfil.PERFIL_MARKER).write_text(
        json.dumps({"campos": {"cod_nbs": "126019000", "emit_since": "2020-01-01"}}),
        encoding="utf-8")
    assert perfil.FISCAL.ler(tmp_path) == {"cod_nbs": "126019000"}


# --- the marker wins over the environment (§4.4c precedent) ------------------

def test_the_marker_overrides_the_environment(tmp_path, monkeypatch):
    for var, val in [
        ("WASHFISCAL_VENDPAGO_USERNAME", "u"), ("WASHFISCAL_VENDPAGO_PASSWORD", "p"),
        ("WASHFISCAL_CNPJ", "12345678000195"), ("WASHFISCAL_COD_MUNICIPIO", "3205309"),
        ("WASHFISCAL_COD_TRIB_NACIONAL", "141001"), ("WASHFISCAL_COD_NBS", "126019000"),
        ("WASHFISCAL_PFX_PATH", "certificado.pfx"), ("WASHFISCAL_PFX_PASSWORD", "x"),
        ("WASHFISCAL_AMBIENTE", "homologacao"), ("WASHFISCAL_EMIT_SINCE", "2026-07-13"),
        ("WASHFISCAL_DATA_DIR", str(tmp_path)),
    ]:
        monkeypatch.setenv(var, val)

    assert Config.from_env().cod_trib_nacional == "141001"

    perfil.FISCAL.gravar(tmp_path, {"cod_trib_nacional": "080101",
                                    "reg_ap_trib_sn": "2",
                                    "cod_municipio_prestacao": "3205309"},
                         "dono", "homologacao")
    cfg = Config.from_env()
    assert cfg.cod_trib_nacional == "080101"
    assert cfg.reg_ap_trib_sn == "2"
    assert cfg.cod_municipio_prestacao == "3205309"
    # Untouched fields still come from the environment.
    assert cfg.cod_nbs == "126019000"


# --- the daemon must not keep emitting a profile that changed (§4.4d) --------

class _FakeRunner:
    """`perfil_changed` touches only `self.cfg`, so building a real Runner
    (which loads a .pfx and opens a database) would test the fixture, not the
    behaviour. Same shape as the alíquota's fake, for the same reason."""

    def __init__(self, cfg):
        self.cfg = cfg

    _como_texto = Runner._como_texto


def _cfg(tmp_path, **over):
    from dataclasses import replace
    from .test_core import make_cfg
    return replace(make_cfg(tmp_path), **over)


def test_a_changed_profile_asks_the_daemon_to_restart(tmp_path):
    """A daemon left running keeps emitting the código de tributação it started
    with, and nothing fails — the document authorizes either way, which is what
    makes the silence expensive."""
    running = _cfg(tmp_path, cod_trib_nacional="141001")
    perfil.FISCAL.gravar(running.data_dir, {"cod_trib_nacional": "141001"},
                         "op", running.ambiente)
    assert Runner.perfil_changed(_FakeRunner(running)) is False

    perfil.FISCAL.gravar(running.data_dir, {"cod_trib_nacional": "080101"},
                         "op", running.ambiente)
    assert Runner.perfil_changed(_FakeRunner(running)) is True


def test_reconfirming_an_unchanged_profile_costs_no_cycle(tmp_path):
    """Compared by value, not mtime — re-confirming is an ordinary act."""
    running = _cfg(tmp_path, cod_nbs="126019000")
    perfil.FISCAL.gravar(running.data_dir, {"cod_nbs": "126019000"}, "op",
                         running.ambiente)
    perfil.FISCAL.gravar(running.data_dir, {"cod_nbs": "126019000"}, "op",
                         running.ambiente)
    assert Runner.perfil_changed(_FakeRunner(running)) is False


def test_an_unreadable_profile_does_not_cause_a_restart_loop(tmp_path):
    """`Config` already logged and fell back; restarting into the same fallback
    would turn a reporting problem into a crash loop."""
    running = _cfg(tmp_path)
    (running.data_dir / perfil.PERFIL_MARKER).write_text("{broken",
                                                         encoding="utf-8")
    assert Runner.perfil_changed(_FakeRunner(running)) is False


# --- the portal group (§4.4d) -----------------------------------------------

@pytest.mark.parametrize("nome,bom,esperado", [
    ("empresa_nome", "  Lavanderia do Zé  ", "Lavanderia do Zé"),
    ("empresa_cidade", "Linhares/ES", "Linhares/ES"),
    ("whatsapp", "(27) 99999-8888", "27999998888"),
    ("whatsapp", "", ""),
    ("avaliacao_url", "https://g.page/r/x", "https://g.page/r/x"),
    ("portal_url", "https://nfse.exemplo.com.br/", "https://nfse.exemplo.com.br"),
    ("portal_url", "nfse.exemplo.com.br", "nfse.exemplo.com.br"),
    ("endereco", "Rua A, 1\nCentro", "Rua A, 1 Centro"),
])
def test_a_good_portal_value_is_accepted_and_normalised(nome, bom, esperado):
    assert perfil.PORTAL.validar(nome, bom, "producao") == esperado


@pytest.mark.parametrize("nome,ruim", [
    ("empresa_nome", ""),                     # the portal would show the placeholder
    ("empresa_razao", ""),                    # LGPD controller line
    ("empresa_cidade", ""),
    ("empresa_nome", "x" * 61),
    ("whatsapp", "123"),                      # unparseable = a broken link
    ("avaliacao_url", "g.page/r/x"),          # not a full URL
    ("portal_url", "nfse.exemplo.com.br/consulta"),   # a path, not a host
    ("portal_url", "exemplo"),                # no dot: not a hostname
])
def test_a_bad_portal_value_is_refused(nome, ruim):
    with pytest.raises(PerfilInvalido):
        perfil.PORTAL.validar(nome, ruim, "producao")


def test_the_logo_path_is_not_settable_from_a_form():
    """It is a filesystem path the portal opens and serves, so a field for it
    would be a file-read primitive pointed at whatever the container can
    reach."""
    assert "logo_path" not in perfil.PORTAL.por_nome
    assert not any("LOGO" in c.env for c in perfil.PORTAL.campos)


def test_no_portal_field_can_reach_a_fiscal_one():
    """The two groups are separate files precisely so a form posting one cannot
    write the other; the field names must not overlap either."""
    assert not (set(perfil.FISCAL.por_nome) & set(perfil.PORTAL.por_nome))
    for grupo in perfil.GRUPOS:
        for proibido in ("cnpj", "cod_municipio", "serie_dps", "ambiente",
                         "emit_since", "role", "aliquota_sn", "pfx_password"):
            assert proibido not in grupo.por_nome


def test_the_two_groups_never_share_a_file():
    assert perfil.FISCAL.marker != perfil.PORTAL.marker


def test_the_portal_marker_overrides_the_environment(tmp_path, monkeypatch):
    from washfiscal.config import Branding

    monkeypatch.setenv("WASHFISCAL_EMPRESA_NOME", "Do .env")
    assert Branding.from_env("11222333000181").nome == "Do .env"

    perfil.PORTAL.gravar(tmp_path, {"empresa_nome": "Do painel"}, "op",
                         "producao")
    marca = Branding.from_env("11222333000181", tmp_path, "producao")
    assert marca.nome == "Do painel"
    # And it is no longer "still the packaged default".
    assert marca.unconfigured is False


def test_a_bad_stored_portal_field_costs_only_itself(tmp_path, caplog):
    (tmp_path / perfil.PORTAL_MARKER).write_text(
        json.dumps({"campos": {"empresa_nome": "Lava Bem",
                               "whatsapp": "nao-e-telefone"}}),
        encoding="utf-8")
    with caplog.at_level("ERROR"):
        aplicado = perfil.PORTAL.aplicar(tmp_path, "producao")
    assert aplicado == {"empresa_nome": "Lava Bem"}
    assert "whatsapp" in caplog.text


def test_an_unreadable_portal_marker_names_the_right_consequence(tmp_path, caplog):
    """One message for both groups would be the useful half of neither: this
    one has nothing to do with what the notas declare."""
    (tmp_path / perfil.PORTAL_MARKER).write_text("{nope", encoding="utf-8")
    with caplog.at_level("ERROR"):
        assert perfil.PORTAL.ler(tmp_path) == {}
    assert "client portal" in caplog.text
    assert "notas" not in caplog.text


def test_a_portal_url_alone_does_not_count_as_configured(tmp_path, monkeypatch):
    """The warning exists for exactly this tenant: someone who set the address
    their poster points at and never noticed the page still shows the placeholder."""
    from washfiscal.config import _BRANDING_VARS, Branding
    for var in _BRANDING_VARS:
        monkeypatch.delenv(var, raising=False)

    perfil.PORTAL.gravar(tmp_path, {"portal_url": "nfse.exemplo.com.br"},
                         "op", "producao")
    marca = Branding.from_env("11222333000181", tmp_path, "producao")
    assert marca.portal_url == "nfse.exemplo.com.br"
    assert marca.unconfigured is True
