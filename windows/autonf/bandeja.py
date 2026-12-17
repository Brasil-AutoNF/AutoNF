"""The tray icon (spec §6.2): one colour and one line, read from the service.

Green: running, sales being read, nothing blocked. Yellow: running with a
warning. Red: money may be wrong, or the service is not answering at all. The
verdict is the service's (`estado.py`), from the monitor's own rules; the tray
only reads `estado\\bandeja.json`, which is why it needs no rights over the
data folder and can run as whoever is logged in.

It never starts, stops or changes anything. Emission does not depend on it.
"""

from __future__ import annotations

import subprocess
import threading

from . import estado as estado_mod
from . import locais

INTERVALO = 15.0
CORES = {
    estado_mod.VERDE: (30, 150, 70),
    estado_mod.AMARELO: (230, 170, 20),
    estado_mod.VERMELHO: (200, 40, 40),
}
AZUL = (0, 120, 190)


def icone(cor: str, lado: int = 64):
    """A blue disc with a status dot. Drawn, not shipped, so the
    three states can never drift from the colours above."""
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (lado, lado), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((2, 2, lado - 2, lado - 2), fill=AZUL)
    d.text((lado * 0.22, lado * 0.28), "NF", fill=(255, 255, 255))
    r = lado * 0.22
    d.ellipse((lado - 2 * r - 1, lado - 2 * r - 1, lado - 1, lado - 1),
              fill=CORES.get(cor, CORES[estado_mod.VERMELHO]),
              outline=(255, 255, 255))
    return img


DICA_MAX = 127


def dica(resumo: dict) -> str:
    """Windows caps tray tooltips at 127 characters. A line that does not fit
    is cut at a word and says so with "…", never mid-word: "emita à mã" read
    as a typo, and a cut word can read as a different one."""
    texto = f"AutoNF: {resumo.get('linha', '')}"
    if len(texto) <= DICA_MAX:
        return texto
    corte = texto[:DICA_MAX - 1]
    if " " in corte:
        corte = corte[:corte.rindex(" ")]
    return corte.rstrip(" ,;:") + "…"


def rodar() -> int:
    import pystray

    def abrir_painel(_icone=None, _item=None):
        # Its own process: WebView2 stays out of the tray, which runs all
        # day, and closing the window gives its memory back.
        from .supervisor import comando_autonf
        subprocess.Popen(comando_autonf() + ["janela", "comecar"],
                         close_fds=True)

    def abrir_portal(_icone=None, _item=None):
        import webbrowser
        webbrowser.open(f"http://127.0.0.1:{locais.PORTA_PORTAL}/")

    parar = threading.Event()

    def sair(icone_, _item=None):
        parar.set()
        icone_.stop()

    resumo = estado_mod.ler()
    menu = pystray.Menu(
        pystray.MenuItem("Abrir painel", abrir_painel, default=True),
        pystray.MenuItem("Ver página do cliente (prévia)", abrir_portal),
        pystray.MenuItem("Fechar este ícone (o serviço continua)", sair),
    )
    ic = pystray.Icon("AutoNF", icone(resumo["cor"]), dica(resumo),
                      menu)

    def atualizar():
        ultimo = None
        while not parar.wait(INTERVALO if ultimo else 0):
            r = estado_mod.ler()
            chave = (r.get("cor"), r.get("linha"))
            if chave != ultimo:
                ic.icon = icone(r["cor"])
                ic.title = dica(r)
                ultimo = chave

    threading.Thread(target=atualizar, daemon=True).start()
    ic.run()
    return 0
