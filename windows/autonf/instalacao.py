"""The installation's configuration, and the environment `washfiscal` runs in.

`washfiscal` is configured entirely by `WASHFISCAL_*` variables (its
`config.py`). On the box they come from a `.env` an operator edits over SSH;
here they come from two files the elevated wizard writes in `config\\`:

- `autonf.env`: the non-secret settings. Among them the four CONTRACT §4.9
  keeps out of every web form (`AMBIENTE`, `EMIT_SINCE`, `ROLE`, `CNPJ`). The
  service can read this folder and cannot write it (`acl.sddl_config`), which
  is the Windows form of the VPS's read-only `/config` mount.
- `segredos.bin`: the password the A1 is stored under, sealed with DPAPI
  (machine scope) through `washfiscal.segredo`.

The ERP login, the panel login, the fiscal profile and the termo are not here:
they are `washfiscal`'s own markers in `dados\\`, written by `washfiscal`'s own
functions, exactly as the panel writes them on the box.

**The environment is built, never inherited.** Every `WASHFISCAL_*` variable
of the calling process is dropped before the files are applied: a variable a
user once set in their Windows profile must not be able to switch the
ambiente or move the data directory of the service.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from . import acl, locais

# Keys the wizard writes. Anything else in the file is refused on read: the
# file is ours, and a key we never write is somebody else's edit.
CHAVES = (
    "WASHFISCAL_AMBIENTE",
    "WASHFISCAL_EMIT_SINCE",
    "WASHFISCAL_ROLE",
    "WASHFISCAL_POLICY",
    "WASHFISCAL_ERP",
    "WASHFISCAL_PORTALS",
    "WASHFISCAL_CNPJ",
    "WASHFISCAL_COD_MUNICIPIO",
    "WASHFISCAL_SERIE_DPS",
    "WASHFISCAL_TIMEZONE",
    "WASHFISCAL_HTTP_TIMEOUT",
    "WASHFISCAL_ALIQUOTA_SN",
    "WASHFISCAL_COD_TRIB_NACIONAL",
    "WASHFISCAL_COD_NBS",
    "WASHFISCAL_COD_MUNICIPIO_PRESTACAO",
    "WASHFISCAL_REG_AP_TRIB_SN",
    "WASHFISCAL_LEIAUTE_NT009_DESDE",
)

# Set by the service from `locais`, never stored: moving %ProgramData% must not
# leave the configuration pointing at the old place.
CALCULADAS = ("WASHFISCAL_DATA_DIR", "WASHFISCAL_PFX_PATH",
              "WASHFISCAL_LOG_DIR", "WASHFISCAL_PFX_PASSWORD",
              "WASHFISCAL_LOGO_PATH", "WASHFISCAL_POLL_DAYS_INICIO",
              "WASHFISCAL_RETER_APOS_PARADA_MIN", "WASHFISCAL_RETER_VIRADA_MES")

# A PC is switched off at night and over weekends, which the box never is.
# The daemon's first poll after a start reaches this far back for washes
# (the engine's WASHFISCAL_POLL_DAYS_INICIO); recharges cannot be caught up
# at all, which `supervisor.verificar_parada` tells the operator.
DIAS_RECUPERACAO = 7

# Engine CONTRACT §4.2d, operator's decision 2026-11-30: after the PC was off
# for this long, every sale from before it came back waits for the operator
# on the panel ("Vendas retidas"): they may have issued some by hand. And a
# sale from another month is never emitted by the system at all.
RETER_APOS_PARADA_MIN = 30

LOGO_MAXIMO = 2 * 1024 * 1024


class LogoInvalido(ValueError):
    """Not a PNG, JPEG or WEBP, or too big for a page header."""


def extensao_logo(dados: bytes) -> str:
    """The file's real type, read from its first bytes, never its name.

    SVG is refused on purpose: it is a document that can carry script, and
    the portal serves the logo from its own address. A raster image is only
    pixels.
    """
    if len(dados) > LOGO_MAXIMO:
        raise LogoInvalido(
            f"O arquivo tem {len(dados) // 1024} KB; o máximo é "
            f"{LOGO_MAXIMO // (1024 * 1024)} MB.")
    if dados.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if dados[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if dados[:4] == b"RIFF" and dados[8:12] == b"WEBP":
        return ".webp"
    raise LogoInvalido("O arquivo não é uma imagem PNG, JPG ou WEBP.")


def gravar_logo(dados: bytes) -> Path:
    """Into `config`, under its canonical name, replacing any other."""
    destino = locais.pasta_config() / f"logo{extensao_logo(dados)}"
    for nome in locais.NOMES_LOGO:
        outro = locais.pasta_config() / nome
        if outro != destino:
            outro.unlink(missing_ok=True)
    acl.gravar_herdando(destino, dados)
    return destino

_LINHA = re.compile(r"^(WASHFISCAL_[A-Z0-9_]+)=(.*)$")


class ConfigInvalida(ValueError):
    """The installation's files are missing or not ours. Never guessed past."""


def formatar_env(valores: dict[str, str]) -> str:
    """The file's text. Refuses a key we do not write and a value that could
    smuggle a second line in."""
    linhas = ["# AutoNF. Escrito pelo assistente de instalação.",
              "# Não edite: AMBIENTE, EMIT_SINCE e CNPJ decidem o que é",
              "# declarado e em nome de quem (CONTRACT §4.9).", ""]
    for chave, valor in valores.items():
        if chave not in CHAVES:
            raise ConfigInvalida(f"chave desconhecida: {chave}")
        valor = str(valor)
        if "\n" in valor or "\r" in valor or "\0" in valor:
            raise ConfigInvalida(f"valor com quebra de linha em {chave}")
        linhas.append(f"{chave}={valor}")
    return "\n".join(linhas) + "\n"


def ler_env(caminho: Path | None = None) -> dict[str, str]:
    caminho = caminho or locais.arquivo_env()
    try:
        texto = caminho.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigInvalida(
            f"{caminho} não existe: a instalação não foi concluída. "
            "Rode o assistente de novo.") from None
    valores: dict[str, str] = {}
    for n, bruta in enumerate(texto.splitlines(), 1):
        linha = bruta.strip()
        if not linha or linha.startswith("#"):
            continue
        m = _LINHA.match(linha)
        if not m or m.group(1) not in CHAVES:
            raise ConfigInvalida(f"{caminho}:{n}: linha não reconhecida")
        valores[m.group(1)] = m.group(2)
    return valores


def gravar_env(valores: dict[str, str]) -> None:
    acl.gravar_herdando(locais.arquivo_env(),
                        formatar_env(valores).encode("utf-8"))


def gravar_segredos(segredos: dict[str, str]) -> None:
    from washfiscal import segredo
    segredo.gravar_texto(locais.arquivo_segredos(),
                         json.dumps(segredos, sort_keys=True), cifrar=True)


def ler_segredos() -> dict[str, str]:
    from washfiscal import segredo
    try:
        return json.loads(segredo.ler_texto(locais.arquivo_segredos()))
    except FileNotFoundError:
        raise ConfigInvalida("segredos.bin não existe: rode o assistente de "
                             "novo.") from None


def ambiente_processo(base: dict[str, str] | None = None) -> dict[str, str]:
    """The environment for every `washfiscal` process the service starts."""
    base = dict(os.environ if base is None else base)
    env = {k: v for k, v in base.items() if not k.startswith("WASHFISCAL_")}
    env.update(ler_env())
    segredos = ler_segredos()
    senha = segredos.get("pfx_password", "")
    if not senha:
        # washfiscal refuses an empty one too (`_pfx_password`); saying so here
        # names the file that is wrong instead of a variable nobody set.
        raise ConfigInvalida("segredos.bin não tem a senha do certificado")
    dados = locais.pasta_dados()
    tmp = dados / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    env.update({
        "WASHFISCAL_DATA_DIR": str(dados),
        "WASHFISCAL_PFX_PATH": str(locais.caminho_pfx()),
        "WASHFISCAL_LOG_DIR": str(dados / "logs"),
        "WASHFISCAL_PFX_PASSWORD": senha,
        # `load_pfx` writes the decrypted key to a temporary file for mTLS
        # (`requests` takes only paths). Inside `dados`, it is under the
        # service's own ACL rather than in a profile folder whose permissions
        # we did not choose.
        "TEMP": str(tmp),
        "TMP": str(tmp),
        "PYTHONIOENCODING": "utf-8",
        "WASHFISCAL_POLL_DAYS_INICIO": str(DIAS_RECUPERACAO),
        "WASHFISCAL_RETER_APOS_PARADA_MIN": str(RETER_APOS_PARADA_MIN),
        "WASHFISCAL_RETER_VIRADA_MES": "1",
    })
    logo = locais.logo_da_empresa()
    if logo is not None:
        env["WASHFISCAL_LOGO_PATH"] = str(logo)
    # The panel is on this computer only: the authenticator is the owner's
    # choice there, and the AutoNF-only pages exist (engine CONTRACT §4.9c).
    env["WASHFISCAL_PAINEL_LOCAL"] = "1"
    env.update(virada_efetiva(env))
    return env


def virada_efetiva(env: dict[str, str], agora=None) -> dict[str, str]:
    """The produção switch the owner scheduled on the panel, once its
    midnight has passed (engine `admin/virada.py`). `autonf.env` stays as the
    wizard wrote it: the service, which may not write `config` (acl.py),
    applies the request from `dados` instead. Only ever homologação ->
    produção: an installation already in produção keeps its own EMIT_SINCE."""
    if env.get("WASHFISCAL_AMBIENTE", "homologacao") == "producao":
        return {}
    from washfiscal.admin import virada
    return virada.efetiva(locais.pasta_dados(),
                          env.get("WASHFISCAL_CNPJ", ""), agora) or {}


def aplicar_no_processo() -> None:
    """Make this process's `os.environ` the service environment, so
    `washfiscal.config.Config.from_env` can be called in-process (the tray
    summary does, through the probe)."""
    novo = ambiente_processo()
    for chave in [k for k in os.environ if k.startswith("WASHFISCAL_")]:
        del os.environ[chave]
    os.environ.update(novo)


def config_washfiscal():
    """A `washfiscal` Config for this installation. `from_env` is given a
    path that does not exist on purpose: the only `.env` it may read is the one
    already applied above, never one next to the installed package."""
    from washfiscal.config import Config
    aplicar_no_processo()
    return Config.from_env(dotenv=locais.pasta_config() / "nao-existe.env")
