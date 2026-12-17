"""Folder permissions for the three data folders (see `locais`).

Each folder gets a whole, protected DACL (nothing inherited from
`%ProgramData%`, whose default lets every local user read), and its files
inherit it. Same approach as `washfiscal.segredo`: the DACL is written as SDDL
and replaced whole, never edited with icacls, and every account is named by
SID, because a pt-BR Windows calls Administrators "Administradores".

Single files that hold a secret do not come through here. They go through
`washfiscal.segredo`, with `WASHFISCAL_SEGREDO_SID` naming the service.
"""

from __future__ import annotations

import ctypes
import os
import tempfile
from pathlib import Path

from . import locais

SID_SYSTEM = "S-1-5-18"
SID_ADMINISTRADORES = "S-1-5-32-544"
SID_USUARIOS = "S-1-5-32-545"

# (A;OICI;<rights>;;;<sid>): allow, inherited by files and subfolders.
_TOTAL = "FA"
_LEITURA = "FR"
_ESCRITA = "FRFW"


def _ace(direito: str, sid: str) -> str:
    return f"(A;OICI;{direito};;;{sid})"


def sddl_config(sid_servico: str = locais.SID_SERVICO) -> str:
    """Admins write, the service reads. What the panel runs inside the service
    can therefore never change the ambiente or the cutover (CONTRACT §4.9).

    The one exception the owner has, the panel's "Passar para produção"
    (engine CONTRACT §4.9c), does not go through here either: it writes a
    request to `dados`, which the service applies at midnight
    (`instalacao.virada_efetiva`). This file stays read-only to the service."""
    return ("D:P" + _ace(_TOTAL, SID_SYSTEM) + _ace(_TOTAL, SID_ADMINISTRADORES)
            + _ace(_LEITURA, sid_servico))


def sddl_dados(sid_servico: str = locais.SID_SERVICO) -> str:
    """The service owns it; Admins may read it for support. No ordinary user:
    this is the database, the A1 and every customer document."""
    return ("D:P" + _ace(_TOTAL, SID_SYSTEM) + _ace(_TOTAL, SID_ADMINISTRADORES)
            + _ace(_TOTAL, sid_servico))


def sddl_estado(sid_servico: str = locais.SID_SERVICO) -> str:
    """The tray runs as whoever is logged in, so Users may read this one. The
    service writes nothing here that identifies anyone (`estado.resumir`)."""
    return (sddl_dados(sid_servico) + _ace(_LEITURA, SID_USUARIOS))


def sddl_pedidos(sid_servico: str = locais.SID_SERVICO) -> str:
    """Users may create and touch a file here, so a window opened by whoever
    is logged in can ask for the panel. Nothing in it is read but a time, and
    the panel keeps its own login: asking for it opens nothing."""
    return (sddl_dados(sid_servico) + _ace(_ESCRITA, SID_USUARIOS))


_SDDL_REVISION_1 = 1
_SE_FILE_OBJECT = 1
_DACL_SECURITY_INFORMATION = 0x4
_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000


def _aplicar_windows(caminho: str, sddl: str) -> None:
    from ctypes import wintypes
    advapi32 = ctypes.windll.advapi32    # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32    # type: ignore[attr-defined]
    converter = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW
    converter.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                          ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    converter.restype = wintypes.BOOL
    obter_dacl = advapi32.GetSecurityDescriptorDacl
    obter_dacl.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL),
                           ctypes.POINTER(ctypes.c_void_p),
                           ctypes.POINTER(wintypes.BOOL)]
    obter_dacl.restype = wintypes.BOOL
    aplicar = advapi32.SetNamedSecurityInfoW
    aplicar.argtypes = [wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD,
                        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                        ctypes.c_void_p]
    aplicar.restype = wintypes.DWORD
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    sd = ctypes.c_void_p()
    if not converter(sddl, _SDDL_REVISION_1, ctypes.byref(sd), None):
        raise OSError(f"SDDL recusado: {ctypes.WinError()}")  # type: ignore[attr-defined]
    try:
        presente, padrao = wintypes.BOOL(), wintypes.BOOL()
        dacl = ctypes.c_void_p()
        if not obter_dacl(sd, ctypes.byref(presente), ctypes.byref(dacl),
                          ctypes.byref(padrao)) or not presente:
            raise OSError(f"DACL ausente: {ctypes.WinError()}")  # type: ignore[attr-defined]
        erro = aplicar(caminho, _SE_FILE_OBJECT,
                       _DACL_SECURITY_INFORMATION
                       | _PROTECTED_DACL_SECURITY_INFORMATION,
                       None, None, dacl, None)
        if erro:
            raise OSError(f"ACL não aplicada em {caminho}: "
                          f"{ctypes.FormatError(erro)} ({erro})")  # type: ignore[attr-defined]
    finally:
        kernel32.LocalFree(sd)


def preparar_pastas(sid_servico: str = locais.SID_SERVICO) -> None:
    """Create the four folders with their permissions. Idempotent: re-running
    the installer re-applies them, which also repairs a hand-edited ACL."""
    for pasta, sddl, modo in (
            (locais.pasta_config(), sddl_config(sid_servico), 0o750),
            (locais.pasta_dados(), sddl_dados(sid_servico), 0o700),
            (locais.pasta_estado(), sddl_estado(sid_servico), 0o755),
            (locais.pasta_pedidos(), sddl_pedidos(sid_servico), 0o777)):
        pasta.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            _aplicar_windows(str(pasta), sddl)
        else:
            os.chmod(pasta, modo)


def gravar_herdando(caminho: Path, dados: bytes) -> None:
    """Atomic write of a non-secret file that takes its folder's permissions.

    The temporary file is created in the same folder, so it inherits the same
    ACL, and a rename within one folder keeps it.
    """
    caminho = Path(caminho)
    fd, tmp = tempfile.mkstemp(dir=caminho.parent, prefix=f".{caminho.name}.",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(dados)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, caminho)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
