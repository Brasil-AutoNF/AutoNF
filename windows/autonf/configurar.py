"""The setup wizard in a window (spec §5), for people who never open a terminal.

**Not a second wizard.** Every question, check, refusal and the one write at
the end are `Assistente`'s, unchanged; this module is only another `Console`.
The wizard runs in a worker thread and each `Console` call becomes a form in
the window, then waits for the answer. So the window cannot drift from the
console wizard or from its tests: there is one set of steps.

Closing the window mid-way is the console's Ctrl+C: the waiting question
raises `JanelaFechada`, `Assistente.rodar` cleans its temporary folder, and nothing
was written (§5.5).

Runs elevated (`autonf-configurar.exe` carries a requireAdministrator
manifest): it writes `config` and registers the service.
"""

from __future__ import annotations

import html
import queue
import re
import textwrap
import subprocess
import threading
from pathlib import Path

from .assistente import Console, JanelaFechada, Voltar

FECHADA = object()
# What the page answers when "Voltar" is pressed. Not a string anything typed
# can be: the page sends it as its own JSON object.
VOLTAR = {"voltar": True}

# --- terminal colour sequences to HTML -----------------------------------------

_SGR = re.compile(r"\x1b\[([0-9;]*)m")


def ansi_para_html(texto: str) -> str:
    """The wizard writes VT sequences for the console (bold, red, and the
    theme sample's 24-bit colours). Here they become spans; anything else is
    escaped text."""
    saida: list[str] = []
    estilo: dict[str, str] = {}
    aberto = False
    pos = 0

    def abrir():
        nonlocal aberto
        if estilo:
            css = ";".join(f"{k}:{v}" for k, v in estilo.items())
            saida.append(f'<span style="{css}">')
            aberto = True

    for m in _SGR.finditer(texto):
        saida.append(html.escape(texto[pos:m.start()]))
        pos = m.end()
        if aberto:
            saida.append("</span>")
            aberto = False
        codigos = [int(c) for c in m.group(1).split(";") if c.isdigit()] or [0]
        i = 0
        while i < len(codigos):
            c = codigos[i]
            if c == 0:
                estilo.clear()
            elif c == 1:
                estilo["font-weight"] = "600"
            elif c == 31:
                estilo["color"] = "#b91c1c"
            elif c in (38, 48) and codigos[i + 1:i + 2] == [2] \
                    and len(codigos) >= i + 5:
                r, g, b = codigos[i + 2:i + 5]
                chave = "color" if c == 38 else "background"
                estilo[chave] = f"#{r:02x}{g:02x}{b:02x}"
                i += 4
            i += 1
        abrir()
    saida.append(html.escape(texto[pos:]))
    if aberto:
        saida.append("</span>")
    return "".join(saida)


_ETAPA = re.compile(r"^\s*(?:\x1b\[1m)?(\d+)\.\s+([^\x1b\n]+)")


# --- the bridge between the wizard thread and the page -------------------------

class Ponte:
    """What the page reads (`eventos`) and answers (`responder`)."""

    def __init__(self):
        self._eventos: list[dict] = []
        self._trava = threading.Lock()
        self._respostas: queue.Queue = queue.Queue()
        self._seq = 0
        self.fim: int | None = None

    def publicar(self, evento: dict) -> None:
        with self._trava:
            self._eventos.append(evento)

    def eventos(self, desde: int) -> dict:
        with self._trava:
            return {"eventos": self._eventos[desde:], "fim": self.fim}

    def perguntar(self, **pergunta):
        self._seq += 1
        self.publicar({"t": "pergunta", "id": self._seq, **pergunta})
        while True:
            ident, valor = self._respostas.get()
            if ident is FECHADA:
                raise JanelaFechada("Janela fechada. Nada foi gravado.")
            if ident == self._seq:
                return valor

    def responder(self, ident: int, valor) -> None:
        self._respostas.put((ident, valor))

    def fechar(self) -> None:
        self._respostas.put((FECHADA, None))


class ConsoleJanela(Console):
    def __init__(self, ponte: Ponte, escolher_arquivo=None):
        self.p = ponte
        self._escolher_arquivo = escolher_arquivo

    def _perguntar(self, **pergunta):
        r = self.p.perguntar(voltar=self.pode_voltar, **pergunta)
        if r == VOLTAR:
            if self.pode_voltar:
                raise Voltar()
            return self._perguntar(**pergunta)
        return r

    def mostrar(self, texto: str = "") -> None:
        m = _ETAPA.match(texto)
        if m:
            self.p.publicar({"t": "etapa", "n": int(m.group(1)),
                             "titulo": m.group(2).strip()})
            return
        if texto.strip():
            # The console indents with spaces; a page has its own margins.
            limpo = textwrap.dedent(texto.strip("\n"))
            self.p.publicar({"t": "msg", "html": ansi_para_html(limpo)})

    def tabela(self, linhas: list[tuple[str, str]]) -> None:
        self.p.publicar({"t": "tabela",
                         "linhas": [[str(k), str(v)] for k, v in linhas]})

    def perguntar(self, rotulo: str, padrao: str = "",
                  explicacao: str = "") -> str:
        r = self._perguntar(tipo="texto", rotulo=rotulo.strip(), padrao=padrao,
                            explicacao=explicacao)
        return (str(r).strip() or padrao)

    def senha(self, rotulo: str) -> str:
        return str(self._perguntar(tipo="senha", rotulo=rotulo.strip()))

    def confirmar(self, pergunta: str, padrao: bool = False) -> bool:
        return bool(self._perguntar(tipo="sim_nao", rotulo=pergunta.strip(),
                                    padrao=padrao))

    def escolher(self, rotulo: str, opcoes: list[str],
                 padrao: int | None = None, explicacao: str = "") -> int:
        while True:
            r = self._perguntar(tipo="escolha", rotulo=rotulo.strip(),
                                opcoes=list(opcoes), padrao=padrao,
                                explicacao=explicacao)
            if isinstance(r, int) and 0 <= r < len(opcoes):
                return r

    def arquivo(self, rotulo: str,
                tipos: tuple[str, str] = ("Certificado A1", "*.pfx *.p12")
                ) -> Path:
        filtro = f"{tipos[0]} ({';'.join(tipos[1].split())})"
        return Path(str(self._perguntar(tipo="arquivo", rotulo=rotulo.strip(),
                                        filtro=filtro)))

    def qr(self, uri: str) -> None:
        import segno
        svg = segno.make(uri, error="m").svg_inline(scale=5, border=2)
        self.p.publicar({"t": "msg", "html": f'<div class="qr">{svg}</div>'})


# --- the window ------------------------------------------------------------------

class Api:
    """Exposed to the page by pywebview. Only methods: pywebview walks public
    attributes, so the state lives behind underscores."""

    def __init__(self, ponte: Ponte):
        self._ponte = ponte
        self._janela = None

    def eventos(self, desde):
        return self._ponte.eventos(int(desde))

    def responder(self, ident, valor):
        self._ponte.responder(int(ident), valor)

    def escolher_arquivo(self, filtro):
        import webview
        tipos = (str(filtro), "Todos os arquivos (*.*)")
        r = self._janela.create_file_dialog(webview.OPEN_DIALOG,
                                            file_types=tipos)
        return r[0] if r else ""

    def abrir_painel(self):
        import sys
        from .supervisor import comando_autonf
        cmd = comando_autonf()
        if getattr(sys, "frozen", False):     # the window's exe, not ours
            cmd = [str(Path(sys.executable).with_name("autonf-janela.exe"))]
        subprocess.Popen(cmd + ["janela", "comecar"], close_fds=True)

    def fechar(self):
        self._janela.destroy()


def _pagina() -> str:
    return (Path(__file__).with_name("configurar.html")
            .read_text(encoding="utf-8"))


def rodar() -> int:
    import webview

    from . import desinstalacao, servico_windows
    from .assistente import Assistente
    import os

    ponte = Ponte()
    api = Api(ponte)
    instalar = servico_windows.instalar if os.name == "nt" else None
    desinstalador = desinstalacao.localizar()
    resultado: dict = {}

    def assistente():
        a = Assistente(ConsoleJanela(ponte), instalar_servico=instalar,
                       desinstalador=desinstalador,
                       servico_existe=servico_windows.existe)
        try:
            resultado["codigo"] = a.rodar()
        except Exception as exc:          # shown, never a silent window
            ponte.publicar({"t": "msg", "html": ansi_para_html(
                f"\x1b[31mErro inesperado: {exc}\x1b[0m")})
            resultado["codigo"] = 1
        resultado["remover"] = a.remover
        ponte.fim = resultado["codigo"]
        if a.remover:
            # The window goes first: the uninstaller cannot delete a program
            # that still has it open.
            janela.destroy()

    trabalho = threading.Thread(target=assistente, daemon=True)
    janela = webview.create_window(
        "AutoNF: instalação", html=_pagina(), js_api=api,
        width=880, height=760, min_size=(560, 560))
    api._janela = janela
    janela.events.closed += ponte.fechar
    webview.start(trabalho.start)
    ponte.fechar()
    trabalho.join(timeout=30)       # let `rodar` remove its temporary folder
    if resultado.get("remover") and desinstalador is not None:
        desinstalacao.iniciar(desinstalador)
    return resultado.get("codigo", 1)

