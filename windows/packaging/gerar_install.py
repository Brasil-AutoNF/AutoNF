"""Write dist/install.ps1 for one release: version, URL and the installer's
SHA-256 embedded, so the one-liner can only ever run the file it was made for.

    python packaging/gerar_install.py --url-base https://<host>/autonf
"""
import argparse
import hashlib
import re
from pathlib import Path

from autonf import __version__

RAIZ = Path(__file__).resolve().parent.parent

p = argparse.ArgumentParser()
p.add_argument("--url-base", required=True,
               help="where the installer and install.ps1 will be served")
p.add_argument("--assinante", default="",
               help="publisher name once the installer is signed (empty = unsigned)")
a = p.parse_args()

instalador = RAIZ / "dist" / f"AutoNF-{__version__}-instalador.exe"
sha = hashlib.sha256(instalador.read_bytes()).hexdigest()
base = a.url_base.rstrip("/")
for valor in (base, a.assinante):
    if "'" in valor or not valor.isascii():
        raise SystemExit("URL/assinante: só ASCII, sem aspas simples")
if not re.match(r"^https://", base):
    raise SystemExit("a URL base tem de ser https")

texto = (RAIZ / "packaging" / "install.ps1.modelo").read_text(encoding="ascii")
for chave, valor in {"__VERSAO__": __version__,
                     "__URL_SCRIPT__": f"{base}/install.ps1",
                     "__URL__": f"{base}/{instalador.name}",
                     "__SHA256__": sha, "__ASSINANTE__": a.assinante}.items():
    texto = texto.replace(chave, valor)
assert "__" not in re.sub(r"#.*", "", texto), "marcador sem valor"
(RAIZ / "dist" / "install.ps1").write_text(texto, encoding="ascii", newline="\r\n")
(RAIZ / "dist" / f"{instalador.name}.sha256").write_text(f"{sha}  {instalador.name}\n")
print(f"{instalador.name} {sha}")
