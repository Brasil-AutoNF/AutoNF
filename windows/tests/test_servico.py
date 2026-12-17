"""The supervisor (spec §6.1) and what the tray is told (§6.2)."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path

import pytest

from autonf import __main__ as cli
from autonf import estado, locais, supervisor


class Proc:
    _pid = 100

    def __init__(self, argv, env=None, **_):
        Proc._pid += 1
        self.pid, self.argv, self.env = Proc._pid, argv, env
        self.codigo = None
        self.terminado = self.morto = False

    def poll(self):
        return self.codigo

    def terminate(self):
        self.terminado = True
        self.codigo = 0

    def wait(self, timeout=None):
        return self.codigo

    def kill(self):
        self.morto = True


class Relogio:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def montar(cert=True, painel=True):
    iniciados: list[Proc] = []

    def popen(argv, **kw):
        p = Proc(argv, **kw)
        iniciados.append(p)
        return p
    rel = Relogio()
    sup = supervisor.Supervisor(
        ambiente=lambda: {"WASHFISCAL_PFX_PATH": "x",
                          "WASHFISCAL_PFX_PASSWORD": "y"},
        popen=popen, relogio=rel, cert_ok=lambda env: cert,
        pedido=lambda: painel["quer"] if isinstance(painel, dict) else painel)
    return sup, iniciados, rel


def test_it_starts_the_three_processes_on_loopback():
    sup, iniciados, _ = montar()
    sup.passo()
    nomes = [p.argv[p.argv.index("wf") + 1] for p in iniciados]
    assert nomes == ["daemon", "portal-serve", "audit-serve"]
    for p in iniciados[1:]:
        assert p.argv[p.argv.index("--host") + 1] == "127.0.0.1"
    # The panel runs on demand, so the monitor never counts it: its stopping
    # when the window closes must not read as a process gone missing.
    assert sup.vivos() == {"daemon": 1, "portal-serve": 1, "cloudflared": 0}


def test_the_panel_starts_only_when_asked_and_stops_when_nobody_looks():
    quer = {"quer": False}
    sup, iniciados, rel = montar(painel=quer)
    sup.passo()
    nomes = [p.argv[p.argv.index("wf") + 1] for p in iniciados]
    assert nomes == ["daemon", "portal-serve"]
    quer["quer"] = True
    sup.passo()
    painel = iniciados[-1]
    assert painel.argv[painel.argv.index("wf") + 1] == "audit-serve"
    sup.passo()
    assert len(iniciados) == 3                # running, not started twice
    quer["quer"] = False
    sup.passo()
    assert painel.terminado
    assert sup.filhos[2].proc is None
    rel.t += 1
    sup.passo()
    assert len(iniciados) == 3                # a stop is not a crash to restart


def test_an_idle_stop_carries_no_backoff_into_the_next_open():
    quer = {"quer": True}
    sup, iniciados, rel = montar(painel=quer)
    sup.passo()
    iniciados[-1].codigo = 1                  # a crash grows the backoff
    sup.passo()
    quer["quer"] = False
    sup.passo()
    quer["quer"] = True
    sup.passo()                               # opened again: starts at once
    assert iniciados[-1].argv[iniciados[-1].argv.index("wf") + 1] == "audit-serve"
    assert len(iniciados) == 4


def test_the_request_is_a_recent_touch(tmp_path, monkeypatch):
    f = tmp_path / "pedidos" / "painel"
    monkeypatch.setattr(locais, "arquivo_pedido_painel", lambda: f)
    assert not supervisor.painel_pedido_recente()
    f.parent.mkdir()
    f.touch()
    assert supervisor.painel_pedido_recente()
    velho = time.time() - supervisor.PAINEL_OCIOSO_APOS - 1
    os.utime(f, (velho, velho))
    assert not supervisor.painel_pedido_recente()


def test_children_carry_the_mark_that_lets_wf_start_a_daemon():
    sup, iniciados, _ = montar()
    sup.passo()
    assert all(p.env["AUTONF_FILHO"] == "1" for p in iniciados)


def test_no_usable_certificate_holds_only_the_daemon_back():
    sup, iniciados, rel = montar(cert=False)
    sup.passo()
    assert [p.argv[-1] if "daemon" in p.argv else "srv" for p in iniciados] \
        == ["srv", "srv"]
    rel.t += supervisor.ESPERA_CERTIFICADO
    sup.passo()
    assert not any("daemon" in p.argv for p in iniciados)


def test_a_crash_is_restarted_with_growing_backoff():
    sup, iniciados, rel = montar()
    sup.passo()
    daemon = iniciados[0]
    daemon.codigo = 1
    sup.passo()                               # notices the exit
    rel.t += supervisor.BACKOFF_INICIAL - 1
    sup.passo()
    assert len(iniciados) == 3                # not yet
    rel.t += 1
    sup.passo()
    assert len(iniciados) == 4                # restarted after 15 s
    iniciados[-1].codigo = 1
    sup.passo()
    rel.t += supervisor.BACKOFF_INICIAL
    sup.passo()
    assert len(iniciados) == 4                # now it waits 30 s
    rel.t += supervisor.BACKOFF_INICIAL
    sup.passo()
    assert len(iniciados) == 5


def test_the_backoff_resets_once_a_process_has_been_up_a_while():
    sup, iniciados, rel = montar()
    sup.passo()
    f = sup.filhos[0]
    f.espera = supervisor.BACKOFF_MAXIMO
    rel.t += supervisor.ESTAVEL_APOS
    sup.passo()
    assert f.espera == supervisor.BACKOFF_INICIAL


def test_stopping_terminates_every_child():
    sup, iniciados, _ = montar()
    sup.passo()
    sup.parar()
    assert all(p.terminado for p in iniciados)
    assert sup.vivos()["daemon"] == 0


# --- the decrypted key on disk ------------------------------------------------

def _chave(pasta):
    pasta.mkdir(parents=True, exist_ok=True)
    f = pasta / "govapi-abc-key.pem"
    f.write_text("chave")
    return f


def test_each_child_has_its_own_temp_folder():
    sup, iniciados, _ = montar()
    sup.passo()
    pastas = [p.env["TEMP"] for p in iniciados]
    assert len(set(pastas)) == 3
    for p in iniciados:
        assert p.env["TMP"] == p.env["TEMP"] and os.path.isdir(p.env["TEMP"])


def test_stopping_removes_the_keys_the_children_left():
    """`terminate` on Windows is TerminateProcess: no `atexit`, so the child
    never deletes the decrypted key it wrote for mTLS."""
    sup, iniciados, _ = montar()
    sup.passo()
    chaves = [_chave(Path(p.env["TEMP"])) for p in iniciados]
    sup.parar()
    assert not any(c.exists() for c in chaves)


def test_a_crashed_childs_key_goes_and_its_siblings_stays():
    sup, iniciados, _ = montar()
    sup.passo()
    daemon, portal = (_chave(Path(p.env["TEMP"])) for p in iniciados[:2])
    iniciados[0].codigo = 1
    sup.passo()
    assert not daemon.exists() and portal.exists()


def test_closing_the_panel_removes_its_key():
    quer = {"quer": True}
    sup, iniciados, _ = montar(painel=quer)
    sup.passo()
    chave = _chave(Path(iniciados[-1].env["TEMP"]))
    quer["quer"] = False
    sup.passo()
    assert not chave.exists()


def test_a_start_sweeps_what_a_power_cut_or_an_older_version_left():
    raiz = locais.pasta_dados() / "tmp"
    antiga, do_filho = _chave(raiz), _chave(raiz / "daemon")
    sup, iniciados, _ = montar()
    sup.rodar(lambda _: True)
    assert not antiga.exists() and not do_filho.exists()


# --- `autonf wf` ------------------------------------------------------------

@pytest.mark.parametrize("comando", sorted(cli.SO_PELO_SERVICO))
def test_a_second_daemon_cannot_be_started_by_hand(comando, monkeypatch, capsys):
    """CONTRACT §4.1: two daemons each emit an invoice for every sale."""
    monkeypatch.delenv(cli.MARCA_FILHO, raising=False)
    import washfiscal.__main__ as wfm
    monkeypatch.setattr(wfm, "main", lambda: pytest.fail("rodou"))
    assert cli.main(["wf", comando]) == 2
    assert "só roda pelo serviço" in capsys.readouterr().err


def test_the_service_child_may(monkeypatch):
    monkeypatch.setenv(cli.MARCA_FILHO, "1")
    import washfiscal.__main__ as wfm
    chamado = []
    monkeypatch.setattr(wfm, "main", lambda: chamado.append(1) or 0)
    assert cli.main(["wf", "daemon"]) == 0
    assert chamado == [1]


# --- the tray's verdict -----------------------------------------------------

def _estado(**condicoes):
    return {"condicoes": {k: {"alertado": True, "texto": v}
                          for k, v in condicoes.items()}}


SONDA = {"ambiente": "producao",
         "sinais": {"ingest": {"idade_s": 12}}}


def test_nothing_alerted_is_green():
    r = estado.resumir(_estado(), SONDA)
    assert r["cor"] == estado.VERDE
    assert "12 s" in r["linha"]


def test_money_conditions_are_red_and_lead():
    r = estado.resumir(_estado(varredura="saldo velho",
                               nao_declarado="R$ 17,90 com nota não autorizada"),
                       SONDA)
    assert r["cor"] == estado.VERMELHO
    assert r["linha"].startswith("R$ 17,90")


def test_other_conditions_are_yellow():
    r = estado.resumir(_estado(certificado="A1 vence em 5 dia(s)"), SONDA)
    assert r["cor"] == estado.AMARELO


def test_a_condition_not_yet_past_its_threshold_is_not_shown():
    e = {"condicoes": {"nao_declarado": {"alertado": False, "texto": "x"}}}
    assert estado.resumir(e, SONDA)["cor"] == estado.VERDE


def test_homologacao_says_so_on_every_line():
    r = estado.resumir(_estado(), {**SONDA, "ambiente": "homologacao"})
    assert r["linha"].startswith("[homologação")


def test_a_missing_or_stale_file_is_red(tmp_path):
    f = tmp_path / "bandeja.json"
    assert estado.ler(f)["cor"] == estado.VERMELHO
    estado.gravar(estado.resumir(_estado(), SONDA), f)
    assert estado.ler(f)["cor"] == estado.VERDE
    velho = time.time() + estado.VELHO_APOS_S + 1
    assert estado.ler(f, agora=velho)["cor"] == estado.VERMELHO


def test_the_tray_file_identifies_nobody():
    """Users may read the estado folder. A probe full of identities must come
    out of `resumir` with none of them."""
    sonda = {**SONDA, "cnpj": "11222333000181", "tomador": "Fulano de Tal",
             "dinheiro": {"nao_declarado": {"notas": [{"chave": "9" * 50}]}}}
    r = json.dumps(estado.resumir(_estado(), sonda))
    for proibido in ("11222333000181", "Fulano", "9" * 50):
        assert proibido not in r


def test_the_status_probe_runs_the_monitors_own_rules(monkeypatch):
    """No second opinion (CONTRACT §7): the verdict comes from vigia.avaliar."""
    import washfiscal.vigia.avaliar as av
    import washfiscal.vigia.sonda as so
    sup, _, _ = montar()
    doc = {"ambiente": "homologacao", "sinais": {"ingest": {"idade_s": 3}}}
    monkeypatch.setattr(so, "coletar", lambda cfg, desde, proc=None: dict(doc))
    visto = {}
    original = av.avaliar

    def espia(estado_, leitura, agora):
        visto["leitura"] = leitura
        return original(estado_, leitura, agora)
    monkeypatch.setattr(av, "avaliar", espia)
    r = sup.atualizar_estado(cfg_fn=lambda: object())
    assert visto["leitura"]["sonda"]["processos"] == sup.vivos()
    assert locais.arquivo_bandeja().exists()
    assert r["cor"] in (estado.VERDE, estado.AMARELO, estado.VERMELHO)


def test_a_probe_that_fails_still_writes_a_file(monkeypatch):
    sup, _, _ = montar()

    def quebra():
        raise RuntimeError("unable to open database file")
    r = sup.atualizar_estado(cfg_fn=quebra)
    assert r["cor"] == estado.AMARELO
    assert "Iniciando" in r["linha"]


# --- a night the PC was off -------------------------------------------------

from datetime import timedelta, timezone  # noqa: E402

BRT = timezone(timedelta(hours=-3))


def test_a_stop_across_midnight_warns_for_the_rest_of_that_day():
    ontem_18h = datetime(2026, 11, 30, 18, 2, tzinfo=BRT)
    hoje_8h = datetime(2026, 12, 1, 8, 15, tzinfo=BRT)
    assert estado.registrar_parada(hoje_8h, ontem_18h.timestamp())
    aviso = estado.aviso_parada(hoje_8h + timedelta(hours=3), 7)
    assert aviso.startswith("Parado 30/11 18:02 a 01/12 08:15")
    assert "recargas" in aviso and "lavagens" not in aviso
    # Today's are still on the ERP's report and the daemon reads them: telling
    # the operator to issue those by hand invites a double declaration.
    assert "recargas até 30/11 sem nota" in aviso
    r = estado.resumir({"condicoes": {}}, SONDA, avisos=[aviso])
    assert r["cor"] == estado.AMARELO and r["linha"] == aviso
    # The next day it is history, not a warning.
    assert estado.aviso_parada(hoje_8h + timedelta(days=1), 7) is None


def test_the_warning_fits_the_tray_tooltip_in_homologacao():
    desde = datetime(2026, 11, 20, 18, 2, tzinfo=BRT)
    ate = datetime(2026, 12, 1, 8, 15, tzinfo=BRT)
    estado.registrar_parada(ate, desde.timestamp())
    aviso = estado.aviso_parada(ate, 7)
    assert "lavagens com +7 dias" in aviso
    r = estado.resumir({"condicoes": {}}, {**SONDA, "ambiente": "homologacao"},
                       avisos=[aviso])
    from autonf import bandeja
    # Whole, not cut: the instruction is the last words.
    assert bandeja.dica(r) == "AutoNF: " + r["linha"]
    assert len(bandeja.dica(r)) <= 127 and r["linha"].endswith("emita à mão")


def test_the_overnight_warning_fits_whole_in_homologacao():
    """0.1.5 cut the 07/12 stop to "emita à mã" (128 characters)."""
    desde = datetime(2026, 12, 7, 21, 42, tzinfo=BRT)
    ate = datetime(2026, 12, 8, 8, 34, tzinfo=BRT)
    estado.registrar_parada(ate, desde.timestamp())
    aviso = estado.aviso_parada(ate, 7)
    r = estado.resumir({"condicoes": {}}, {**SONDA, "ambiente": "homologacao"},
                       avisos=[aviso])
    from autonf import bandeja
    assert bandeja.dica(r).endswith("emita à mão")
    assert len(bandeja.dica(r)) <= 127


def test_a_line_too_long_for_the_tooltip_is_cut_at_a_word():
    from autonf import bandeja
    linha = "palavra " * 30 + "final"
    d = bandeja.dica({"linha": linha})
    assert len(d) <= 127 and d.endswith("palavra…")
    assert bandeja.dica({"linha": "curta"}) == "AutoNF: curta"


def test_a_stop_within_the_day_or_a_first_start_is_no_warning():
    hoje_8h = datetime(2026, 12, 1, 8, 15, tzinfo=BRT)
    assert estado.registrar_parada(hoje_8h, None) is None
    assert estado.registrar_parada(
        hoje_8h, (hoje_8h - timedelta(hours=1)).timestamp()) is None
    assert estado.aviso_parada(hoje_8h, 7) is None


def test_the_supervisor_checks_once_before_its_first_write(monkeypatch):
    sup, _, _ = montar()
    bandeja_json = locais.arquivo_bandeja()
    bandeja_json.parent.mkdir(parents=True, exist_ok=True)
    bandeja_json.write_text("{}")
    dois_dias = time.time() - 2 * 86400
    os.utime(bandeja_json, (dois_dias, dois_dias))
    r = sup.atualizar_estado(cfg_fn=lambda: (_ for _ in ()).throw(
        RuntimeError("x")))
    assert estado.arquivo_parada().exists()
    estado.arquivo_parada().unlink()
    sup.atualizar_estado(cfg_fn=lambda: (_ for _ in ()).throw(RuntimeError("x")))
    assert not estado.arquivo_parada().exists()       # once per start
    assert r["cor"] == estado.AMARELO


def test_the_daemon_catches_up_a_week_of_washes_after_a_start(monkeypatch):
    from autonf import instalacao
    monkeypatch.setattr(instalacao, "ler_env", lambda: {})
    monkeypatch.setattr(instalacao, "ler_segredos",
                        lambda: {"pfx_password": "x"})
    env = instalacao.ambiente_processo({})
    assert env["WASHFISCAL_POLL_DAYS_INICIO"] == "7"
    # §4.2d: a PC that was off asks before emitting what it missed, and never
    # emits another month's sale.
    assert env["WASHFISCAL_RETER_APOS_PARADA_MIN"] == "30"
    assert env["WASHFISCAL_RETER_VIRADA_MES"] == "1"
    assert "WASHFISCAL_POLL_DAYS_INICIO" in instalacao.CALCULADAS
