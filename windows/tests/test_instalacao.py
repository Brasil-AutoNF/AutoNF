"""Where things live, who the service is, and the environment it gets."""

from __future__ import annotations

import json

import pytest

from autonf import diagnostico, instalacao, janela, locais


def test_the_service_sid_is_the_one_windows_derives():
    """Pinned against a SID Windows itself publishes for a service virtual
    account: NT SERVICE\\TrustedInstaller."""
    assert locais.sid_de_servico("TrustedInstaller") == (
        "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464")
    assert locais.sid_de_servico("trustedinstaller") == \
        locais.sid_de_servico("TrustedInstaller")


def test_the_service_sid_is_one_segredo_will_accept():
    from washfiscal import segredo
    assert segredo._SID_DE_SERVICO.match(locais.SID_SERVICO)


def test_the_env_file_holds_only_keys_we_write():
    with pytest.raises(instalacao.ConfigInvalida):
        instalacao.formatar_env({"WASHFISCAL_DATA_DIR": "/elsewhere"})
    with pytest.raises(instalacao.ConfigInvalida):
        instalacao.formatar_env({"WASHFISCAL_AMBIENTE": "homologacao\n"
                                 "WASHFISCAL_AMBIENTE=producao"})


def test_a_foreign_line_in_the_file_is_refused_not_ignored():
    locais.pasta_config().mkdir(parents=True)
    locais.arquivo_env().write_text("WASHFISCAL_AMBIENTE=homologacao\n"
                                    "WASHFISCAL_DR_TAKEOVER=1\n")
    with pytest.raises(instalacao.ConfigInvalida):
        instalacao.ler_env()


def _instalar(env=None):
    locais.pasta_config().mkdir(parents=True, exist_ok=True)
    instalacao.gravar_env(env or {"WASHFISCAL_AMBIENTE": "homologacao",
                                  "WASHFISCAL_CNPJ": "11222333000181"})
    instalacao.gravar_segredos({"pfx_password": "s3nha"})


def test_the_environment_is_built_never_inherited():
    """A WASHFISCAL_* a user set in their profile must not reach the service."""
    _instalar()
    env = instalacao.ambiente_processo({
        "PATH": "p", "WASHFISCAL_AMBIENTE": "producao",
        "WASHFISCAL_EMIT_SINCE": "2020-01-01",
        "WASHFISCAL_DATA_DIR": "/outro"})
    assert env["WASHFISCAL_AMBIENTE"] == "homologacao"
    assert "WASHFISCAL_EMIT_SINCE" not in env
    assert env["WASHFISCAL_DATA_DIR"] == str(locais.pasta_dados())
    assert env["WASHFISCAL_PFX_PASSWORD"] == "s3nha"
    assert env["PATH"] == "p"
    assert env["TEMP"].startswith(str(locais.pasta_dados()))


def test_an_empty_certificate_password_is_refused():
    _instalar()
    instalacao.gravar_segredos({"pfx_password": ""})
    with pytest.raises(instalacao.ConfigInvalida):
        instalacao.ambiente_processo({})


def test_no_installation_says_so():
    with pytest.raises(instalacao.ConfigInvalida, match="assistente"):
        instalacao.ambiente_processo({})


def test_the_window_only_opens_our_own_pages():
    assert janela.url("aliquota").endswith(":8393/aliquota")
    assert janela.url("http://evil/").endswith(":8393/comecar")
    assert janela.url("../../x").startswith("http://127.0.0.1:8393/")


def test_the_panel_has_every_page_the_window_offers():
    """A window link to a page audit-serve does not serve is a dead button."""
    from pathlib import Path
    import washfiscal.admin.audit_view as av
    codigo = Path(av.__file__).read_text(encoding="utf-8")
    for pagina in janela.PAGINAS - {""}:
        assert f'"/{pagina}"' in codigo, pagina


# --- diagnóstico ------------------------------------------------------------

def test_the_diagnostic_carries_no_identity_and_no_money():
    sonda = {
        "ambiente": "homologacao", "role": "production",
        "emit_since": "2025-03-14",   # never today: gerado_em carries today
        "certificado": {"dias": 200, "expira": "2027-06-01"},
        "aliquota": {"valor": "6.00", "stale": True, "dias": None,
                     "fonte": "env"},
        "dinheiro": {
            "backlog_lavagens": {"n": 1, "cents": 1790},
            "nao_declarado": {"n": 1, "cents": 1790,
                              "notas": [{"n_dps": 7, "day": "2026-11-28"}]},
            "notas": {"emitted": {"n": 3}},
            "sequencia": {"serie": "1", "lacunas": 0, "linhas": 3,
                          "reservado": 3, "ultimo": 3}},
        "sinais": {"ingest": {"idade_s": 5, "stale": False},
                   "ancora": {"desde": None}},
        "saldo": {"abertos": {"x": 0}},
        "log": {"linhas": [{"fluxo": "daemon", "nivel": "WARNING",
                            "msg": "'Fulano' names 3 different clients "
                                   "CPF 12345678909"}]},
        "cnpj": "11222333000181",
    }
    rel = diagnostico.redigir(sonda)
    texto = json.dumps(rel, ensure_ascii=False)
    for proibido in ("11222333000181", "Fulano", "12345678909", "1790",
                     "17,90", "2025-03-14", "2027-06-01", "6.00"):
        assert proibido not in texto, proibido
    assert rel["emit_since_definido"] is True
    assert rel["nao_declarado_n"] == 1
    assert rel["log_linhas_por_nivel"] == {"daemon:WARNING": 1}


def test_opening_the_window_asks_for_the_panel(monkeypatch):
    from autonf import supervisor
    assert not supervisor.painel_pedido_recente()
    assert not janela.pedir_painel()          # no installation: no folder
    locais.pasta_pedidos().mkdir(parents=True)
    assert janela.pedir_painel()
    assert supervisor.painel_pedido_recente()


def test_waiting_for_the_panel_gives_up(monkeypatch):
    monkeypatch.setattr(janela, "painel_responde", lambda timeout=1.0: False)
    t = [0.0]
    assert not janela.esperar_painel(5, dormir=lambda s: t.__setitem__(0, t[0] + s),
                                     relogio=lambda: t[0])


def test_the_frozen_service_runs_its_own_exe(monkeypatch, tmp_path):
    import sys
    from autonf import servico_windows
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "autonf.exe"))
    assert servico_windows.comando_servico() == [
        str(tmp_path / "autonf-servico.exe")]
    assert servico_windows.linha_de_comando().endswith("autonf-servico.exe servico")
