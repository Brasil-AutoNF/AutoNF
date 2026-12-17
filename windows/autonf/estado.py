"""What the tray shows, computed by the service (spec §6.2).

The tray **forms no second opinion** (CONTRACT §7): the service runs the same
read-only probe the box's monitor runs (`washfiscal.vigia.sonda.coletar`) and
judges it with the same rules and thresholds (`washfiscal.vigia.avaliar`).
This module only maps those rules' verdicts to a colour and one line.

The result goes to `estado\\bandeja.json`, the one folder every local user may
read, because the tray runs as whoever is logged in and the data folder is the
service's alone. So nothing written here may identify anyone: no CNPJ, no
names, no documents, no logins. Money appears as a condition's own text,
which `avaliar` already writes without any of those.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import acl, locais

VERDE, AMARELO, VERMELHO = "verde", "amarelo", "vermelho"

# Conditions that mean money is, or may be, wrong. Everything else alerted is
# a warning: worth a look, nothing undeclared because of it.
CONDICOES_VERMELHAS = {
    "processo:daemon", "nao_declarado", "ancora", "integridade", "sequencia",
    "nota_com_duas_vendas", "carteira_com_nota", "marca_nula", "ambiente_nulo",
    "backlog_lavagens", "backlog_recargas",
}

# The tray reads the file's age: a service that stopped writing is a service
# that stopped, whatever the last file said.
VELHO_APOS_S = 180


def resumir(estado: dict, sonda: dict | None, erro: str | None = None,
            agora: datetime | None = None,
            avisos: list[str] | None = None) -> dict:
    """`avisos` are the service's own yellow lines (a night the PC was off),
    shown after anything `avaliar` raised."""
    agora = agora or datetime.now().astimezone()
    base = {"atualizado_em": agora.isoformat(timespec="seconds"),
            "ambiente": (sonda or {}).get("ambiente")}
    if erro is not None:
        return {**base, "cor": AMARELO, "linha": erro, "detalhes": []}
    alertadas = {k: v.get("texto", k)
                 for k, v in estado.get("condicoes", {}).items()
                 if v.get("alertado")}
    vermelhas = sorted(k for k in alertadas if k in CONDICOES_VERMELHAS)
    detalhes = [alertadas[k] for k in sorted(alertadas,
                                             key=lambda k: (k not in vermelhas, k))]
    detalhes += list(avisos or [])
    if vermelhas:
        cor, linha = VERMELHO, alertadas[vermelhas[0]]
    elif detalhes:
        cor, linha = AMARELO, detalhes[0]
    else:
        cor = VERDE
        ing = ((sonda or {}).get("sinais", {}).get("ingest", {}))
        idade = ing.get("idade_s")
        linha = ("Tudo em dia" + (f"; última leitura de vendas há {idade} s"
                                  if idade is not None else ""))
    if base["ambiente"] and base["ambiente"] != "producao":
        linha = f"[homologação, nenhuma nota real] {linha}"
    return {**base, "cor": cor, "linha": linha[:200], "detalhes": detalhes[:10]}


# --- a night the service did not see ------------------------------------------

def arquivo_parada() -> Path:
    return locais.pasta_estado() / "parada.json"


def registrar_parada(agora: datetime, ultimo_sinal: float | None) -> dict | None:
    """Called once when the service starts. `ultimo_sinal` is when the
    previous run last wrote the tray file. A gap that crossed midnight lost
    the recharges of every day it touched: the ERP shows recharges for today
    only (engine CONTRACT §6), so the daemon can never read them again."""
    if ultimo_sinal is None:
        return None
    desde = datetime.fromtimestamp(ultimo_sinal, agora.tzinfo)
    if desde.date() >= agora.date():
        return None
    parada = {"desde": desde.isoformat(timespec="minutes"),
              "ate": agora.isoformat(timespec="minutes"),
              "dia": agora.date().isoformat()}
    arquivo_parada().parent.mkdir(parents=True, exist_ok=True)
    acl.gravar_herdando(arquivo_parada(),
                        json.dumps(parada).encode("utf-8"))
    return parada


def aviso_parada(agora: datetime, dias_recuperados: int) -> str | None:
    """The line for the rest of the day the service came back on."""
    try:
        p = json.loads(arquivo_parada().read_text(encoding="utf-8"))
        desde = datetime.fromisoformat(p["desde"])
        ate = datetime.fromisoformat(p["ate"])
    except (OSError, ValueError, KeyError):
        return None
    if p.get("dia") != agora.date().isoformat():
        return None
    # Short: the tray tooltip holds 127 characters, "AutoNF: " and
    # homologação's prefix included, and the instruction is the last words, so
    # a cut there loses the one part the owner has to act on (0.1.5 showed
    # "emita à mã"). The long stop drops the hours to make room for the
    # lavagens.
    # Only up to the day before: the ERP still lists the recharges of the day
    # the service came back, and the daemon reads those itself. Asking for them
    # by hand as well is how the same money gets declared twice.
    perdidas = ate.date() - timedelta(days=1)
    if (ate.date() - desde.date()).days >= dias_recuperados:
        return (f"Parado {desde:%d/%m} a {ate:%d/%m}: recargas até "
                f"{perdidas:%d/%m} e lavagens com +{dias_recuperados} dias "
                f"sem nota, emita à mão")
    return (f"Parado {desde:%d/%m %H:%M} a {ate:%d/%m %H:%M}: recargas até "
            f"{perdidas:%d/%m} sem nota, emita à mão")


def gravar(resumo: dict, caminho: Path | None = None) -> None:
    caminho = caminho or locais.arquivo_bandeja()
    caminho.parent.mkdir(parents=True, exist_ok=True)
    acl.gravar_herdando(caminho, json.dumps(resumo, ensure_ascii=False,
                                            indent=1).encode("utf-8"))


def ler(caminho: Path | None = None, agora: float | None = None) -> dict:
    """What the tray displays. A missing or stale file is red: the tray cannot
    tell a stopped service from a hung one, and both stop declaring."""
    caminho = caminho or locais.arquivo_bandeja()
    agora = time.time() if agora is None else agora
    try:
        idade = agora - caminho.stat().st_mtime
        dados = json.loads(caminho.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"cor": VERMELHO, "linha": "O serviço do AutoNF não está rodando",
                "detalhes": []}
    if idade > VELHO_APOS_S:
        return {"cor": VERMELHO,
                "linha": f"O serviço do AutoNF parou de responder há "
                         f"{int(idade // 60)} min", "detalhes": []}
    return dados
