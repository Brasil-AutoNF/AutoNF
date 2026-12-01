"""The box-side probe: `washfiscal vigia` (CONTRACT §7, "vigia").

One JSON document per run, read-only from end to end, meant to be fetched every
few minutes by `vigia.monitor` over a forced-command SSH key. Three rules, each
learned from an incident this system already had:

- **It reads the money through the emitter's own selectors.** The backlog is
  `ledger.pending_emission` / `pending_recharge_invoices` with the cutover
  floor, and "is it declared?" is `ledger.undeclared`. A hand-written backlog
  query with two predicates instead of four read a month of wallet washes as
  undeclared money on 2026-08-28; the pilot's recharge table read R$550,00 of
  homologação rows as a backlog on 2026-09-22. Mirror, never approximate.
- **Absence is reported as absence.** Every age is `None` when there is
  nothing to measure, never 0, and the ingest signal is the age of its
  `runtime_state` row (`db.state_age_seconds`), never the `value` column.
- **It cannot write, by construction.** The database is opened
  `file:...?mode=ro`, nothing here imports the emitter or the sequence
  reservation, and `test_vigia` holds that structurally. The certificate is
  read with `expira_no_arquivo`, because `load_pfx` writes the decrypted key to
  `/tmp`, and a probe that runs 288 times a day must not do that.

Log lines are returned past a cursor (`desde`, the log's own local timestamp),
so the monitor never has to translate between the container's clock and its
own. Only the ERROR/CRITICAL lines of the daemon and portal and the
WARNING-and-up lines of `audit.log` (the security record) travel; everything
else is counted, not copied.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..config import Config, aliquota_estado
from ..core import db, ledger, retomada, saldo, solicitacoes
from ..fiscal import danfse
from ..fiscal.certificate import expira_no_arquivo
from .. import logs

VERSAO = 1

# What travels, per stream. `audit` is the security record (§7): a failed
# login is a WARNING there and is exactly what a remote reader wants to see.
NIVEIS = {
    "daemon": ("ERROR", "CRITICAL"),
    "portal": ("ERROR", "CRITICAL"),
    "audit": ("WARNING", "ERROR", "CRITICAL"),
}
MAX_LINHAS = 200
MAX_TEXTO = 400
JANELA_PADRAO = timedelta(hours=1)

_LINHA = re.compile(
    r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3}) ([A-Z]+) ([\w.]+): (.*)$")
# The cursor as it travels over SSH: no space, so it cannot be split into two
# words by a shell on the way. `desde_do_argumento` accepts both spellings.
CURSOR = re.compile(r"^\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(,\d{3})?$")


def desde_do_argumento(bruto: str | None, agora: datetime | None = None) -> str:
    """The log timestamp to read after, in the log's own format.

    Refuses anything that is not a timestamp: this string arrives from the far
    side of an SSH connection. Absent, it is the last hour of local time.
    """
    if not bruto:
        agora = agora or datetime.now()
        return (agora - JANELA_PADRAO).strftime("%Y-%m-%d %H:%M:%S,000")
    if not CURSOR.match(bruto):
        raise ValueError(f"cursor inválido: {bruto!r}")
    texto = bruto.replace("T", " ")
    return texto if "," in texto else texto + ",000"


def conectar(db_path: Path) -> sqlite3.Connection:
    """Read-only, the way the audit view and the portal open it (§4.9)."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _idade_utc(conn: sqlite3.Connection, carimbo: str | None) -> int | None:
    """Seconds since a UTC `datetime('now')` stamp, subtracted inside SQLite
    for the same reason `state_age_seconds` does: no local clock involved."""
    if not carimbo:
        return None
    row = conn.execute(
        "SELECT CAST(strftime('%s','now') AS INTEGER) "
        "- CAST(strftime('%s', ?) AS INTEGER)", (carimbo,)).fetchone()
    return None if row[0] is None else int(row[0])


def _fila(conn: sqlite3.Connection, linhas: list[sqlite3.Row]) -> dict:
    mais_antiga = min((r["ingested_at"] for r in linhas), default=None)
    return {"n": len(linhas),
            "cents": sum(r["amount_cents"] for r in linhas),
            "mais_antiga_ha_s": _idade_utc(conn, mais_antiga)}


def dinheiro(conn: sqlite3.Connection, cfg: Config) -> dict:
    """The money invariants, each scoped to the active ambiente."""
    amb, since = cfg.ambiente, cfg.emit_since
    lavagens = ledger.pending_emission(conn, since=since)
    recargas = ledger.pending_recharge_invoices(conn, since=since)
    nao = ledger.undeclared(conn, amb)
    # §4.2d: rows held for the operator are not a backlog the emitter is
    # failing to clear; they wait on a person. Split with the emitter's own
    # predicate, so the two counts cannot disagree with what it does.
    retida = retomada.filtro(conn, cfg)
    retidas = [r for r in lavagens + recargas if retida(r)]
    lavagens = [r for r in lavagens if not retida(r)]
    recargas = [r for r in recargas if not retida(r)]

    notas = {}
    for r in conn.execute(
            "SELECT status, COUNT(*) AS n, MIN(created_at) AS mais_antiga "
            "FROM invoices WHERE ambiente = ? GROUP BY status", (amb,)):
        notas[r["status"]] = {"n": r["n"],
                              "mais_antiga_ha_s": _idade_utc(conn, r["mais_antiga"])}

    serie = cfg.serie_dps
    seq = conn.execute(
        "SELECT COUNT(*) AS n, COUNT(DISTINCT n_dps) AS distintos, "
        "MIN(n_dps) AS primeiro, MAX(n_dps) AS ultimo "
        "FROM invoices WHERE ambiente = ? AND serie = ?", (amb, serie)).fetchone()
    # A número with no successor below the maximum. Phase 1 inserts a row for
    # every número it reserves, rejected ones included (§4.2), so inside one
    # (ambiente, série) the invoice rows are contiguous; a hole is a row that
    # went missing, not a legal SEFIN gap.
    lacunas = conn.execute(
        "SELECT COUNT(*) FROM invoices a WHERE a.ambiente = ? AND a.serie = ? "
        "AND a.n_dps < (SELECT MAX(n_dps) FROM invoices "
        "               WHERE ambiente = a.ambiente AND serie = a.serie) "
        "AND NOT EXISTS (SELECT 1 FROM invoices b WHERE b.ambiente = a.ambiente "
        "                AND b.serie = a.serie AND b.n_dps = a.n_dps + 1)",
        (amb, serie)).fetchone()[0]

    # One nota claimed by two sales is one declaration for two sales' money.
    # `stone_transactions` is deliberately left out: the only such pairs on the
    # box are July recharges seen by both that feed and `recharge_events`,
    # pointing at one nota — one sale, two observers, correct (2026-09-22).
    duplicidade = conn.execute(
        "SELECT COUNT(*) FROM (SELECT s.invoice_id FROM ("
        "  SELECT invoice_id FROM transactions WHERE invoice_id IS NOT NULL"
        "  UNION ALL"
        "  SELECT invoice_id FROM recharge_events WHERE invoice_id IS NOT NULL"
        ") s JOIN invoices i ON i.id = s.invoice_id AND i.ambiente = ? "
        "GROUP BY s.invoice_id HAVING COUNT(*) > 1)", (amb,)).fetchone()[0]

    piso = since or "0000-00-00"
    # A wallet wash carrying a nota is money declared twice (§2). The two
    # pre-cutover PayBlu mockup rows on the box fall below the floor.
    carteira_com_nota = conn.execute(
        "SELECT COUNT(*) FROM transactions WHERE payment_brand = 'Private Label' "
        "AND invoice_id IS NOT NULL AND day >= ?", (piso,)).fetchone()[0]
    # The brand stamp is what keeps a wallet wash out of emission, and SQLite
    # passes a NULL straight through `IS NOT 'Private Label'` (§6). Counted
    # whether or not it already carries a nota: the emitter picks such a row up
    # within a cycle, so "still pending" would almost never be seen.
    marca_nula = conn.execute(
        "SELECT COUNT(*) FROM transactions WHERE payment_brand IS NULL "
        "AND day >= ?", (piso,)).fetchone()[0]
    ambiente_nulo = conn.execute(
        "SELECT (SELECT COUNT(*) FROM transactions WHERE ambiente IS NULL) + "
        "(SELECT COUNT(*) FROM recharge_events WHERE ambiente IS NULL)"
    ).fetchone()[0]

    return {
        "backlog_lavagens": _fila(conn, lavagens),
        "backlog_recargas": _fila(conn, recargas),
        "retidas": _fila(conn, retidas),
        "nao_declarado": {
            "n": len(nao), "cents": sum(r["amount_cents"] for r in nao),
            "notas": [{"n_dps": r["n_dps"], "status": r["status"],
                       "day": r["day"], "cents": r["amount_cents"]}
                      for r in nao[:10]]},
        "notas": notas,
        "sequencia": {"serie": serie,
                      "reservado": db.last_dps_number(conn, amb, serie),
                      "linhas": seq["n"], "distintos": seq["distintos"],
                      "primeiro": seq["primeiro"], "ultimo": seq["ultimo"],
                      "lacunas": lacunas},
        "nota_com_duas_vendas": duplicidade,
        "carteira_com_nota": carteira_com_nota,
        "marca_nula": marca_nula,
        "ambiente_nulo": ambiente_nulo,
    }


def _estado(conn: sqlite3.Connection, chave: str) -> dict:
    quando, idade = db.state_age_seconds(conn, chave)
    return {"desde": quando, "idade_s": idade}


def sinais(conn: sqlite3.Connection, cfg: Config) -> dict:
    """The daemon's own stamps, plus what can be read off disk."""
    ingest = _estado(conn, db.INGEST_OK_KEY)
    ingest["stale"] = (None if ingest["idade_s"] is None
                       else ingest["idade_s"] > db.STALE_INGEST_SECONDS)

    ancora = _estado(conn, db.ANCORA_BLOQUEADA_KEY)
    if ancora["desde"] is not None:
        # The reason string IS the value for this key (ancora_health reads it
        # the same way); only `last_ingest_ok` stores nothing.
        row = conn.execute("SELECT value FROM runtime_state WHERE key = ?",
                           (db.ANCORA_BLOQUEADA_KEY,)).fetchone()
        ancora["motivo"] = row[0] if row else None
    # Outside produção nothing is minted, so there is nothing to block (§4.2c).
    ancora["aplicavel"] = cfg.ambiente == "producao"

    return {"ingest": ingest, "ancora": ancora,
            "danfse_falhando": _estado(conn, db.DANFSE_FAILING_KEY),
            "danfse_render": _danfse_render(conn, cfg)}


def _danfse_render(conn: sqlite3.Connection, cfg: Config) -> dict:
    """Render the newest nota locally, exactly as `Runner.danfse_health` does.

    The daemon only looks once a day while healthy, so between its looks this
    is the only thing that would notice the archive going missing. No network.
    """
    row = conn.execute(
        "SELECT n_dps, chave_acesso FROM invoices WHERE ambiente = ? "
        "AND status = 'emitted' AND chave_acesso IS NOT NULL "
        "ORDER BY id DESC LIMIT 1", (cfg.ambiente,)).fetchone()
    if row is None:
        return {"ok": None, "n_dps": None}
    try:
        danfse.render_arquivo(cfg.data_dir / "nfse" / f"{row['chave_acesso']}.xml")
    except Exception as exc:
        return {"ok": False, "n_dps": row["n_dps"], "erro": str(exc)[:MAX_TEXTO]}
    return {"ok": True, "n_dps": row["n_dps"]}


def certificado(cfg: Config) -> dict:
    fim = expira_no_arquivo(cfg.pfx_path, cfg.pfx_password)
    if fim is None:
        return {"expira": None, "dias": None}
    return {"expira": fim.date().isoformat(),
            "dias": (fim - datetime.now(timezone.utc)).days}


def carteiras(conn: sqlite3.Connection, cfg: Config) -> dict:
    """§4.6c, with the sweep's age: zero findings from a detector that stopped
    sweeping reads exactly like zero from a healthy one."""
    h = saldo.health(conn)
    idade = None
    if h["ultima_varredura"]:
        try:
            quando = datetime.fromisoformat(h["ultima_varredura"])
            agora = datetime.fromisoformat(saldo.agora(cfg.timezone))
            if quando.tzinfo is None:
                agora = agora.replace(tzinfo=None)
            idade = round((agora - quando).total_seconds() / 3600, 1)
        except ValueError:
            idade = None
    h["varredura_ha_horas"] = idade
    return h


def processos(proc: Path = Path("/proc")) -> dict[str, int]:
    """Which long-running processes exist in this container right now.

    `status` cannot answer this: it is a one-shot in its own process, and a
    dead daemon leaves every row in the database looking exactly as it did.
    """
    contagem = {"daemon": 0, "portal-serve": 0, "audit-serve": 0,
                "cloudflared": 0}
    try:
        entradas = list(proc.iterdir())
    except OSError:
        return contagem
    for entrada in entradas:
        if not entrada.name.isdigit():
            continue
        try:
            partes = (entrada / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue  # exited while we were looking
        args = [p.decode(errors="replace") for p in partes if p]
        if not args:
            continue
        if Path(args[0]).name == "cloudflared":
            contagem["cloudflared"] += 1
        elif "washfiscal" in args:
            i = args.index("washfiscal")
            comando = args[i + 1] if i + 1 < len(args) else ""
            if comando in contagem:
                contagem[comando] += 1
    return contagem


def _arquivos(pasta: Path, fluxo: str, piso_epoch: float) -> list[Path]:
    """Oldest first: `x.log.3` … `x.log.1`, `x.log`. A rotation last written
    before the cursor cannot hold a line after it, so it is not read."""
    candidatos = sorted(pasta.glob(f"{fluxo}.log.*"),
                        key=lambda p: -int(p.suffix[1:]) if p.suffix[1:].isdigit() else 0)
    candidatos.append(pasta / f"{fluxo}.log")
    saida = []
    for p in candidatos:
        try:
            if p.stat().st_mtime >= piso_epoch:
                saida.append(p)
        except OSError:
            continue
    return saida


def ler_logs(pasta: Path | None, desde: str) -> dict:
    """Lines after `desde`, filtered per stream by `NIVEIS`.

    `ultimo` is the newest timestamp *seen*, reported or not, so the monitor's
    cursor advances over quiet stretches instead of re-reading them. The
    portal-unreachable WARNINGs are counted rather than copied: one is benign,
    and a worsening outage produces fewer of them, not more (§7) — the ingest
    age is the signal, this is context.
    """
    saida = {"linhas": [], "truncado": False, "ultimo": None,
             "portal_inalcancavel": 0, "desde": desde}
    if pasta is None:
        return saida
    try:
        piso = time.mktime(time.strptime(desde[:19], "%Y-%m-%d %H:%M:%S")) - 1
    except ValueError:
        piso = 0.0
    linhas: list[dict] = []
    for fluxo, niveis in NIVEIS.items():
        for arquivo in _arquivos(pasta, fluxo, piso):
            try:
                texto = arquivo.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for bruta in texto.splitlines():
                m = _LINHA.match(bruta)
                if not m or m.group(1) <= desde:
                    continue
                ts, nivel, origem, msg = m.groups()
                if saida["ultimo"] is None or ts > saida["ultimo"]:
                    saida["ultimo"] = ts
                if fluxo == "daemon" and "portal unreachable" in msg:
                    saida["portal_inalcancavel"] += 1
                if nivel in niveis:
                    linhas.append({"ts": ts, "fluxo": fluxo, "nivel": nivel,
                                   "origem": origem, "msg": msg[:MAX_TEXTO]})
    linhas.sort(key=lambda l: l["ts"])
    if len(linhas) > MAX_LINHAS:
        saida["truncado"] = True
        linhas = linhas[-MAX_LINHAS:]
    saida["linhas"] = linhas
    return saida


def coletar(cfg: Config, desde: str, proc: Path = Path("/proc")) -> dict:
    """The whole document. Never raises past a missing database: a probe that
    dies is read by the monitor as "cannot see", which is the right reading."""
    agora = datetime.now().astimezone()
    doc: dict = {
        "versao": VERSAO,
        "ambiente": cfg.ambiente,
        "role": cfg.role,
        "agora_local": agora.isoformat(timespec="seconds"),
        "hora_local": agora.hour,
        "emit_since": cfg.emit_since,
        "processos": processos(proc),
        "certificado": certificado(cfg),
        "aliquota": aliquota_estado(cfg),
        "logs_uso": logs.usage(cfg),
        "solicitacoes": {
            estado: len(solicitacoes.listar(cfg.data_dir, estado, 500))
            for estado in (solicitacoes.PENDENTES, solicitacoes.RECUSADAS)},
        "log": ler_logs(logs.log_dir(cfg), desde),
    }
    conn = conectar(cfg.db_path)
    try:
        doc["dinheiro"] = dinheiro(conn, cfg)
        doc["sinais"] = sinais(conn, cfg)
        doc["saldo"] = carteiras(conn, cfg)
        hoje = ledger.audit_day(conn, agora.date().isoformat())
        doc["hoje"] = {"lavagens": hoje["washes"], "recargas": hoje["recharges"]}
        doc["integridade"] = conn.execute("PRAGMA quick_check").fetchone()[0]
    finally:
        conn.close()
    return doc


def main(cfg: Config, desde_bruto: str | None) -> int:
    try:
        desde = desde_do_argumento(desde_bruto)
    except ValueError as exc:
        print(json.dumps({"versao": VERSAO, "erro": str(exc)}))
        return 2
    print(json.dumps(coletar(cfg, desde), ensure_ascii=False,
                     separators=(",", ":")))
    return 0

