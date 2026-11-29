"""What the Receita's public CNPJ base says about a company (spec §5.2).

Public data only, and only *proposals*: every value here is shown to the
tenant as "é isto que a Receita diz", never as "isto está correto"
(onboarding §5.3). The mirrors are free and flaky (CONTRACT §4.4b measured
BrasilAPI 429 and minhareceita 503 on one afternoon), so they are tried in
order and the first complete answer wins.

The hosts are the three `washfiscal` already uses for razão social; the
egress list (spec §8.3, `egresso.py`) names exactly these.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass

FONTES = (
    ("brasilapi", "https://brasilapi.com.br/api/cnpj/v1/{cnpj}"),
    ("minhareceita", "https://minhareceita.org/{cnpj}"),
    ("cnpjws", "https://publica.cnpj.ws/cnpj/{cnpj}"),
)
TIMEOUT = 20


@dataclass(frozen=True)
class Empresa:
    cnpj: str
    razao_social: str
    nome_fantasia: str
    uf: str
    municipio: str
    cod_municipio: str          # IBGE, 7 digits: becomes cLocEmi
    simples: bool | None        # opção pelo Simples Nacional; None = unknown
    endereco: str
    fonte: str


class ConsultaFalhou(RuntimeError):
    pass


def _texto(v) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()


def _simples(v) -> bool | None:
    if isinstance(v, bool):
        return v
    s = _texto(v).casefold()
    if s in ("sim", "s", "true", "optante"):
        return True
    if s in ("não", "nao", "n", "false"):
        return False
    return None


def _endereco(logradouro, numero, bairro, cep) -> str:
    partes = [p for p in (_texto(logradouro), _texto(numero), _texto(bairro))
              if p]
    if cep:
        partes.append("CEP " + _texto(cep))
    return ", ".join(partes)


def ler(fonte: str, cnpj: str, dados: dict) -> Empresa:
    """Normalise one mirror's answer. Raises if a field the wizard depends on
    (the município code above all) is missing: a partial answer is the next
    mirror's turn, never a blank the tenant has to notice."""
    if fonte == "cnpjws":
        est = dados.get("estabelecimento") or {}
        cidade = est.get("cidade") or {}
        estado = est.get("estado") or {}
        simples = (dados.get("simples") or {}).get("simples")
        e = Empresa(
            cnpj=cnpj, razao_social=_texto(dados.get("razao_social")),
            nome_fantasia=_texto(est.get("nome_fantasia")),
            uf=_texto(estado.get("sigla")).upper(),
            municipio=_texto(cidade.get("nome")),
            cod_municipio=_texto(cidade.get("ibge_id")),
            simples=_simples(simples),
            endereco=_endereco(
                " ".join(filter(None, (_texto(est.get("tipo_logradouro")),
                                       _texto(est.get("logradouro"))))),
                est.get("numero"), est.get("bairro"), est.get("cep")),
            fonte=fonte)
    else:
        e = Empresa(
            cnpj=cnpj, razao_social=_texto(dados.get("razao_social")),
            nome_fantasia=_texto(dados.get("nome_fantasia")),
            uf=_texto(dados.get("uf")).upper(),
            municipio=_texto(dados.get("municipio")),
            cod_municipio=_texto(dados.get("codigo_municipio_ibge")),
            simples=_simples(dados.get("opcao_pelo_simples")),
            endereco=_endereco(
                " ".join(filter(None, (_texto(dados.get("descricao_tipo_de_logradouro")),
                                       _texto(dados.get("logradouro"))))),
                dados.get("numero"), dados.get("bairro"), dados.get("cep")),
            fonte=fonte)
    if not (e.razao_social and re.fullmatch(r"\d{7}", e.cod_municipio)
            and len(e.uf) == 2):
        raise ConsultaFalhou(f"{fonte}: resposta incompleta")
    return e


def _buscar(url: str) -> dict:
    req = urllib.request.Request(url, headers={
        "Accept": "application/json",
        # A generic client name: nothing about the tenant leaves in a header.
        "User-Agent": "AutoNF"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


def consultar(cnpj: str, buscar=_buscar) -> Empresa:
    cnpj = re.sub(r"\D", "", cnpj)
    if len(cnpj) != 14:
        raise ConsultaFalhou("CNPJ deve ter 14 dígitos")
    erros = []
    for fonte, modelo in FONTES:
        try:
            return ler(fonte, cnpj, buscar(modelo.format(cnpj=cnpj)))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError,
                ConsultaFalhou) as exc:
            erros.append(f"{fonte}: {exc}")
    raise ConsultaFalhou("nenhuma fonte respondeu (" + "; ".join(erros) + ")")


# The DPS clock is Brasília time (`washfiscal/fiscal/dps.py`, a fixed
# America/Sao_Paulo). These states are not, and whether a sale at 23:30 in
# Manaus belongs to that day's competência or the next is a fiscal decision
# nobody has made yet (CONTRACT §8.4). Until it is, the wizard stops there.
FUSO_DIFERENTE = {"AC", "AM", "RR", "RO", "MT", "MS"}
