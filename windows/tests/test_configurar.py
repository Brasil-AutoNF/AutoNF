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
