"""Orchestration: the real-time ingest→emit loop.

Real-time path (~30 s):  VendPago poll → ledger.record → (policy
per_transaction) emit_wash per new row. Wallet washes consume pre-invoiced
credit inside emit_wash. Totem recharges are polled the same way
(recharge_cycle) and invoiced same-day with the registry CPF. Emission failures
leave the row selectable and are retried next cycle.

There was a daily reconciliation phase here until 2026-08-18, comparing
yesterday against Stone's card settlement. It is gone with the rest of the
Stone integration (§4.6): VendPago sources its transactions from Stone's own
ERP API, so the two were never independent views of the money, and in 43 runs
across 42 days it found no discrepancy the feed had not already reported. The
daily safety nets that remain are `undeclared_health` (money with a nota SEFIN
never authorized) and `core/saldo.py` (§4.6c).
"""
from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .. import perfil
from ..config import Config, aliquota_estado, read_aliquota_marker
from ..fiscal.certificate import expires_at, load_pfx
from ..fiscal import danfse
from ..fiscal import dps as dps_mod
from ..fiscal.client import SefinClient
from ..ingest import clients as registry
from ..ingest import erp
from ..ingest.erp import PortalUnreachable, SessionExpired
from ..ingest.models import normalize, normalize_recharge
from . import ancora as ancora_mod
from . import db, ledger, retomada, saldo, solicitacoes, wallet
from .emission import Emitter, backfill_client_links

log = logging.getLogger("washfiscal.runner")

# The daily registry refresh runs at the first cycle after this local hour.
# It was RECON_HOUR and belonged to the reconciliation; the reconciliation is
# gone (§4.6) and the refresh is not, so the constant moved here rather than
# being deleted with it.
SYNC_HOUR = 5

MAX_BACKOFF = 600  # cap on the exponential retry delay during outages (seconds)
RESOLVE_INTERVAL = 300  # seconds between in-loop attempts to settle unknowns
# Beyond this, "no new sales" stops being a plausible explanation and the
# daemon is presumed blind (§ status). Generous enough to absorb a full
# MAX_BACKOFF wait plus a slow cycle, tight enough to catch a real outage.
# Bound to core.db like the keys below, not redeclared: the audit view and the
# /comecar checklist judge the same row by the same number, and this module is
# the one they must not import to learn it.
STALE_INGEST_SECONDS = db.STALE_INGEST_SECONDS
# Both runtime_state keys now live beside the table in core.db: the audit view
# reads them too, and it must not import this module to learn their names.
INGEST_OK_KEY = db.INGEST_OK_KEY      # stamped by ingest_cycle on every poll
# A1 renewal is a purchase plus an in-person/video validation, so 30 days is
# the point where starting is comfortable and 7 is the point where it is not.
CERT_WARN_DAYS = 30
CERT_CRITICAL_DAYS = 7
# Kept from when this probed the ADN, which blipped: short 502 bursts that
# cleared on their own, four on 2026-07-28 alone. The check is local now and
# does not blip — but a DR rebuild refetches `data/nfse/` over minutes, and
# during that window the newest nota's XML is legitimately absent. Same
# machinery, same reason: shouting BROKEN through a transient state is how a
# monitor becomes wallpaper.
# The SEFIN anchor (core/ancora.py) blocks emission until it is `livre`, so a
# block that could only clear on a restart would be a new way to stop declaring
# tax. Re-probed on this interval instead: a SEFIN outage clears itself, and a
# collision clears the moment `dr-rebuild --apply` moves the sequence past it.
# Restated in the log hourly rather than every probe, per §7 on health signals.
ANCORA_RETRY_INTERVAL = 300
ANCORA_RELOG = 3600
# The probe gets its own, much shorter timeout than emission's 60 s, and its own
# client to carry it. It runs inside `_phase("emit")`, and §7 forbids waiting on
# an external system in there for the reason the DANFSe check learned: the cycle
# is one thread, so a stalled phase stalls ingest and recovery behind it. A
# healthy SEFIN answers this call in ~70 ms (measured against produção
# 2026-08-16), so 10 s is ~140x headroom and still caps a hung probe at 30 s for
# the whole look-ahead. Emission itself keeps the long timeout: there the wait
# is the work, and giving up early on a document mid-flight is how an `unknown`
# is manufactured.
ANCORA_TIMEOUT = 10
DANFSE_RETRY_INTERVAL = 120   # seconds between re-checks while it is failing
DANFSE_BROKEN_AFTER = 600     # sustained this long, it is an outage not a blip
DANFSE_BROKEN_RELOG = 3600    # restate a continuing outage hourly, not per probe
DANFSE_FAILING_KEY = db.DANFSE_FAILING_KEY   # lets `status` and the view see it
# Attached to a failure so whoever reads the red field knows what it is now
# about. It used to explain that a suspended government API was not our fault;
# since we render the document ourselves (NT 008/2026, fiscal/danfse.py) a
# failure here IS ours, and the note has to say the opposite of what it did.
DANFSE_LOCAL = (
    "O DANFSe é gerado por este sistema a partir do XML autorizado em "
    "data/nfse/. Nada fiscal depende disto: a nota já está emitida, "
    "autorizada e consultável em nfse.gov.br pela chave de acesso — mas o "
    "cliente não consegue baixar o documento por aqui.")


def _danfse_why(h: dict) -> str:
    """One-line reason a DANFSe render failed, for the log."""
    return h.get("error") or "motivo desconhecido"


class Runner:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.conn = db.connect(cfg.db_path, cfg.ambiente)
        # Through the seam (`ingest/erp.py`), never a named ERP class. The
        # attribute keeps its historical name: it is read in many places and
        # renaming it buys nothing while VendPago is the only ERP.
        self.vendpago = erp.cliente(cfg)
        cert = load_pfx(cfg.pfx_path, cfg.pfx_password)
        self.cert = cert
        self.emitter = Emitter(cfg, self.conn, cert,
                               SefinClient(cfg.sefin_base_url, cert),
                               # Our registry copy is a day stale at worst; let
                               # a sale carrying an unknown document pay for a
                               # fresh look (§4.4, _bind_after_registry_refresh).
                               registry_refresh=self.sync_registry)
        empty = self.conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 0
        self._adopt_backlog = empty and not cfg.emit_backlog
        self._danfse_checked_on: date | None = None
        self._danfse_failing_since: float | None = None
        self._danfse_failures = 0
        self._danfse_probe_at: float | None = None
        self._danfse_broken_logged_at: float | None = None
        self._cert_checked_on: date | None = None
        # Baseline for the swap check, taken from the file we just loaded.
        self._cert_stamp = self._pfx_stamp()
        self._resolved_at: float | None = None
        # None until the first probe. Emission is blocked while it is not
        # `livre`, so the initial value must be the blocking one: a daemon that
        # emitted during the window before its first probe would have the guard
        # in name only.
        self._ancora: ancora_mod.Ancora | None = None
        self._ancora_probe_at: float | None = None
        self._ancora_logged_at: float | None = None
        # Same certificate, same host, deliberately not the emitter's client:
        # see ANCORA_TIMEOUT. Sharing it would mean either a probe that can
        # stall a phase for three minutes or an emission that gives up on a
        # document in ten seconds.
        self._ancora_sefin = SefinClient(cfg.sefin_base_url, cert,
                                         timeout=ANCORA_TIMEOUT)
        self._saldo_sweep: int | None = None  # last sweep the residual was scored on
        self._registry_day: str | None = None  # last date the daily sync ran
        self._clock = time.monotonic   # seam: the DANFSe retry spans cycles
        self._primeira_leitura_feita = False  # `poll_days_inicio` until set

    # -- real-time ingest ----------------------------------------------------

    def _days_to_poll(self) -> list[str]:
        today = datetime.now().date()
        n = self.cfg.poll_days
        if not self._primeira_leitura_feita:
            n = max(n, self.cfg.poll_days_inicio)
        return [(today - timedelta(days=i)).isoformat() for i in range(n)]

    def ingest_cycle(self, days: list[str] | None = None) -> int:
        """One poll across portals+days; returns count of new transactions."""
        # No portals configured means no feed to poll — and `ensure_authenticated`
        # below runs BEFORE the loop, so without this guard an empty
        # WASHFISCAL_PORTALS still logs into the ERP on every cycle. That is not
        # merely noise: a tenant container brought up without credentials would
        # hammer VendPago's login from a new IP on a schedule, and the account it
        # would be failing against is the one the produção box depends on.
        #
        # Returning here also skips the INGEST_OK stamp below, deliberately: a
        # cycle that polled nothing must not report a successful look. A tenant
        # that never had a feed reads as `stale: null` with "nenhuma ingestão
        # registrada ainda" — no false alarm — while one whose portals were
        # emptied after ingesting keeps its last stamp and goes stale, which is
        # the correct alarm. The alternative, stamping anyway, would make an
        # accidentally-emptied WASHFISCAL_PORTALS look healthy forever, and §7
        # is explicit that a health signal which cannot go bad is worse than
        # none.
        if not self.cfg.feed_configurado:
            return 0
        self.vendpago.ensure_authenticated()
        new = 0
        for portal in self.cfg.portals:
            for day in days or self._days_to_poll():
                try:
                    records = self.vendpago.fetch_day(portal, day)
                except SessionExpired as exc:
                    log.warning("Session expired (%s); re-authenticating", exc)
                    self.vendpago.login()
                    records = self.vendpago.fetch_day(portal, day)
                for rec in records:
                    txn = normalize(portal, rec, self.cfg.timezone)
                    if txn is None:
                        continue
                    excluded = self._is_excluded(txn.customer, txn.wallet_user_name)
                    if ledger.record(self.conn, txn, excluded,
                                     adopted=self._adopt_backlog,
                                     ambiente=self.cfg.ambiente):
                        new += 1
                        if txn.wallet_user_name:
                            wallet.upsert_client(
                                self.conn, txn.wallet_user_name,
                                email=txn.wallet_user_email,
                                wallet_user_id=txn.wallet_user_id,
                                source="vendpago_registry",
                            )
        self.conn.commit()
        # A poll that returned zero rows is still a *successful look*. Stamping
        # only on new sales would make a quiet hour indistinguishable from a
        # blind one — which is exactly the confusion this signal exists to end.
        db.mark_state(self.conn, INGEST_OK_KEY)
        if days is None:
            # Only a cycle that got through every day counts: a portal that
            # failed halfway leaves the long look to be retried next cycle.
            self._primeira_leitura_feita = True
        if self._adopt_backlog and new:
            log.info("Adopted %d existing transactions as backlog (not emitted)", new)
        self._adopt_backlog = False
        return new

    def recharge_cycle(self) -> int:
        """Poll today's totem recharges and emit each new one same-day, CPF
        from the registry account (the totem report's date filter is broken
        server-side, so only today is visible; days missed across downtime are
        detected, and never declared, by `core/saldo.py`). Returns new events."""
        if not self.cfg.feed_configurado or "vendtef" not in self.cfg.portals:
            return 0
        records: list = []
        try:
            self.vendpago.ensure_authenticated()
            try:
                records = self.vendpago.fetch_recharges("vendtef")
            except SessionExpired as exc:
                log.warning("Session expired (%s); re-authenticating", exc)
                self.vendpago.login()
                records = self.vendpago.fetch_recharges("vendtef")
        except Exception:
            # Fetching and emitting are separate concerns: a portal that will
            # not answer must not also strand the recharges we already recorded
            # and have yet to declare. Fall through to the emission loop.
            log.exception("Recharge poll failed; still emitting what is pending")
        new = 0
        for rec in records:
            ev = normalize_recharge(rec, self.cfg.timezone)
            if ev is None:
                continue
            if ledger.record_recharge_event(
                    self.conn, ev, excluded=self._is_excluded(ev.customer),
                    ambiente=self.cfg.ambiente):
                new += 1
        self.conn.commit()
        # Recording the events is always safe; declaring them is what these
        # gates decide. Recharges are minted by the same `_emit` and the same
        # `dps_sequence` as washes, so guarding only `emit_pending` leaves the
        # second door open — which is exactly what happened: the ambiente and
        # policy gates lived on the wash path alone, and on 2026-08-24 a pilot
        # reporting `policy: off` in homologação declared a real R$50,00
        # recharge to SEFIN. Anything that decides whether to emit belongs in
        # `pode_emitir`, so both doors keep asking the same question.
        if not self.pode_emitir():
            return new
        self.maybe_check_ancora()
        if self._ancora is None or not self._ancora.pode_emitir:
            return new
        retida = retomada.filtro(self.conn, self.cfg)
        for row in ledger.pending_recharge_invoices(self.conn,
                                                    since=self.cfg.emit_since):
            if retida(row):
                continue        # §4.2d: the operator decides on the panel
            try:
                self.emitter.emit_wallet_recharge(row)
            except Exception:
                log.exception("Recharge emission failed for %s; will retry",
                              row["dedup_key"])
        return new

    def _is_excluded(self, *names: str | None) -> bool:
        for name in names:
            if name and wallet.normalize_name(name) in self.cfg.excluded_customers:
                return True
        return False

    # -- emission ------------------------------------------------------------
    # The SEFIN anchor (core/ancora.py) gates both minting paths.

    def maybe_check_ancora(self) -> None:
        """Probe SEFIN for the next número, at startup and while not `livre`.

        Never raises — `ancora.verificar` reports a transport failure as
        `indeterminado` rather than throwing, and this is called from `loop`
        outside `_phase` as well as inside it.
        """
        if self._ancora is not None and self._ancora.pode_emitir:
            return  # settled: the sequence is ours, further probes buy nothing
        now = self._clock()
        if (self._ancora_probe_at is not None
                and now - self._ancora_probe_at < ANCORA_RETRY_INTERVAL):
            return
        self._ancora_probe_at = now
        anterior = self._ancora
        self._ancora = ancora_mod.verificar(self.cfg, self.conn,
                                            self._ancora_sefin)
        self._log_ancora(anterior, now)
        # Stamped for `status`, which runs in another process and must not form
        # its own opinion by re-probing (§7, the DANFSe stamp). Never raising:
        # a heartbeat that cannot be written must not stop the daemon deciding.
        try:
            if self._ancora.pode_emitir:
                db.clear_state(self.conn, db.ANCORA_BLOQUEADA_KEY)
            else:
                db.mark_state(self.conn, db.ANCORA_BLOQUEADA_KEY,
                              f"{self._ancora.estado}: {self._ancora.detalhe}")
        except Exception:
            log.exception("Could not stamp the anchor state; continuing")

    def _log_ancora(self, anterior, now: float) -> None:
        a = self._ancora
        if a.pode_emitir:
            if anterior is None:
                log.info("Sequência DPS ancorada no SEFIN: %s", a.detalhe)
            else:
                log.warning("Sequência DPS liberada: %s — emissão retomada",
                            a.detalhe)
            self._ancora_logged_at = None
            return
        mudou = anterior is None or anterior.estado != a.estado
        if not mudou and self._ancora_logged_at is not None \
                and now - self._ancora_logged_at < ANCORA_RELOG:
            return
        self._ancora_logged_at = now
        if a.estado == ancora_mod.TOMADO:
            # An ERROR, and it must stay one: this is the only state in the
            # system where the right thing to do is stop declaring money, so
            # the operator has to find out from something louder than a
            # counter (§4.2 — a silent non-emission cancels the obligation).
            log.error(
                "EMISSÃO BLOQUEADA — %s (dps_id %s, chave %s). Ou esta base "
                "está desatualizada (volume restaurado), ou outra instalação "
                "usa a mesma série deste CNPJ. Corrija com uma série própria "
                "(WASHFISCAL_SERIE_DPS) ou reconstrua a sequência com "
                "`washfiscal dr-rebuild --apply`.",
                a.detalhe, a.dps_id, a.chave)
        else:
            log.warning("Emissão suspensa até o SEFIN responder — %s",
                        a.detalhe)

    def ancora_health(self) -> dict:
        if self.cfg.ambiente != "producao":
            # §4.2c: this install cannot emit at all, so "EMISSÃO BLOQUEADA" is
            # not a finding about it — and outside produção the anchor is only
            # probed at startup (both minting paths return at `pode_emitir`
            # first), so a stamp left by one unlucky probe against a slow SEFIN
            # would otherwise sit red for the life of the deployment with
            # nothing able to clear it. What the ambiente means is already said,
            # once, by `pronto`'s cutover item.
            return {"ok": True, "estado": None, "pode_emitir": False,
                    "serie": self.cfg.serie_dps, "desde": None,
                    "detalhe": f"{self.cfg.ambiente}: esta instalação não emite, "
                               "então não há número a ancorar"}
        a = self._ancora
        if a is None:
            # This process has not probed — which is every `status` run. Report
            # the daemon's stamp rather than probing here: a fresh probe from a
            # second process would answer about a sequence this process is not
            # minting from, and would hit SEFIN on every status call.
            desde, _ = db.state_age_seconds(self.conn, db.ANCORA_BLOQUEADA_KEY)
            if desde is None:
                return {"ok": True, "estado": None, "pode_emitir": True,
                        "serie": self.cfg.serie_dps, "desde": None,
                        "detalhe": "o daemon não registrou bloqueio algum"}
            row = self.conn.execute(
                "SELECT value FROM runtime_state WHERE key = ?",
                (db.ANCORA_BLOQUEADA_KEY,)).fetchone()
            return {"ok": False, "estado": None, "pode_emitir": False,
                    "serie": self.cfg.serie_dps, "desde": desde,
                    "detalhe": (row[0] if row else None)
                    or "o daemon registrou um bloqueio sem motivo legível"}
        return {
            "ok": a.pode_emitir,
            "estado": a.estado,
            "pode_emitir": a.pode_emitir,
            "numero": a.numero,
            "serie": self.cfg.serie_dps,
            "dps_id": a.dps_id,
            "chave": a.chave,
            "detalhe": a.detalhe,
        }

    def pode_emitir(self) -> bool:
        """Whether this deployment may declare anything at all, before we ask
        SEFIN about the next número.

        Both minting paths ask this, and it is deliberately the *only* place
        either of them reads `ambiente` or `policy`: the two gates were written
        into `emit_pending` alone once, and the recharge path emitted for a
        month with neither (§4.2c). `Emitter._emit` refuses on ambiente again as
        the invariant backstop; this one keeps the daemon from building a
        document it is not allowed to send.
        """
        if self.cfg.ambiente != "producao":
            return False
        return self.cfg.policy == "per_transaction"

    def emit_pending(self) -> int:
        """Emit every selectable row (per_transaction policy). Retries included."""
        if not self.pode_emitir():
            return 0
        # Nothing is minted until SEFIN has vouched for the next número. This
        # sits before `pending_emission` rather than inside the emitter so the
        # rows stay selectable: a block defers emission, it never consumes the
        # obligation (§4.2).
        self.maybe_check_ancora()
        if self._ancora is None or not self._ancora.pode_emitir:
            return 0
        emitted = 0
        retida = retomada.filtro(self.conn, self.cfg)
        for row in ledger.pending_emission(self.conn, since=self.cfg.emit_since):
            if retida(row):
                continue        # §4.2d: the operator decides on the panel
            try:
                if self.emitter.emit_wash(row) is not None:
                    emitted += 1
            except Exception:
                log.exception("Emission failed for %s; will retry", row["dedup_key"])
        return emitted

    def sync_registry(self) -> dict:
        # Same guard, same reason as ingest_cycle: the registry lives behind the
        # same ERP login. The zeroed stats keep the shape `clients-sync` prints.
        if not self.cfg.feed_configurado:
            return {"users": 0, "with_cpf": 0, "with_cnpj": 0, "saldos": 0}
        self.vendpago.ensure_authenticated()
        return registry.sync(self.conn, self.vendpago, self.cfg.timezone)

    def maybe_sync_registry(self) -> None:
        """The daily registry refresh, once per date after SYNC_HOUR.

        This lived inside `maybe_recon` until 2026-08-18 and nearly went with
        it: removing the Stone reconciliation (§4.6) would have left
        `sync_registry` running **only at startup**, which is a silent
        regression with two heads. A client who registers in the morning would
        stay unbound until the next restart, so their nota goes out sem tomador
        informado (the 2026-08-09 Horizonte Azul case, §4.4); and
        `conferir_saldos` only recomputes when a **new sweep** lands, and
        sweeps are produced by this sync, so the wallet-balance detector would
        have gone quiet after the first cycle.

        The marker is in memory rather than a table, and a restart therefore
        re-syncs: `_startup` already syncs unconditionally, so the worst case
        is one extra refresh of a cache, against the failure mode of a daemon
        that restarts daily and never refreshes at all.
        """
        hoje = datetime.now()
        if hoje.hour < SYNC_HOUR or self._registry_day == hoje.date().isoformat():
            return
        self.sync_registry()
        self._registry_day = hoje.date().isoformat()

    def conferir_saldos(self) -> dict:
        """Score the wallet balances the registry sync just snapshotted (§4.6c).

        Its own phase rather than a tail of `sync_registry`, for the reason the
        cycle phases exist at all (§7): this is a detector, and a detector that
        can break the sync it rides on is worse than no detector.

        **Only when a new sweep has landed.** `verificar` folds every stored
        snapshot once per window, and there is nothing new to say between two
        sweeps — running it on every cycle meant that scan 2,880 times a day
        (`poll_interval` is 30 s) against a table that only grows. Sweeps happen
        at startup, at 05:00 and on each binding refresh, so the recompute that
        catches a backfilled wash still runs comfortably inside the `poll_days`
        window it exists for.
        """
        ultimo = self.conn.execute(
            "SELECT MAX(id) AS id FROM wallet_sweeps").fetchone()["id"]
        if ultimo is None or ultimo == self._saldo_sweep:
            return {"varredura": ultimo, "conferido": False}
        resultado = saldo.verificar(self.conn)
        self._saldo_sweep = ultimo
        # Tier 1 needs no portal, so it runs first and whatever it explains
        # never costs an extrato request.
        resultado["cashback"] = saldo.explicar_cashback(self.conn)
        self.conn.commit()
        # Tier 2, and only now: the per-wallet extrato is an expensive request,
        # so it runs against the handful of wallets that were just flagged
        # rather than the 796 that were swept. `explicar` swallows its own
        # portal failures — an unreachable extrato leaves the alert open, which
        # is the direction that costs a glance rather than tax.
        if self.cfg.feed_configurado:
            def extrato(portal_id: str, carteira: str = saldo.VENDTEF) -> dict:
                self.vendpago.ensure_authenticated()
                if carteira == saldo.PAYBLU:
                    # PayBlu's statement reaches yesterday and no further, so a
                    # window older than that simply finds nothing and the alert
                    # stays open — the safe direction, and the reason this asks
                    # for `ontem` rather than today.
                    return self.vendpago.fetch_extrato_payblu(portal_id)
                return self.vendpago.fetch_extrato(portal_id)

            explicados = saldo.explicar(self.conn, extrato)["explicados"]
            resultado["explicados"] = explicados
            self.conn.commit()
            if explicados:
                log.info("Saldo de carteira: %d alerta(s) explicado(s) pelo "
                         "extrato do portal (adição manual de saldo)",
                         explicados)
        # Warned from the health block rather than from `novos`, so a finding
        # the extrato explained in the same cycle never reaches the operator as
        # an alarm it has already answered.
        saude = saldo.health(self.conn)
        if resultado.get("novos") and saude["nao_explicado_cents"]:
            log.warning(
                "Saldo de carteira: movimento(s) sem origem conhecida, "
                "R$ %.2f no total — nada foi emitido, ver `washfiscal saldo`",
                saude["nao_explicado_cents"] / 100)
        return resultado

    # -- health ----------------------------------------------------------------

    def danfse_health(self) -> dict:  # noqa: D401 — see _log_danfse_health
        """Can a client actually download their invoice?

        The audit proves the money is declared; nothing proved the *client* can
        retrieve the document. For months the portal answered every download
        with a bad gateway (SefinNacional returns 501 to /danfse; the PDF lived
        on the ADN — CONTRACT §6) and it went unnoticed until a client tried.
        The check has existed ever since so that failure mode cannot be silent.

        **What it probes changed with the thing it is about.** NT 008/2026
        suspended the ADN's generation API on 03/08/2026, so a client's download
        no longer depends on it: `fiscal/danfse.py` renders the document here,
        from the XML SEFIN authorized. Probing the ADN would now be reporting on
        a service nothing needs — and reporting it *red*, permanently, on the
        one card an operator uses to answer "is anything broken". §7 is explicit
        that a signal which is wrong every day is one nobody reads on the day it
        is right.

        So it renders the newest real invoice exactly as the portal does. No
        network, no certificate, and the two ways it can fail are the two real
        ones: the archived XML is missing, or it will not render.

        Read-only, and it never fails the caller: a broken DANFSe is a
        reporting problem, not a fiscal one — emission must not depend on it.
        """
        row = self.conn.execute(
            "SELECT n_dps, chave_acesso FROM invoices WHERE ambiente = ? "
            "AND status = 'emitted' AND chave_acesso IS NOT NULL "
            "ORDER BY id DESC LIMIT 1", (self.cfg.ambiente,)).fetchone()
        if row is None:
            return {"ok": None, "reason": "nenhuma nota emitida ainda"}

        arquivo = self.cfg.data_dir / "nfse" / f"{row['chave_acesso']}.xml"
        try:
            pagina = danfse.render_arquivo(arquivo)
        except danfse.DanfseIndisponivel as exc:
            return self._with_daemon_view(
                {"ok": False, "n_dps": row["n_dps"], "arquivo": str(arquivo),
                 "error": str(exc)})
        except Exception as exc:
            return self._with_daemon_view(
                {"ok": False, "n_dps": row["n_dps"], "arquivo": str(arquivo),
                 "error": f"{type(exc).__name__}: {exc}"})
        return self._with_daemon_view({
            "ok": True,
            "fonte": "local",
            "bytes": len(pagina),
            "n_dps": row["n_dps"],
        })

    def _with_daemon_view(self, health: dict) -> dict:
        """Add what the *daemon* has been seeing, which one check cannot know.

        `status` runs in its own process, so a single reading would report a
        healthy DANFSe in the middle of an outage the daemon has been logging
        for an hour — the mirror image of the blips it used to over-report back
        when this probed the ADN. The daemon stamps `runtime_state` when a
        failure streak starts and clears it on recovery, so both directions
        stay honest.
        """
        since, seconds = db.state_age_seconds(self.conn, DANFSE_FAILING_KEY)
        if since is not None:
            health["daemon_failing_since"] = since
            health["daemon_failing_seconds"] = seconds
        if health.get("ok") is False:
            health["nota"] = DANFSE_LOCAL
        return health

    def undeclared_health(self) -> dict:
        """Money that has a nota which SEFIN never authorized.

        The gap this closes: an invoice reaching a terminal non-`emitted` state
        leaves its source row still linked to it, so the sale is gone from
        `pending_emission` and every other safety net reads clean. The day
        totals agree, and `status` said `invoices: {emitted: 434, rejected: 1}`, a
        counter that looks like bookkeeping rather than R$17,90 nobody
        declared. Produção nº 405 sat that way for two days, and nº 161 before
        it (§4.2) for six.

        So the number is stated in money and named `nao_declarado`, because
        "1 rejected" is a fact about a table and "R$17,90 undeclared" is a fact
        about the business. Scoped to the active ambiente — a homologação
        rejection is not an obligation.

        Read-only; never raises.
        """
        rows = ledger.undeclared(self.conn, self.cfg.ambiente)
        return {
            "n": len(rows),
            "cents": sum(r["amount_cents"] for r in rows),
            "notas": [{"n_dps": r["n_dps"], "status": r["status"],
                       "day": r["day"], "cents": r["amount_cents"],
                       "erro": r["erro"]} for r in rows[:20]],
        }

    def cert_health(self) -> dict:
        """How long the A1 certificate keeps working.

        This is the one outage whose date we know in advance, and the only
        record of it was a line in CONTRACT §6 and a note in someone's memory.
        When it lapses, emission does not degrade — it stops: the certificate
        both signs the DPS and opens the mTLS connection, so every transmission
        fails at the TLS handshake, and the ledger cannot tell you why.

        Read-only; never raises.
        """
        expires = expires_at(self.cert)
        if expires is None:
            return {"expires": None, "days_left": None, "expired": None,
                    "reason": "não foi possível ler a validade do certificado"}
        days = (expires - datetime.now(timezone.utc)).days
        return {"expires": expires.isoformat(), "days_left": days,
                "expired": days < 0}

    def maybe_check_cert(self) -> None:
        """Once a day, in the loop. A deploy can be months apart and an expiry
        date does not care; the daemon is what runs every day."""
        today = datetime.now().date()
        if self._cert_checked_on == today:
            return
        self._cert_checked_on = today
        h = self.cert_health()
        days = h["days_left"]
        renew = "renove e instale com `washfiscal-cert novo.pfx`"
        if days is None:
            log.warning("Certificate validity unreadable: %s", h.get("reason"))
        elif days < 0:
            log.error("A1 certificate EXPIRED %d day(s) ago (%s) — nothing can "
                      "be signed or transmitted; %s", -days, h["expires"], renew)
        elif days <= CERT_CRITICAL_DAYS:
            log.error("A1 certificate expires in %d day(s) (%s) — emission "
                      "STOPS COMPLETELY when it does; %s", days, h["expires"],
                      renew)
        elif days <= CERT_WARN_DAYS:
            log.warning("A1 certificate expires in %d days (%s) — %s",
                        days, h["expires"], renew)
        else:
            log.info("A1 certificate valid for %d more days (%s)",
                     days, h["expires"])

    def certificate_replaced(self) -> bool:
        """True once the .pfx on disk is no longer the one we loaded.

        The admin page can install a renewed A1 (admin/certificado.py), but the
        certificate is read once in `__init__` — it is handed to the Emitter,
        to SefinClient and to two temp PEM files for mTLS — so a daemon that
        kept running would go on signing with the old one right through the
        expiry it was renewed to avoid.

        Rebuilding those in place is the tempting fix and the wrong one: it
        would swap the signing identity underneath an emission already in
        flight. Restarting is a path this program takes constantly and is
        known to be safe, so the daemon notices, says so, and lets the
        supervisor start it again with the new file.
        """
        current = self._pfx_stamp()
        if current is None or self._cert_stamp is None:
            # Unreadable now, or unreadable when we started: either way this is
            # not the signal that diagnoses it — `cert_health` is.
            return False
        return current != self._cert_stamp

    def _pfx_stamp(self) -> tuple[int, int] | None:
        try:
            stat = Path(self.cfg.pfx_path).stat()
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size)

    def aliquota_changed(self) -> bool:
        """True once the marker holds a rate other than the one we loaded.

        Same reasoning as `certificate_replaced`, and the same fix. The rate is
        read once by `Config.from_env` and copied into every `DpsData` the
        Emitter builds, so a daemon left running would keep disclosing the old
        bracket on every nota — silently, since a wrong `pTotTribSN` produces a
        perfectly valid authorized document (§4.4c). The operator would have
        set it on the page, seen it accepted, and been wrong until the next
        restart for an unrelated reason.

        Compared by **value**, not by mtime: re-confirming an unchanged rate is
        an ordinary act (it is how the staleness signal is cleared), and it
        must not cost an emission cycle. A marker that has become unreadable
        reports False — `Config` already logged it and fell back, and
        restarting into the same fallback would only make a crash loop out of a
        reporting problem.
        """
        marker = read_aliquota_marker(self.cfg.data_dir)
        if marker is None:
            return False
        return marker[0] != self.cfg.aliquota_sn

    def perfil_changed(self) -> bool:
        """True once the stored fiscal profile differs from the one we loaded.

        The alíquota's reasoning (above) generalises to every field the tenant
        can set on their panel (§4.4d): `Config.from_env` reads them once and
        `dps_data_for` copies them into every `DpsData`, so a daemon left
        running keeps emitting the código de tributação, the município da
        prestação, the regime de apuração and the descrições this process
        started with — while the page that changed them reports success. None
        of it fails: the document is authorized either way, which is exactly
        what makes the silence expensive.

        Compared by **value** against the live `Config`, not by mtime, for the
        same reason as the alíquota: re-confirming an unchanged profile is an
        ordinary act and must not cost an emission cycle. A field the stored
        profile does not mention is not a difference — that is the environment
        still supplying it, which is what `Config` did at startup too.
        """
        for grupo in (perfil.FISCAL, perfil.CREDENCIAIS):
            for nome, valor in grupo.aplicar(self.cfg.data_dir,
                                             self.cfg.ambiente).items():
                if valor != self._como_texto(nome):
                    return True
        return False

    def _como_texto(self, nome: str) -> str:
        """The live `Config` value in the marker's own shape.

        `portals` is a tuple on `Config` and a comma-joined string in the file,
        and the optional credentials are `str | None` against `""`. Comparing
        the raw attribute would report a difference on every cycle for exactly
        the fields whose difference triggers a restart — a restart loop that
        stops emission for as long as it lasts.
        """
        atual = getattr(self.cfg, nome, None)
        if isinstance(atual, tuple):
            return ",".join(atual)
        return "" if atual is None else str(atual)

    def perfil_health(self) -> dict:
        """What the panel has stored, and whether any of it is being ignored.

        `campos_ignorados` is the signal worth the whole block. A stored value
        that no longer validates is dropped to the environment's — per field,
        so one mistake does not cost the others (`perfil.Grupo.aplicar`) — and
        that degradation is invisible from every other angle: the daemon runs,
        the notas authorize, the panel still displays the value it saved. This
        is where "the deployment is not using what you confirmed" becomes
        something a human can read without going through the logs.
        """
        out: dict[str, dict] = {}
        for grupo in perfil.TODOS_OS_GRUPOS:
            estado = grupo.estado(self.cfg.data_dir)
            aplicado = grupo.aplicar(self.cfg.data_dir, self.cfg.ambiente)
            out[grupo.nome] = {
                "fonte": "painel" if estado["campos"] else "env",
                "confirmado_em": estado["confirmado_em"],
                "confirmado_por": estado["confirmado_por"],
                "do_painel": sorted(aplicado),
                "ignorados": sorted(set(estado["campos"]) - set(aplicado)),
            }
        return {
            "grupos": out,
            # The fiscal and credentials groups only: the portal reloads its
            # own identity per request (`portal._reler_identidade`), so there
            # is nothing pending there to report.
            "pendente_restart": self.perfil_changed(),
        }

    def aliquota_health(self) -> dict:
        """Is the disclosed rate one somebody actually chose, and recently?

        This is the §7 question — "what does this field say when nobody has
        touched it?" — asked about a number whose correctness expires. Every
        other health signal here watches something that breaks; this one
        watches something that *drifts*, and drift has no symptom. The nota is
        authorized either way.

        Never raises, and never a hard error: emitting at a stale rate is a
        disclosure defect to be corrected by substituição, not a reason to stop
        declaring money (§8.4 — failing to emit is the recoverable direction,
        but not emitting at all over a percentage would be absurd).
        """
        estado = aliquota_estado(self.cfg)
        # Added here and nowhere else: this is the emitting process, so
        # `cfg.aliquota_sn` really is the rate going onto notas right now. The
        # gap is real and brief — the marker changes, and the loop restarts
        # within a cycle — but during it the honest answer to "what am I
        # disclosing?" is two numbers, not one.
        estado["em_uso"] = self.cfg.aliquota_sn
        estado["pendente_restart"] = estado["valor"] != self.cfg.aliquota_sn
        return estado

    def leiaute_health(self) -> dict:
        """Which DPS layout is going out, when it flips, and whether SEFIN has
        been refusing our schema (§6, two layouts).

        `ok: false` in two states. Produção with no switch date: from SEFIN's
        switch onward every sale is rejected, and nothing else here would say
        why. And any E1235 in produção over the last 7 days: a rejection is
        final (§4.2) and each one is a sale to re-issue by hand. Never raises.
        """
        try:
            agora = datetime.now(dps_mod.TZ)
            desde = self.cfg.nt009_desde
            estado: dict = {
                "em_uso": dps_mod.leiaute_em(desde, agora),
                "nt009_desde": desde.isoformat() if desde else None,
            }
            e1235 = self.conn.execute(
                "SELECT COUNT(*) FROM invoices WHERE ambiente = ? "
                "AND status = 'rejected' AND sefin_response LIKE '%E1235%' "
                "AND created_at >= datetime('now', '-7 days')",
                (self.cfg.ambiente,)).fetchone()[0]
            estado["rejeicoes_e1235_7d"] = e1235
            sem_data = self.cfg.ambiente == "producao" and desde is None
            estado["ok"] = not sem_data and e1235 == 0
            if e1235:
                estado["nota"] = (
                    f"{e1235} nota(s) recusada(s) por esquema (E1235): venda "
                    "NÃO declarada, emitir à mão; conferir a data de virada")
            elif sem_data:
                estado["nota"] = (
                    "WASHFISCAL_LEIAUTE_NT009_DESDE não definida: quando a "
                    "SEFIN virar para a NT 009, toda venda será recusada")
            return estado
        except Exception as exc:  # a health check never raises
            return {"ok": False, "erro": str(exc)}

    def ingest_health(self) -> dict:
        """How long since we could last *look* at the portals.

        `status` reporting a clean ledger proves nothing when the ledger has
        stopped being filled: on 2026-07-27 the VendPago report endpoints went
        slow enough to blow the HTTP timeout, every cycle failed for two hours,
        and `status` answered `pending_emission: 0` with a healthy DANFSe the
        whole time — because a sale nobody ingested is a sale nobody can call
        pending. Absence of data read as absence of problems, which is the same
        blindness that hid produção nº 161 (§4.2).

        `stale` is therefore the honest headline: it says *we do not know*, not
        *everything is fine*. Read-only; the daemon stamps the key.
        """
        last, age = db.state_age_seconds(self.conn, INGEST_OK_KEY)
        if last is None:
            # Pre-dates the signal, or the daemon has not completed one poll yet.
            return {"last_ok": None, "age_seconds": None, "stale": None,
                    "reason": "nenhuma ingestão registrada ainda"}
        return {"last_ok": last, "age_seconds": age,
                "stale": age > STALE_INGEST_SECONDS}

    def aplicar_solicitacoes(self) -> dict:
        """Drain the panel's request markers into the database (§4.4b, §4.9).

        `/identificar` and `/cancelar` cannot write `washfiscal.db` — no admin
        path may — so they leave files and this process, the only writer, acts
        on them. It runs *before* `emit_pending` on purpose: a legal name
        confirmed while the client is still at the counter should reach the
        notas minted this cycle, not the next one.

        Returns counts rather than nothing so `status` can say how many
        requests are waiting on a daemon that may not be running at all.
        """
        return solicitacoes.aplicar_pendentes(
            self.conn, self.cfg.data_dir, self.cfg.ambiente)

    def maybe_resolve_pending(self) -> None:
        """Settle `pending`/`unknown` invoices from inside the loop, not only
        once at startup (§4.2 step 3).

        An `unknown` invoice is the one state that means *money may be
        undeclared*: the DPS was numbered, signed and archived, but SEFIN timed
        out and never said whether it authorized. Its transaction is already
        linked to that invoice, so it is gone from `pending_emission` and no
        other path will ever pick it up again.

        `resolve_pending` heals exactly that — but it used to run only before
        the `while` loop, so a timeout mid-run stayed unknown until somebody
        restarted the daemon. Produção nº 161 sat that way for six days
        (2026-07-21 → 27) on a box with thirteen days of uptime; SEFIN had in
        fact never generated it (E2404) and R$17,90 went undeclared. `audit`
        listed it the whole time and nothing escalated.

        Throttled to RESOLVE_INTERVAL instead of running every ~30 s cycle: the
        usual cause of `unknown` is a SEFIN outage, and re-POSTing a document
        through one every half minute is pointless load. Never raises —
        recovery is best-effort and must not stop the cycle that declares
        today's sales."""
        now = time.monotonic()
        if self._resolved_at is not None and now - self._resolved_at < RESOLVE_INTERVAL:
            return
        self._resolved_at = now
        try:
            self.emitter.resolve_pending()
        except Exception:
            log.exception("resolve_pending failed; retrying in %ds", RESOLVE_INTERVAL)

    def maybe_check_danfse(self) -> None:
        """Once a day while healthy; every DANFSE_RETRY_INTERVAL while failing.

        **It never sleeps.** The retry used to be `time.sleep(20)` inside the
        check, which stopped the entire cycle — ingest, emission and
        `resolve_pending` with it — over a *reporting* problem, the exact
        coupling §7 forbids everywhere else. And 20 s was still shorter than
        the blips it was meant to absorb, so it cried BROKEN through all of
        them anyway. Re-probing on a later cycle costs nothing and can span as
        long as the judgement needs.
        """
        now = self._clock()
        today = datetime.now().date()
        if self._danfse_failing_since is None and self._danfse_checked_on == today:
            return
        if self._danfse_probe_at is not None and now < self._danfse_probe_at:
            return
        try:
            self._check_danfse(now, today)
        except Exception:
            log.exception("DANFSe health check failed; continuing")

    def _check_danfse(self, now: float, today: date) -> None:
        """One probe, and the decision of what it means."""
        h = self.danfse_health()
        if h["ok"] is None:
            log.info("DANFSe check skipped: %s", h["reason"])
            self._danfse_checked_on = today
            return
        if h["ok"]:
            if not self._danfse_recovered(now):
                log.info("DANFSe OK: nº %s rendered locally (%d bytes)",
                         h.get("n_dps"), h.get("bytes", 0))
            # Clear on *any* success, not only when this process opened the
            # streak. The stamp outlives the process that wrote it, so a
            # restart into a healthy ADN used to leave it in the DB forever:
            # `_danfse_recovered` sees no in-memory streak, returns early, and
            # never reaches this. That is what happened on the box across the
            # NT 008/2026 sobrestamento — `status` reported `ok: true` beside a
            # `daemon_failing_since` four days old, discrediting the one field
            # that is supposed to outrank a lucky one-shot probe.
            db.clear_state(self.conn, DANFSE_FAILING_KEY)
            self._danfse_checked_on = today
            self._danfse_probe_at = None
            return
        self._danfse_failed(now, h)

    def _danfse_failed(self, now: float, h: dict) -> None:
        """A failed probe: schedule the next one, and escalate only on time.

        A single failure says nothing — the ADN answers 502 for under a minute
        and then serves the same PDF. Only a failure that *survives*
        DANFSE_BROKEN_AFTER is the 501 class of bug, where every client
        download is broken and nobody else will tell us.
        """
        why = _danfse_why(h)
        if self._danfse_failing_since is None:
            self._danfse_failing_since = now
            self._danfse_failures = 0
            # Stamped once, so its age *is* the length of the outage.
            db.mark_state(self.conn, DANFSE_FAILING_KEY, why)
        self._danfse_failures += 1
        self._danfse_probe_at = now + DANFSE_RETRY_INTERVAL

        down = now - self._danfse_failing_since
        if down < DANFSE_BROKEN_AFTER:
            log.warning("DANFSe fetch failed (%s) — re-probing in %ds before "
                        "calling it broken", why, int(DANFSE_RETRY_INTERVAL))
            return
        if (self._danfse_broken_logged_at is not None
                and now - self._danfse_broken_logged_at < DANFSE_BROKEN_RELOG):
            return   # already reported; do not re-shout every two minutes
        self._danfse_broken_logged_at = now
        log.error("DANFSe BROKEN for %d min — clients cannot download their "
                  "invoices (nº %s): %d failed checks, last %s",
                  int(down // 60), h.get("n_dps"), self._danfse_failures, why)

    def _danfse_recovered(self, now: float) -> bool:
        """True when this success ends a failure streak *this process lived
        through* — which is worth a line of its own, so the log says how long
        clients were actually affected. Clearing the DB stamp is the caller's
        job, because that has to happen even when there is no streak here."""
        if self._danfse_failing_since is None:
            return False
        seconds = int(now - self._danfse_failing_since)
        if self._danfse_broken_logged_at is not None:
            log.warning("DANFSe recovered after %d min down (%d failed probes) "
                        "— client downloads work again",
                        seconds // 60, self._danfse_failures)
        else:
            log.warning("DANFSe blip: recovered after %d failed probe(s) over "
                        "%ds; a client downloading just then saw it fail",
                        self._danfse_failures, seconds)
        self._danfse_failing_since = None
        self._danfse_failures = 0
        self._danfse_broken_logged_at = None
        return True

    # -- main loop -------------------------------------------------------------

    def _phase(self, name: str, fn) -> bool:
        """Run one cycle phase, swallowing its failure. Returns success.

        Swallowing is the point (see `loop`): the phases are independent, so a
        failure must cost only its own phase. The return value feeds the
        backoff, which still slows the whole cycle down while anything is
        unhealthy.
        """
        try:
            fn()
            return True
        except PortalUnreachable as exc:
            log.warning("%s: portal unreachable (%s)", name, exc)
        except Exception:
            log.exception("%s failed; other phases continue this cycle", name)
        return False

    def loop(self) -> None:
        log.info("WashFiscal starting: ambiente=%s policy=%s portals=%s",
                 self.cfg.ambiente, self.cfg.policy, ",".join(self.cfg.portals))
        # Through the same throttle, so the first cycle does not repeat it.
        self.maybe_resolve_pending()
        try:
            # Anonymous invoices issued before invoices.client_id existed: link
            # them to their buyer so the portal can hand them a recibo (§4.7).
            backfill_client_links(self.conn)
        except Exception:
            log.exception("client_id backfill failed; continuing")
        try:
            self.sync_registry()
        except Exception:
            log.exception("Initial registry sync failed; continuing")
        # Before the first cycle can mint anything, and through the same
        # throttle so the cycle does not immediately repeat it. Startup is
        # where a restored volume or a freshly-copied tenant `.env` announces
        # itself, which is exactly when this question is worth asking.
        self.maybe_check_ancora()
        # Through the same daily guard, so the first cycle does not repeat it.
        self.maybe_check_danfse()
        self.maybe_check_cert()
        # §4.2d: before the first heartbeat, which would erase the evidence.
        retomada.registrar_inicio(self.conn, self.cfg)
        failures = 0
        while True:
            started = time.monotonic()
            retomada.bater(self.conn)
            if self.certificate_replaced():
                log.warning("A1 certificate on disk changed — restarting to "
                            "sign with the new one (the supervisor brings the "
                            "daemon back in a few seconds)")
                return
            if self.aliquota_changed():
                log.warning("Alíquota disclosed on the nota changed — "
                            "restarting so pTotTribSN stops being the rate "
                            "this process started with (the supervisor brings "
                            "the daemon back in a few seconds)")
                return
            if self.perfil_changed():
                log.warning("Fiscal profile on the panel changed — restarting "
                            "so the notas stop carrying the values this "
                            "process started with (the supervisor brings the "
                            "daemon back in a few seconds)")
                return
            # Each phase is guarded on its own. They fail for unrelated reasons
            # (the portals, SEFIN and the ADN are three separate outages)
            # and one `try` around all of them made the first failure cancel the
            # rest. On 2026-07-27 a slow VendPago report did exactly that for
            # two hours: because `ingest_cycle` is first, its timeout skipped
            # emission and recovery too. Nothing was pending
            # that day, so nothing was lost; the next time there would be. A
            # portal we cannot read must never stop us from declaring sales we
            # already read.
            results = [
                # Order still matters: settle unknowns before minting numbers.
                self._phase("ingest", self.ingest_cycle),
                self._phase("resolve", self.maybe_resolve_pending),
                self._phase("solicitacoes", self.aplicar_solicitacoes),
                # Before `emit`, so a sale marked as issued by hand is never
                # minted in the same cycle that releases its retomada.
                self._phase("retencao", lambda: retomada.aplicar_decisoes(
                    self.conn, self.cfg.data_dir)),
                self._phase("emit", self.emit_pending),
                self._phase("recharge", self.recharge_cycle),
                self._phase("registry", self.maybe_sync_registry),
                # After `recharge`, so a top-up seen this cycle is already
                # netted out of its own wallet's residual rather than flagged
                # for the minute it takes the next phase to record it.
                self._phase("saldo", self.conferir_saldos),
                self._phase("danfse", self.maybe_check_danfse),
                self._phase("cert", self.maybe_check_cert),
            ]
            failures = 0 if all(results) else failures + 1
            delay = self.cfg.poll_interval - (time.monotonic() - started)
            if failures:
                delay = max(delay, min(self.cfg.poll_interval * 2 ** failures,
                                       MAX_BACKOFF))
            time.sleep(max(delay, 1))
