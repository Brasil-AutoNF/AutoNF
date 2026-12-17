"""Log persistence must survive a redeploy and must never grow without bound.

The first half is why the file exists at all (a deploy erases `docker logs`);
the second half is the constraint that makes it safe to put on an appliance
whose /data is inside the weekly backup.
"""
from __future__ import annotations

import logging
import sys

import pytest

from washfiscal import logs

from .test_core import make_cfg


@pytest.fixture
def cfg(tmp_path):
    return make_cfg(tmp_path)


@pytest.fixture(autouse=True)
def clean_root():
    """Each test starts with a bare root logger and restores the real one."""
    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    saved_hook = sys.excepthook
    root.handlers = []
    root.setLevel(logging.INFO)
    yield root
    for h in list(root.handlers):
        root.removeHandler(h)
        h.close()
    root.handlers, root.level = saved_handlers, saved_level
    sys.excepthook = saved_hook


def test_records_reach_a_file_under_the_data_dir(cfg, clean_root):
    path = logs.configure(cfg, "daemon")
    assert path == cfg.data_dir / "logs" / "daemon.log"

    logging.getLogger("washfiscal.runner").info("emitida nota 344")
    assert "emitida nota 344" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("stdout_first", [True, False])
def test_records_land_whichever_order_the_two_setups_run_in(cfg, clean_root,
                                                            stdout_first):
    # basicConfig silently does nothing once a handler exists, so the wrong
    # order used to leave the root at WARNING and drop every INFO record —
    # from the file and from stdout at once, with no error anywhere.
    clean_root.setLevel(logging.WARNING)  # the interpreter default
    if stdout_first:
        logs.configure_stdout()
        path = logs.configure(cfg, "daemon")
    else:
        path = logs.configure(cfg, "daemon")
        logs.configure_stdout()

    logging.getLogger("washfiscal.runner").info("recarga de R$50,00 declarada")
    assert "recarga de R$50,00 declarada" in path.read_text(encoding="utf-8")


def test_a_deliberately_quieter_root_is_left_alone(cfg, clean_root):
    clean_root.setLevel(logging.ERROR)
    logs.configure(cfg, "daemon", level=logging.ERROR)
    assert clean_root.level == logging.ERROR


def test_each_process_writes_its_own_file(cfg):
    # The add-on runs these concurrently; a shared RotatingFileHandler would
    # let one process rotate the file out from under the others.
    assert logs.stream_name("daemon") == "daemon"
    assert logs.stream_name("portal-serve") == "portal"
    # The security record gets its own file: sharing `cli` put every failed
    # login in the same rotation as `status` and `recon`, written from another
    # process. The two names are one character apart and must not be confused —
    # `audit-serve` is the long-running panel, `audit` is the one-shot report.
    assert logs.stream_name("audit-serve") == "audit"
    assert logs.stream_name("audit") == "cli"
    # `webhook-serve` was a stream until 2026-08-14; with the Pix half gone it
    # is not a command at all, so it falls through to the shared one-shot log.
    assert logs.stream_name("webhook-serve") == "cli"
    # Everything one-shot shares a single log rather than minting a file each.
    assert logs.stream_name("status") == "cli"
    assert len(set(logs._STREAMS.values()) | {"cli"}) == logs.MAX_STREAMS


def test_stdout_keeps_working(cfg, clean_root):
    # `docker logs`, the washfiscal-logs alias and the Supervisor's log view
    # all read stdout; a container that prints nothing looks hung.
    stream = logging.StreamHandler()
    clean_root.addHandler(stream)
    logs.configure(cfg, "daemon")
    assert stream in clean_root.handlers


def test_rotation_caps_the_bytes_on_disk(cfg, clean_root, monkeypatch):
    monkeypatch.setenv("WASHFISCAL_LOG_MAX_MB", "0.1")  # floored to 100 kB
    monkeypatch.setenv("WASHFISCAL_LOG_BACKUPS", "2")
    path = logs.configure(cfg, "daemon")

    log = logging.getLogger("washfiscal.runner")
    for i in range(4000):  # ~400 kB of records against a 300 kB ceiling
        log.info("linha de teste %d %s", i, "x" * 80)

    directory = path.parent
    written = [p for p in directory.iterdir() if p.is_file()]
    # maxBytes + backupCount=2 -> daemon.log, .1, .2 and nothing else.
    assert sorted(p.name for p in written) == [
        "daemon.log", "daemon.log.1", "daemon.log.2"]
    total = sum(p.stat().st_size for p in written)
    assert total <= 3 * 100_000 * 1.1, f"log grew to {total} bytes"
    # The newest records survived; the oldest are the ones dropped.
    assert "linha de teste 3999" in path.read_text(encoding="utf-8")


def test_usage_reports_the_ceiling_status_promises(cfg, clean_root, monkeypatch):
    monkeypatch.setenv("WASHFISCAL_LOG_MAX_MB", "1")
    monkeypatch.setenv("WASHFISCAL_LOG_BACKUPS", "3")
    logs.configure(cfg, "daemon")
    logging.getLogger("washfiscal.runner").info("uma linha")

    usage = logs.usage(cfg)
    assert usage["enabled"] is True
    assert usage["files"] == 1
    assert usage["bytes"] > 0
    # 4 files per stream x 1 MB x 5 streams — the number quoted in CONTRACT §7.
    # It dropped to 3 streams when the webhook receiver was removed (§4.6),
    # went back to 4 when the panel's security log stopped sharing `cli`, and
    # to 5 when the MCP server got its own (§4.9b).
    assert usage["max_bytes"] == 20_000_000
    assert 0 <= usage["pct_of_max"] < 1


def test_usage_never_raises_before_anything_is_written(cfg):
    # `status` runs on a fresh box too, and must not fail on a missing dir.
    assert logs.usage(cfg)["bytes"] == 0


def test_file_logging_can_be_switched_off(cfg, clean_root, monkeypatch):
    monkeypatch.setenv("WASHFISCAL_LOG_DIR", "")
    assert logs.configure(cfg, "daemon") is None
    assert logs.usage(cfg) == {"enabled": False}
    assert not (cfg.data_dir / "logs").exists()


def test_an_unwritable_dir_does_not_stop_the_daemon(cfg, clean_root, monkeypatch,
                                                    tmp_path):
    # Losing the log file is an inconvenience; losing the daemon is money.
    blocked = tmp_path / "read-only" / "logs"
    monkeypatch.setenv("WASHFISCAL_LOG_DIR", str(blocked))
    monkeypatch.setattr(
        logs.Path, "mkdir",
        lambda *a, **k: (_ for _ in ()).throw(PermissionError("read-only fs")))
    assert logs.configure(cfg, "daemon") is None
    logging.getLogger("washfiscal.runner").info("still running")


def test_configuring_twice_does_not_double_every_line(cfg, clean_root):
    logs.configure(cfg, "daemon")
    path = logs.configure(cfg, "daemon")
    logging.getLogger("washfiscal.runner").info("apenas uma vez")
    assert path.read_text(encoding="utf-8").count("apenas uma vez") == 1


def test_a_fatal_traceback_is_written_to_the_file(cfg, clean_root):
    # run.sh restarts a dead process 15 s later; without this the log shows a
    # second startup banner and no reason beside it.
    path = logs.configure(cfg, "daemon")
    try:
        raise RuntimeError("cert load exploded")
    except RuntimeError:
        sys.excepthook(*sys.exc_info())

    text = path.read_text(encoding="utf-8")
    assert "Uncaught RuntimeError" in text
    assert "cert load exploded" in text


def test_a_clean_exit_is_not_logged_as_a_crash(cfg, clean_root):
    path = logs.configure(cfg, "daemon")
    try:
        raise KeyboardInterrupt
    except KeyboardInterrupt:
        sys.excepthook(*sys.exc_info())
    assert "Uncaught" not in path.read_text(encoding="utf-8")


def test_a_bad_budget_setting_falls_back_instead_of_failing(monkeypatch):
    monkeypatch.setenv("WASHFISCAL_LOG_MAX_MB", "muito")
    assert logs.budget() == (int(logs.DEFAULT_MAX_MB * 1_000_000),
                             logs.DEFAULT_BACKUPS)
