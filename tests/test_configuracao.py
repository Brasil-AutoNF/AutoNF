"""The /configuracao page (§4.4d): what it shows, what it refuses to save, and
the two things it must never do — preview by writing, or save half a profile."""
from __future__ import annotations

from dataclasses import replace

import pytest

from washfiscal import perfil
from washfiscal.admin import configuracao
from washfiscal.config import Branding

from .test_core import make_cfg


BOM = {
    "cod_trib_nacional": "141001",
    "cod_nbs": "126019000",
    "cod_municipio_prestacao": "",
    "reg_ap_trib_sn": "1",
    "descricao_servico": "Lavagem em {paid_at}",
    "descricao_recarga": "Credito pre-pago em {date}",
    "empresa_nome": "Lavanderia do Zé",
    "empresa_razao": "Zé Lavagem Ltda",
    "empresa_cidade": "Linhares/ES",
    "empresa_titulo": "",
    "empresa_marca": "",
    "endereco": "Rua das Flores, 100",
    "whatsapp": "27999998888",
    "avaliacao_url": "",
    "portal_url": "nfse.lavanderiadoze.com.br",
}


@pytest.fixture
def cfg(tmp_path):
    return make_cfg(tmp_path)


# --- the form ---------------------------------------------------------------

def test_every_published_field_comes_back_even_when_the_browser_omits_it():
    """A cleared field and an absent one must not look alike: one is a decision
    (remove the WhatsApp link), the other is a browser quirk."""
    vindo = configuracao.do_formulario({"cod_nbs": "126019000"})
    esperado = {c.nome for g in perfil.GRUPOS for c in g.campos}
    assert set(vindo) == esperado
    assert vindo["empresa_nome"] == ""


def test_nothing_outside_the_published_fields_survives_the_form():
    """A hand-posted body must not be able to name something Config reads."""
    vindo = configuracao.do_formulario(
        {"emit_since": "2020-01-01", "ambiente": "producao", "senha": "x"})
    assert "emit_since" not in vindo
    assert "ambiente" not in vindo
    assert "senha" not in vindo


def test_every_bad_field_is_reported_at_once(cfg):
    """Fifteen inputs and one error per round trip is how a setup page becomes
    the thing a tenant gives up on."""
    ruim = dict(BOM, cod_trib_nacional="14", cod_nbs="nope", whatsapp="123")
    with pytest.raises(configuracao.Recusado) as exc:
        configuracao.validar(ruim, cfg.ambiente)
    assert set(exc.value.erros) == {"cod_trib_nacional", "cod_nbs", "whatsapp"}


def test_the_form_is_prefilled_from_disk_not_from_a_stale_config(cfg):
    """The admin server's Config is built at startup and never reloaded, so
    after the first save it holds values nothing uses — and this dict is what
    an operator would re-submit believing they had changed nothing."""
    perfil.FISCAL.gravar(cfg.data_dir, {"cod_trib_nacional": "080101"},
                         "op", cfg.ambiente)
    assert configuracao.valores_atuais(cfg)["cod_trib_nacional"] == "080101"
    # Untouched fields still come from the live Config.
    assert configuracao.valores_atuais(cfg)["cod_nbs"] == cfg.cod_nbs


# --- saving -----------------------------------------------------------------

def test_a_good_form_reaches_both_markers(cfg):
    configuracao.salvar(cfg, BOM, "dono")
    assert perfil.FISCAL.ler(cfg.data_dir)["cod_trib_nacional"] == "141001"
    assert perfil.PORTAL.ler(cfg.data_dir)["empresa_nome"] == "Lavanderia do Zé"
    # Neither file holds the other's fields.
    assert "empresa_nome" not in perfil.FISCAL.ler(cfg.data_dir)
    assert "cod_trib_nacional" not in perfil.PORTAL.ler(cfg.data_dir)


def test_one_bad_fiscal_field_saves_nothing_at_all(cfg):
    """The must-NOT. A partial save would leave the deployment running on some
    values the operator chose and some they did not — the one state the preview
    cannot show them — and the portal group is written first, so a fiscal
    mistake must not land the company details either."""
    with pytest.raises(configuracao.Recusado):
        configuracao.salvar(cfg, dict(BOM, cod_trib_nacional="x"), "op")
    assert not (cfg.data_dir / perfil.PERFIL_MARKER).exists()
    assert not (cfg.data_dir / perfil.PORTAL_MARKER).exists()


def test_one_bad_portal_field_does_not_change_a_single_nota(cfg):
    with pytest.raises(configuracao.Recusado):
        configuracao.salvar(cfg, dict(BOM, whatsapp="nope"), "op")
    assert not (cfg.data_dir / perfil.PERFIL_MARKER).exists()


def test_a_saved_profile_is_what_the_next_boot_would_load(cfg, monkeypatch):
    """End to end through the real `aplicar`, because the file sits on disk
    between the write and the read and that is where a value stops being the
    one the operator confirmed."""
    configuracao.salvar(cfg, dict(BOM, cod_municipio_prestacao="3203205"), "op")
    aplicado = perfil.FISCAL.aplicar(cfg.data_dir, cfg.ambiente)
    assert aplicado["cod_municipio_prestacao"] == "3203205"
    guardado = perfil.PORTAL.aplicar(cfg.data_dir, cfg.ambiente)
    assert guardado["whatsapp"] == "27999998888"   # normalised to digits


def test_clearing_a_field_is_a_decision_not_a_fallback(cfg, monkeypatch):
    """Emptying the WhatsApp removes every contact link on the portal. Falling
    back to the environment there would answer "I have no number" by publishing
    the packaged one, which belongs to another company."""
    monkeypatch.setenv("WASHFISCAL_WHATSAPP", "5527999990000")
    configuracao.salvar(cfg, dict(BOM, whatsapp=""), "op")
    marca = Branding.from_env(cfg.cnpj, cfg.data_dir, cfg.ambiente)
    assert marca.whatsapp == ""
    assert marca.tem_contato is False


# --- the preview ------------------------------------------------------------

def test_the_preview_shows_the_pending_values_not_the_stored_ones(cfg):
    pendente = configuracao.cfg_pendente(
        cfg, configuracao.validar(dict(BOM, cod_trib_nacional="080101"),
                                  cfg.ambiente))
    assert pendente.cod_trib_nacional == "080101"
    assert cfg.cod_trib_nacional == "141001"     # untouched


def test_the_preview_reads_the_aliquota_from_its_own_marker(cfg):
    """It is not a field on this page but it is printed on every nota shown,
    and this server's Config holds whatever it was at startup. Notas nº 1–18
    disclosed 0.00 for this class of reason."""
    from washfiscal.admin import aliquota
    aliquota.confirmar(cfg, "8.50", "op")
    pendente = configuracao.cfg_pendente(
        cfg, configuracao.validar(BOM, cfg.ambiente))
    assert pendente.aliquota_sn == "8.50"
    assert cfg.aliquota_sn == "6.00"


def test_the_preview_writes_nothing(cfg):
    """It reserves no número, opens nothing for writing and reaches nobody —
    which is why it is behind the session alone and not a second factor."""
    from washfiscal.admin import nota_preview

    antes = sorted(p.name for p in cfg.data_dir.iterdir())
    html = nota_preview.blocos(configuracao.cfg_pendente(
        cfg, configuracao.validar(BOM, cfg.ambiente)))
    assert "141001" in html
    assert sorted(p.name for p in cfg.data_dir.iterdir()) == antes
    assert not (cfg.data_dir / perfil.PERFIL_MARKER).exists()


def test_the_preview_is_built_from_the_document_the_emitter_would_send(cfg):
    """Not a description of the nota — the nota. A preview that agrees with the
    emitter by coincidence will one day reassure an operator about a document
    that no longer looks like that."""
    from washfiscal.admin import nota_preview

    pendente = configuracao.cfg_pendente(
        cfg, configuracao.validar(
            dict(BOM, descricao_servico="Lavanderia do Zé em {paid_at}"),
            cfg.ambiente))
    html = nota_preview.blocos(pendente)
    assert "Lavanderia do Zé em" in html
    # The DPS id is composed from CNPJ/cLocEmi/série, none of which this page
    # can touch (§4.3) — so it must be the same one the emitter would build.
    assert f"DPS{cfg.cod_municipio}2{cfg.cnpj}" in html


# --- rendering --------------------------------------------------------------

def test_the_page_never_echoes_the_password_back(cfg):
    pagina = configuracao.render(cfg, "", configuracao.do_formulario(
        dict(BOM, senha="hunter2", codigo="123456")))
    assert "hunter2" not in pagina
    assert "123456" not in pagina


def test_the_page_warns_while_the_portal_still_says_aqua_magic(cfg, monkeypatch):
    for var in ("WASHFISCAL_EMPRESA_NOME", "WASHFISCAL_EMPRESA_RAZAO",
                "WASHFISCAL_EMPRESA_CIDADE", "WASHFISCAL_WHATSAPP",
                "WASHFISCAL_AVALIACAO_URL", "WASHFISCAL_LOGO_PATH",
                "WASHFISCAL_EMPRESA_TITULO", "WASHFISCAL_EMPRESA_MARCA"):
        monkeypatch.delenv(var, raising=False)
    outro = replace(cfg, cnpj="11222333000181")
    assert "dados de exemplo" in configuracao.render(
        outro, "", configuracao.valores_atuais(outro))
    # ...and stops once the operator has said who they are.
    configuracao.salvar(outro, BOM, "op")
    assert "dados de exemplo" not in configuracao.render(
        outro, "", configuracao.valores_atuais(outro))
