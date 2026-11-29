"""Disaster recovery: rebuild local state from the authoritative outside.

After losing the box (and with it the database), every piece of state has a
surviving source of truth:

  invoices  — SEFIN itself. The DPS id is deterministic (fiscal profile +
              série + número, fiscal/dps.make_dps_id) and números are
              sequential, so walking 1, 2, 3… through GET /dps/{id}
              enumerates every document ever authorized — and yields the
              true next free número, so the sequence can never collide with
              or silently pass documents SEFIN already holds.
  money     — the VendPago per-day transaction feed. Only the totem recharge
              report is unrecoverable (today-only), so a recharge invoice
              that finds no re-fetched event gets a synthetic one, which is
              what keeps the daemon from declaring its money a second time.
  identity  — the registry sync (portal-registered clients) plus the
              tomador printed on each recovered invoice (its xNome IS a
              Receita legal name — SEFIN authorized it).

dr-rebuild NEVER emits: Emitter._emit stays the only invoice creator
(CONTRACT §4.2). This module recovers and LINKS; the residual gap, money
with no invoice, is then emitted by the existing tested path, which is the
daemon. Matching is
by (day, amount): within a group the assignment is fiscally irrelevant
(same day, same value, mostly sem tomador), what matters is that each
recovered invoice consumes exactly one money row, so nothing re-emits and
nothing is forgotten. An invoice that matches NOTHING is reported and
blocks the all-clear — its money row may be sitting unlinked, and emitting
before explaining it risks the double declaration this whole exercise
exists to avoid.

The default run is a REHEARSAL against a snapshot copy of the database
(the report is real, the writes are discarded); --apply runs the same
pipeline against the live file.
"""
from __future__ import annotations

import base64
import gzip
import json
import logging
import re
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from lxml import etree

from ..config import Config
from ..fiscal.certificate import load_pfx
from ..fiscal.client import SefinClient
from ..fiscal.dps import NFSE_NS, make_dps_id
from ..ingest import clients as registry
from ..ingest import erp
from ..ingest.erp import ClienteERP, SessionExpired
from ..ingest.clients import documento_from_customer
from ..ingest.models import normalize, normalize_recharge
from . import db, ledger, wallet

log = logging.getLogger("washfiscal.dr")

# Consecutive números unknown to BOTH SEFIN and the local DB before the walk
# decides it is past the end of the sequence. Gaps from rejected emissions are
# legal (§4.2) but rejected rows rarely cluster; a lost DB cannot tell a gap
# from the end, so the margin is generous.
GAP_LIMIT = 25
_TRANSMIT_RETRIES = 3

_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_RECHARGE_WORDS = ("pre-pago", "pré-pago", "prepago", "recarga")


@dataclass
class RecoveredNfse:
    numero: int
    dps_id: str
    chave_acesso: str
    serie: str
    tp_amb: str
    descricao: str
    total_cents: int
    d_compet: str
    dh_proc: str | None
    tomador_cpf: str | None
    tomador_cnpj: str | None
    tomador_nome: str | None
    xml: bytes


class DrError(RuntimeError):
    """The rebuild cannot be trusted to continue (e.g. SEFIN unreachable)."""


# --- parsing the authorized NFS-e ------------------------------------------

def parse_nfse(xml: bytes) -> RecoveredNfse:
    root = etree.fromstring(xml)
    ns = {"n": NFSE_NS}

    def text(path: str) -> str | None:
        el = root.find(path, ns)
        return el.text if el is not None else None

    inf_nfse = root.find(".//n:infNFSe", ns)
    if inf_nfse is None:
        raise DrError("XML has no infNFSe element")
    chave = (inf_nfse.get("Id") or "").removeprefix("NFS")
    valor = text(".//n:infDPS/n:valores/n:vServPrest/n:vServ")
    if not chave or valor is None:
        raise DrError("NFS-e XML missing chave or vServ")
    return RecoveredNfse(
        numero=int(text(".//n:infDPS/n:nDPS") or 0),
        dps_id=(root.find(".//n:infDPS", ns).get("Id") or ""),
        chave_acesso=chave,
        serie=text(".//n:infDPS/n:serie") or "",
        tp_amb=text(".//n:infDPS/n:tpAmb") or "",
        descricao=text(".//n:xDescServ") or "",
        total_cents=int(Decimal(valor) * 100),
        d_compet=text(".//n:infDPS/n:dCompet") or "",
        dh_proc=text(".//n:dhProc"),
        tomador_cpf=text(".//n:toma/n:CPF"),
        tomador_cnpj=text(".//n:toma/n:CNPJ"),
        tomador_nome=text(".//n:toma/n:xNome"),
        xml=xml,
    )


def _template_matcher(template: str) -> re.Pattern:
    pattern = re.sub(r"\\\{\w+\\\}", ".*", re.escape(template))
    return re.compile(f"^{pattern}$", re.S)


def classify_kind(cfg: Config, descricao: str) -> str:
    """'wash' or 'recharge', from the descrição.

    Current templates first; descriptions from template wordings since
    retired fall back to the one word every recharge wording has carried
    ("pré-pago"/"recarga") — a wash description never mentions credit."""
    if _template_matcher(cfg.descricao_recarga).match(descricao):
        return "recharge"
    if _template_matcher(cfg.descricao_servico).match(descricao):
        return "wash"
    folded = descricao.casefold()
    return "recharge" if any(w in folded for w in _RECHARGE_WORDS) else "wash"


def _desc_date(descricao: str, fallback: str) -> str:
    """The sale/recharge day the description discloses ({paid_at}/{date});
    dCompet — same-day emission for every automated path — as fallback."""
    m = _DATE_RE.search(descricao)
    return m.group(0) if m else fallback


# --- 1. enumerate SEFIN ------------------------------------------------------

def walk_sefin(cfg: Config, sefin: SefinClient, conn: sqlite3.Connection,
               start: int = 1, gap_limit: int = GAP_LIMIT) -> dict:
    """Walk números via GET /dps/{id} until `gap_limit` consecutive números
    are unknown to both SEFIN and the local DB. Returns the recovered
    documents and the walk's anomalies; raises DrError if SEFIN cannot be
    trusted to answer (recovery must not guess)."""
    db_rows = {
        int(r["n_dps"]): r for r in conn.execute(
            "SELECT n_dps, status, chave_acesso FROM invoices "
            "WHERE ambiente = ? AND serie = ?",
            (cfg.ambiente, cfg.serie_dps))
    }
    recovered: list[RecoveredNfse] = []
    gaps: list[int] = []
    misses = 0
    numero = start
    max_seen = 0
    while misses < gap_limit:
        dps_id = make_dps_id(cfg.cod_municipio, cfg.cnpj, cfg.serie_dps, numero)
        status, body = _get_with_retry(sefin.get_dps, dps_id)
        if status == 200 and isinstance(body, dict) and body.get("chaveAcesso"):
            misses = 0
            max_seen = numero
            recovered.append(_fetch_nfse(sefin, body, dps_id))
        elif status == 404:
            row = db_rows.get(numero)
            if row is not None and row["status"] == "rejected":
                # A known burned número: proves the sequence extends past it.
                misses = 0
                max_seen = numero
            else:
                gaps.append(numero)
                misses += 1
        else:
            raise DrError(f"SEFIN answered {status} for {dps_id}: {body!r:.200}")
        numero += 1

    found = {r.numero for r in recovered}
    phantom = [
        n for n, r in sorted(db_rows.items())
        if r["status"] == "emitted" and n not in found
    ]
    unsettled = [n for n, r in sorted(db_rows.items())
                 if r["status"] in ("pending", "unknown")]
    return {
        "recovered": recovered,
        "walked_to": numero - 1,
        "max_numero": max_seen,
        "unknown_gaps": gaps[:-gap_limit] if len(gaps) >= gap_limit else gaps,
        "db_emitted_not_at_sefin": phantom,
        "db_pending_unknown": unsettled,
    }


def _get_with_retry(call, arg):
    for attempt in range(_TRANSMIT_RETRIES):
        try:
            status, body = call(arg)
        except Exception as exc:
            if attempt == _TRANSMIT_RETRIES - 1:
                raise DrError(f"SEFIN unreachable ({exc})") from exc
            time.sleep(2 ** (attempt + 1))
            continue
        if status in (200, 404):
            return status, body
        if attempt < _TRANSMIT_RETRIES - 1:
            time.sleep(2 ** (attempt + 1))
    return status, body


def _fetch_nfse(sefin: SefinClient, dps_body: dict, dps_id: str) -> RecoveredNfse:
    chave = dps_body["chaveAcesso"]
    xml = _xml_from_body(dps_body)
    if xml is None:
        status, body = _get_with_retry(sefin.get_nfse, chave)
        if status == 200:
            if isinstance(body, dict):
                xml = _xml_from_body(body)
            elif isinstance(body, str) and body.lstrip().startswith("<"):
                xml = body.encode("utf-8")
    if xml is None:
        raise DrError(f"could not fetch the NFS-e XML for {dps_id} "
                      f"(chave {chave}) — recovery cannot match it blind")
    nfse = parse_nfse(xml)
    if nfse.chave_acesso != chave:
        raise DrError(f"chave mismatch for {dps_id}: consulted {chave}, "
                      f"XML says {nfse.chave_acesso}")
    return nfse


def _xml_from_body(body: dict) -> bytes | None:
    b64 = body.get("nfseXmlGZipB64")
    if not b64:
        return None
    return gzip.decompress(base64.b64decode(b64))


# --- 2. store what SEFIN holds ----------------------------------------------

def store_recovered(cfg: Config, conn: sqlite3.Connection,
                    recovered: list[RecoveredNfse]) -> dict:
    """Mirror SEFIN's documents into `invoices` and move the sequence FORWARD
    to the highest authorized número.

    This is the sanctioned DR exception to "never hand-edit invoices /
    dps_sequence" (CONTRACT §4.2/§8): every row written here mirrors a
    document SEFIN has already authorized — no new fiscal document is
    created, and the sequence only ever increases."""
    stats = {"new": 0, "already": 0, "settled": 0}
    nfse_dir = cfg.data_dir / "nfse"
    nfse_dir.mkdir(parents=True, exist_ok=True)
    with conn:
        for r in recovered:
            archive = nfse_dir / f"{r.chave_acesso}.xml"
            if not archive.is_file():
                archive.write_bytes(r.xml)
            row = conn.execute(
                "SELECT id, status, chave_acesso FROM invoices "
                "WHERE ambiente = ? AND dps_id = ?",
                (cfg.ambiente, r.dps_id)).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO invoices (ambiente, serie, n_dps, dps_id, kind, "
                    "tomador_nome, tomador_cpf, tomador_cnpj, descricao, "
                    "total_cents, status, chave_acesso, sefin_response, "
                    "emitted_at) VALUES (?,?,?,?,?,?,?,?,?,?, 'emitted', ?, "
                    "'dr-rebuild: recovered from SEFIN', ?)",
                    (cfg.ambiente, r.serie, r.numero, r.dps_id,
                     classify_kind(cfg, r.descricao), r.tomador_nome,
                     r.tomador_cpf, r.tomador_cnpj, r.descricao, r.total_cents,
                     r.chave_acesso, r.dh_proc or r.d_compet),
                )
                stats["new"] += 1
            elif row["status"] != "emitted" or row["chave_acesso"] != r.chave_acesso:
                # SEFIN authorized it; the DB just never learned. Same
                # settlement resolve_pending performs via the same probe.
                conn.execute(
                    "UPDATE invoices SET status = 'emitted', chave_acesso = ?, "
                    "sefin_response = 'dr-rebuild: settled against SEFIN', "
                    "emitted_at = COALESCE(emitted_at, ?) WHERE id = ?",
                    (r.chave_acesso, r.dh_proc or r.d_compet, row["id"]),
                )
                stats["settled"] += 1
            else:
                stats["already"] += 1
        if recovered:
            top = max(r.numero for r in recovered)
            conn.execute(
                "INSERT INTO dps_sequence (ambiente, serie, last_number) "
                "VALUES (?, ?, ?) ON CONFLICT(ambiente, serie) DO UPDATE SET "
                "last_number = MAX(last_number, excluded.last_number)",
                (cfg.ambiente, cfg.serie_dps, top),
            )
            stats["next_dps_number"] = max(top, _last_number(conn, cfg)) + 1
    return stats


def _last_number(conn: sqlite3.Connection, cfg: Config) -> int:
    row = conn.execute(
        "SELECT last_number FROM dps_sequence WHERE ambiente = ? AND serie = ?",
        (cfg.ambiente, cfg.serie_dps)).fetchone()
    return int(row["last_number"]) if row else 0


def restore_legal_names(conn: sqlite3.Connection,
                        recovered: list[RecoveredNfse]) -> dict:
    """Cache each recovered tomador's xNome as that document's legal name —
    SEFIN authorized the document with it, which is better provenance than a
    fresh SERPRO call. Identity rows are created but NOT promoted to
    tomador-eligible: bindings are operator assertions (§4.4), so documents
    with no surviving binding are reported for the operator to re-bind."""
    cached = 0
    unbound: list[str] = []
    with conn:
        for r in recovered:
            doc = r.tomador_cpf or r.tomador_cnpj
            if not doc or not r.tomador_nome:
                continue
            wallet.client_by_documento(conn, doc, None)
            if wallet.legal_name(conn, doc) is None:
                wallet.set_legal_name(conn, doc, r.tomador_nome, "manual")
                cached += 1
            if wallet.tomador_client_by_documento(conn, doc) is None:
                masked = doc[:3] + "…" + doc[-2:]
                if masked not in unbound:
                    unbound.append(masked)
    return {"legal_names_cached": cached, "tomador_docs_without_binding": unbound}


# --- 3. rebuild the money side ----------------------------------------------

def _is_excluded(cfg: Config, *names: str | None) -> bool:
    return any(name and wallet.normalize_name(name) in cfg.excluded_customers
               for name in names)


def rebuild_vendpago(cfg: Config, conn: sqlite3.Connection,
                     vendpago: ClienteERP, days: list[str]) -> dict:
    """Re-record the window's transactions (adopted=0: post-cutover money owes
    an invoice; matching then links what was already invoiced). Today's totem
    recharges are re-fetched too — the report only serves today, and without
    the events a same-day recovery would re-emit today's recharges."""
    stats = {"transactions": 0, "recharge_events": 0}
    vendpago.ensure_authenticated()
    for portal in cfg.portals:
        for day in days:
            try:
                records = vendpago.fetch_day(portal, day)
            except SessionExpired:
                vendpago.login()  # long windows outlive a portal session
                records = vendpago.fetch_day(portal, day)
            for rec in records:
                txn = normalize(portal, rec, cfg.timezone)
                if txn is None:
                    continue
                if ledger.record(conn, txn,
                                 _is_excluded(cfg, txn.customer, txn.wallet_user_name)):
                    stats["transactions"] += 1
    if "vendtef" in cfg.portals and date.today().isoformat() in days:
        for rec in vendpago.fetch_recharges("vendtef"):
            ev = normalize_recharge(rec, cfg.timezone)
            if ev is not None and ledger.record_recharge_event(
                    conn, ev, excluded=_is_excluded(cfg, ev.customer)):
                stats["recharge_events"] += 1
    conn.commit()
    return stats


# --- 4. match recovered invoices to the rebuilt money -----------------------

def match_recovered(cfg: Config, conn: sqlite3.Connection) -> dict:
    """Link every recovered (or orphaned) emitted invoice to the money row it
    declared, so the emission selectors skip that money forever.

    Since 2026-08-18 the only money sources are the VendPago transaction feed
    and the totem recharge events; the Stone settlement leg is gone with the
    rest of that integration (§4.6)."""
    stats = {"wash_linked": 0, "recharge_event_linked": 0,
             "recharge_synthetic": 0, "unmatched": []}
    invoices = conn.execute(
        "SELECT * FROM invoices i WHERE i.ambiente = ? AND i.status = 'emitted' "
        "AND NOT EXISTS (SELECT 1 FROM transactions t WHERE t.invoice_id = i.id) "
        "AND NOT EXISTS (SELECT 1 FROM recharge_events e WHERE e.invoice_id = i.id) "
        "ORDER BY n_dps",
        (cfg.ambiente,),
    ).fetchall()
    with conn:
        for inv in invoices:
            day = _desc_date(inv["descricao"], (inv["emitted_at"] or "")[:10])
            if not _DATE_RE.fullmatch(day):
                stats["unmatched"].append(_unmatched(inv, day or "?"))
                continue
            if inv["kind"] == "wash":
                if _link_wash(conn, inv, day):
                    stats["wash_linked"] += 1
                else:
                    stats["unmatched"].append(_unmatched(inv, day))
            else:
                stats[_link_recharge(conn, inv, day)] += 1
    return stats


def _unmatched(inv: sqlite3.Row, day: str) -> dict:
    return {"n_dps": inv["n_dps"], "kind": inv["kind"], "day": day,
            "total_cents": inv["total_cents"],
            "chave_acesso": inv["chave_acesso"]}


def _link_wash(conn: sqlite3.Connection, inv: sqlite3.Row, day: str) -> bool:
    doc = inv["tomador_cpf"] or inv["tomador_cnpj"]
    for candidate_day in (day, _day_before(day)):
        rows = conn.execute(
            "SELECT dedup_key, customer FROM transactions WHERE invoice_id IS NULL "
            "AND excluded = 0 AND adopted = 0 "
            "AND payment_brand IS NOT 'Private Label' "
            "AND day = ? AND amount_cents = ? ORDER BY paid_at",
            (candidate_day, inv["total_cents"]),
        ).fetchall()
        if not rows:
            continue
        chosen = rows[0]
        if doc:
            for r in rows:
                cpf, cnpj = documento_from_customer(r["customer"])
                if doc in (cpf, cnpj):
                    chosen = r
                    break
        conn.execute("UPDATE transactions SET invoice_id = ? WHERE dedup_key = ?",
                     (inv["id"], chosen["dedup_key"]))
        return True
    return False


def _day_before(day: str) -> str:
    try:
        return (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    except ValueError:
        return day


def _link_recharge(conn: sqlite3.Connection, inv: sqlite3.Row, day: str) -> str:
    """Consume today's re-fetched totem event if there is one, else record a
    synthetic event so this invoice owns its money and the daemon cannot
    declare it a second time (§4.6)."""
    ev = conn.execute(
        "SELECT dedup_key FROM recharge_events WHERE invoice_id IS NULL "
        "AND excluded = 0 AND amount_cents = ? "
        "AND day BETWEEN ? AND ? ORDER BY day, paid_at",
        (inv["total_cents"], _day_before(day), day),
    ).fetchone()
    if ev is not None:
        conn.execute("UPDATE recharge_events SET invoice_id = ? WHERE dedup_key = ?",
                     (inv["id"], ev["dedup_key"]))
        return "recharge_event_linked"

    conn.execute(
        "INSERT INTO recharge_events (dedup_key, day, amount_cents, customer, "
        "invoice_id, raw) VALUES (?, ?, ?, '', ?, ?) "
        "ON CONFLICT(dedup_key) DO NOTHING",
        (f"dr:{inv['chave_acesso']}", day, inv["total_cents"], inv["id"],
         json.dumps({"dr_rebuild": True, "n_dps": inv["n_dps"]})),
    )
    return "recharge_synthetic"


# --- 5. what remains to emit -------------------------------------------------

def residual_gap(cfg: Config, conn: sqlite3.Connection, days: list[str]) -> dict:
    """Money in the window still owing an invoice. The daemon emits it AFTER
    the operator reviews this report."""
    washes = [r for r in ledger.pending_emission(conn, since=cfg.emit_since)
              if r["day"] in days]
    events = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(amount_cents), 0) AS cents "
        "FROM recharge_events WHERE invoice_id IS NULL AND excluded = 0 "
        "AND day >= ?", (cfg.emit_since or min(days),),
    ).fetchone()
    return {
        "washes": {"n": len(washes),
                   "cents": sum(r["amount_cents"] for r in washes)},
        "recharge_events": {"n": events["n"], "cents": events["cents"]},
    }


# --- orchestration -----------------------------------------------------------

def run(cfg: Config, *, apply: bool = False, since: str | None = None,
        until: str | None = None,
        start_dps: int = 1, gap_limit: int = GAP_LIMIT) -> dict:
    """The full rebuild. Dry-run (default) rehearses against a snapshot copy
    of the database — same pipeline, same report, writes discarded."""
    since = since or cfg.emit_since
    if since is None:
        raise SystemExit(
            "dr-rebuild needs a window start: set WASHFISCAL_EMIT_SINCE (the "
            "produção cutover) or pass --since YYYY-MM-DD.")
    until = until or date.today().isoformat()
    days = _day_range(since, until)

    live = db.connect(cfg.db_path, cfg.ambiente)
    snapshot: Path | None = None
    if apply:
        conn = live
    else:
        fd_path = tempfile.NamedTemporaryFile(
            prefix="washfiscal-dr-rehearsal-", suffix=".db", delete=False)
        fd_path.close()
        snapshot = Path(fd_path.name)
        copy = sqlite3.connect(snapshot)
        live.backup(copy)
        copy.close()
        conn = db.connect(snapshot, cfg.ambiente)

    report: dict = {"mode": "apply" if apply else "dry-run",
                    "ambiente": cfg.ambiente, "serie": cfg.serie_dps,
                    "window": {"since": since, "until": until}}
    try:
        cert = load_pfx(cfg.pfx_path, cfg.pfx_password)
        sefin = SefinClient(cfg.sefin_base_url, cert)
        vendpago = erp.cliente(cfg)

        log.info("DR rebuild (%s): walking SEFIN %s série %s from nº %d",
                 report["mode"], cfg.ambiente, cfg.serie_dps, start_dps)
        walk = walk_sefin(cfg, sefin, conn, start=start_dps, gap_limit=gap_limit)
        recovered = walk.pop("recovered")
        report["sefin"] = walk | store_recovered(cfg, conn, recovered)
        log.info("SEFIN holds %d documents (walked to nº %d)",
                 len(recovered), walk["walked_to"])

        vendpago.ensure_authenticated()
        report["registry"] = registry.sync(conn, vendpago)
        report["identity"] = restore_legal_names(conn, recovered)

        report["vendpago"] = rebuild_vendpago(cfg, conn, vendpago, days)
        report["matching"] = match_recovered(cfg, conn)
        report["residual_to_emit"] = residual_gap(cfg, conn, days)

        problems = []
        if walk["db_emitted_not_at_sefin"]:
            problems.append(
                f"DB claims emitted, SEFIN does not know: nº "
                f"{walk['db_emitted_not_at_sefin']}")
        if walk["db_pending_unknown"]:
            problems.append(
                f"pending/unknown invoices to settle via `washfiscal resolve`: "
                f"nº {walk['db_pending_unknown']}")
        if report["matching"]["unmatched"]:
            problems.append(
                f"{len(report['matching']['unmatched'])} emitted invoice(s) "
                "matched no money row — their money may sit unlinked and would "
                "re-emit; explain each before emitting anything")
        report["problems"] = problems
        report["ok"] = not problems
        report["next_steps"] = _next_steps(apply, days, report)
        return report
    finally:
        conn.close()
        if conn is not live:
            live.close()
        if snapshot is not None:
            snapshot.unlink(missing_ok=True)


def _day_range(since: str, until: str) -> list[str]:
    d0, d1 = date.fromisoformat(since), date.fromisoformat(until)
    if d1 < d0:
        raise SystemExit(f"--until {until} precedes --since {since}")
    return [(d0 + timedelta(days=i)).isoformat() for i in range((d1 - d0).days + 1)]


def _next_steps(apply: bool, days: list[str], report: dict) -> list[str]:
    if not report["ok"]:
        return ["resolve the problems above, then re-run dr-rebuild"]
    if not apply:
        return ["review this report, then run: python -m washfiscal dr-rebuild --apply"]
    steps = []
    if report["sefin"]["db_pending_unknown"]:
        steps.append("python -m washfiscal resolve")
    steps += [
        "review `python -m washfiscal audit --days %d`" % len(days),
        "python -m washfiscal daemon  (under dr-takeover on a standby machine)",
    ]
    return steps
