"""Real Windows calls. Skipped elsewhere; CI runs them on windows-latest."""

from __future__ import annotations

import os
import subprocess

import pytest

from autonf import acl, instalacao, locais

so_windows = pytest.mark.skipif(os.name != "nt", reason="Windows ACL/DPAPI")


def _icacls(caminho) -> str:
    """The ACEs only: icacls prefixes the first one with the path, and a path
    under C:\\Users would otherwise read as a grant to Users."""
    raiz = os.environ.get("SystemRoot", r"C:\Windows")
    saida = subprocess.run([os.path.join(raiz, "System32", "icacls.exe"),
                            str(caminho)], capture_output=True, text=True,
                           check=True).stdout
    return saida.replace(str(caminho), "")


@so_windows
def test_the_three_folders_get_their_own_protected_acls():
    acl.preparar_pastas()
    for pasta in (locais.pasta_config(), locais.pasta_dados(),
                  locais.pasta_estado()):
        saida = _icacls(pasta)
        assert "(I)" not in saida.split("\n")[0], saida   # nothing inherited
    # Users may read the tray file's folder, and nothing else.
    assert "S-1-5-32-545" in acl.sddl_estado()
    estado = _icacls(locais.pasta_estado()).lower()
    dados = _icacls(locais.pasta_dados()).lower()
    assert ("users" in estado or "usuários" in estado)
    assert "users" not in dados and "usuários" not in dados
    pedidos = _icacls(locais.pasta_pedidos()).lower()
    assert "users" in pedidos or "usuários" in pedidos


@so_windows
def test_secrets_are_sealed_and_granted_to_the_service(monkeypatch):
    from washfiscal import segredo
    monkeypatch.setenv(segredo.CONTA_ENV, locais.SID_SERVICO)
    acl.preparar_pastas()
    instalacao.gravar_segredos({"pfx_password": "s3nha-secreta"})
    bruto = locais.arquivo_segredos().read_bytes()
    assert bruto.startswith(segredo.ENVELOPE)
    assert b"s3nha-secreta" not in bruto
    assert instalacao.ler_segredos()["pfx_password"] == "s3nha-secreta"


@so_windows
def test_a_config_file_inherits_the_config_folder_acl():
    acl.preparar_pastas()
    instalacao.gravar_env({"WASHFISCAL_AMBIENTE": "homologacao"})
    saida = _icacls(locais.arquivo_env())
    assert "(I)" in saida        # inherited from config\, not its own
