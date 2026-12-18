"""0.1.7 (operator 2026-12-18): the public installer shipped without
`cloudflared.exe`, so the Muse tunnel never opened on an owner's machine.

The public release is built by `publico/modelo/.github/workflows/ci.yml`, not
by this repository's own workflow; the two had drifted. These tests keep the
public build doing what the private one does, step for step.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

RAIZ = Path(__file__).resolve().parents[1]
PRIVADA = RAIZ / ".github" / "workflows" / "ci.yml"
# Here, the template; in the public tree (this folder is `windows/` there),
# the workflow that actually builds the release.
PUBLICA = RAIZ / "publico" / "modelo" / ".github" / "workflows" / "ci.yml"
if not PUBLICA.exists():
    PUBLICA = RAIZ.parent / ".github" / "workflows" / "ci.yml"
so_aqui = pytest.mark.skipif(not PRIVADA.exists(),
                             reason="no repositório público não há o workflow privado")


def _job(texto: str, nome: str) -> str:
    """The text of one top-level job (two-space indented key)."""
    m = re.search(rf"^  {nome}:\n(.*?)(?=^  [a-z][\w-]*:\n|\Z)", texto, re.M | re.S)
    assert m, f"job {nome} não encontrado"
    return m.group(1)


def _passos(job: str) -> list[str]:
    return re.findall(r"^      - name: (.+)$", job, re.M)


def _cloudflared(texto: str) -> tuple[str, str]:
    versao = re.search(r'\$versao = "([\d.]+)"\n\s*\$sha = "([0-9a-f]{64})"', texto)
    assert versao, "passo do cloudflared sem versão e hash fixos"
    return versao.group(1), versao.group(2)


@so_aqui
def test_the_public_installer_downloads_the_same_pinned_cloudflared():
    assert _cloudflared(PUBLICA.read_text(encoding="utf-8")) == \
        _cloudflared(PRIVADA.read_text(encoding="utf-8"))


def test_the_public_installer_puts_cloudflared_beside_autonf_exe():
    texto = PUBLICA.read_text(encoding="utf-8")
    _cloudflared(texto)
    job = _job(texto, "instalador")
    passos = _passos(job)
    cf = passos.index("cloudflared for the Muse tunnel (pinned by version and hash)")
    assert passos.index("PyInstaller") < cf < passos.index("Build the installer")
    assert r'$dest = "windows\dist\autonf\cloudflared.exe"' in job


@so_aqui
def test_every_private_build_step_is_in_the_public_build():
    # The install.ps1 step differs on purpose: the public one bakes in the
    # release URL, the private one a placeholder host.
    privados = {p for p in _passos(_job(PRIVADA.read_text(encoding="utf-8"), "instalador"))
                if not p.startswith("install.ps1")}
    publicos = set(_passos(_job(PUBLICA.read_text(encoding="utf-8"), "instalador")))
    assert privados <= publicos, sorted(privados - publicos)


def test_both_builds_check_the_service_exe_starts():
    for wf in (PRIVADA, PUBLICA):
        if not wf.exists():
            continue
        assert "autonf-servico.exe versao" in wf.read_text(encoding="utf-8"), wf


def test_the_smoke_test_checks_cloudflared_is_installed():
    texto = (RAIZ / "packaging" / "fumaca.py").read_text(encoding="utf-8")
    assert "locais.EXE_CLOUDFLARED" in texto and '"--version"' in texto
