"""Hold sales for the operator after a stop, and across a month boundary (§4.2d).

Two gates, both **off unless configured** (the box sets neither; the Windows
edition sets both), both of which only ever *delay* or *hand over* an emission,
never add one:

1. **After a stop** (`WASHFISCAL_RETER_APOS_PARADA_MIN`). A PC is switched off
   at night; while it was off the operator may have issued notas by hand. So
   when the daemon starts and its last heartbeat is older than the threshold,
   it records a *retomada*, and every sale paid before that moment that still
   has no nota is **held** until the operator decides, on the panel, per sale:
   emit it, or "I already issued it by hand". Sales paid after the restart
   emit as usual.

2. **Across a month** (`WASHFISCAL_RETER_VIRADA_MES`). `dCompet` follows the
   emission date (§4.2), so a November sale emitted in December is declared in
   December. With this gate a sale from another month is never emitted by the
   system: the panel lists it to be issued by hand at the Emissor Nacional,
   where the competência can be chosen, and then marked as issued.

"Issued by hand" stamps the row the way every other hand-declared sale is
stamped (`transactions.adopted = 1`, `recharge_events.excluded = 1`), so it
leaves `pending_emission` and `nao_declarado` exactly as those do, and writes
who said so into `retencao_decisoes`.

The heartbeat lives in its own table, not `runtime_state`: that table must be
safe to lose (§7), and losing a heartbeat here would silently skip a hold.
A database with no heartbeat but with money already recorded (an upgrade to a
version with this gate) therefore opens a retomada too: fail closed.

The panel never writes the database (§4.9). It writes a marker under
`retencao/pendentes/`; the daemon applies it, as with `solicitacoes`.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import ledger

log = logging.getLogger(__name__)

DIR = "retencao"
PENDENTES, APLICADAS, RECUSADAS = "pendentes", "aplicadas", "recusadas"

APOS_PARADA = "apos_parada"
VIRADA_MES = "virada_de_mes"

TABELAS = {"transactions": "adopted", "recharge_events": "excluded"}

# The tables (`batimento`, `retomadas`, `retencao_decisoes`) are in db.SCHEMA.

_FMT = "%Y-%m-%d %H:%M:%S"


def _agora_utc() -> datetime:
    return datetime.now(timezone.utc)


def _txt(d: datetime) -> str:
    return d.astimezone(timezone.utc).strftime(_FMT)


def _de_txt(s: str) -> datetime:
    return datetime.strptime(s, _FMT).replace(tzinfo=timezone.utc)


def _local(s: str | None, cfg) -> str:
    """A stored UTC moment as the operator's wall clock, for the log: the
    daemon log is in local time, and a UTC hour in it read as the
    hour the PC was switched off, three hours late."""
    if s is None:
        return "(sem registro)"
    return _de_txt(s).astimezone(ZoneInfo(cfg.timezone)).strftime(_FMT)


def ativa(cfg) -> bool:
    return cfg.reter_apos_parada_min > 0 or cfg.reter_virada_mes


# --- the heartbeat and the start ----------------------------------------------

def bater(conn: sqlite3.Connection, agora: datetime | None = None) -> None:
    conn.execute("INSERT INTO batimento (id, ultimo) VALUES (1, ?) "
                 "ON CONFLICT(id) DO UPDATE SET ultimo = excluded.ultimo",
                 (_txt(agora or _agora_utc()),))
    conn.commit()


def registrar_inicio(conn: sqlite3.Connection, cfg,
                     agora: datetime | None = None) -> int | None:
    """Called once when the daemon starts, before its first heartbeat.
    Returns the new retomada's id, or None when there was no stop to speak of."""
    if cfg.reter_apos_parada_min <= 0:
        return None
    agora = agora or _agora_utc()
    row = conn.execute("SELECT ultimo FROM batimento WHERE id = 1").fetchone()
    if row is None:
        tem_dinheiro = conn.execute(
            "SELECT EXISTS(SELECT 1 FROM transactions) "
            "OR EXISTS(SELECT 1 FROM recharge_events)").fetchone()[0]
        if not tem_dinheiro:
            return None             # a first start: nothing could be owed yet
        desde = None
    else:
        desde = row[0]
        parado_s = (agora - _de_txt(desde)).total_seconds()
        if parado_s < cfg.reter_apos_parada_min * 60:
            return None
    cur = conn.execute("INSERT INTO retomadas (parada_desde, retomada_em) "
                       "VALUES (?, ?)", (desde, _txt(agora)))
    conn.commit()
    log.warning("Retomada %s: parado desde %s; vendas anteriores a %s ficam "
                "retidas até o operador decidir no painel", cur.lastrowid,
                _local(desde, cfg), _local(_txt(agora), cfg))
    return cur.lastrowid


# --- what is held ----------------------------------------------------------------

def _abertas(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM retomadas WHERE liberada_em IS NULL "
                        "ORDER BY id").fetchall()


def motivo(row: sqlite3.Row, cfg, abertas: list[sqlite3.Row],
           agora: datetime | None = None) -> str | None:
    """Why this pending row may not be emitted now, or None."""
    agora = agora or _agora_utc()
    if cfg.reter_virada_mes:
        mes = agora.astimezone(ZoneInfo(cfg.timezone)).strftime("%Y-%m")
        if (row["day"] or "")[:7] != mes:
            return VIRADA_MES
    if abertas:
        try:
            pago = datetime.fromisoformat(row["paid_at"]).astimezone(timezone.utc)
        except (TypeError, ValueError):
            return APOS_PARADA      # no time: cannot prove it came after
        for r in abertas:
            if pago < _de_txt(r["retomada_em"]):
                return APOS_PARADA
    return None


@dataclass(frozen=True)
class Retida:
    tabela: str
    dedup_key: str
    day: str
    paid_at: str | None
    amount_cents: int
    descricao: str
    motivo: str


def retidas(conn: sqlite3.Connection, cfg,
            agora: datetime | None = None) -> list[Retida]:
    if not ativa(cfg):
        return []
    abertas = _abertas(conn)
    saida = []
    for tabela, linhas in (
            ("transactions", ledger.pending_emission(conn, since=cfg.emit_since)),
            ("recharge_events",
             ledger.pending_recharge_invoices(conn, since=cfg.emit_since))):
        for r in linhas:
            m = motivo(r, cfg, abertas, agora)
            if m:
                desc = ("recarga" if tabela == "recharge_events"
                        else f"lavagem ({r['payment_brand'] or '?'})")
                saida.append(Retida(tabela, r["dedup_key"], r["day"],
                                    r["paid_at"], r["amount_cents"], desc, m))
    return saida


def filtro(conn: sqlite3.Connection, cfg, agora: datetime | None = None):
    """For the emission loops: a predicate that says whether a row is held."""
    if not ativa(cfg):
        return lambda row: False
    abertas = _abertas(conn)
    return lambda row: motivo(row, cfg, abertas, agora) is not None


# --- the operator's decision: a marker the daemon applies ------------------------

class DecisaoInvalida(ValueError):
    """Refused before anything was written; shown to the operator."""


def _pasta(data_dir: Path, estado: str) -> Path:
    return Path(data_dir) / DIR / estado


def registrar_decisao(data_dir: Path, *, liberar: list[int],
                      emitidas_a_mao: list[tuple[str, str]], quem: str) -> Path:
    """Written by the panel. `liberar`: retomadas whose remaining held sales
    may now be emitted. `emitidas_a_mao`: (tabela, dedup_key) the operator
    says they already issued by hand."""
    if not liberar and not emitidas_a_mao:
        raise DecisaoInvalida("Nada foi escolhido.")
    for tabela, _ in emitidas_a_mao:
        if tabela not in TABELAS:
            raise DecisaoInvalida("Venda desconhecida.")
    pasta = _pasta(data_dir, PENDENTES)
    pasta.mkdir(parents=True, exist_ok=True)
    caminho = pasta / f"{uuid.uuid4().hex}.json"
    tmp = caminho.with_suffix(".tmp")
    tmp.write_text(json.dumps({
        "liberar": [int(i) for i in liberar],
        "emitidas_a_mao": [list(x) for x in emitidas_a_mao],
        "por": quem, "em": _txt(_agora_utc())}), encoding="utf-8")
    os.replace(tmp, caminho)
    return caminho


def aplicar_decisoes(conn: sqlite3.Connection, data_dir: Path) -> int:
    """Drain `pendentes/`. Hand-issued rows first, then the releases, in one
    transaction per marker, so a release can never emit a sale the same
    marker said was issued by hand."""
    pasta = _pasta(data_dir, PENDENTES)
    if not pasta.is_dir():
        return 0
    feitos = 0
    for arquivo in sorted(pasta.glob("*.json")):
        d: dict = {}
        try:
            d = json.loads(arquivo.read_text(encoding="utf-8"))
            _aplicar(conn, d)
            destino, d["resultado"] = APLICADAS, "aplicada"
            feitos += 1
        except (ValueError, KeyError, TypeError, DecisaoInvalida) as exc:
            conn.rollback()
            d = d if isinstance(d, dict) else {}
            destino, d["resultado"] = RECUSADAS, str(exc) or "inválida"
            log.warning("Decisão de retenção recusada (%s): %s",
                        arquivo.name, exc)
        alvo = _pasta(data_dir, destino)
        alvo.mkdir(parents=True, exist_ok=True)
        (alvo / arquivo.name).write_text(json.dumps(d), encoding="utf-8")
        arquivo.unlink(missing_ok=True)
    return feitos


def _aplicar(conn: sqlite3.Connection, d: dict) -> None:
    quem = str(d["por"])
    agora = _txt(_agora_utc())
    for tabela, chave in d.get("emitidas_a_mao", []):
        coluna = TABELAS.get(tabela)
        if coluna is None:
            raise DecisaoInvalida(f"tabela desconhecida: {tabela}")
        cur = conn.execute(
            f"UPDATE {tabela} SET {coluna} = 1 "      # noqa: S608 - fixed names
            "WHERE dedup_key = ? AND invoice_id IS NULL", (chave,))
        if cur.rowcount != 1:
            raise DecisaoInvalida("Essa venda já tem nota ou não existe; nada "
                                  "foi alterado.")
        conn.execute("INSERT OR REPLACE INTO retencao_decisoes VALUES "
                     "(?, ?, 'emitida_a_mao', ?, ?)", (tabela, chave, quem, agora))
    for ident in d.get("liberar", []):
        conn.execute("UPDATE retomadas SET liberada_em = ?, liberada_por = ? "
                     "WHERE id = ? AND liberada_em IS NULL",
                     (agora, quem, int(ident)))
    conn.commit()


def recusadas(data_dir: Path, limite: int = 10) -> list[dict]:
    pasta = _pasta(data_dir, RECUSADAS)
    if not pasta.is_dir():
        return []
    arquivos = sorted(pasta.glob("*.json"), key=lambda p: p.stat().st_mtime,
                      reverse=True)[:limite]
    return [json.loads(a.read_text(encoding="utf-8")) for a in arquivos]


def pendentes(data_dir: Path) -> int:
    pasta = _pasta(data_dir, PENDENTES)
    return len(list(pasta.glob("*.json"))) if pasta.is_dir() else 0


def retomadas_abertas(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return _abertas(conn)
