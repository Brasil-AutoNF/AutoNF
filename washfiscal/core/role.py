"""Preconditions for running an emission-capable command.

Two independent refusals live here, both answering "may this command run?"
before anything touches the ledger: the machine-role guard (§4.1, below) and
the produção cutover guard (§3, `require_cutover`).

Machine role: which machine is allowed to emit (CONTRACT §4.1).

Exactly one daemon may write. The HA box runs with the default
`WASHFISCAL_ROLE=production`; the dev machine's .env declares
`WASHFISCAL_ROLE=standby`, and on a standby machine every service that can
emit or receive webhooks refuses to start unless a disaster-recovery
takeover has been explicitly declared (`washfiscal dr-takeover`).

The takeover is a marker file in the data dir, not an env var, so that it
survives restarts during the emergency but cannot be left on silently in a
committed config. Declaring it first checks that the production box is
actually unreachable — two machines emitting at once is the §4.1 incident
this module exists to prevent.
"""
from __future__ import annotations

import json
import logging
import socket
from datetime import datetime, timezone
from pathlib import Path

from ..config import Config

log = logging.getLogger("washfiscal.role")

TAKEOVER_FILENAME = "DR_TAKEOVER"

# Commands that emit invoices, write the ledger, receive external calls, or
# repoint them — everything CONTRACT §4.1 forbids on a second machine.
# hijack production's Pix-file delivery.
GUARDED_COMMANDS = frozenset(
    {"daemon", "ingest", "resolve", "reabrir", "portal-serve"}
)


# The produção cutover (§3) is WASHFISCAL_EMIT_SINCE, and both places that
# enforce it are conditional on the value existing: `pending_emission(since=
# None)` filters nothing.
# So an unset variable does not relax the rule — it deletes it, silently, and
# every sale still in the ledger becomes fair game, including whatever the
# operator already invoiced by hand across the cutover.
#
# Only the commands that turn ledger rows into NEW notas are guarded. `status`,
# `audit` and the portal must keep working, or a refusal takes away the very
# tools needed to understand it. `dr-rebuild` guards itself (dr.run needs a
# window start); `ingest` only records; `resolve` retransmits documents that
# already exist.
CUTOVER_COMMANDS = frozenset({"daemon"})


def require_cutover(cfg: Config, command: str) -> None:
    """Refuse to emit in produção when no cutover date is configured (§3).

    Fails closed on purpose. Refusing emits nothing — visible, and fixed by
    typing one date. The alternative silently emits too much, and those become
    authorized documents at SEFIN that no database edit can retract (§4.6b).
    That asymmetry is §8.4: emitting less needs a human okay, emitting more is
    never okay.
    """
    if command not in CUTOVER_COMMANDS or cfg.ambiente != "producao":
        return
    if cfg.emit_since:
        return
    raise SystemExit(
        f"'{command}' is refused: WASHFISCAL_AMBIENTE=producao with no "
        "WASHFISCAL_EMIT_SINCE.\n"
        "That variable IS the produção cutover (CONTRACT §3). Unset, the "
        "guard is not relaxed but absent: every sale still in the ledger "
        "would be auto-invoiced, including any the operator already invoiced "
        "by hand across the cutover — declaring that money twice.\n"
        "Set it to the date automatic emission began, e.g.\n"
        "  WASHFISCAL_EMIT_SINCE=2026-07-13\n"
        "and if this is a new deployment, set it to the date THIS client's "
        "automatic emission starts — never earlier than their last "
        "hand-issued nota."
    )


# `require_webhook_secret` and WEBHOOK_COMMANDS lived here until 2026-08-14.
# The Stone webhook was the only unauthenticated way into a money table — it
# wrote `pix_files`, and the reconciliation fetched that URL and imported what
# came back as settled money — so serving it without a shared secret was
# refused outright. The whole Pix half is gone (§4.6), so there is no receiver
# to protect and no secret to require. Nothing replaces this: the guard was
# correct, and it is the thing it guarded that no longer exists.


def takeover_path(cfg: Config) -> Path:
    return cfg.data_dir / TAKEOVER_FILENAME


def takeover_info(cfg: Config) -> dict | None:
    """The active takeover declaration, or None."""
    path = takeover_path(cfg)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {"declared_at": None, "reason": "unreadable takeover file"}


def production_reachable(host: str, timeout: float = 5.0) -> bool:
    """TCP-connect probe of the production box ("host" or "host:port").

    Reachable does not prove the daemon is running — it proves the box is
    alive, which is enough to refuse an accidental takeover. A dead box
    (the actual disaster) fails this probe and the takeover proceeds.
    """
    addr, _, port = host.partition(":")
    try:
        with socket.create_connection((addr, int(port or 22)), timeout=timeout):
            return True
    except OSError:
        return False


def require_allowed(cfg: Config, command: str) -> None:
    """Refuse emission-capable commands on a standby machine (§4.1).

    Raises SystemExit with instructions; a no-op on the production role or
    for commands that only read.
    """
    if command not in GUARDED_COMMANDS or cfg.role == "production":
        return
    if takeover_info(cfg) is not None:
        log.warning("Standby machine running '%s' under DR takeover", command)
        return
    raise SystemExit(
        f"'{command}' is refused: this machine is WASHFISCAL_ROLE=standby and "
        "the production box owns emission (CONTRACT §4.1).\n"
        "If the production box is DOWN and you are taking over, declare it:\n"
        "  python -m washfiscal dr-takeover --reason \"why\"\n"
        "then follow the restore runbook in docs/box-operations.md."
    )


def start_takeover(cfg: Config, reason: str, force: bool = False) -> dict:
    """Declare the DR takeover: standby becomes the emitter.

    Refused while the production box still answers, unless --force (e.g. the
    box is up but its disk is gone). Raises SystemExit on refusal.
    """
    if cfg.role == "production":
        raise SystemExit(
            "dr-takeover only makes sense on a standby machine — this one is "
            "WASHFISCAL_ROLE=production (or unset, which defaults to it)."
        )
    if cfg.production_host and not force:
        if production_reachable(cfg.production_host):
            raise SystemExit(
                f"REFUSED: the production box ({cfg.production_host}) is still "
                "reachable. Two emitting machines double-declare every sale "
                "(CONTRACT §4.1). Stop the add-on there first, or pass --force "
                "if the box is up but WashFiscal on it is beyond recovery."
            )
    info = {
        "declared_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "reason": reason,
        "forced": force,
    }
    path = takeover_path(cfg)
    path.write_text(json.dumps(info, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    log.warning("DR takeover declared: %s", info)
    return info


def end_takeover(cfg: Config) -> bool:
    """End the takeover (production is back). Returns True if one was active."""
    path = takeover_path(cfg)
    if not path.is_file():
        return False
    path.unlink()
    log.warning("DR takeover ended — this machine is standby again")
    return True
