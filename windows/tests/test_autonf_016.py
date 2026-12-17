"""0.1.6 (operator 2026-12-16): the optional authenticator, the produção
switch the owner schedules on the panel, and the Muse connection.

The engine side (pages, marker, OAuth) is tested in washfiscal
(`tests/test_autonf_local.py`); here, what AutoNF itself does with them.
"""

from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

from autonf import instalacao, locais, supervisor

from .conftest import CNPJ
from .test_servico import Proc, Relogio

TZ = ZoneInfo("America/Sao_Paulo")


def _instalar(ambiente="homologacao"):
    locais.pasta_config().mkdir(parents=True, exist_ok=True)
    locais.pasta_dados().mkdir(parents=True, exist_ok=True)
    instalacao.gravar_env({"WASHFISCAL_AMBIENTE": ambiente,
                           "WASHFISCAL_CNPJ": CNPJ})
    instalacao.gravar_segredos({"pfx_password": "s3nha"})


def _agendar(dia="2026-12-17", cnpj=CNPJ, emit_since=None):
    from washfiscal.admin import virada
    (locais.pasta_dados() / virada.MARKER).write_text(json.dumps({
        "versao": virada.VERSAO, "agendada_para": f"{dia}T00:00:00-03:00",
        "emit_since": emit_since or dia, "agendada_em": "x",
        "agendada_por": "dono", "cnpj": cnpj}))


# --- the environment ------------------------------------------------------------

def test_the_service_marks_its_panel_as_local():
    _instalar()
    assert instalacao.ambiente_processo({})["WASHFISCAL_PAINEL_LOCAL"] == "1"


def test_the_scheduled_switch_applies_only_after_its_midnight():
    _instalar()
    _agendar()
    env = {"WASHFISCAL_AMBIENTE": "homologacao", "WASHFISCAL_CNPJ": CNPJ}
    antes = datetime(2026, 12, 16, 23, 59, 59, tzinfo=TZ)
    depois = datetime(2026, 12, 17, 0, 0, tzinfo=TZ)
    assert instalacao.virada_efetiva(env, antes) == {}
    assert instalacao.virada_efetiva(env, depois) == {
        "WASHFISCAL_AMBIENTE": "producao", "WASHFISCAL_EMIT_SINCE": "2026-12-17"}
    # autonf.env is never rewritten: the request lives in dados.
    assert instalacao.ler_env()["WASHFISCAL_AMBIENTE"] == "homologacao"


def test_a_marker_for_another_cnpj_or_an_earlier_date_switches_nothing():
    _instalar()
    env = {"WASHFISCAL_AMBIENTE": "homologacao", "WASHFISCAL_CNPJ": CNPJ}
    tarde = datetime(2027, 1, 1, tzinfo=TZ)
    _agendar(cnpj="99999999000199")
    assert instalacao.virada_efetiva(env, tarde) == {}
    _agendar(emit_since="2026-01-01")      # would invoice the whole year
    assert instalacao.virada_efetiva(env, tarde) == {}


def test_an_installation_already_in_producao_keeps_its_own_emit_since():
    _instalar("producao")
    _agendar()
    env = {"WASHFISCAL_AMBIENTE": "producao", "WASHFISCAL_CNPJ": CNPJ,
           "WASHFISCAL_EMIT_SINCE": "2026-12-01"}
    assert instalacao.virada_efetiva(env, datetime(2027, 1, 1, tzinfo=TZ)) == {}


def test_after_midnight_the_service_environment_is_producao(monkeypatch):
    _instalar()
    _agendar("2020-01-01")                 # long past
    env = instalacao.ambiente_processo({})
    assert env["WASHFISCAL_AMBIENTE"] == "producao"
    assert env["WASHFISCAL_EMIT_SINCE"] == "2020-01-01"


# --- the supervisor -------------------------------------------------------------

def _montar(monkeypatch, muse=False, tunel=True, tmp_path=None):
    if tunel:
        exe = tmp_path / "cloudflared.exe"
        exe.write_text("")
        monkeypatch.setenv("AUTONF_CLOUDFLARED", str(exe))
    estado = {"muse": muse}
    monkeypatch.setattr(supervisor, "muse_ligado", lambda: estado["muse"])
    iniciados: list[Proc] = []

    def popen(argv, **kw):
        p = Proc(argv, **kw)
        iniciados.append(p)
        return p
    filhos = supervisor.filhos_padrao()
    for f in filhos:
        if f.condicao is not None:
            f.condicao = lambda: estado["muse"]
    sup = supervisor.Supervisor(
        filhos=filhos,
        ambiente=lambda: {"WASHFISCAL_PFX_PATH": "x", "WASHFISCAL_PFX_PASSWORD": "y"},
        popen=popen, relogio=Relogio(), cert_ok=lambda env: True,
        pedido=lambda: False)
    return sup, iniciados, estado


def _nomes(iniciados):
    return [p.argv[p.argv.index("wf") + 1] if "wf" in p.argv else "cloudflared"
            for p in iniciados]


def test_the_muse_processes_run_only_while_it_is_on(monkeypatch, tmp_path):
    sup, iniciados, estado = _montar(monkeypatch, tmp_path=tmp_path)
    sup.passo()
    assert _nomes(iniciados) == ["daemon", "portal-serve"]
    estado["muse"] = True
    sup.passo()
    assert _nomes(iniciados) == ["daemon", "portal-serve", "mcp-serve", "cloudflared"]
    tunel = iniciados[-1]
    # The tunnel reaches the MCP port and nothing else.
    assert tunel.argv[-2:] == ["--url", f"http://127.0.0.1:{locais.PORTA_MCP}"]
    assert str(locais.PORTA_PAINEL) not in " ".join(tunel.argv)
    mcp = iniciados[2]
    assert mcp.argv[mcp.argv.index("--host") + 1] == "127.0.0.1"
    # Turning it off is a choice, not an outage for the monitor.
    assert sup.vivos() == {"daemon": 1, "portal-serve": 1, "cloudflared": 0}
    estado["muse"] = False
    sup.passo()
    assert tunel.terminado and mcp.terminado


def test_without_a_shipped_cloudflared_only_mcp_serve_starts(monkeypatch, tmp_path):
    monkeypatch.delenv("AUTONF_CLOUDFLARED", raising=False)
    sup, iniciados, estado = _montar(monkeypatch, muse=True, tunel=False,
                                     tmp_path=tmp_path)
    sup.passo()
    assert _nomes(iniciados) == ["daemon", "portal-serve", "mcp-serve"]


def test_the_tunnel_address_is_read_from_its_log_and_cleared_when_off(monkeypatch, tmp_path):
    from washfiscal.admin import muse
    locais.pasta_dados().mkdir(parents=True, exist_ok=True)
    sup, iniciados, estado = _montar(monkeypatch, muse=True, tmp_path=tmp_path)
    sup.passo()
    assert muse.url_publica(locais.pasta_dados()) is None
    locais.arquivo_log_tunel().write_text(
        "INF |  Your quick Tunnel has been created! Visit it at:\n"
        "INF |  https://tres-palavras-aqui.trycloudflare.com\n")
    sup.passo()
    assert muse.url_publica(locais.pasta_dados()) == \
        "https://tres-palavras-aqui.trycloudflare.com"
    estado["muse"] = False
    sup.passo()
    assert muse.url_publica(locais.pasta_dados()) is None


def test_the_children_restart_when_the_switch_takes_effect(monkeypatch, tmp_path):
    _instalar()
    sup, iniciados, _ = _montar(monkeypatch, tmp_path=tmp_path)
    ativo = {"v": {}}
    monkeypatch.setattr(instalacao, "virada_efetiva", lambda env: ativo["v"])
    sup.passo()
    primeiros = list(iniciados)
    assert len(primeiros) == 2
    ativo["v"] = {"WASHFISCAL_AMBIENTE": "producao",
                  "WASHFISCAL_EMIT_SINCE": "2026-12-17"}
    sup.relogio.t += supervisor.INTERVALO_VIRADA
    sup.passo()
    assert all(p.terminado for p in primeiros)
    assert len(iniciados) == 4             # both started again, at once


def test_the_finish_page_runs_the_wizard_elevated():
    """0.1.6 test: "Configurar o AutoNF agora" failed with error 740, because a
    postinstall entry runs unelevated unless told otherwise, and the wizard
    exe demands administrator."""
    from pathlib import Path

    iss = (Path(__file__).resolve().parent.parent / "packaging" / "autonf.iss"
           ).read_text(encoding="utf-8")
    linha = next(x for x in iss.splitlines()
                 if x.startswith('Filename: "{app}\\autonf-configurar.exe"'))
    flags = linha.split("Flags:", 1)[1].split(";", 1)[0].split()
    assert "postinstall" in flags and "runascurrentuser" in flags
    assert "runasoriginaluser" not in flags


def test_uninstall_asks_before_deleting_the_data_and_keeps_by_default():
    """0.1.6 test: the uninstaller left C:\\ProgramData\\AutoNF behind without
    a word. It now asks; "Não" (keep) is the default button and the answer a
    suppressed box gives, and a silent uninstall never deletes."""
    from pathlib import Path

    iss = (Path(__file__).resolve().parent.parent / "packaging" / "autonf.iss"
           ).read_text(encoding="utf-8")
    corpo = iss.split("procedure CurUninstallStepChanged", 1)[1]
    corpo = corpo.split("\nend;", 1)[0]
    assert "usPostUninstall" in corpo
    assert "{commonappdata}\\AutoNF" in corpo
    assert "UninstallSilent()" in corpo
    assert "MB_DEFBUTTON2" in corpo and "IDNO) <> IDYES" in corpo
    # Deleting is reached only after the silent exit and the "Sim" answer.
    assert corpo.index("UninstallSilent()") < corpo.index("DelTree")
    assert corpo.index("IDNO) <> IDYES") < corpo.index("DelTree")


def test_no_installer_script_line_starts_with_a_hash_inside_code():
    """ISPP takes any line starting with "#" as a directive and aborts the
    build ("Unknown preprocessor directive"): only real directives may."""
    from pathlib import Path

    iss = (Path(__file__).resolve().parent.parent / "packaging" / "autonf.iss"
           ).read_text(encoding="utf-8-sig")
    diretivas = ("#define", "#if", "#ifdef", "#ifndef", "#else", "#endif",
                 "#include", "#error", "#elif")
    for n, linha in enumerate(iss.splitlines(), 1):
        if linha.lstrip().startswith("#"):
            assert linha.lstrip().startswith(diretivas), (n, linha)
