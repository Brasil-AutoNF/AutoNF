"""Files only this installation may read: one place, both operating systems.

Every file in the data dir that holds a secret — the panel credentials
(`config-credenciais.json`), the login (`config-admin.json`), the acceptance marker,
the A1 and its backups, and the decrypted key `load_pfx` hands to `requests` —
is written through here. Until 2026-11-27 each module did its own
`os.chmod(…, 0o600)` or `os.fchmod`, which is POSIX-only twice over: `chmod`
on Windows changes nothing but the read-only bit, and **`os.fchmod` does not
exist there at all**, so a Windows install died loading its own certificate.

What each platform gets:

- **POSIX (the box, the VPS):** exactly what it had — mode 0600 set on the
  temporary file *before* the rename, plaintext contents. Byte-for-byte the
  previous behaviour; nothing on an existing install changes.
- **Windows (AutoNF):** the file's DACL is replaced whole with a protected one
  granting only the current account, SYSTEM and Administrators — the
  equivalent of 0600 under a `%ProgramData%` directory whose inherited ACL
  would otherwise let every local user read it. The accounts are named by
  well-known SID, never by name: a pt-BR Windows calls Administrators
  "Administradores", and a name lookup that fails there would fail closed on
  every write.

  Files written with `cifrar=True` (the secret-bearing markers) are also
  sealed with **DPAPI in machine scope**. The ACL is what stops another local
  user; DPAPI is what makes a copy of the file useless off this machine — an
  OneDrive backup of the data dir, a disk pulled from the PC. Machine scope
  rather than user scope because the service, the panel and an elevated
  `washfiscal status` run under different accounts and must all read it. The
  cost, stated: restoring the data dir onto another PC leaves these markers
  unreadable, which every reader already treats as "fall back to the
  environment, loudly" (CONTRACT §4.4d) — the tenant re-enters a password.

**Fails closed.** A write whose protection cannot be applied raises and leaves
nothing under the final name. A secret stored world-readable is not a degraded
success.
"""

from __future__ import annotations

import ctypes
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

MODO_SEGREDO = 0o600

# Sealed contents start with this line, so a reader knows to unseal and a
# POSIX reader can say *why* it cannot, instead of failing to parse JSON.
ENVELOPE = b"WASHFISCAL-DPAPI-1\n"

# Well-known SIDs (never localised names — see the module docstring).
SID_SYSTEM = "S-1-5-18"
SID_ADMINISTRADORES = "S-1-5-32-544"

# Absolute, never a bare name: Windows looks for a bare `whoami` in the current
# directory before System32, and an elevated `washfiscal status` run from a
# folder other users can write to would execute whatever was planted there.
def _exe_sistema(nome: str) -> str:
    raiz = os.environ.get("SystemRoot") or r"C:\Windows"
    return os.path.join(raiz, "System32", nome)


# On Windows a rename onto a file another process holds open (the panel
# reading the marker while the service saves it) fails with PermissionError
# until that handle closes. Brief, so retried briefly.
_TENTATIVAS_RENOMEAR = 5
_ESPERA_RENOMEAR = 0.1

_CRYPTPROTECT_UI_FORBIDDEN = 0x1
_CRYPTPROTECT_LOCAL_MACHINE = 0x4


class SegredoIlegivel(OSError):
    """A sealed file this machine cannot open."""


class ProtecaoFalhou(OSError):
    """The file's protection could not be applied; nothing was written."""


def _plataforma() -> str:
    """`os.name`, behind a function so tests can exercise the Windows branch."""
    return os.name


# --- Windows: ACL --------------------------------------------------------

_sid_atual: str | None = None

# The account a private file is granted to, when it is not this process's own.
# AutoNF's setup wizard runs as the elevated user at the console, but every
# file it writes is read afterwards by the service, which runs as its own
# low-privilege account (`NT SERVICE\AutoNF`). Granted to the wizard's
# user, those files would be unreadable to the one process that needs them.
# Set only by AutoNF's installer and wizard; the service itself never sets it,
# because there the current account already is the right one. Restricted to
# service SIDs (S-1-5-80-…): a variable that could name *any* account would let
# a mistake grant the A1 to an ordinary user.
CONTA_ENV = "WASHFISCAL_SEGREDO_SID"
_SID_DE_SERVICO = re.compile(r"^S-1-5-80(-\d{1,10}){5}$")


def _sid_da_conta() -> str:
    """The SID private files are granted to: `CONTA_ENV` when set (a service
    SID, validated), else the account this process runs as. `whoami` ships
    with every Windows since XP and prints the SID itself, so no name is ever
    resolved."""
    global _sid_atual
    if _sid_atual is None:
        forcado = os.environ.get(CONTA_ENV, "").strip()
        if forcado:
            if not _SID_DE_SERVICO.match(forcado):
                raise ProtecaoFalhou(
                    f"{CONTA_ENV} deve ser o SID de um serviço (S-1-5-80-…), "
                    f"não {forcado!r}")
            _sid_atual = forcado
            return _sid_atual
        saida = subprocess.run(
            [_exe_sistema("whoami.exe"), "/user", "/fo", "csv", "/nh"],
            capture_output=True, text=True, check=True).stdout
        # "maquina\\usuario","S-1-5-21-…"
        _sid_atual = saida.strip().rsplit(",", 1)[-1].strip().strip('"')
        if not _sid_atual.startswith("S-1-"):
            raise ProtecaoFalhou(f"SID ilegível: {saida!r}")
    return _sid_atual


def sddl_privado(sid_conta: str) -> str:
    """The whole DACL a private file gets, as SDDL: protected (`P`, nothing
    inherited) and exactly three full-control grants, by SID. Separate so the
    exact grant can be tested on any platform.

    The DACL is *replaced*, not edited. `icacls /inheritance:r /grant:r`
    was tried first and is not the same thing: it leaves every explicit ACE
    it was not told about — Windows CI found an `OWNER RIGHTS` grant surviving
    on a file created in a directory whose ACEs children copy as explicit."""
    return "D:P" + "".join(f"(A;;FA;;;{sid})" for sid in
                           (sid_conta, SID_SYSTEM, SID_ADMINISTRADORES))


_SDDL_REVISION_1 = 1
_SE_FILE_OBJECT = 1
_DACL_SECURITY_INFORMATION = 0x4
_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000


def _restringir_windows(caminho: str) -> None:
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
    if not converter(sddl_privado(_sid_da_conta()), _SDDL_REVISION_1,
                     ctypes.byref(sd), None):
        raise ProtecaoFalhou(f"SDDL recusado: {ctypes.WinError()}")  # type: ignore[attr-defined]
    try:
        presente, padrao = wintypes.BOOL(), wintypes.BOOL()
        dacl = ctypes.c_void_p()
        if not obter_dacl(sd, ctypes.byref(presente), ctypes.byref(dacl),
                          ctypes.byref(padrao)) or not presente:
            raise ProtecaoFalhou(f"DACL ausente: {ctypes.WinError()}")  # type: ignore[attr-defined]
        erro = aplicar(caminho, _SE_FILE_OBJECT,
                       _DACL_SECURITY_INFORMATION
                       | _PROTECTED_DACL_SECURITY_INFORMATION,
                       None, None, dacl, None)
        if erro:
            raise ProtecaoFalhou(
                f"ACL não aplicada em {caminho}: "
                f"{ctypes.FormatError(erro)} ({erro})")  # type: ignore[attr-defined]
    finally:
        kernel32.LocalFree(sd)


# --- Windows: DPAPI ------------------------------------------------------

class _Blob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32),
                ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob(dados: bytes) -> tuple[_Blob, ctypes.Array]:
    buf = ctypes.create_string_buffer(dados, len(dados))
    return _Blob(len(dados), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _dpapi(func_nome: str, dados: bytes) -> bytes:
    crypt32 = ctypes.windll.crypt32      # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32    # type: ignore[attr-defined]
    entrada, _buf = _blob(dados)
    saida = _Blob()
    func = getattr(crypt32, func_nome)
    flags = _CRYPTPROTECT_UI_FORBIDDEN
    if func_nome == "CryptProtectData":
        flags |= _CRYPTPROTECT_LOCAL_MACHINE
    # Both calls share one signature: (in, descr, entropy, reserved, prompt,
    # flags, out). The description out-param of Unprotect is not needed.
    ok = func(ctypes.byref(entrada), None, None, None, None, flags,
              ctypes.byref(saida))
    if not ok:
        raise ctypes.WinError()          # type: ignore[attr-defined]
    try:
        return ctypes.string_at(saida.pbData, saida.cbData)
    finally:
        kernel32.LocalFree(saida.pbData)


def _selar(dados: bytes) -> bytes:
    return _dpapi("CryptProtectData", dados)


def _abrir(dados: bytes) -> bytes:
    return _dpapi("CryptUnprotectData", dados)


# --- Public --------------------------------------------------------------

def restringir(caminho: str | os.PathLike[str]) -> None:
    """Make an existing file readable by this installation only."""
    if _plataforma() == "nt":
        _restringir_windows(os.fspath(caminho))
    else:
        os.chmod(caminho, MODO_SEGREDO)


def gravar(caminho: Path, dados: bytes, *, cifrar: bool = False) -> None:
    """Atomically write a private file.

    The temporary file is created empty, protected, *then* filled and renamed,
    so the contents never exist under a weaker protection or a final name.
    `cifrar` seals with DPAPI on Windows and is ignored on POSIX, where the
    contents stay exactly as they were before this module existed.
    """
    caminho = Path(caminho)
    caminho.parent.mkdir(parents=True, exist_ok=True)
    if cifrar and _plataforma() == "nt":
        dados = ENVELOPE + _selar(dados)
    fd, tmp = tempfile.mkstemp(dir=caminho.parent,
                               prefix=f".{caminho.name}.", suffix=".tmp")
    try:
        try:
            os.close(fd)
            restringir(tmp)
            with open(tmp, "wb") as f:
                f.write(dados)
                f.flush()
                os.fsync(f.fileno())
            _renomear(tmp, caminho)
        except BaseException:
            # Including a failed rename: a protected copy of the secret left
            # under a temporary name is still a copy nobody will clean up.
            Path(tmp).unlink(missing_ok=True)
            raise
    except ProtecaoFalhou:
        raise
    except OSError as exc:
        raise ProtecaoFalhou(f"não foi possível gravar {caminho}: {exc}") from exc


def _renomear(origem: str, destino: Path) -> None:
    for tentativa in range(_TENTATIVAS_RENOMEAR):
        try:
            os.replace(origem, destino)
            return
        except PermissionError:
            if (_plataforma() != "nt"
                    or tentativa == _TENTATIVAS_RENOMEAR - 1):
                raise
            time.sleep(_ESPERA_RENOMEAR)


def gravar_texto(caminho: Path, texto: str, *, cifrar: bool = False) -> None:
    gravar(caminho, texto.encode("utf-8"), cifrar=cifrar)


def ler(caminho: Path) -> bytes:
    """A private file's contents, unsealed if it was sealed."""
    dados = Path(caminho).read_bytes()
    if not dados.startswith(ENVELOPE):
        return dados
    if _plataforma() != "nt":
        raise SegredoIlegivel(
            f"{caminho} foi cifrado com DPAPI no Windows e não pode ser lido "
            "nesta plataforma")
    try:
        return _abrir(dados[len(ENVELOPE):])
    except OSError as exc:
        # Most often: the data dir was restored onto a different machine.
        raise SegredoIlegivel(
            f"{caminho} não pode ser aberto nesta máquina (DPAPI): {exc}") from exc


def ler_texto(caminho: Path) -> str:
    return ler(caminho).decode("utf-8")


def temporario_privado(conteudo: bytes, sufixo: str) -> str:
    """A private temporary file for `requests`' mTLS, which accepts only
    paths. Protected before the key is written into it."""
    fd, caminho = tempfile.mkstemp(prefix="govapi-", suffix=sufixo)
    try:
        os.close(fd)
        restringir(caminho)
        with open(caminho, "wb") as f:
            f.write(conteudo)
    except BaseException:
        Path(caminho).unlink(missing_ok=True)
        raise
    return caminho
