"""Persist the log to the data dir, bounded, alongside stdout.

`docker logs` reaches back only as far as container creation, so **every
deploy erases the record**. On 2026-07-28 a deploy discarded the logs of the
last pre-fix reconciliation run, and the six duplicate notas it had emitted
that morning had to be reconstructed from the database instead. The ledger
remembered; the logs did not. Every incident in CONTRACT §4.6b/§7 was
diagnosed from logs — losing them on the very action taken to fix an incident
is backwards.

The size cap is the whole design constraint, not an afterthought. `/data`
sits inside the weekly Home Assistant backup next to a 3 MB database, on an
appliance in a laundromat with nobody watching its disk. So the budget is a
**hard ceiling**, not merely rotation: one file per process,
`WASHFISCAL_LOG_MAX_MB` each (default 1) with `WASHFISCAL_LOG_BACKUPS`
rotations (default 3), over at most five streams — **20 MB**, and at the
observed volume (~20 KB/day) the daemon's four files hold well over a year.
`WASHFISCAL_LOG_DIR=` (empty) switches file logging off entirely.

Nothing here may raise. A daemon that is declaring taxes must not die
because it could not open a log file, and `status` must not fail because it
could not stat one.
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import sys
from pathlib import Path

log = logging.getLogger("washfiscal.logs")

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

DEFAULT_MAX_MB = 1.0
DEFAULT_BACKUPS = 3
MIN_MAX_BYTES = 100_000

# One file per long-running process. The add-on runs the daemon, the portal
# and the audit view concurrently in one container, and RotatingFileHandler
# cannot be shared between processes — each would rotate the file out from
# under the others, interleaving and truncating what the rest had written.
#
# `audit-serve` belongs here for a second reason: it is the only stream that
# is a security record. It carries every failed login with the address
# cloudflared reported, every throttle refusal, every certificate window and
# every refused privileged POST. Until 2026-08-14 it fell through to `cli`
# and so shared one file — and one 4 MB budget — with `status`, `recon`,
# `bind` and every other one-shot run, written concurrently from a different
# process. That is exactly the hazard named above, aimed at the one log whose
# loss would be silent.
_STREAMS = {
    "daemon": "daemon",
    "portal-serve": "portal",
    "audit-serve": "audit",
    # Its own file for the audit one's reason: every refused token is here.
    "mcp-serve": "mcp",
}
# The long-running streams plus the shared one-shot log every other command
# (status, audit, recon, bind…) writes to.
MAX_STREAMS = len(_STREAMS) + 1


def stream_name(command: str) -> str:
    """Which log file a command writes to."""
    return _STREAMS.get(command, "cli")


def budget() -> tuple[int, int]:
    """(max bytes per file, rotations kept). Bad values fall back to the
    defaults rather than failing — this is not a fiscal setting."""
    try:
        max_mb = float(os.environ.get("WASHFISCAL_LOG_MAX_MB", DEFAULT_MAX_MB))
        backups = int(os.environ.get("WASHFISCAL_LOG_BACKUPS", DEFAULT_BACKUPS))
    except ValueError:
        max_mb, backups = DEFAULT_MAX_MB, DEFAULT_BACKUPS
    return max(int(max_mb * 1_000_000), MIN_MAX_BYTES), max(backups, 0)


def log_dir(cfg) -> Path | None:
    """Where the files go, or None when file logging is switched off."""
    raw = os.environ.get("WASHFISCAL_LOG_DIR")
    if raw is not None and not raw.strip():
        return None
    return Path(raw.strip()) if raw else cfg.data_dir / "logs"


def configure_stdout(level: int = logging.INFO) -> None:
    """stdout logging, installed before the config is even read so that a
    configuration error is still visible."""
    logging.basicConfig(level=level, format=FORMAT)


def configure(cfg, command: str, level: int = logging.INFO) -> Path | None:
    """Add a bounded rotating file beside the existing stdout handler.

    stdout stays. `docker logs`, the `washfiscal-logs` alias and the HA
    Supervisor's own add-on log view all read it, and a container that prints
    nothing looks hung.

    The root level is raised to `level` if it is currently stricter. This is
    not tidiness: `basicConfig` silently does nothing once a handler exists,
    so calling it *after* this function leaves the root at its WARNING default
    and every INFO record vanishes — into the file as well as stdout. Setting
    it here makes the two calls safe in either order.
    """
    directory = log_dir(cfg)
    if directory is None:
        return None
    path = directory / f"{stream_name(command)}.log"
    max_bytes, backups = budget()
    try:
        directory.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            path, maxBytes=max_bytes, backupCount=backups, encoding="utf-8")
    except OSError as exc:
        # Read-only mount, full disk, bad permissions. Keep running on stdout:
        # losing the log file is an inconvenience, losing the daemon is money.
        log.warning("Log file %s unavailable (%s); logging to stdout only",
                    path, exc)
        return None
    handler.setFormatter(logging.Formatter(FORMAT))
    root = logging.getLogger()
    if root.level == logging.NOTSET or root.level > level:
        root.setLevel(level)
    _drop_file_handlers(root)
    root.addHandler(handler)
    _capture_uncaught()
    return path


def _capture_uncaught() -> None:
    """Route a fatal traceback through logging so it reaches the file too.

    Python prints uncaught exceptions straight to stderr, which is the one
    place that does not survive the container. run.sh restarts the process 15 s
    later, so without this the only trace of *why* a process died is a second
    startup banner in the log and no reason beside it.
    """
    previous = sys.excepthook
    if getattr(previous, "_washfiscal", False):
        return

    def hook(exc_type, exc, tb):
        if not issubclass(exc_type, (KeyboardInterrupt, SystemExit)):
            log.critical("Uncaught %s — process is exiting",
                         exc_type.__name__, exc_info=(exc_type, exc, tb))
        previous(exc_type, exc, tb)  # keep the normal stderr traceback

    hook._washfiscal = True
    sys.excepthook = hook


def _drop_file_handlers(root: logging.Logger) -> None:
    """Configuring twice in one process must not double every line."""
    for handler in list(root.handlers):
        if isinstance(handler, logging.handlers.RotatingFileHandler):
            root.removeHandler(handler)
            handler.close()


def usage(cfg) -> dict:
    """What the logs cost on disk right now — the number `status` reports, so
    that "mind the size" is something the operator can check, not assume."""
    directory = log_dir(cfg)
    if directory is None:
        return {"enabled": False}
    max_bytes, backups = budget()
    ceiling = max_bytes * (backups + 1) * MAX_STREAMS
    total, files = 0, 0
    try:
        for entry in directory.iterdir():
            if entry.is_file() and ".log" in entry.name:
                files += 1
                total += entry.stat().st_size
    except OSError:
        pass  # not created yet, or unreadable — reported as zero, never fatal
    return {
        "enabled": True,
        "dir": str(directory),
        "files": files,
        "bytes": total,
        "max_bytes": ceiling,
        "pct_of_max": round(100 * total / ceiling, 1) if ceiling else 0.0,
    }
