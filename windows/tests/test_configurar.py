"""The setup window (`configurar`): the console wizard behind another Console."""

from __future__ import annotations

import threading
from pathlib import Path


from autonf import configurar, locais
from autonf.assistente import Abortar

from .test_assistente import arquivo_pfx, montar, respostas  # noqa: F401


def test_colour_sequences_become_spans_and_text_stays_escaped():
    h = configurar.ansi_para_html("\x1b[1mTítulo\x1b[0m <b>&\x1b[31mruim\x1b[0m")
    assert '<span style="font-weight:600">Título</span>' in h
    assert "&lt;b&gt;&amp;" in h
    assert '<span style="color:#b91c1c">ruim</span>' in h


def test_the_theme_sample_keeps_its_colours():
    h = configurar.ansi_para_html(
        "\x1b[48;2;4;30;82m\x1b[38;2;255;255;255m Consultar \x1b[0m")
    assert "background:#041e52" in h and "color:#ffffff" in h
    assert "Consultar" in h and "\x1b" not in h


def test_a_numbered_heading_is_a_step_not_a_message():
    p = configurar.Ponte()
    c = configurar.ConsoleJanela(p)
    c.mostrar("\n\x1b[1m6. Como a página do cliente apresenta a empresa\x1b[0m")
    c.mostrar("texto")
    ev = p.eventos(0)["eventos"]
    assert ev[0] == {"t": "etapa", "n": 6,
                     "titulo": "Como a página do cliente apresenta a empresa"}
    assert ev[1]["t"] == "msg"


def test_closing_the_window_aborts_the_waiting_question():
    p = configurar.Ponte()
    c = configurar.ConsoleJanela(p)
    erro = {}

    def wizard():
        try:
            c.perguntar("Nome")
        except Abortar as exc:
            erro["msg"] = str(exc)
    t = threading.Thread(target=wizard)
    t.start()
    p.fechar()
    t.join(5)
    assert "Nada foi gravado" in erro["msg"]


def test_a_stale_answer_is_not_taken_for_the_current_question():
    p = configurar.Ponte()
    c = configurar.ConsoleJanela(p)
    p.responder(99, "velha")
    r = {}
    t = threading.Thread(target=lambda: r.setdefault("v", c.perguntar("Nome", "x")))
    t.start()
    while not p.eventos(0)["eventos"]:
        pass
    p.responder(1, "")
    t.join(5)
    assert r["v"] == "x"                     # empty keeps the proposal


def _responder_sozinho(p: configurar.Ponte, roteiro: list, pfx: Path,
                       perguntas: list):
    """Plays the page: answers each question from the console script."""
    lidos = 0
    while p.fim is None:
        evs = p.eventos(lidos)["eventos"]
        for ev in evs:
            lidos += 1
            if ev["t"] != "pergunta":
                continue
            perguntas.append((ev["tipo"], ev["rotulo"]))
            if ev["tipo"] == "arquivo":
                p.responder(ev["id"], str(pfx))
                continue
            r = roteiro.pop(0)
            if r is None:
                r = ev.get("padrao", "") if ev["tipo"] != "texto" else ""
            p.responder(ev["id"], r)


def test_the_window_runs_the_whole_wizard_and_installs(arquivo_pfx):
    p = configurar.Ponte()
    c = configurar.ConsoleJanela(p)
    a, _ = montar(c)
    perguntas: list = []
    roteiro = respostas()
    t = threading.Thread(target=_responder_sozinho,
                         args=(p, roteiro, arquivo_pfx, perguntas), daemon=True)
    t.start()
    p.fim = a.rodar()
    t.join(5)
    assert p.fim == 0, [e for e in p.eventos(0)["eventos"] if e["t"] == "msg"][-3:]
    assert roteiro == []
    assert locais.arquivo_env().exists()
    assert (perguntas[0][0], perguntas[1][0]) == ("arquivo", "senha")
    etapas = [e["n"] for e in p.eventos(0)["eventos"] if e["t"] == "etapa"]
    assert etapas == sorted(etapas) and etapas[0] == 1 and etapas[-1] == 8


def test_the_page_ships_with_the_package_and_loads_nothing_from_outside():
    pagina = (Path(configurar.__file__).with_name("configurar.html")
              .read_text(encoding="utf-8"))
    assert "pywebviewready" in pagina
    for proibido in ("http://", "https://", "<script src", "<link "):
        assert proibido not in pagina


def _uma_pergunta(c, chamada):
    """Runs one console call in a thread; returns (event, outcome getter)."""
    p = c.p
    saida = {}

    def wizard():
        try:
            saida["v"] = chamada()
        except Exception as exc:          # noqa: BLE001 - the test reads it
            saida["exc"] = exc
    t = threading.Thread(target=wizard, daemon=True)
    t.start()
    while not [e for e in p.eventos(0)["eventos"] if e["t"] == "pergunta"]:
        pass
    ev = [e for e in p.eventos(0)["eventos"] if e["t"] == "pergunta"][-1]
    return ev, t, saida


def test_voltar_from_the_page_goes_back_only_where_offered():
    from autonf.assistente import Voltar
    p = configurar.Ponte()
    c = configurar.ConsoleJanela(p)
    c.pode_voltar = True
    ev, t, saida = _uma_pergunta(c, lambda: c.perguntar("Nome"))
    assert ev["voltar"] is True
    p.responder(ev["id"], configurar.VOLTAR)
    t.join(5)
    assert isinstance(saida.get("exc"), Voltar)


def test_voltar_on_the_first_step_is_asked_again_not_obeyed():
    p = configurar.Ponte()
    c = configurar.ConsoleJanela(p)
    ev, t, saida = _uma_pergunta(c, lambda: c.perguntar("Nome", "x"))
    assert ev["voltar"] is False
    p.responder(ev["id"], configurar.VOLTAR)        # a forged click
    while len([e for e in p.eventos(0)["eventos"] if e["t"] == "pergunta"]) < 2:
        pass
    p.responder(2, "")
    t.join(5)
    assert saida["v"] == "x"


def test_a_choice_carries_its_preselection_and_explanation():
    p = configurar.Ponte()
    c = configurar.ConsoleJanela(p)
    ev, t, saida = _uma_pergunta(
        c, lambda: c.escolher("Opção", ["a", "b"], padrao=1, explicacao="E"))
    assert (ev["padrao"], ev["explicacao"]) == (1, "E")
    p.responder(ev["id"], 1)
    t.join(5)
    assert saida["v"] == 1


def test_a_table_is_its_own_event():
    p = configurar.Ponte()
    configurar.ConsoleJanela(p).tabela([("CNPJ", "1"), ("Nome", "<b>")])
    ev = p.eventos(0)["eventos"][-1]
    assert ev == {"t": "tabela", "linhas": [["CNPJ", "1"], ["Nome", "<b>"]]}


def test_a_closed_window_is_told_apart_from_a_cancel():
    """`JanelaFechada` stops the wizard without the keep-or-remove question:
    nobody is left to answer it (plano-0.1.5 §1.4)."""
    from autonf.assistente import JanelaFechada
    p = configurar.Ponte()
    c = configurar.ConsoleJanela(p)
    erro = {}

    def wizard():
        try:
            c.perguntar("Nome")
        except JanelaFechada as exc:
            erro["tipo"] = type(exc)
    t = threading.Thread(target=wizard)
    t.start()
    p.fechar()
    t.join(5)
    assert erro["tipo"] is JanelaFechada
