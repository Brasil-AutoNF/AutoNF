"""The supervisor (spec §6.1) and what the tray is told (§6.2)."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime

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


def montar(cert=True):
    iniciados: list[Proc] = []

    def popen(argv, **kw):
        p = Proc(argv, **kw)
        iniciados.append(p)
        return p
    rel = Relogio()
    sup = supervisor.Supervisor(
        ambiente=lambda: {"WASHFISCAL_PFX_PATH": "x",
                          "WASHFISCAL_PFX_PASSWORD": "y"},
        popen=popen, relogio=rel, cert_ok=lambda env: cert)
    return sup, iniciados, rel


def test_it_starts_the_three_processes_on_loopback():
    sup, iniciados, _ = montar()
    sup.passo()
    nomes = [p.argv[p.argv.index("wf") + 1] for p in iniciados]
    assert nomes == ["daemon", "portal-serve", "audit-serve"]
    for p in iniciados[1:]:
        assert p.argv[p.argv.index("--host") + 1] == "127.0.0.1"
    assert sup.vivos() == {"daemon": 1, "portal-serve": 1, "audit-serve": 1,
                           "cloudflared": 0}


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
