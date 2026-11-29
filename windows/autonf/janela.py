"""The panel window (spec §6.3): the existing local pages, in a window.

No page is rebuilt here. `audit-serve` already renders the checklist
(`/comecar`), the audit, configuração, alíquota, certificado and credenciais,
with their tests; a second set of screens would be a second set of money views
to keep in step. The pages keep their own login (spec §6.3: the PC may be
shared at the laundromat, and a session is what CONTRACT §4.9 protects).

WebView2 through `pywebview` when it starts; the default browser otherwise,
which shows the same pages and is always there.
"""

from __future__ import annotations

import webbrowser

from . import locais

PAGINAS = {"comecar", "", "emissao", "configuracao", "aliquota", "certificado",
           "credenciais", "extrato", "termo"}


def url(pagina: str) -> str:
    # Only our own pages on loopback: nothing the caller passes picks a host.
    pagina = pagina if pagina in PAGINAS else "comecar"
    return f"http://127.0.0.1:{locais.PORTA_PAINEL}/{pagina}"


def abrir(pagina: str = "comecar") -> int:
    destino = url(pagina)
    try:
        import webview
        webview.create_window("AutoNF", destino, width=1100,
                              height=800, min_size=(420, 500))
        webview.start()
        return 0
    except Exception:
        webbrowser.open(destino)
        return 0
