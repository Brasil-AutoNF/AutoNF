"""Where things live on the PC, and who the service is.

Two roots (spec §4):

- **code** under `%ProgramFiles%\\AutoNF`, replaced by an update;
- **data** under `%ProgramData%\\AutoNF`, never touched by an update
  or an uninstall. In produção it holds the fiscal record and the DPS sequence
  (spec §10.1), so deleting it with the program would be a double declaration
  waiting for the next install.

The data root has four folders with different owners:

| folder    | written by                 | read by                  |
|-----------|----------------------------|--------------------------|
| `config`  | the elevated wizard only   | the service              |
| `dados`   | the service (`washfiscal`) | the service, Admins      |
| `estado`  | the service                | everyone (the tray)      |
| `pedidos` | anyone logged in           | the service              |

`config` holds what CONTRACT §4.9 keeps out of every web form (`AMBIENTE`,
`EMIT_SINCE`, `ROLE`, the CNPJ): the service can read it and not change it, so
nothing the panel runs inside the service can reach it.

`AUTONF_RAIZ` overrides both roots for tests and for development on Linux.
"""

from __future__ import annotations

import hashlib
import os
import struct
from pathlib import Path

NOME_PRODUTO = "AutoNF"
SERVICO = "AutoNF"
SERVICO_EXIBICAO = "AutoNF (notas fiscais)"
CONTA_SERVICO = f"NT SERVICE\\{SERVICO}"

PORTA_PORTAL = 8392
PORTA_PAINEL = 8393
PORTA_MCP = 8394        # `mcp-serve`, reached from outside only by the Muse tunnel


def sid_de_servico(nome: str) -> str:
    """The SID Windows gives a service's virtual account, `NT SERVICE\\<nome>`.

    It is not looked up: Windows derives it from the name alone, as
    S-1-5-80 followed by the SHA-1 of the upper-cased name in UTF-16LE, read as
    five little-endian 32-bit integers. Computing it means the wizard can
    grant files to the service before the service exists, and the test pins it
    against a SID Windows itself publishes (TrustedInstaller's).
    """
    digest = hashlib.sha1(nome.upper().encode("utf-16-le")).digest()
    partes = struct.unpack("<5I", digest)
    return "S-1-5-80-" + "-".join(str(p) for p in partes)


SID_SERVICO = sid_de_servico(SERVICO)


def _raiz_teste() -> Path | None:
    bruto = os.environ.get("AUTONF_RAIZ", "").strip()
    return Path(bruto) if bruto else None


def raiz_dados() -> Path:
    teste = _raiz_teste()
    if teste:
        return teste / "ProgramData"
    base = os.environ.get("ProgramData") or r"C:\ProgramData"
    return Path(base) / NOME_PRODUTO


def pasta_config() -> Path:
    return raiz_dados() / "config"


def pasta_dados() -> Path:
    """`WASHFISCAL_DATA_DIR`: the database, the archives, the markers, the A1."""
    return raiz_dados() / "dados"


def pasta_estado() -> Path:
    """What the tray reads. Nothing in here may identify anyone (spec §6.2)."""
    return raiz_dados() / "estado"


def arquivo_env() -> Path:
    return pasta_config() / "autonf.env"


# The company's logo, if it has one: a file in `config`, never a setting.
# `autonf.env` accepts only its own fixed keys, and a path the portal opens
# and serves must not be something a line of text can point anywhere (the
# engine's CONTRACT §4.4d says the same of WASHFISCAL_LOGO_PATH). The service
# computes that variable from whichever of these exists, in this order.
NOMES_LOGO = ("logo.webp", "logo.png", "logo.jpg")


def logo_da_empresa() -> Path | None:
    for nome in NOMES_LOGO:
        p = pasta_config() / nome
        if p.is_file():
            return p
    return None


def arquivo_segredos() -> Path:
    return pasta_config() / "segredos.bin"


def pasta_pedidos() -> Path:
    """Where the window asks the service for the panel. Holds no data: only
    a file's modification time is read (`supervisor.painel_pedido_recente`)."""
    return raiz_dados() / "pedidos"


def arquivo_pedido_painel() -> Path:
    return pasta_pedidos() / "painel"


def arquivo_bandeja() -> Path:
    return pasta_estado() / "bandeja.json"


def caminho_pfx() -> Path:
    return pasta_dados() / "certificado.pfx"


EXE_CLOUDFLARED = "cloudflared.exe"


def caminho_cloudflared() -> Path | None:
    """The `cloudflared` the installer ships beside `autonf.exe` (spec item 3,
    operator 2026-12-16). None outside a frozen install, where the Muse
    tunnel simply does not start."""
    import sys
    teste = os.environ.get("AUTONF_CLOUDFLARED", "").strip()
    if teste:
        return Path(teste)
    if not getattr(sys, "frozen", False):
        return None
    p = Path(sys.executable).with_name(EXE_CLOUDFLARED)
    return p if p.is_file() else None


def arquivo_log_tunel() -> Path:
    return pasta_dados() / "logs" / "cloudflared.log"
