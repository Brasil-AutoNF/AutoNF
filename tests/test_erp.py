"""The ERP seam (`ingest/erp.py`): one way in, one installer-only choice."""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

import pytest

import washfiscal
from washfiscal.config import ERPS_CONHECIDOS, Config
from washfiscal.ingest import erp
from washfiscal.ingest.client import VendPagoClient

from .test_core import make_cfg
from .test_credenciais import _env_minimo

PACOTE = Path(washfiscal.__file__).parent


def test_the_registry_and_the_config_agree():
    """`Config` validates against a tuple because it cannot import the
    registry (ingest imports config). The two must name the same ERPs, or a
    name passes startup and then has no client — or has a client nobody can
    select."""
    assert tuple(erp.ERPS) == ERPS_CONHECIDOS


def test_vendpago_satisfies_the_protocol(tmp_path):
    assert isinstance(VendPagoClient(make_cfg(tmp_path)), erp.ClienteERP)


def test_the_factory_builds_the_configured_erp(tmp_path):
    assert type(erp.cliente(make_cfg(tmp_path))) is VendPagoClient


def test_an_unknown_erp_on_a_hand_built_config_is_refused(tmp_path):
    with pytest.raises(ValueError):
        erp.cliente(replace(make_cfg(tmp_path), erp="outro"))


def test_unset_means_vendpago_so_existing_installs_are_unaffected(
        tmp_path, monkeypatch):
    sem = _env_minimo(monkeypatch, tmp_path)
    monkeypatch.delenv("WASHFISCAL_ERP", raising=False)
    assert Config.from_env(sem).erp == "vendpago"


def test_an_empty_erp_line_means_vendpago(tmp_path, monkeypatch):
    """A blank `WASHFISCAL_ERP=` in a template is unset, not a typo: it must
    not stop the daemon."""
    sem = _env_minimo(monkeypatch, tmp_path)
    monkeypatch.setenv("WASHFISCAL_ERP", "  ")
    assert Config.from_env(sem).erp == "vendpago"


def test_an_unknown_erp_refuses_to_start(tmp_path, monkeypatch):
    """Guessing an ERP is how an installation reads somebody else's sales, and
    a typo here would otherwise fall through to a client that cannot log in."""
    sem = _env_minimo(monkeypatch, tmp_path)
    monkeypatch.setenv("WASHFISCAL_ERP", "vendpag")
    with pytest.raises(SystemExit):
        Config.from_env(sem)


def test_the_erp_is_never_a_panel_setting():
    """Dedup keys are per ERP (§4.3): switching on a live installation makes
    every past sale look new. So it is installer-only, like PORTALS."""
    from washfiscal import perfil
    envs = {c.env for g in (perfil.CAMPOS_FISCAL, perfil.CAMPOS_PORTAL,
                            perfil.CAMPOS_CREDENCIAIS) for c in g}
    assert "WASHFISCAL_ERP" not in envs


def test_nothing_outside_ingest_names_a_particular_erp_client():
    """The seam only holds if nobody walks around it. Every module outside
    `ingest/` gets its client from `erp.cliente`."""
    ofensores = []
    for arquivo in PACOTE.rglob("*.py"):
        if "ingest" in arquivo.relative_to(PACOTE).parts:
            continue
        codigo = arquivo.read_text(encoding="utf-8")
        if re.search(r"\bVendPagoClient\b", codigo):
            ofensores.append(str(arquivo.relative_to(PACOTE)))
    assert ofensores == []
