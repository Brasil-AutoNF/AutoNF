"""The chave de acesso has letters from NT 009 release 3 on.

Every test here uses a chave the old `\\d{50}` refused. The nota behind it is
authorized and paid for, so refusing it means a client told "não encontrada".
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from washfiscal import __main__ as cli
from washfiscal.admin import importar
from washfiscal.core import db, ledger, solicitacoes
from washfiscal.fiscal import chave_acesso, danfse

from .test_danfse import nfse
from .test_portal import get, insert_invoice, server  # noqa: F401 (fixture)

DIGITOS = "32015062211222333000181000000000012326120000000001"
NOVA = "32015062211222333000181000000000012426120000" + "1A7ZK" + "4"
CNPJ_ALFA = "3201506221" + "2ABC34501DE35" + DIGITOS[23:]


def test_the_samples_are_chaves():
    assert {len(c) for c in (DIGITOS, NOVA, CNPJ_ALFA)} == {50}


@pytest.mark.parametrize("chave", [DIGITOS, NOVA, CNPJ_ALFA])
def test_valid(chave):
    assert chave_acesso.valida(chave)


@pytest.mark.parametrize("ruim", [
    "", NOVA[:-1], NOVA + "0", NOVA.lower(), NOVA + "\n", "X" * 50,
    "../" + NOVA[3:], NOVA[:20] + "/" + NOVA[21:], NOVA[:20] + "." + NOVA[21:],
    NOVA[:20] + "É" + NOVA[21:], "٣" * 50,          # \d matched these digits
])
def test_never_valid(ruim):
    """It becomes a file name under /data, so this is a path check too."""
    assert not chave_acesso.valida(ruim)


@pytest.mark.parametrize("bruto", [
    NOVA, NOVA.lower(), f" {NOVA[:25]} {NOVA[25:]}\n", f"NFS{NOVA}",
    f"Chave de acesso: {NOVA}", ".".join([NOVA[:10], NOVA[10:]])])
def test_what_a_person_pastes_becomes_the_chave(bruto):
    assert solicitacoes.normalizar_chave(bruto) == NOVA
    assert importar.validar_chave(bruto) == NOVA


def test_a_letter_is_never_silently_dropped():
    """Dropping it would turn 51 characters into a different, valid-looking
    chave."""
    with pytest.raises(solicitacoes.SolicitacaoInvalida):
        solicitacoes.normalizar_chave(DIGITOS[:30] + "A" + DIGITOS[30:])


def test_found_in_a_file_without_the_xml_prefix():
    assert chave_acesso.encontrar(
        f"nº 1 {DIGITOS}\nNFS{NOVA};R$ 17,90\n?chave={CNPJ_ALFA}&x\n"
    ) == [DIGITOS, NOVA, CNPJ_ALFA]


def test_our_danfse_renders_it():
    assert NOVA in danfse.render(nfse(chave=NOVA))


def test_the_portal_serves_the_nota_and_the_recibo(server):  # noqa: F811
    _, conn, base, calls = server
    insert_invoice(conn, chave=NOVA, cpf=None)
    conn.execute("INSERT INTO clients (name, name_norm, cpf, source) "
                 "VALUES ('Cliente Teste', 'cliente teste', '52998224725', 'manual')")
    conn.execute("UPDATE invoices SET client_id = (SELECT id FROM clients)")
    conn.commit()
    assert get(f"{base}/danfse/{NOVA}")[0] == 200
    assert calls == [NOVA]
    status, corpo, _ = get(f"{base}/recibo/{NOVA}")
    assert status == 200 and NOVA in corpo.decode()


def test_the_portal_still_serves_only_our_own(server):  # noqa: F811
    _, _, base, calls = server
    assert get(f"{base}/danfse/{NOVA}")[0] == 404
    assert get(f"{base}/recibo/{NOVA}")[0] == 404
    assert calls == []


def test_a_cancelamento_is_recorded_and_subtracted(tmp_path):
    conn = db.connect(tmp_path / "washfiscal.db")
    insert_invoice(conn, chave=NOVA, ambiente="producao")
    solicitacoes.registrar_cancelamento(
        tmp_path, "producao", chave=NOVA.lower(), tipo="cancelamento",
        quem="operador")
    solicitacoes.aplicar_pendentes(conn, tmp_path, "producao")
    assert ledger.declared_totals(conn, "producao")["canceladas"] == 1790


def test_nobody_defines_the_shape_a_second_time():
    raiz = Path(cli.__file__).parent
    culpados = [p.name for p in raiz.rglob("*.py")
                if p.name != "chave_acesso.py"
                and re.search(r"\\d\{50\}", p.read_text(encoding="utf-8"))]
    assert culpados == []
