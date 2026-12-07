"""The NT 009 DPS layout and the dated switch to it (CONTRACT §6, two layouts).

Produção restrita has required NT SE/CGNFS-e 009 since its XSD of 20/10/2026;
produção still takes the 09/02/2026 layout until SEFIN switches it. No DPS is
valid under both (NT 009 makes `finNFSe` mandatory, the older schema rejects
it), so the layout is chosen per document from `WASHFISCAL_LEIAUTE_NT009_DESDE`
and from the same instant that becomes `dhEmi`.

Every assertion about a document's shape is checked against the official XSD
of the layout it claims to be, not against a description of it.
"""

import datetime
import logging
from dataclasses import replace
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from lxml import etree

from washfiscal.config import (
    NT009_PRODUCAO_RESTRITA_DESDE, parse_leiaute_desde)
from washfiscal.core import db, ledger
from washfiscal.core.emission import Emitter, dps_data_for
from washfiscal.core.runner import Runner
from washfiscal.fiscal.dps import (
    LEIAUTE_ANTERIOR, LEIAUTE_NT009, NFSE_NS, DpsData, Tomador, build_dps_xml,
    leiaute_em)
from washfiscal.fiscal.signer import sign_dps, to_xml_bytes

from .test_core import FailingSefin, FakeSefin, make_cfg, wash

TZ = ZoneInfo("America/Sao_Paulo")
NS = {"n": NFSE_NS}
EMISSAO = datetime.datetime(2026, 7, 8, 12, 0, 0, tzinfo=TZ)
VIRADA = datetime.datetime(2026, 12, 1, 0, 0, 0, tzinfo=TZ)


def assinado(doc, cert):
    """The bytes SEFIN receives, parsed back. Validating signxml's in-memory
    tree directly trips libxml2 on the default-namespace Signature node; the
    serialized document is the one that matters anyway."""
    return etree.fromstring(to_xml_bytes(sign_dps(doc, cert)))


def make_data(**overrides) -> DpsData:
    campos = dict(
        tp_amb="1", serie="1", numero=7, cnpj_prestador="12345678000195",
        cod_municipio="3205309", cod_trib_nacional="141001",
        cod_nbs="126019000", descricao="Lavagem em 08/07/2026",
        valor="17.90", aliquota_sn="6.00", emissao=EMISSAO)
    campos.update(overrides)
    return DpsData(**campos)


TOMADORES = {
    "sem_tomador": None,
    "cpf": Tomador("FULANO DE TAL", cpf="11144477735"),
    "cnpj": Tomador("EMPRESA LTDA", cnpj="33311387000156"),
}


# --- byte identity: an unset switch changes nothing -------------------------

# Rendered by the builder at 5143979, before any of this existed. With no
# switch date (the box's state until the operator sets one) the document must
# be exactly what produção has authorized 1.700+ times.
GOLDEN_SEM_TOMADOR = (
    '<DPS xmlns="http://www.sped.fazenda.gov.br/nfse" versao="1.01"><infDPS Id="DPS320530921234567800019500001000000000000007"><tpAmb>1</tpAmb><dhEmi>2026-07-08T12:00:00-03:00</dhEmi><verAplic>GovAPI-0.1.0</verAplic><serie>1</serie><nDPS>7</nDPS><dCompet>2026-07-08</dCompet><tpEmit>1</tpEmit><cLocEmi>3205309</cLocEmi><prest><CNPJ>12345678000195</CNPJ><regTrib><opSimpNac>3</opSimpNac><regApTribSN>1</regApTribSN><regEspTrib>0</regEspTrib></regTrib></prest><serv><locPrest><cLocPrestacao>3205309</cLocPrestacao></locPrest><cServ><cTribNac>141001</cTribNac><xDescServ>Lavagem em 08/07/2026</xDescServ><cNBS>126019000</cNBS></cServ></serv><valores><vServPrest><vServ>17.90</vServ></vServPrest><trib><tribMun><tribISSQN>1</tribISSQN><tpRetISSQN>1</tpRetISSQN></tribMun><totTrib><pTotTribSN>6.00</pTotTribSN></totTrib></trib></valores></infDPS></DPS>'  # noqa: E501
)
GOLDEN_CNPJ = (
    '<DPS xmlns="http://www.sped.fazenda.gov.br/nfse" versao="1.01"><infDPS Id="DPS320530921234567800019500001000000000000007"><tpAmb>1</tpAmb><dhEmi>2026-07-08T12:00:00-03:00</dhEmi><verAplic>GovAPI-0.1.0</verAplic><serie>1</serie><nDPS>7</nDPS><dCompet>2026-07-08</dCompet><tpEmit>1</tpEmit><cLocEmi>3205309</cLocEmi><prest><CNPJ>12345678000195</CNPJ><regTrib><opSimpNac>3</opSimpNac><regApTribSN>1</regApTribSN><regEspTrib>0</regEspTrib></regTrib></prest><toma><CNPJ>33311387000156</CNPJ><xNome>EMPRESA LTDA</xNome></toma><serv><locPrest><cLocPrestacao>3205309</cLocPrestacao></locPrest><cServ><cTribNac>141001</cTribNac><xDescServ>Lavagem em 08/07/2026</xDescServ><cNBS>126019000</cNBS></cServ></serv><valores><vServPrest><vServ>17.90</vServ></vServPrest><trib><tribMun><tribISSQN>1</tribISSQN><tpRetISSQN>1</tpRetISSQN></tribMun><totTrib><pTotTribSN>6.00</pTotTribSN></totTrib></trib></valores></infDPS></DPS>'  # noqa: E501
)


def test_no_switch_date_builds_todays_document_byte_for_byte():
    assert etree.tostring(build_dps_xml(make_data())).decode() == GOLDEN_SEM_TOMADOR
    assert etree.tostring(build_dps_xml(
        make_data(tomador=TOMADORES["cnpj"]))).decode() == GOLDEN_CNPJ


def test_a_future_switch_date_also_builds_todays_document():
    """Deploying with the date already set must not move a single byte
    before it arrives."""
    assert etree.tostring(build_dps_xml(
        make_data(nt009_desde=VIRADA))).decode() == GOLDEN_SEM_TOMADOR


# --- each layout validates against its own official schema ------------------

@pytest.mark.parametrize("nbs", ["126019000", ""])
@pytest.mark.parametrize("quem", list(TOMADORES))
def test_older_layout_is_valid_under_its_schema(
        xsd_20260209, throwaway_cert, quem, nbs):
    doc = assinado(build_dps_xml(
        make_data(tomador=TOMADORES[quem], cod_nbs=nbs)), throwaway_cert)
    assert xsd_20260209.validate(doc), xsd_20260209.error_log


@pytest.mark.parametrize("nbs", ["126019000", ""])
@pytest.mark.parametrize("quem", list(TOMADORES))
def test_nt009_layout_is_valid_under_its_schema(
        xsd_nt009, throwaway_cert, quem, nbs):
    doc = assinado(build_dps_xml(make_data(
        tomador=TOMADORES[quem], cod_nbs=nbs,
        emissao=VIRADA, nt009_desde=VIRADA)), throwaway_cert)
    assert xsd_nt009.validate(doc), xsd_nt009.error_log


def test_the_older_layout_is_what_produção_restrita_rejects(xsd_nt009):
    """The E1235 NotaNaMao drew on 17/11, reproduced: SEFIN's complemento
    names the same element the schema does."""
    assert not xsd_nt009.validate(build_dps_xml(make_data()))
    assert "finNFSe" in xsd_nt009.error_log.last_error.message


def test_the_nt009_layout_is_rejected_by_produção_today(xsd_20260209):
    """Why the layout cannot be adopted early: the older schema refuses the
    very element NT 009 requires."""
    doc = build_dps_xml(make_data(nt009_desde=EMISSAO))
    assert not xsd_20260209.validate(doc)
    assert "finNFSe" in xsd_20260209.error_log.last_error.message


@pytest.mark.parametrize("quem", list(TOMADORES))
def test_nt009_without_inddest_is_what_produção_restrita_rejects(
        xsd_nt009, quem):
    """Since the produção restrita XSD of 24/11/2026, indDest is mandatory:
    the NT 009 document as built before 2026-12-07 fails there, for every
    tomador shape."""
    doc = build_dps_xml(make_data(tomador=TOMADORES[quem],
                                  nt009_desde=EMISSAO))
    ind = doc.find("n:infDPS/n:indDest", NS)
    ind.getparent().remove(ind)
    assert not xsd_nt009.validate(doc)
    assert "indDest" in xsd_nt009.error_log.last_error.message


def test_the_older_layout_never_carries_inddest():
    for t in TOMADORES.values():
        doc = build_dps_xml(make_data(tomador=t))
        assert doc.find(".//n:indDest", NS) is None


def test_nt009_shape():
    doc = build_dps_xml(make_data(nt009_desde=EMISSAO,
                                  tomador=TOMADORES["cpf"]))
    inf = doc.find("n:infDPS", NS)
    nomes = [etree.QName(e).localname for e in inf]
    assert nomes[nomes.index("tpEmit") + 1] == "finNFSe"
    assert inf.findtext("n:finNFSe", namespaces=NS) == "0"
    cserv = [etree.QName(e).localname
             for e in inf.find("n:serv/n:cServ", NS)]
    assert cserv == ["cTribNac", "cNBS", "xDescServ"]
    # indDest = 0 (operator, 2026-12-07), right before serv, and never a
    # `dest` group, which 0 forbids (E0908).
    assert nomes[nomes.index("serv") - 1] == "indDest"
    assert inf.findtext("n:indDest", namespaces=NS) == "0"
    assert inf.find("n:dest", NS) is None
    # xNome became optional in NT 009 and is still sent (§4.4b).
    assert inf.findtext("n:toma/n:xNome", namespaces=NS) == "FULANO DE TAL"
    # NT 009 also renames vDedRed to vAjusteBC; we emit neither.
    assert doc.find(".//n:vDedRed", NS) is None
    assert doc.find(".//n:vAjusteBC", NS) is None


# --- the switch is decided from dhEmi ---------------------------------------

def test_the_switch_is_inclusive_and_to_the_second():
    um_segundo = datetime.timedelta(seconds=1)
    assert leiaute_em(VIRADA, VIRADA - um_segundo) == LEIAUTE_ANTERIOR
    assert leiaute_em(VIRADA, VIRADA) == LEIAUTE_NT009
    assert leiaute_em(None, VIRADA) == LEIAUTE_ANTERIOR


def test_layout_and_dhemi_come_from_the_same_instant():
    um_segundo = datetime.timedelta(seconds=1)
    antes = build_dps_xml(make_data(emissao=VIRADA - um_segundo,
                                    nt009_desde=VIRADA))
    depois = build_dps_xml(make_data(emissao=VIRADA, nt009_desde=VIRADA))
    assert antes.find(".//n:finNFSe", NS) is None
    assert antes.findtext(".//n:dhEmi", namespaces=NS) == "2026-11-30T23:59:59-03:00"
    assert depois.findtext(".//n:finNFSe", namespaces=NS) == "0"
    assert depois.findtext(".//n:dhEmi", namespaces=NS) == "2026-12-01T00:00:00-03:00"


# --- the setting ------------------------------------------------------------

def test_parse_accepts_a_date_or_a_local_time():
    assert parse_leiaute_desde("") is None
    assert parse_leiaute_desde("  ") is None
    assert parse_leiaute_desde("2026-12-01") == VIRADA
    assert parse_leiaute_desde("2026-12-01T06:30") == VIRADA.replace(hour=6, minute=30)


@pytest.mark.parametrize("ruim", ["01/12/2026", "dezembro", "2026-13-01",
                                  "2026-12-01T00:00-03:00"])
def test_an_unreadable_switch_date_refuses_to_start(ruim):
    """Either fallback would emit in a layout nobody chose, and one of them
    is rejected by SEFIN on every sale. An offset is refused too: the value is
    local time, and a stray `Z` would move the switch by three hours."""
    with pytest.raises(SystemExit):
        parse_leiaute_desde(ruim)


@pytest.mark.parametrize("valor,esperado", [
    ("2026-12-01", VIRADA), ("", None)])
def test_config_reads_the_switch_date(tmp_path, monkeypatch, valor, esperado):
    from washfiscal.config import Config

    for k, v in {
        "WASHFISCAL_VENDPAGO_USERNAME": "u", "WASHFISCAL_VENDPAGO_PASSWORD": "p",
        "WASHFISCAL_PFX_PATH": "x.pfx", "WASHFISCAL_PFX_PASSWORD": "s",
        "WASHFISCAL_CNPJ": "12345678000195", "WASHFISCAL_COD_MUNICIPIO": "3205309",
        "WASHFISCAL_COD_TRIB_NACIONAL": "141001", "WASHFISCAL_ALIQUOTA_SN": "6",
        "WASHFISCAL_DATA_DIR": str(tmp_path),
        "WASHFISCAL_AMBIENTE": "producao", "WASHFISCAL_EMIT_SINCE": "2026-07-13",
        "WASHFISCAL_LEIAUTE_NT009_DESDE": valor,
    }.items():
        monkeypatch.setenv(k, v)
    cfg = Config.from_env(dotenv=tmp_path / "absent.env")
    assert cfg.leiaute_nt009_desde == esperado
    assert cfg.nt009_desde == esperado


def test_config_refuses_an_unreadable_switch_date(tmp_path, monkeypatch):
    from washfiscal.config import Config

    monkeypatch.setenv("WASHFISCAL_LEIAUTE_NT009_DESDE", "01/12/2026")
    with pytest.raises(SystemExit, match="LEIAUTE_NT009_DESDE"):
        Config.from_env(dotenv=tmp_path / "absent.env")


def test_produção_follows_the_setting_and_homologação_is_always_nt009(tmp_path):
    prod = make_cfg(tmp_path, ambiente="producao")
    assert prod.nt009_desde is None
    assert replace(prod, leiaute_nt009_desde=VIRADA).nt009_desde == VIRADA

    homolog = make_cfg(tmp_path, ambiente="homologacao")
    assert homolog.nt009_desde == NT009_PRODUCAO_RESTRITA_DESDE
    # The produção date is irrelevant there.
    assert replace(homolog, leiaute_nt009_desde=VIRADA).nt009_desde == \
        NT009_PRODUCAO_RESTRITA_DESDE


def test_dps_data_for_carries_the_switch(tmp_path):
    """The one assembly shared by `_emit` and the preview (§4.2)."""
    cfg = replace(make_cfg(tmp_path, ambiente="producao"),
                  leiaute_nt009_desde=VIRADA)
    assert dps_data_for(cfg, 1, None, "x", 1790).nt009_desde == VIRADA


# --- emission ---------------------------------------------------------------

def _enviado(emitter) -> bytes:
    return emitter.sefin.sent[-1]


def test_produção_emits_the_older_layout_until_the_switch(
        conn, tmp_path, throwaway_cert):
    cfg = replace(make_cfg(tmp_path, ambiente="producao"),
                  leiaute_nt009_desde=datetime.datetime(2099, 1, 1, tzinfo=TZ))
    emitter = Emitter(cfg, conn, throwaway_cert, FakeSefin())
    ledger.record(conn, wash(), excluded=False)
    emitter.emit_wash(ledger.pending_emission(conn)[0])
    assert b"finNFSe" not in _enviado(emitter)


def test_produção_emits_nt009_from_the_switch(conn, tmp_path, throwaway_cert):
    cfg = replace(make_cfg(tmp_path, ambiente="producao"),
                  leiaute_nt009_desde=datetime.datetime(2020, 1, 1, tzinfo=TZ))
    emitter = Emitter(cfg, conn, throwaway_cert, FakeSefin())
    ledger.record(conn, wash(), excluded=False)
    emitter.emit_wash(ledger.pending_emission(conn)[0])
    assert b"<finNFSe>0</finNFSe>" in _enviado(emitter)


E1235 = {"erros": [{"Codigo": "E1235", "Descricao": "Falha no esquema XML do "
                    "DF-e", "Complemento": "The element 'infDPS' has invalid "
                    "child element 'cLocEmi'. List of possible elements "
                    "expected: 'cMotivoEmisTI, finNFSe'."}]}


def test_a_schema_rejection_stays_rejected_and_says_why(
        conn, tmp_path, throwaway_cert, caplog):
    """E1235 is a verdict on our document, so it dead-letters (§4.2, the
    operator re-issues the sale by hand). What changes is that the log names
    the layout and the setting, so a switch day is diagnosable at a glance."""
    cfg = make_cfg(tmp_path, ambiente="producao")
    emitter = Emitter(cfg, conn, throwaway_cert, FailingSefin(400, E1235))
    ledger.record(conn, wash(), excluded=False)
    with caplog.at_level(logging.ERROR):
        invoice_id = emitter.emit_wash(ledger.pending_emission(conn)[0])

    inv = conn.execute("SELECT status FROM invoices WHERE id = ?",
                       (invoice_id,)).fetchone()
    assert inv["status"] == "rejected"
    assert len(ledger.undeclared(conn, cfg.ambiente)) == 1
    texto = caplog.text
    assert "E1235 (schema)" in texto
    assert "leiaute 20260209" in texto
    assert "WASHFISCAL_LEIAUTE_NT009_DESDE (now unset)" in texto


def test_other_rejections_do_not_blame_the_layout(
        conn, tmp_path, throwaway_cert, caplog):
    cfg = make_cfg(tmp_path, ambiente="producao")
    raw = {"erros": [{"Codigo": "E0300", "Descricao": "CNPJ inválido"}]}
    emitter = Emitter(cfg, conn, throwaway_cert, FailingSefin(400, raw))
    ledger.record(conn, wash(), excluded=False)
    with caplog.at_level(logging.ERROR):
        emitter.emit_wash(ledger.pending_emission(conn)[0])
    assert "E1235 (schema)" not in caplog.text


# --- status -----------------------------------------------------------------

def _health(cfg, conn) -> dict:
    return Runner.leiaute_health(SimpleNamespace(cfg=cfg, conn=conn))


def test_health_flags_produção_without_a_switch_date(tmp_path, conn):
    estado = _health(make_cfg(tmp_path, ambiente="producao"), conn)
    assert estado["ok"] is False
    assert estado["em_uso"] == LEIAUTE_ANTERIOR
    assert estado["nt009_desde"] is None
    assert "não definida" in estado["nota"]


def test_health_is_green_with_a_date_and_no_rejections(tmp_path, conn):
    cfg = replace(make_cfg(tmp_path, ambiente="producao"),
                  leiaute_nt009_desde=VIRADA)
    estado = _health(cfg, conn)
    assert estado["ok"] is True
    assert estado["nt009_desde"] == "2026-12-01T00:00:00-03:00"
    assert estado["rejeicoes_e1235_7d"] == 0


def test_health_reports_recent_schema_rejections(
        tmp_path, conn, throwaway_cert):
    cfg = replace(make_cfg(tmp_path, ambiente="producao"),
                  leiaute_nt009_desde=VIRADA)
    emitter = Emitter(cfg, conn, throwaway_cert, FailingSefin(400, E1235))
    ledger.record(conn, wash(), excluded=False)
    emitter.emit_wash(ledger.pending_emission(conn)[0])

    estado = _health(cfg, conn)
    assert estado["ok"] is False
    assert estado["rejeicoes_e1235_7d"] == 1
    assert "emitir à mão" in estado["nota"]


def test_health_in_homologação_needs_no_date(tmp_path, conn):
    estado = _health(make_cfg(tmp_path, ambiente="homologacao"), conn)
    assert estado["ok"] is True
    assert estado["em_uso"] == LEIAUTE_NT009


def test_health_never_raises(tmp_path):
    fechada = db.connect(tmp_path / "x.db")
    fechada.close()
    estado = _health(make_cfg(tmp_path, ambiente="producao"), fechada)
    assert estado["ok"] is False


# --- the preview ------------------------------------------------------------

def test_the_preview_shows_the_layout_and_the_switch(tmp_path):
    from washfiscal.admin import nota_preview

    cfg = replace(make_cfg(tmp_path, ambiente="producao"),
                  leiaute_nt009_desde=datetime.datetime(2099, 1, 1, tzinfo=TZ))
    html = nota_preview._config(cfg)
    assert "leiaute do DPS" in html
    assert "NT 009 a partir de 01/01/2099 00:00" in html

    sem = nota_preview._config(make_cfg(tmp_path, ambiente="producao"))
    assert "virada para a NT 009 não definida" in sem


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "test.db")


