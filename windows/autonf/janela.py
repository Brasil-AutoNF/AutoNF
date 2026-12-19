"""The panel window (spec §6.3): the existing local pages, in a window.

No page is rebuilt here. `audit-serve` already renders the checklist
(`/comecar`), the audit, configuração, alíquota, certificado and credenciais,
with their tests; a second set of screens would be a second set of money views
to keep in step. The pages keep their own login (spec §6.3: the PC may be
shared at the laundromat, and a session is what CONTRACT §4.9 protects).

The panel server runs only while it is wanted (`supervisor`): opening the
window touches `pedidos\\painel`, and the window touches it again every
`RENOVAR_S` while it is open. The service starts the panel within a few
seconds and stops it once nobody has touched the file for twenty minutes.

WebView2 through `pywebview` when it starts; the default browser otherwise,
which shows the same pages and is always there.
"""

from __future__ import annotations

import os
import socket
import threading
import time
import webbrowser

from . import locais

PAGINAS = {"comecar", "", "emissao", "configuracao", "aliquota", "certificado",
           "credenciais", "extrato", "termo", "retidas"}
RENOVAR_S = 60.0
ESPERA_PAINEL_S = 45.0


def url(pagina: str) -> str:
    # Only our own pages on loopback: nothing the caller passes picks a host.
    pagina = pagina if pagina in PAGINAS else "comecar"
    return f"http://127.0.0.1:{locais.PORTA_PAINEL}/{pagina}"


def pedir_painel() -> bool:
    """Ask the service for the panel. False when the request cannot be made
    (no installation, or a folder from before 0.1.3 the installer has not
    prepared yet)."""
    caminho = locais.arquivo_pedido_painel()
    try:
        with open(caminho, "ab"):
            pass
        os.utime(caminho)
        return True
    except OSError:
        return False


def painel_responde(timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", locais.PORTA_PAINEL),
                                      timeout=timeout):
            return True
    except OSError:
        return False


def esperar_painel(limite: float = ESPERA_PAINEL_S, dormir=time.sleep,
                   relogio=time.monotonic) -> bool:
    fim = relogio() + limite
    while relogio() < fim:
        if painel_responde():
            return True
        dormir(1.0)
    return painel_responde()


_ESPERA_HTML = """<!doctype html><meta charset="utf-8">
<body style="font-family:Segoe UI,sans-serif;display:flex;align-items:center;
justify-content:center;height:90vh;color:#1f2937;background:#f3f4f6">
<div style="text-align:center"><h2>Abrindo o painel…</h2>
<p>O serviço do AutoNF está iniciando o painel. Isso leva alguns segundos.</p>
</div></body>"""

_SEM_SERVICO_HTML = """<!doctype html><meta charset="utf-8">
<body style="font-family:Segoe UI,sans-serif;padding:2em;color:#1f2937">
<h2>O painel não respondeu</h2>
<p>O serviço do AutoNF pode estar parado. Abra <b>Serviços</b> do Windows,
procure <b>AutoNF (notas fiscais)</b> e clique em Iniciar. Se continuar,
use <b>Diagnóstico para suporte</b> no menu Iniciar.</p></body>"""


AVISO_DESINSTALAR = (
    "Isto abre o desinstalador do Windows, que pede permissão de "
    "administrador e confirma antes de remover.\n\n"
    "O programa e o serviço saem. Os dados (certificado, senhas, notas e a "
    "numeração) ficam em C:\\ProgramData\\AutoNF, a menos que você "
    "escolha apagar também quando o desinstalador perguntar.\n\n"
    "Continuar?")


def menu_desinstalar(janela_atual, localizar=None, iniciar=None) -> list:
    """The window's "AutoNF > Desinstalar o AutoNF…" menu (operator
    2026-12-18: uninstall from the panel). Empty when there is no uninstaller
    (development): removal is then never offered. `janela_atual()` returns
    the pywebview window once it exists."""
    from . import desinstalacao
    localizar = localizar or desinstalacao.localizar
    iniciar = iniciar or desinstalacao.iniciar_pelo_windows
    if localizar() is None:
        return []
    from webview.menu import Menu, MenuAction

    def desinstalar():
        j = janela_atual()
        if j is None or not j.create_confirmation_dialog(
                "Desinstalar o AutoNF", AVISO_DESINSTALAR):
            return
        caminho = localizar()
        if caminho is None:
            return
        iniciar(caminho)
        j.destroy()      # our files must not be held open

    return [Menu("AutoNF", [MenuAction("Desinstalar o AutoNF…", desinstalar)])]


def abrir(pagina: str = "comecar") -> int:
    destino = url(pagina)
    pedir_painel()
    aberta = threading.Event()

    def renovar():
        while not aberta.wait(RENOVAR_S):
            pedir_painel()

    try:
        import webview
    except Exception:
        webview = None
    if webview is None:
        esperar_painel()
        webbrowser.open(destino)
        return 0
    pronto = painel_responde()
    criada: list = []
    try:
        menu = menu_desinstalar(lambda: criada[0] if criada else None)
    except Exception:
        menu = []    # a menu problem must never keep the panel closed
    janela = webview.create_window(
        "AutoNF", url=destino if pronto else None,
        html=None if pronto else _ESPERA_HTML,
        width=1100, height=800, min_size=(420, 500), menu=menu)
    criada.append(janela)

    def carregar():
        if pronto:
            return
        if esperar_painel():
            janela.load_url(destino)
        else:
            janela.load_html(_SEM_SERVICO_HTML)

    threading.Thread(target=renovar, daemon=True).start()
    try:
        webview.start(carregar)
    except Exception:
        esperar_painel()
        webbrowser.open(destino)
    finally:
        aberta.set()
    return 0
