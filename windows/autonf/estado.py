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
from datetime import datetime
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
            agora: datetime | None = None) -> dict:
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
    if vermelhas:
        cor, linha = VERMELHO, alertadas[vermelhas[0]]
    elif alertadas:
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
