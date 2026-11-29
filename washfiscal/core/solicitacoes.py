"""Tenant requests the panel records and the daemon applies (§4.4b, §4.9).

Two acts a tenant needs and could not perform: naming a client who asked to be
identified, and recording a nota they cancelled by hand at the Emissor
Nacional. Both change `washfiscal.db`, and **no admin path may write it**
(§4.9) — that is what keeps §4.1's "exactly one daemon writes" true across the
whole admin area. So the panel writes a file and the daemon applies it, the
same shape as the alíquota marker and the `perfil` groups, with one addition
those two do not need: a marker here can be *refused* at apply time, so a
request has three terminal states and the tenant can see all of them.

    solicitacoes/pendentes/   written by the panel, drained every cycle
    solicitacoes/aplicadas/   applied, with the outcome written back in
    solicitacoes/recusadas/   refused, with the reason written back in

**Refused is not deleted and not retried.** A marker naming a chave that is not
ours would otherwise be retried every cycle forever, logging the same failure
into a file nobody reads, while the tenant who typed it sees "registrado" and
believes their statement is now right. Moving it to `recusadas/` with a reason
the page renders is what makes a typo visible to the person who made it.

**Identification is consent, not convenience.** `pedido` is required and free
text — what the client actually said, and when. A checkbox records only that
somebody clicked; on 2026-07-15 the operator reversed a hand-fill of 25 CPFs
precisely because those people were identified without being asked, and the
thing that would have prevented it is a field you cannot fill without
remembering the conversation. This module refuses an empty one.

There is deliberately **no worklist here**. `nome --pending` lists everyone who
*could* be identified, which as a page is a bulk-fill button (§4.4b). The panel
starts from the document the tenant was asked about and goes no wider.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ..ingest.clients import cnpj_is_valid, cpf_is_valid
from . import ledger, wallet

log = logging.getLogger(__name__)

DIR = "solicitacoes"
PENDENTES = "pendentes"
APLICADAS = "aplicadas"
RECUSADAS = "recusadas"

IDENTIFICACAO = "identificacao"
CANCELAMENTO = "cancelamento"
TIPOS = (IDENTIFICACAO, CANCELAMENTO)

# The chave de acesso, as everywhere else that accepts one from a human.
CHAVE_RE = re.compile(r"\d{50}")

# `pedido` shorter than this is not a record of anything. Deliberately small:
# the point is to make the field cost a thought, not to police the wording.
PEDIDO_MINIMO = 4


class SolicitacaoInvalida(ValueError):
    """Refused before anything was written. Shown to the tenant verbatim."""


@dataclass(frozen=True)
class Solicitacao:
    """One request, in whichever of the three directories it currently sits."""
    tipo: str
    chave_natural: str          # documento (identificação) or chave (cancelamento)
    dados: dict
    arquivo: Path

    @property
    def estado(self) -> str:
        return self.arquivo.parent.name

    @property
    def confirmado_por(self) -> str:
        return str(self.dados.get("confirmado_por") or "?")

    @property
    def confirmado_em(self) -> str:
        return str(self.dados.get("confirmado_em") or "")

    @property
    def motivo_recusa(self) -> str:
        return str(self.dados.get("motivo_recusa") or "")


# --- paths ------------------------------------------------------------------

def _dir(data_dir: Path, estado: str) -> Path:
    return data_dir / DIR / estado


def _garantir(data_dir: Path) -> None:
    for estado in (PENDENTES, APLICADAS, RECUSADAS):
        _dir(data_dir, estado).mkdir(parents=True, exist_ok=True)


def _agora() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _carimbo() -> str:
    """Sortable, second-resolution, filename-safe."""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


# --- validation -------------------------------------------------------------

def normalizar_documento(bruto: str) -> str:
    """A checksum-valid CPF or CNPJ, digits only — or `SolicitacaoInvalida`.

    Checksum rather than shape, on §4.4's rule that a **wrong document on an
    invoice is worse than none**: SEFIN validates it against the live Receita
    registry (E0207), so a transposed digit that happens to pass length gets
    the nota rejected at best and lands on a stranger at worst.
    """
    digitos = re.sub(r"\D", "", bruto or "")
    if not digitos:
        raise SolicitacaoInvalida("Digite o CPF ou o CNPJ do cliente.")
    if len(digitos) == 11:
        if not cpf_is_valid(digitos):
            raise SolicitacaoInvalida(
                "Esse CPF não é válido — confira os dígitos. Um documento "
                "errado na nota é pior do que nota nenhuma no nome dele.")
    elif len(digitos) == 14:
        if not cnpj_is_valid(digitos):
            raise SolicitacaoInvalida(
                "Esse CNPJ não é válido — confira os dígitos.")
    else:
        raise SolicitacaoInvalida(
            f"Um CPF tem 11 dígitos e um CNPJ tem 14; você digitou "
            f"{len(digitos)}.")
    return digitos


def normalizar_nome(bruto: str) -> str:
    """The legal name, trimmed — never invented, never derived from a nickname.

    No case folding and no accent stripping: SEFIN copies `xNome` verbatim onto
    the authorized nota (§4.4b), so what the tenant reads off the Emissor
    Nacional is what must be sent, character for character.
    """
    nome = " ".join((bruto or "").split())
    if len(nome) < 3:
        raise SolicitacaoInvalida(
            "Digite o nome legal completo, exatamente como aparece na Receita "
            "(no Emissor Nacional, ao consultar o CPF/CNPJ).")
    return nome


def normalizar_pedido(bruto: str) -> str:
    """How the client asked. Required — see the module docstring."""
    pedido = " ".join((bruto or "").split())
    if len(pedido) < PEDIDO_MINIMO:
        raise SolicitacaoInvalida(
            "Escreva como o cliente pediu para ser identificado (por exemplo: "
            "“pediu no balcão em 12/08”). O CPF só vai na nota de quem pediu, "
            "e este campo é o registro disso.")
    return pedido


def normalizar_chave(bruto: str) -> str:
    digitos = re.sub(r"\D", "", bruto or "")
    if not CHAVE_RE.fullmatch(digitos):
        raise SolicitacaoInvalida(
            f"A chave de acesso tem 50 dígitos; você informou {len(digitos)}. "
            "Ela aparece no DANFSe e no Emissor Nacional.")
    return digitos


# --- writing (the panel side) -----------------------------------------------

def registrar_identificacao(data_dir: Path, ambiente: str, *, documento: str,
                            nome_legal: str, pedido: str,
                            quem: str) -> Solicitacao:
    """Record that this client asked to be identified, and their legal name."""
    dados = {
        "tipo": IDENTIFICACAO,
        "documento": normalizar_documento(documento),
        "nome_legal": normalizar_nome(nome_legal),
        "pedido": normalizar_pedido(pedido),
        "ambiente": ambiente,
        "confirmado_por": quem,
        "confirmado_em": _agora(),
    }
    return _gravar(data_dir, dados, dados["documento"])


def registrar_cancelamento(data_dir: Path, ambiente: str, *, chave: str,
                           tipo: str, ocorrido_em: str = "", motivo: str = "",
                           substituta: str = "", quem: str) -> Solicitacao:
    """Record a nota cancelled or substituted by hand at the Emissor Nacional."""
    if tipo not in ledger.EVENTO_TIPOS:
        raise SolicitacaoInvalida(
            "Escolha cancelamento ou substituição.")
    dados = {
        "tipo": CANCELAMENTO,
        "chave": normalizar_chave(chave),
        "evento": tipo,
        "ocorrido_em": _data_opcional(ocorrido_em),
        "motivo": " ".join((motivo or "").split()) or None,
        "substituta": normalizar_chave(substituta) if substituta.strip() else None,
        "ambiente": ambiente,
        "confirmado_por": quem,
        "confirmado_em": _agora(),
    }
    if dados["evento"] == "substituicao" and not dados["substituta"]:
        raise SolicitacaoInvalida(
            "Uma substituição precisa da chave da nota que substituiu esta.")
    return _gravar(data_dir, dados, dados["chave"])


def _data_opcional(bruto: str) -> str | None:
    texto = (bruto or "").strip()
    if not texto:
        return None
    try:
        return datetime.strptime(texto, "%Y-%m-%d").date().isoformat()
    except ValueError:
        raise SolicitacaoInvalida(
            "A data deve estar no formato AAAA-MM-DD.") from None


def _gravar(data_dir: Path, dados: dict, chave_natural: str) -> Solicitacao:
    """Atomic write into `pendentes/`.

    The filename carries kind, key and a UTC stamp, so two requests for the
    same document sort in the order they were made and the later one wins —
    which is how a tenant corrects a name they mistyped, without us having to
    define an edit.
    """
    _garantir(data_dir)
    nome = f"{dados['tipo']}-{chave_natural}-{_carimbo()}.json"
    destino = _dir(data_dir, PENDENTES) / nome
    tmp = destino.with_suffix(".tmp")
    tmp.write_text(json.dumps(dados, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    os.replace(tmp, destino)
    log.info("Solicitação registrada: %s (%s) por %s", nome, dados["tipo"],
             dados["confirmado_por"])
    return Solicitacao(dados["tipo"], chave_natural, dados, destino)


# --- reading (both sides) ---------------------------------------------------

def listar(data_dir: Path, estado: str, limite: int = 50) -> list[Solicitacao]:
    """Requests in one state, newest first. Never raises on a damaged file.

    A marker we cannot parse is skipped rather than surfaced, because the only
    caller that renders this list is a page the tenant opens *because*
    something is wrong — the same reasoning as `pronto.checklist`.
    """
    pasta = _dir(data_dir, estado)
    if not pasta.is_dir():
        return []
    saida = []
    for arquivo in sorted(pasta.glob("*.json"), reverse=True)[:limite]:
        try:
            dados = json.loads(arquivo.read_text(encoding="utf-8"))
        except Exception:
            log.warning("Solicitação ilegível, ignorada: %s", arquivo.name)
            continue
        if not isinstance(dados, dict) or dados.get("tipo") not in TIPOS:
            continue
        natural = str(dados.get("documento") or dados.get("chave") or "")
        saida.append(Solicitacao(dados["tipo"], natural, dados, arquivo))
    return saida


# --- applying (the daemon side) ---------------------------------------------

def aplicar_pendentes(conn: sqlite3.Connection, data_dir: Path,
                      ambiente: str) -> dict:
    """Drain `pendentes/`. Returns counts; never raises.

    Called as its own cycle phase, before emission, so a name registered while
    the tenant was on the phone with their client reaches the notas minted this
    cycle rather than the next one.

    Ordered by filename, which is (kind, key, timestamp) — so two requests for
    the same document apply oldest first and the newest value is what remains.
    """
    contagem = {"aplicadas": 0, "recusadas": 0}
    pendentes = _dir(data_dir, PENDENTES)
    if not pendentes.is_dir():
        return contagem
    for arquivo in sorted(pendentes.glob("*.json")):
        try:
            dados = json.loads(arquivo.read_text(encoding="utf-8"))
        except Exception:
            _mover(arquivo, data_dir, RECUSADAS,
                   {"motivo_recusa": "arquivo ilegível"})
            contagem["recusadas"] += 1
            continue
        try:
            recusa = _aplicar_uma(conn, dados, ambiente)
        except Exception as exc:                       # pragma: no cover - guard
            log.exception("Falha ao aplicar %s", arquivo.name)
            recusa = f"erro inesperado: {exc}"
        if recusa:
            _mover(arquivo, data_dir, RECUSADAS, {"motivo_recusa": recusa})
            contagem["recusadas"] += 1
            log.warning("Solicitação recusada (%s): %s", recusa, arquivo.name)
        else:
            _mover(arquivo, data_dir, APLICADAS, {"aplicado_em": _agora()})
            contagem["aplicadas"] += 1
            log.info("Solicitação aplicada: %s", arquivo.name)
    return contagem


def _aplicar_uma(conn: sqlite3.Connection, dados: dict,
                 ambiente: str) -> str | None:
    """Apply one request. Returns None on success, or the refusal reason.

    An `ambiente` mismatch is refused rather than applied: a cancelamento names
    a chave that exists in exactly one ambiente, and a homologação marker drained
    by a produção daemon would either find nothing or — far worse, if the two
    ever shared a chave — subtract real money on a test decision.
    """
    if dados.get("ambiente") and dados["ambiente"] != ambiente:
        return (f"registrada em {dados['ambiente']}, e esta instalação está "
                f"em {ambiente}")

    if dados.get("tipo") == IDENTIFICACAO:
        documento = str(dados.get("documento") or "")
        nome = str(dados.get("nome_legal") or "")
        if not documento or not nome:
            return "solicitação incompleta"
        col = wallet.doc_column(documento)
        existe = conn.execute(
            f"SELECT COUNT(*) FROM clients WHERE {col} = ?",
            (documento,)).fetchone()[0]
        if not existe:
            # Silent no-op otherwise: `set_legal_name` UPDATEs zero rows and
            # says nothing, and the tenant would keep waiting for a nota in
            # their client's name that nothing is going to produce.
            return ("nenhum cliente cadastrado com esse documento — o cliente "
                    "precisa estar registrado no portal do cartão antes de "
                    "poder ser identificado na nota")
        with conn:
            wallet.set_legal_name(conn, documento, nome, "manual")
        return None

    if dados.get("tipo") == CANCELAMENTO:
        chave = str(dados.get("chave") or "")
        evento = str(dados.get("evento") or "")
        if not CHAVE_RE.fullmatch(chave) or evento not in ledger.EVENTO_TIPOS:
            return "solicitação incompleta"
        nossa = conn.execute(
            "SELECT 1 FROM invoices WHERE ambiente = ? AND chave_acesso = ?",
            (ambiente, chave)).fetchone()
        if nossa is None:
            # The CLI refuses the same case for the same reason: recording an
            # event for a chave we never emitted subtracts money from the
            # statement that no nota of ours ever declared.
            return "essa chave não corresponde a nenhuma nota desta instalação"
        try:
            with conn:
                ledger.record_nota_evento(
                    conn, ambiente, chave, evento,
                    ocorrido_em=dados.get("ocorrido_em"),
                    motivo=dados.get("motivo"),
                    substituta=dados.get("substituta"),
                    registrado_por=f"painel:{dados.get('confirmado_por', '?')}")
        except ledger.EventoConflitante as exc:
            # Never `corrigir=True` from the panel: the two tipos move
            # different money and only a human knows which happened, so this
            # stays a deliberate CLI act (§4.9).
            return str(exc)
        return None

    return "tipo de solicitação desconhecido"


def _mover(arquivo: Path, data_dir: Path, estado: str, extra: dict) -> None:
    """Move a drained marker, writing the outcome into it first.

    One file keeps the whole record — who asked, who confirmed, when it was
    applied or why it was not — because the consent trail is the reason these
    are files and not log lines.
    """
    _garantir(data_dir)
    destino = _dir(data_dir, estado) / arquivo.name
    try:
        dados = json.loads(arquivo.read_text(encoding="utf-8"))
        if isinstance(dados, dict):
            dados.update(extra)
            arquivo.write_text(
                json.dumps(dados, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8")
    except Exception:
        log.warning("Não foi possível anotar o desfecho em %s", arquivo.name)
    os.replace(arquivo, destino)
