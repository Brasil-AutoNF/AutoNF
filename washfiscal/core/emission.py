"""Fiscal emission engine — turns ledger rows into authorized NFS-e.

Crash-safety contract:
  1. Reserve DPS number + insert `pending` invoice row + link/consume in ONE
     SQLite transaction (committed BEFORE talking to SEFIN).
  2. POST to SEFIN; update status to emitted/rejected/unknown.
  3. A `pending`/`unknown` invoice found at startup is resolved via
     GET /dps/{id}: authorized → mark emitted; not found → retransmit the
     exact same signed XML (same number).
`rejected` rows are a dead-letter queue: retried only manually after a fix.
"""
from __future__ import annotations

import ast
import logging
import re
import sqlite3
import time

from lxml import etree

from ..config import Config
from ..fiscal import dps as dps_mod
from ..fiscal import certificate
from ..fiscal import receita as receita_mod
from ..fiscal import serpro as serpro_mod
from ..fiscal.certificate import Certificate
from ..fiscal.client import SefinClient
from ..fiscal.dps import DpsData, Tomador
from ..fiscal.signer import sign_dps, to_xml_bytes
from ..ingest.clients import documento_from_customer
from . import db, wallet

log = logging.getLogger("washfiscal.emission")


def _brl(cents: int) -> str:
    return f"{cents / 100:.2f}"


# A template whose {payer} is empty leaves a dangling separator
# ("... em 2026-07-14 - "); the description is printed on the invoice.
_TRAILING_SEP = re.compile(r"[\s\-–—,;:]+$")


# Portal payer names sometimes arrive with card metadata appended
# ("Kaique - Nº Cartão: 13688169085 - Matrícula: "); a card number must
# never end up on an NFS-e description.
_PAYER_JUNK = re.compile(r"\s*-?\s*(n[ºo°.]?\s*cart[ãa]o|matr[íi]cula)\b.*$",
                         re.IGNORECASE)


def _clean_payer(name: str | None) -> str:
    if not name:
        return ""
    return _PAYER_JUNK.sub("", name).strip(" -\t")


def dps_data_for(cfg: Config, numero: int, tomador: Tomador | None,
                 descricao: str, total_cents: int) -> DpsData:
    """The one place a DpsData is assembled from a Config.

    Shared deliberately with the admin's nota preview
    (`admin/nota_preview.py`). A preview built from its own idea of the fields
    is a preview that drifts, and it drifts *silently*: it keeps rendering a
    plausible nota while the emitted one changes underneath it, which is worse
    than having no preview at all — an operator checks it precisely when they
    want to be sure. Whatever this returns is what SEFIN is asked to authorize,
    short of the signature.

    It allocates nothing. `numero` is a parameter because reserving one belongs
    to `_emit`, inside its transaction (§4.2); a preview must never consume a
    DPS number, and keeping the reservation out of this function is what puts
    it out of a caller's reach.
    """
    return DpsData(
        tp_amb=cfg.tp_amb,
        serie=cfg.serie_dps,
        numero=numero,
        cnpj_prestador=cfg.cnpj,
        cod_municipio=cfg.cod_municipio,
        cod_trib_nacional=cfg.cod_trib_nacional,
        descricao=_TRAILING_SEP.sub("", descricao),
        valor=_brl(total_cents),
        aliquota_sn=cfg.aliquota_sn,
        cod_nbs=cfg.cod_nbs,
        tomador=tomador,
        # The rest of the profile keeps `DpsData`'s defaults, which are the
        # constants they replaced (§4.4d) — only these two are configurable so
        # far, and the pinned three are pinned in `DpsData` itself.
        cod_municipio_prestacao=cfg.cod_municipio_prestacao,
        reg_ap_trib_sn=cfg.reg_ap_trib_sn,
        # The layout is picked inside `build_dps_xml` from the same instant
        # that becomes `dhEmi` (§6, two layouts).
        nt009_desde=cfg.nt009_desde,
    )


def _client_link_id(client: sqlite3.Row | None) -> int | None:
    """`invoices.client_id` — who bought this, NOT who is on the document.

    It is written for every invoice whose buyer we know by a sanctioned
    ID-based binding, including the ones issued sem tomador informado for want
    of a legal name (§4.4b): the portal needs it to hand a registered client
    the recibo for their own anonymous nota (§4.7). It never reaches the DPS.

    A `stone_pix` row is a payer document merely observed on a bank statement,
    not a client who registered (§4.4) — it stays unlinked, so an unregistered
    payer remains unfindable on the portal and the nudge to register survives.
    """
    if client is None or client["source"] == "stone_pix":
        return None
    return int(client["id"])


def backfill_client_links(conn: sqlite3.Connection, days: int = 7) -> int:
    """Fill `invoices.client_id` on invoices emitted before the column existed.

    Only the anonymous ones need it (an identified invoice is already findable
    by its tomador document), and only recent ones matter — the portal's recibo
    expires 24 h after emission (§4.7), so this exists to cover the invoices
    already issued on the day the column ships.

    Writes `client_id` and nothing else: no fiscal field of an `invoices` row is
    ever touched outside `_emit` (§4.2). Idempotent — it only fills NULLs, and
    the buyer is re-derived with the same ID-based bindings the emitters use, so
    it can never invent an identity the emitter would not have accepted.
    """
    rows = conn.execute(
        "SELECT id FROM invoices WHERE client_id IS NULL AND tomador_cpf IS NULL "
        "AND tomador_cnpj IS NULL AND emitted_at >= datetime('now', ?)",
        (f"-{int(days)} days",),
    ).fetchall()

    filled = 0
    for inv in rows:
        client = None
        txn = conn.execute(
            "SELECT customer, wallet_user_email, wallet_user_id FROM transactions "
            "WHERE invoice_id = ?", (inv["id"],)).fetchone()
        if txn is not None:
            client = wallet.find_bound_client(
                conn, txn["wallet_user_email"], txn["wallet_user_id"])
            if client is None:
                cpf, cnpj = documento_from_customer(txn["customer"])
                documento = cpf or cnpj
                if documento:
                    client = wallet.tomador_client_by_documento(conn, documento)
        else:
            ev = conn.execute(
                "SELECT customer FROM recharge_events WHERE invoice_id = ?",
                (inv["id"],)).fetchone()
            if ev is not None:
                client = wallet.find_client(conn, ev["customer"])

        client_id = _client_link_id(client)
        if client_id is not None:
            conn.execute("UPDATE invoices SET client_id = ? WHERE id = ?",
                         (client_id, inv["id"]))
            filled += 1
    if filled:
        conn.commit()
        log.info("Backfilled client_id on %d anonymous invoice(s)", filled)
    return filled


# Codes that describe SEFIN's own state rather than a verdict on our document.
# Retryable: the identical XML is expected to be accepted later (§4.2, §6).
_TRANSIENT_CODES = {
    # "Erro não catalogado" — SEFIN-internal, observed environment-wide during
    # outages. A homologação probe drew it once and the identical XML was
    # authorized minutes later.
    "E999",
    # "A data de emissão da DPS não pode ser posterior à data do seu
    # processamento." Not a defect in the document: `dhEmi` is our clock and the
    # comparison is against theirs, so this is a race we lose whenever they read
    # a few milliseconds behind us. Produção nº 405 (2026-08-01) lost it by 17 ms
    # — dhEmi 21:28:23, processed 21:28:22.983 — and R$17,90 went undeclared for
    # two days because a rejection is final and unlinks nothing.
    #
    # Retransmitting fixes it by construction: the same signed XML carries the
    # same dhEmi, which is unambiguously in the past by the next resolve pass.
    # Backdating dhEmi instead was the other candidate and is worse — `dCompet`
    # is derived from the same timestamp, so a margin subtracted just after
    # midnight moves the competência into the previous month, trading a
    # self-healing retry for a silently misdated nota.
    "E0008",
    # "No mês de competência da NFS-e, a opção de situação perante o Simples
    # Nacional, do prestador, informada na DPS não está de acordo com o cadastro
    # Simples Nacional." Worded as a verdict on our document, but it is SEFIN's
    # view of the Simples registry flickering: produção DPS 2270–2275
    # (2026-11-26 09:51–10:48 -03:00, R$107,40) drew it while DPS 2269 before
    # and 2276 after — same month, same kind of sale, byte-identical
    # opSimpNac/regApTribSN/regEspTrib — were authorized. Operator's decision
    # (2026-11-27): retryable. A genuine change of regime would retry rather
    # than stop, and shows up as `status.nao_declarado` money instead (§4.2).
    "E0160",
}

# Codes that mean EITHER "your certificate is invalid" OR "we could not reach
# the CRL to check it" — the official Anexo I (`RN DPS_NFS-e` / `RN_RECEPCAO_DPS`,
# leiaute v1.01) spells out both readings under one code:
#
#   E0715 / E1632  "Certificado Digital da assinatura inválido: - Validade do
#                   Certificado; - Verifica a Cadeia de Certificação;
#                   - Certificado do Transmissor revogado; - LCR indisponível
#                   ou inválida."
#   E1206          "Certificado de Transmissão - Erro de acesso a LCR"
#
# The last clause of each is SEFIN's condition, not a verdict on our document,
# and an unreachable CRL clears on its own. Dead-lettering one of these is the
# E0008 failure again: money that stops existing as an obligation because a
# rejection is final and unlinks nothing.
#
# They are only transient while our own certificate is demonstrably in date —
# otherwise a genuinely expired A1 would retry forever instead of telling the
# operator to renew. Note this gate is belt-and-braces rather than the only
# thing standing between us and a spin loop: the signing cert is the same A1 as
# the mTLS cert, so an expired one fails the TLS handshake and never reaches a
# response body at all.
_CRL_AMBIGUOUS_CODES = {"E0715", "E1632", "E1206"}


def _is_transient(result, cert=None) -> bool:
    """Whether a failed emission should stay retryable (`unknown`) instead of
    dead-lettering as `rejected`.

    The distinction is *whose* problem the response describes. A verdict on our
    document ("CNPJ inválido") will fail identically forever and must stop, so
    an operator fixes it — that is the dead-letter queue, and §4.2 forbids
    auto-retrying it. A statement about SEFIN's own condition will not. Getting
    this wrong in the safe-looking direction is expensive: `rejected` leaves the
    sale linked to its invoice, so it is gone from `pending_emission` and no
    path picks it up again. The money simply stops existing as an obligation.
    """
    if result.status_code >= 500:
        return True
    if not isinstance(result.raw, dict):
        return False
    codigos = {e.get("Codigo") for e in (result.raw.get("erros") or [])
               if isinstance(e, dict)}
    if codigos & _TRANSIENT_CODES:
        return True
    if codigos & _CRL_AMBIGUOUS_CODES:
        # None (unreadable) counts as "not expired": see certificate.vigente.
        return cert is None or certificate.vigente(cert) is not False
    return False


def _is_schema_rejection(result) -> bool:
    """E1235, "Falha no esquema XML do DF-e". After a layout change it is the
    code every sale draws, which is why it is named on its own (§6)."""
    if not isinstance(result.raw, dict):
        return False
    return any(isinstance(e, dict) and e.get("Codigo") == "E1235"
               for e in (result.raw.get("erros") or []))


class ReaberturaRecusada(Exception):
    """`reabrir_rejeitada` refused: the nota stays `rejected`, untouched."""


def _codigos_gravados(sefin_response: str | None) -> set[str]:
    """Error codes from a stored `sefin_response` — written as `str(dict)`, so
    a Python literal, not JSON. Unparseable means no codes: refuse, not guess."""
    try:
        raw = ast.literal_eval(sefin_response or "")
    except (ValueError, SyntaxError):
        return set()
    if not isinstance(raw, dict):
        return set()
    return {e.get("Codigo") for e in (raw.get("erros") or [])
            if isinstance(e, dict) and e.get("Codigo")}


def reabrir_rejeitada(conn: sqlite3.Connection, cfg: Config, n_dps: int) -> str:
    """Move one `rejected` invoice back to `unknown`, so `resolve_pending`
    settles it: authorized at SEFIN → emitted, absent → retransmit the SAME
    archived signed XML under the SAME número. No new document, no new número.

    This is the manual retry §4.2 allows "after a fix", and only for that: the
    rejection must consist solely of codes `_TRANSIENT_CODES` lists today — a
    nota rejected under an old classification since corrected (E0160 on
    2026-11-26, §6). A real verdict on our document stays dead-lettered; the
    CRL-ambiguous codes are excluded because their reading depends on the
    certificate at the time of the rejection, which is no longer knowable.

    Never run this for a nota already issued by hand at the Emissor Nacional:
    the sale would then be declared twice.
    """
    row = conn.execute(
        "SELECT id, dps_id, status, sefin_response FROM invoices "
        "WHERE ambiente = ? AND serie = ? AND n_dps = ?",
        (cfg.ambiente, cfg.serie_dps, n_dps)).fetchone()
    if row is None:
        raise ReaberturaRecusada(
            f"DPS nº {n_dps} não existe em {cfg.ambiente} (série {cfg.serie_dps})")
    if row["status"] != "rejected":
        raise ReaberturaRecusada(
            f"DPS nº {n_dps} está '{row['status']}', não 'rejected'")
    codigos = _codigos_gravados(row["sefin_response"])
    if not codigos or not codigos <= _TRANSIENT_CODES:
        raise ReaberturaRecusada(
            f"DPS nº {n_dps} foi recusada por {sorted(codigos) or 'código ilegível'}, "
            f"que não é transitório: emita à mão no Emissor Nacional")
    xml = cfg.data_dir / "dps" / cfg.ambiente / f"{row['dps_id']}.xml"
    if not xml.is_file():
        raise ReaberturaRecusada(
            f"DPS nº {n_dps}: XML assinado ausente ({xml}), nada a retransmitir")
    with conn:
        conn.execute(
            "UPDATE invoices SET status = 'unknown', sefin_response = ? "
            "WHERE id = ? AND status = 'rejected'",
            (("reaberta (" + ",".join(sorted(codigos)) + "): "
              + (row["sefin_response"] or ""))[:4000], row["id"]))
    log.warning("DPS %s reopened (%s): resolve_pending will settle it",
                row["dps_id"], ",".join(sorted(codigos)))
    return row["dps_id"]


def _leiaute_do_xml(xml: bytes) -> str:
    """Which layout a signed DPS was actually built in, read from the bytes
    that were sent rather than recomputed from the config."""
    return (dps_mod.LEIAUTE_NT009 if b"<finNFSe>" in xml
            else dps_mod.LEIAUTE_ANTERIOR)


# A document we are holding but cannot bind sends us back to the registry at
# most this often. A client who has just registered binds on the first refresh
# and never reaches here again; a document that is genuinely not in the registry
# would otherwise re-ask the ERP on every single wash.
REGISTRY_REFRESH_INTERVAL = 300.0  # seconds


class Emitter:
    def __init__(self, cfg: Config, conn: sqlite3.Connection,
                 cert: Certificate, sefin: SefinClient, serpro=None, receita=None,
                 registry_refresh=None):
        self.cfg = cfg
        self.conn = conn
        self.cert = cert
        self.sefin = sefin
        # Callable that re-pulls the client registry, or None (tests, DR, any
        # caller with no ERP session). None only costs identifications, never
        # money: without it an unknown document emits sem tomador informado,
        # which is what happened before this seam existed.
        self.registry_refresh = registry_refresh
        self._registry_refreshed_at: float | None = None
        self._clock = time.monotonic  # seam: the rate limit spans emissions
        # None when SERPRO is not contracted: then no CPF has a legal name and
        # every invoice for a person goes out sem tomador informado (_tomador).
        self.serpro = serpro if serpro is not None else serpro_mod.from_config(cfg)
        # Companies need no contract: razão social is public data.
        self.receita = receita if receita is not None else receita_mod.from_config(cfg)
        # The DPS id embeds no ambiente, so the two ambientes name the same file
        # for the same número: partition the archive by ambiente or produção
        # overwrites homologação's signed XML (and vice versa).
        self.dps_dir = cfg.data_dir / "dps" / cfg.ambiente
        self.dps_dir.mkdir(parents=True, exist_ok=True)
        (cfg.data_dir / "nfse").mkdir(parents=True, exist_ok=True)

    # -- who may be named on an invoice --------------------------------------

    def _tomador(self, client: sqlite3.Row | None) -> Tomador | None:
        """The tomador for a bound client, or None → sem tomador informado.

        A document alone is not enough. `xNome` is mandatory in the schema and
        SEFIN copies it verbatim onto the NFS-e (it never consults the
        registry), so the name we send IS the invoice's Nome/Razão Social.
        `clients.name` is self-typed at VendPago registration ("Wilson",
        "Obras Construcoe") — putting it there states a false legal name on a
        real fiscal document. Only a Receita name qualifies: SERPRO for a CPF
        (contracted, billed), the public CNPJ base for a company's razão social
        (free). Without one the invoice is issued sem tomador informado, which
        is legal and correct.
        """
        if client is None:
            return None
        documento = client["cpf"] or client["cnpj"]
        if not documento:
            return None
        is_cnpj = not client["cpf"]

        nome = wallet.legal_name(self.conn, documento)
        if nome is None:
            source = self.receita if is_cnpj else self.serpro
            if source is not None:
                nome = source.nome(documento)
                if nome:
                    with self.conn:
                        wallet.set_legal_name(self.conn, documento, nome,
                                              "receita" if is_cnpj else "serpro")
        if nome is None:
            log.info("No legal name for the bound %s of %r — emitting sem "
                     "tomador informado", "CNPJ" if is_cnpj else "CPF", client["name"])
            return None
        if is_cnpj:
            return Tomador(nome=nome, cnpj=documento)
        return Tomador(nome=nome, cpf=documento)

    def _bind_after_registry_refresh(self, documento: str) -> sqlite3.Row | None:
        """Second look at a document we are holding but cannot bind yet.

        The totem hands us the client's own registry key on the sale itself
        (§4.4 binding 2), but turning it into a tomador needs a registry-backed
        `clients` row — and our copy of the registry is a *cache*, synced at
        daemon startup and once a day at 05:00. A client who
        registers in the morning and washes that afternoon is invisible to us
        until 05:00 the next day. On 2026-08-09 that cost Horizonte Azul two
        anonymous notas while VendPago knew them the whole time: they had just
        logged in at that totem with the very CNPJ we were holding.

        So refresh the cache and look again. This can only ever *add* an
        identity the rules already accept — the row still has to come from the
        registry, exclusion is still checked by the caller, and §4.4b still
        decides the name — and it never blocks the sale: a refresh that fails
        emits sem tomador informado exactly as before.
        """
        if self.registry_refresh is None:
            return None
        now = self._clock()
        if (self._registry_refreshed_at is not None
                and now - self._registry_refreshed_at < REGISTRY_REFRESH_INTERVAL):
            return None
        self._registry_refreshed_at = now
        try:
            self.registry_refresh()
        except Exception:
            # Never fatal: identifying the tomador is not what makes the sale
            # declarable, and an ERP outage must not hold up an emission.
            log.exception("Registry refresh failed while trying to identify a "
                          "document — emitting with what we have")
            return None
        client = wallet.tomador_client_by_documento(self.conn, documento)
        if client is not None:
            log.info("Registry refresh identified %r — registered since the "
                     "last sync", client["name"])
        return client

    # -- public entry points -------------------------------------------------

    def emit_wash(self, txn: sqlite3.Row) -> int | None:
        """Emit the per-wash NFS-e for a ledger row (real-time path).

        Private Label washes never reach here (excluded by the selector):
        wallet money is invoiced at recharge time, from the totem feed.
        Idempotent: rows already invoiced are skipped by the selector.
        """
        if txn["payment_brand"] == "Private Label":  # defense in depth
            log.warning("%s is a wallet wash — not emitted (recharge covers it)",
                        txn["dedup_key"])
            return None

        # A document only via an ID-based binding (wallet email / portal user
        # id) — names are unreliable, and a wrong document is worse than none.
        client = wallet.find_bound_client(
            self.conn, txn["wallet_user_email"], txn["wallet_user_id"]
        )
        if client is None:
            # A totem login paid outside the wallet (Pix/card, user_pl null)
            # surfaces only in the free-text customer field
            # ('Name - Nº Cartão: NNN - Matrícula: NNN'). The card number is a
            # registry key the client typed at the totem — an ID, not a name —
            # so it binds like a wallet id, subject to the same tomador rule as
            # recharges (portal-registered or manually bound documents only).
            # Companies register their CNPJ in the same field.
            cpf, cnpj = documento_from_customer(txn["customer"])
            documento = cpf or cnpj
            if documento:
                if wallet.documento_is_excluded(self.conn, documento):
                    self.conn.execute(
                        "UPDATE transactions SET excluded = 1 WHERE dedup_key = ?",
                        (txn["dedup_key"],),
                    )
                    self.conn.commit()
                    log.info("%s carries an excluded client's document — no NFS-e",
                             txn["dedup_key"])
                    return None
                client = wallet.tomador_client_by_documento(self.conn, documento)
                if client is None:
                    client = self._bind_after_registry_refresh(documento)
        if client is not None and client["excluded"]:
            self.conn.execute(
                "UPDATE transactions SET excluded = 1 WHERE dedup_key = ?",
                (txn["dedup_key"],),
            )
            self.conn.commit()
            log.info("%s belongs to excluded client %s — no NFS-e",
                     txn["dedup_key"], client["name"])
            return None

        descricao = self.cfg.descricao_servico.format(
            product=txn["payment_brand"] or "",
            selection="",
            paid_at=(txn["paid_at"] or txn["day"])[:10],
            payer=_clean_payer(txn["customer"]),
        )

        def link(invoice_id: int) -> None:
            self.conn.execute(
                "UPDATE transactions SET invoice_id = ? WHERE dedup_key = ?",
                (invoice_id, txn["dedup_key"]),
            )

        return self._emit("wash", self._tomador(client), descricao,
                          txn["amount_cents"], link, client)

    def emit_wallet_recharge(self, ev: sqlite3.Row) -> int | None:
        """Emit the NFS-e for a totem recharge event, same day (real-time path).

        `customer` is the wallet ACCOUNT name — VendPago's own identity string,
        the same one the registry lists as Nome — so this name join is an
        account-id binding, not a payer-name guess: nicknames and misspellings
        cancel out because both sides come from the same account record. Only
        the paid amount is invoiced (cashback is bonus credit, not money). The
        The recharge itself is the fato gerador and is declared here."""
        client = wallet.find_client(self.conn, ev["customer"])
        if client is not None and client["source"] == "stone_pix":
            client = None  # a bank payer name is not a wallet account
        if client is not None and client["excluded"]:
            self.conn.execute(
                "UPDATE recharge_events SET excluded = 1 WHERE dedup_key = ?",
                (ev["dedup_key"],),
            )
            self.conn.commit()
            log.info("Recharge %s belongs to excluded client %s — no NFS-e",
                     ev["dedup_key"], client["name"])
            return None

        tomador = self._tomador(client)
        if tomador is None:
            log.info("Recharge %s: no identified tomador for account %r — "
                     "emitting sem tomador informado", ev["dedup_key"], ev["customer"])
        descricao = self.cfg.descricao_recarga.format(
            date=ev["day"], payer=client["name"] if client else "")

        def link(invoice_id: int) -> None:
            self.conn.execute(
                "UPDATE recharge_events SET invoice_id = ? WHERE dedup_key = ?",
                (invoice_id, ev["dedup_key"]),
            )

        return self._emit("recharge", tomador, descricao, ev["amount_cents"],
                          link, client)

    # `emit_recharge` lived here until 2026-08-14 and is deliberately not
    # replaced. It declared a nota for any Stone settlement row our ledger
    # could not match, on the inference that an unmatched row must be a
    # recharge nobody reported. That inference is unfalsifiable from the
    # acquirer's side alone — Stone tells us money arrived, never what it was
    # for — and when the Pix key mapping broke it was wrong 107 times and
    # declared R$1.432,00 twice (§4.6b). It also earned nothing: after the
    # matcher was fixed on 28/07 it minted zero notas in the month before it
    # was removed, because the same-day totem report always got there first.
    #
    # The reporting half that replaced it lived in `recon.classify_recharges`,
    # and went with the rest of the Stone integration on 2026-08-18 (§4.6).
    # What remains, and is enough, is `core/saldo.py` (§4.6c), which watches
    # the same event from the wallet side and likewise stops at the question.
    # If a real missed recharge turns up there, the operator issues it by hand
    # at the Emissor Nacional, because deciding that money is a sale is a
    # fiscal judgement and no inference over settlement rows can make it.

    # -- the two-phase emission ----------------------------------------------

    def _emit(self, kind: str, tomador: Tomador | None, descricao: str,
              total_cents: int, link, client: sqlite3.Row | None = None) -> int | None:
        # §4.2c — outside produção nothing is transmitted, whatever the policy
        # says. This sits at the one function §4.2 names as the only invoice
        # creator, so it covers both minting paths from a single place, and it
        # sits BEFORE phase 1: no número is spent, no row is inserted, no XML is
        # archived, so `resolve_pending` finds nothing to retransmit later. The
        # test is `!= "producao"` and not `== "homologacao"` so that any third
        # ambiente refuses by default rather than by omission.
        #
        # A refusal is not an error. The source row is never linked, so it stays
        # selectable and the obligation is deferred, never consumed — the same
        # shape as `policy=off` and as an âncora that will not vouch (§4.2b).
        if self.cfg.ambiente != "producao":
            log.warning("Refusing to emit %s of %d cents in %s: only produção "
                        "transmits a DPS (§4.2c)",
                        kind, total_cents, self.cfg.ambiente)
            return None
        descricao = _TRAILING_SEP.sub("", descricao)
        client_id = _client_link_id(client)
        # Phase 1: reserve + persist intent atomically.
        with self.conn:
            n_dps = db.next_dps_number(self.conn, self.cfg.ambiente, self.cfg.serie_dps)
            data = dps_data_for(self.cfg, n_dps, tomador, descricao, total_cents)
            dps_id = dps_mod.dps_id(data)
            signed = sign_dps(dps_mod.build_dps_xml(data), self.cert)
            xml = to_xml_bytes(signed)
            (self.dps_dir / f"{dps_id}.xml").write_bytes(xml)
            cur = self.conn.execute(
                "INSERT INTO invoices (ambiente, serie, n_dps, dps_id, kind, "
                "tomador_nome, tomador_cpf, tomador_cnpj, descricao, total_cents, "
                "status, client_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
                (self.cfg.ambiente, self.cfg.serie_dps, n_dps, dps_id, kind,
                 tomador.nome if tomador else None,
                 tomador.cpf if tomador else None,
                 tomador.cnpj if tomador else None,
                 descricao, total_cents, client_id),
            )
            invoice_id = int(cur.lastrowid)
            link(invoice_id)

        # Phase 2: transmit and record the outcome.
        self._transmit(invoice_id, dps_id, xml)
        return invoice_id

    def _transmit(self, invoice_id: int, dps_id: str, xml: bytes) -> None:
        try:
            result = self.sefin.emit_dps(xml)
        except Exception as exc:  # timeout / network — resolve via /dps later
            log.error("SEFIN transmit failed for %s: %s", dps_id, exc)
            with self.conn:
                self.conn.execute(
                    "UPDATE invoices SET status = 'unknown', sefin_response = ? WHERE id = ?",
                    (str(exc), invoice_id),
                )
            return
        with self.conn:
            if result.ok and result.chave_acesso:
                if result.nfse_xml:
                    (self.cfg.data_dir / "nfse" / f"{result.chave_acesso}.xml").write_bytes(
                        result.nfse_xml
                    )
                self.conn.execute(
                    "UPDATE invoices SET status = 'emitted', chave_acesso = ?, "
                    "sefin_response = ?, emitted_at = datetime('now') WHERE id = ?",
                    (result.chave_acesso, str(result.raw)[:4000], invoice_id),
                )
                log.info("NFS-e emitted: %s (invoice %d)", result.chave_acesso, invoice_id)
            elif _is_transient(result, self.cert):
                self.conn.execute(
                    "UPDATE invoices SET status = 'unknown', sefin_response = ? WHERE id = ?",
                    (str(result.raw)[:4000], invoice_id),
                )
                log.warning("SEFIN transient failure for DPS %s (will retry at "
                            "next startup): %s", dps_id, result.raw)
            else:
                self.conn.execute(
                    "UPDATE invoices SET status = 'rejected', sefin_response = ? WHERE id = ?",
                    (str(result.raw)[:4000], invoice_id),
                )
                log.error("SEFIN rejected DPS %s: %s", dps_id, result.raw)
                if _is_schema_rejection(result):
                    log.error(
                        "E1235 (schema) on DPS %s, built in leiaute %s. If SEFIN "
                        "has switched produção to NT 009, check "
                        "WASHFISCAL_LEIAUTE_NT009_DESDE (now %s). This sale is "
                        "NOT declared: re-issue it by hand (§4.2, §6).",
                        dps_id, _leiaute_do_xml(xml),
                        self.cfg.nt009_desde.isoformat()
                        if self.cfg.nt009_desde else "unset")

    def resolve_pending(self) -> None:
        """Startup recovery: settle invoices left 'pending'/'unknown' by a crash
        or timeout. Authorized at SEFIN → emitted; unknown there → retransmit.
        Scoped to the ACTIVE ambiente: after the produção switch, a leftover
        homologação invoice must never be probed against — let alone
        retransmitted to — the produção SEFIN."""
        rows = self.conn.execute(
            "SELECT id, dps_id FROM invoices WHERE status IN ('pending', 'unknown') "
            "AND ambiente = ?",
            (self.cfg.ambiente,),
        ).fetchall()
        for row in rows:
            status_code, body = self.sefin.get_dps(row["dps_id"])
            if status_code == 200 and isinstance(body, dict) and body.get("chaveAcesso"):
                with self.conn:
                    self.conn.execute(
                        "UPDATE invoices SET status = 'emitted', chave_acesso = ?, "
                        "sefin_response = ?, emitted_at = datetime('now') WHERE id = ?",
                        (body["chaveAcesso"], str(body)[:4000], row["id"]),
                    )
                log.info("Resolved %s as already authorized", row["dps_id"])
            else:
                # §4.2c — the probe above is a read and always runs, because
                # settling a row SEFIN already authorized creates nothing. The
                # retransmission is a POST, and outside produção there is no
                # ambiente in which we are willing to make one. Under §4.2c no
                # new pending row can appear here anyway; this guards the ones a
                # homologação database made before the rule existed.
                if self.cfg.ambiente != "producao":
                    log.warning("Not retransmitting %s: only produção transmits "
                                "a DPS (§4.2c)", row["dps_id"])
                    continue
                xml = self._archived_dps_xml(row["dps_id"])
                if xml is not None:
                    log.info("Retransmitting %s", row["dps_id"])
                    self._transmit(row["id"], row["dps_id"], xml)

    def _archived_dps_xml(self, dps_id: str) -> bytes | None:
        """The signed XML to retransmit, from the ambiente's archive. Falls back
        to the flat path used before the archive was partitioned — but only if
        that file really is this ambiente's document: both ambientes wrote the
        same filename there, and retransmitting the other one would push a
        homologação document to the produção SEFIN (or vice versa)."""
        path = self.dps_dir / f"{dps_id}.xml"
        if path.is_file():
            return path.read_bytes()
        legacy = self.cfg.data_dir / "dps" / f"{dps_id}.xml"
        if not legacy.is_file():
            return None
        xml = legacy.read_bytes()
        if f"<tpAmb>{self.cfg.tp_amb}</tpAmb>".encode() not in xml:
            log.error("Legacy DPS archive %s is not a %s document — refusing to "
                      "retransmit it", legacy, self.cfg.ambiente)
            return None
        return xml
