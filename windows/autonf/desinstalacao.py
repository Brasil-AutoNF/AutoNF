"""Removing the program from the wizard (plano-0.1.5 §1.4).

Only Windows' own uninstaller (Inno Setup's `unins000.exe`, next to our
executables) is ever used: it asks for confirmation itself, stops and
deletes the service, closes the tray, and then asks whether to delete
`%ProgramData%\\AutoNF` too, with "keep" as the default (0.1.6,
`packaging/autonf.iss`). Nothing here deletes a file.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path


def localizar(pasta: Path | None = None) -> Path | None:
    """The uninstaller of this installation, or None when there is none
    (development, a Linux checkout): then removal is never offered."""
    if pasta is None:
        if os.name != "nt" or not getattr(sys, "frozen", False):
            return None
        pasta = Path(sys.executable).parent
    achados = sorted(pasta.glob("unins[0-9][0-9][0-9].exe"))
    return achados[0] if achados else None


def iniciar(caminho: Path, popen=subprocess.Popen) -> None:
    """Start the uninstaller and return at once, so our process can exit
    before it deletes our files.

    Its working folder is TEMP, never the program folder: a child started
    inside `{app}` would hold that folder open and the uninstaller could not
    remove it.
    """
    opcoes: dict = {"cwd": tempfile.gettempdir(), "close_fds": True}
    if os.name == "nt":
        opcoes["creationflags"] = (subprocess.DETACHED_PROCESS
                                   | subprocess.CREATE_NEW_PROCESS_GROUP)
    popen([str(caminho)], **opcoes)


def iniciar_pelo_windows(caminho: Path, abrir=None) -> None:
    """Start the uninstaller from an unelevated process (the panel window).

    `iniciar` uses CreateProcess, which is right from the elevated wizard but
    fails with error 740 from a normal user's process when the uninstaller
    asks for administrator rights. ShellExecute (`os.startfile`) shows the
    UAC prompt instead. Working folder TEMP, for the reason in `iniciar`.
    """
    if abrir is None:
        abrir = os.startfile  # type: ignore[attr-defined]  # Windows only
    abrir(str(caminho), cwd=tempfile.gettempdir())
