"""Removing the program from the wizard (plano-0.1.5 §1.4)."""

from __future__ import annotations

import tempfile
from pathlib import Path

from autonf import desinstalacao


def test_the_uninstaller_is_found_next_to_the_program(tmp_path):
    (tmp_path / "autonf.exe").write_bytes(b"")
    (tmp_path / "unins000.exe").write_bytes(b"")
    assert desinstalacao.localizar(tmp_path) == tmp_path / "unins000.exe"


def test_no_uninstaller_means_none(tmp_path):
    (tmp_path / "unins000.dat").write_bytes(b"")     # the log, not the program
    assert desinstalacao.localizar(tmp_path) is None


def test_a_development_checkout_never_offers_removal():
    assert desinstalacao.localizar() is None


def test_the_uninstaller_runs_outside_the_program_folder(tmp_path):
    chamadas = []
    exe = tmp_path / "unins000.exe"
    desinstalacao.iniciar(exe, popen=lambda args, **kw: chamadas.append((args, kw)))
    (args, kw), = chamadas
    assert args == [str(exe)]                  # no /SILENT: it asks him itself
    assert kw["cwd"] == tempfile.gettempdir()
    assert Path(kw["cwd"]) != tmp_path
