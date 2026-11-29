"""Private files on both platforms (`washfiscal/segredo.py`).

The POSIX half must be byte-for-byte what the box had. The Windows half is
exercised here through fakes for the two OS calls (ACL and DPAPI), so its
ordering and envelope logic are tested on every run; the real calls are tested
at the bottom, on Windows only.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

import pytest

import washfiscal
from washfiscal import perfil, segredo

PACOTE = Path(washfiscal.__file__).parent
posix = pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
so_windows = pytest.mark.skipif(os.name != "nt", reason="real ACL/DPAPI")


# --- POSIX: unchanged behaviour ----------------------------------------------

@posix
def test_posix_writes_0600_plaintext_and_leaves_no_temp(tmp_path):
    alvo = tmp_path / "config-credenciais.json"
    segredo.gravar_texto(alvo, '{"senha": "x"}\n', cifrar=True)
    assert stat.S_IMODE(alvo.stat().st_mode) == 0o600
    # `cifrar` is a Windows-only seal: the box's files stay plaintext.
    assert alvo.read_text(encoding="utf-8") == '{"senha": "x"}\n'
    assert [p.name for p in tmp_path.iterdir()] == [alvo.name]


@posix
def test_posix_temporary_key_file_is_private_before_it_is_used():
    caminho = segredo.temporario_privado(b"-----BEGIN KEY-----", ".pem")
    try:
        assert stat.S_IMODE(os.stat(caminho).st_mode) == 0o600
        assert Path(caminho).read_bytes() == b"-----BEGIN KEY-----"
    finally:
        os.unlink(caminho)


def test_a_sealed_file_on_posix_is_unreadable_and_says_why(tmp_path):
    alvo = tmp_path / "x.json"
    alvo.write_bytes(segredo.ENVELOPE + b"\x01\x02")
    if os.name == "nt":
        pytest.skip("on Windows this is a DPAPI call")
    with pytest.raises(segredo.SegredoIlegivel, match="DPAPI"):
        segredo.ler(alvo)


def test_unreadable_is_an_oserror_so_readers_fall_back_loudly():
    """Every marker reader already catches OSError and falls back to the
    environment with an error log (CONTRACT §4.4d). A new exception type that
    escaped those handlers would crash the daemon over a restored backup."""
    assert issubclass(segredo.SegredoIlegivel, OSError)
    assert issubclass(segredo.ProtecaoFalhou, OSError)


# --- Windows branch, through fakes -------------------------------------------

@pytest.fixture
def windows_falso(monkeypatch):
    """Pretend to be Windows: record ACL calls, seal by reversible wrap."""
    chamadas: list[tuple[str, bytes]] = []

    def acl(caminho):
        # What the file holds at the moment its ACL is applied.
        chamadas.append((caminho, Path(caminho).read_bytes()))

    monkeypatch.setattr(segredo, "_plataforma", lambda: "nt")
    monkeypatch.setattr(segredo, "_restringir_windows", acl)
    monkeypatch.setattr(segredo, "_selar", lambda b: b"SELADO:" + b[::-1])
    monkeypatch.setattr(
        segredo, "_abrir",
        lambda b: b[len(b"SELADO:"):][::-1] if b.startswith(b"SELADO:")
        else (_ for _ in ()).throw(OSError("outra máquina")))
    return chamadas


def test_windows_restricts_the_file_while_it_is_still_empty(tmp_path,
                                                            windows_falso):
    """Protect, then fill, then rename: the secret never exists under the
    directory's inherited ACL, not even for an instant."""
    alvo = tmp_path / "config-admin.json"
    segredo.gravar_texto(alvo, "segredo", cifrar=False)
    assert len(windows_falso) == 1
    caminho, conteudo_na_hora = windows_falso[0]
    assert conteudo_na_hora == b""
    assert caminho != str(alvo)          # the temp file, before the rename
    assert alvo.read_text(encoding="utf-8") == "segredo"


def test_windows_seals_secret_markers_and_reads_them_back(tmp_path,
                                                         windows_falso):
    alvo = tmp_path / "config-credenciais.json"
    segredo.gravar_texto(alvo, '{"vendpago_password": "hunter2"}', cifrar=True)
    bruto = alvo.read_bytes()
    assert bruto.startswith(segredo.ENVELOPE)
    assert b"hunter2" not in bruto
    assert segredo.ler_texto(alvo) == '{"vendpago_password": "hunter2"}'


def test_a_sealed_file_from_another_machine_is_unreadable(tmp_path,
                                                          windows_falso):
    alvo = tmp_path / "config-credenciais.json"
    alvo.write_bytes(segredo.ENVELOPE + b"de outro PC")
    with pytest.raises(segredo.SegredoIlegivel):
        segredo.ler(alvo)


def test_plaintext_files_still_read_on_windows(tmp_path, windows_falso):
    """A marker written before this module (or a non-secret one) has no
    envelope, and must read exactly as before."""
    alvo = tmp_path / "config-fiscal.json"
    alvo.write_text('{"campos": {}}')
    assert segredo.ler_texto(alvo) == '{"campos": {}}'


def test_a_failed_protection_leaves_nothing_behind(tmp_path, monkeypatch):
    monkeypatch.setattr(segredo, "_plataforma", lambda: "nt")

    def falha(caminho):
        raise segredo.ProtecaoFalhou("ACL não aplicada")

    monkeypatch.setattr(segredo, "_restringir_windows", falha)
    alvo = tmp_path / "config-admin.json"
    with pytest.raises(segredo.ProtecaoFalhou):
        segredo.gravar_texto(alvo, "segredo")
    assert list(tmp_path.iterdir()) == []


def test_the_sensitive_profile_group_round_trips_sealed(tmp_path,
                                                        windows_falso):
    """End to end through `perfil`: the credentials page stores the VendPago
    password sealed, and the deployment still reads it."""
    perfil.CREDENCIAIS.gravar(
        tmp_path, {"vendpago_username": "loja", "vendpago_password": "hunter2"},
        quem="teste", ambiente="homologacao")
    bruto = (tmp_path / perfil.CREDENCIAIS.marker).read_bytes()
    assert b"hunter2" not in bruto
    lidos = perfil.CREDENCIAIS.aplicar(tmp_path, "homologacao")
    assert lidos["vendpago_password"] == "hunter2"


def test_a_non_sensitive_group_is_not_sealed(tmp_path, windows_falso):
    """The fiscal profile is not a secret, and sealing it would make the one
    file an accountant might be asked to read unreadable for no gain."""
    from washfiscal.perfil import FISCAL
    assert not FISCAL.sensivel
    FISCAL.gravar(tmp_path, {}, quem="teste", ambiente="homologacao")
    bruto = (tmp_path / FISCAL.marker).read_bytes()
    assert not bruto.startswith(segredo.ENVELOPE)
    assert b'"campos"' in bruto          # readable JSON, as before
    assert windows_falso == []           # and no ACL either: not private


def test_a_failed_rename_leaves_no_copy_of_the_secret(tmp_path, monkeypatch):
    """The temp file is already full when the rename runs. If that fails, a
    protected copy under a temporary name is still a copy nobody cleans up."""
    def falha(origem, destino):
        raise OSError("disco cheio")
    monkeypatch.setattr(segredo.os, "replace", falha)
    alvo = tmp_path / "config-admin.json"
    with pytest.raises(segredo.ProtecaoFalhou):
        segredo.gravar_texto(alvo, "segredo")
    assert list(tmp_path.iterdir()) == []


def test_windows_retries_a_rename_onto_a_file_held_open(tmp_path, monkeypatch,
                                                        windows_falso):
    """On Windows the panel reading the marker while the service saves it
    makes the rename fail until that handle closes."""
    real = os.replace
    falhas = [PermissionError("em uso"), PermissionError("em uso")]

    def ocupado(origem, destino):
        if falhas:
            raise falhas.pop(0)
        real(origem, destino)
    monkeypatch.setattr(segredo.os, "replace", ocupado)
    monkeypatch.setattr(segredo, "_ESPERA_RENOMEAR", 0)
    alvo = tmp_path / "config-admin.json"
    segredo.gravar_texto(alvo, "segredo")
    assert alvo.read_text(encoding="utf-8") == "segredo"
    assert [p.name for p in tmp_path.iterdir()] == [alvo.name]


def test_a_rename_that_never_succeeds_still_cleans_up(tmp_path, monkeypatch,
                                                      windows_falso):
    def sempre(origem, destino):
        raise PermissionError("em uso")
    monkeypatch.setattr(segredo.os, "replace", sempre)
    monkeypatch.setattr(segredo, "_ESPERA_RENOMEAR", 0)
    with pytest.raises(segredo.ProtecaoFalhou):
        segredo.gravar_texto(tmp_path / "x.json", "segredo")
    assert list(tmp_path.iterdir()) == []


@posix
def test_posix_does_not_retry_a_refused_rename(tmp_path, monkeypatch):
    """The retry is for Windows' open-handle rule; on POSIX a refused rename
    is a real permission problem and must surface at once, as before."""
    chamadas = []

    def recusa(origem, destino):
        chamadas.append(1)
        raise PermissionError("negado")
    monkeypatch.setattr(segredo.os, "replace", recusa)
    with pytest.raises(segredo.ProtecaoFalhou):
        segredo.gravar_texto(tmp_path / "x.json", "segredo")
    assert len(chamadas) == 1


def test_the_acl_grants_by_sid_never_by_name():
    """A pt-BR Windows names the group "Administradores"; a grant by English
    name fails there, and this module fails closed — every write would."""
    sddl = segredo.sddl_privado("S-1-5-21-1-2-3-1001")
    assert sddl == ("D:P(A;;FA;;;S-1-5-21-1-2-3-1001)(A;;FA;;;S-1-5-18)"
                    "(A;;FA;;;S-1-5-32-544)")


def test_the_dacl_is_replaced_whole_not_edited():
    """`D:P` is a complete, protected DACL: nothing inherited and nothing
    explicit from before survives. Exactly three ACEs, all full control."""
    sddl = segredo.sddl_privado("S-1-5-21-9")
    assert sddl.startswith("D:P(")
    aces = re.findall(r"\(([^)]*)\)", sddl)
    assert len(aces) == 3
    assert all(a.startswith("A;;FA;;;S-1-") for a in aces)


def test_system_tools_are_called_by_absolute_path(monkeypatch):
    """A bare `whoami` resolves from the current directory first on Windows:
    an elevated command run from a writable folder would execute a planted
    one. It comes from System32, by full path."""
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    exe = segredo._exe_sistema("whoami.exe")
    assert exe.startswith(r"C:\Windows") and "System32" in exe
    assert exe.endswith("whoami.exe")
    codigo = (PACOTE / "segredo.py").read_text(encoding="utf-8")
    assert not re.search(r'\[\s*"(icacls|whoami)', codigo)
    assert "icacls" not in re.sub(r'""".*?"""', "", codigo, flags=re.S)


def test_nothing_else_sets_file_permissions_by_hand():
    """One place decides how a secret is protected. A stray `chmod` is a
    module that works on Linux and silently does nothing on Windows; a stray
    `fchmod` crashes there."""
    ofensores = []
    for arquivo in PACOTE.rglob("*.py"):
        if arquivo.name == "segredo.py":
            continue
        codigo = arquivo.read_text(encoding="utf-8")
        if re.search(r"\b(f?chmod|mkstemp)\s*\(|0o600", codigo):
            ofensores.append(str(arquivo.relative_to(PACOTE)))
    assert ofensores == []


# --- Real Windows calls ------------------------------------------------------

@so_windows
def test_real_dpapi_round_trip(tmp_path):
    alvo = tmp_path / "x.json"
    segredo.gravar_texto(alvo, "hunter2", cifrar=True)
    assert b"hunter2" not in alvo.read_bytes()
    assert segredo.ler_texto(alvo) == "hunter2"


@so_windows
def test_real_acl_drops_inheritance_and_grants_exactly_three(tmp_path):
    """icacls prints names, which are localised; the count, the rights, the
    absence of inheritance and this account's own name are not."""
    import subprocess
    alvo = tmp_path / "x.json"
    segredo.gravar_texto(alvo, "x")
    # icacls only *reads* here; the module itself never runs it.
    saida = subprocess.run([segredo._exe_sistema("icacls.exe"), str(alvo)],
                           capture_output=True, text=True, check=True).stdout
    assert "(I)" not in saida            # nothing inherited
    entradas = [linha for linha in saida.splitlines() if ":(" in linha]
    assert len(entradas) == 3, saida     # this account, SYSTEM, Administrators
    assert all(e.rstrip().endswith(":(F)") for e in entradas), saida
    eu = subprocess.run([segredo._exe_sistema("whoami.exe")],
                        capture_output=True, text=True,
                        check=True).stdout.strip().lower()
    assert eu in saida.lower(), (eu, saida)


# --- Granting to the service's account (AutoNF) -----------------------------

def test_a_service_sid_in_the_environment_is_who_files_are_granted_to(monkeypatch):
    """AutoNF's wizard runs as the console user and writes files the service
    reads as `NT SERVICE\\AutoNF`. The grant must name the service."""
    monkeypatch.setattr(segredo, "_sid_atual", None)
    sid = "S-1-5-80-1-22-333-4444-55555"
    monkeypatch.setenv(segredo.CONTA_ENV, sid)

    def nao_chame(*a, **k):
        raise AssertionError("whoami must not run when the SID is given")
    monkeypatch.setattr(segredo.subprocess, "run", nao_chame)
    assert segredo._sid_da_conta() == sid
    assert f"(A;;FA;;;{sid})" in segredo.sddl_privado(segredo._sid_da_conta())


@pytest.mark.parametrize("ruim", [
    "S-1-5-21-1-2-3-1001",      # an ordinary user: never grantable this way
    "S-1-5-32-545",             # Users
    "S-1-5-80-1-2",             # truncated service SID
    "S-1-5-80-1-2-3-4-5)(A;;FA;;;WD",   # SDDL injection
])
def test_anything_but_a_service_sid_is_refused(monkeypatch, ruim):
    """Fails closed: a typo must not grant the A1 to someone else."""
    monkeypatch.setattr(segredo, "_sid_atual", None)
    monkeypatch.setenv(segredo.CONTA_ENV, ruim)
    with pytest.raises(segredo.ProtecaoFalhou):
        segredo._sid_da_conta()


def test_unset_or_empty_means_this_account(monkeypatch):
    monkeypatch.setattr(segredo, "_sid_atual", None)
    monkeypatch.setenv(segredo.CONTA_ENV, "")

    class _R:
        stdout = '"maquina\\\\eu","S-1-5-21-7-8-9-1001"\n'
    monkeypatch.setattr(segredo.subprocess, "run", lambda *a, **k: _R())
    assert segredo._sid_da_conta() == "S-1-5-21-7-8-9-1001"
