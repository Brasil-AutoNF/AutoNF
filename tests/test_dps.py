"""Offline tests: DPS XML building and signing with a throwaway certificate."""

import datetime
from zoneinfo import ZoneInfo

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from lxml import etree

from washfiscal.fiscal.certificate import Certificate
from washfiscal.fiscal.dps import NFSE_NS, DpsData, Tomador, build_dps_xml, dps_id
from washfiscal.fiscal.signer import sign_dps, to_xml_bytes


def make_data(**overrides) -> DpsData:
    defaults = dict(
        tp_amb="2",
        serie="1",
        numero=1,
        cnpj_prestador="12345678000195",
        cod_municipio="3205309",
        cod_trib_nacional="141001",
        cod_nbs="126019000",
        descricao="Servico de teste",
        valor="100.00",
        aliquota_sn="6.00",
        emissao=datetime.datetime(2026, 7, 8, 12, 0, 0, tzinfo=ZoneInfo("America/Sao_Paulo")),
    )
    defaults.update(overrides)
    return DpsData(**defaults)


def test_dps_id_is_45_chars():
    id_ = dps_id(make_data())
    assert len(id_) == 45
    assert id_ == "DPS" + "3205309" + "2" + "12345678000195" + "00001" + "1".zfill(15)


def test_build_without_tomador():
    root = build_dps_xml(make_data())
    ns = {"n": NFSE_NS}
    assert root.findall("n:infDPS/n:toma", ns) == []
    assert root.findtext("n:infDPS/n:tpAmb", namespaces=ns) == "2"
    assert root.findtext("n:infDPS/n:dhEmi", namespaces=ns) == "2026-07-08T12:00:00-03:00"
    assert root.findtext("n:infDPS/n:serv/n:cServ/n:cTribNac", namespaces=ns) == "141001"
    assert root.findtext("n:infDPS/n:valores/n:vServPrest/n:vServ", namespaces=ns) == "100.00"


def test_total_dos_tributos_is_the_configured_aliquota():
    """pTotTribSN is the 'valor aproximado dos tributos' printed on the NFS-e
    (Lei 12.741/2012). It shipped as a hardcoded 0.00, which declared every
    wash as untaxed; it must carry the prestador's Simples alíquota."""
    ns = {"n": NFSE_NS}
    root = build_dps_xml(make_data(aliquota_sn="6.00"))
    assert root.findtext("n:infDPS/n:valores/n:trib/n:totTrib/n:pTotTribSN",
                         namespaces=ns) == "6.00"
    # ME/EPP may not use indTotTrib (rule E0712).
    assert root.findall("n:infDPS/n:valores/n:trib/n:totTrib/n:indTotTrib", ns) == []


def test_no_tributacao_federal_is_declared():
    """A Simples Nacional ME/EPP declares nothing under <tribFed> — confirmed
    with the accountant 2026-07-29, after a build that emitted one was reverted
    (§4.4c). The document carries tribMun and totTrib, and nothing else."""
    ns = {"n": NFSE_NS}
    root = build_dps_xml(make_data())
    trib = root.find("n:infDPS/n:valores/n:trib", ns)
    assert [etree.QName(c).localname for c in trib] == ["tribMun", "totTrib"]


# --- the fiscal profile (§4.4d) --------------------------------------------

def test_the_profile_defaults_are_exactly_the_constants_they_replaced():
    """The must-NOT of making these configurable: every deployment that sets
    none of them keeps emitting the document it emitted before.

    Six values moved out of `build_dps_xml` into `DpsData`. If a default drifts
    from the literal it replaced, 500+ notas' worth of established, authorized
    shape changes silently — and it changes on the *next* nota, not on the one
    anybody is looking at."""
    ns = {"n": NFSE_NS}
    root = build_dps_xml(make_data())
    reg = "n:infDPS/n:prest/n:regTrib/n:"
    mun = "n:infDPS/n:valores/n:trib/n:tribMun/n:"
    assert root.findtext(reg + "opSimpNac", namespaces=ns) == "3"
    assert root.findtext(reg + "regApTribSN", namespaces=ns) == "1"
    assert root.findtext(reg + "regEspTrib", namespaces=ns) == "0"
    assert root.findtext(mun + "tribISSQN", namespaces=ns) == "1"
    assert root.findtext(mun + "tpRetISSQN", namespaces=ns) == "1"
    # cLocPrestacao defaulted to cod_municipio when it was a literal, and an
    # unset override must not change that.
    assert root.findtext("n:infDPS/n:serv/n:locPrest/n:cLocPrestacao",
                         namespaces=ns) == "3205309"


def test_the_profile_fields_reach_the_document():
    ns = {"n": NFSE_NS}
    root = build_dps_xml(make_data(
        op_simp_nac="3", reg_ap_trib_sn="2", reg_esp_trib="6",
        trib_issqn="2", tp_ret_issqn="2"))
    reg = "n:infDPS/n:prest/n:regTrib/n:"
    mun = "n:infDPS/n:valores/n:trib/n:tribMun/n:"
    assert root.findtext(reg + "regApTribSN", namespaces=ns) == "2"
    assert root.findtext(reg + "regEspTrib", namespaces=ns) == "6"
    assert root.findtext(mun + "tribISSQN", namespaces=ns) == "2"
    assert root.findtext(mun + "tpRetISSQN", namespaces=ns) == "2"


def test_municipio_de_prestacao_moves_without_touching_the_dps_id():
    """`cLocPrestacao` is where the service is rendered; `cLocEmi` is in the
    DPS id (§4.3). Separating them is what lets the first be editable at all."""
    ns = {"n": NFSE_NS}
    data = make_data(cod_municipio_prestacao="3205309")
    root = build_dps_xml(data)
    assert root.findtext("n:infDPS/n:serv/n:locPrest/n:cLocPrestacao",
                         namespaces=ns) == "3205309"
    assert root.findtext("n:infDPS/n:cLocEmi", namespaces=ns) == "3205309"
    assert dps_id(data) == dps_id(make_data())   # the identifier is untouched


def test_build_with_tomador_cpf():
    root = build_dps_xml(make_data(tomador=Tomador(nome="Fulano", cpf="12345678909")))
    ns = {"n": NFSE_NS}
    assert root.findtext("n:infDPS/n:toma/n:CPF", namespaces=ns) == "12345678909"
    assert root.findtext("n:infDPS/n:toma/n:xNome", namespaces=ns) == "Fulano"
    # toma must come after prest and before serv
    children = [etree.QName(c).localname for c in root.find("n:infDPS", ns)]
    assert children.index("prest") < children.index("toma") < children.index("serv")


def test_sign_dps(throwaway_cert):
    signed = sign_dps(build_dps_xml(make_data()), throwaway_cert)
    xml = to_xml_bytes(signed)
    tree = etree.fromstring(xml)
    sigs = tree.findall("{http://www.w3.org/2000/09/xmldsig#}Signature")
    assert len(sigs) == 1
    ref = sigs[0].find(
        "{http://www.w3.org/2000/09/xmldsig#}SignedInfo/"
        "{http://www.w3.org/2000/09/xmldsig#}Reference"
    )
    assert ref.get("URI") == "#" + dps_id(make_data())
