"""Our own DANFSe (NT 008/2026): what it must print, what it must never print,
and what it must refuse to print at all."""
from __future__ import annotations

import re

from pathlib import Path
from xml.sax.saxutils import escape

import pytest

from washfiscal.fiscal import danfse

# A real authorized NFS-e as SEFIN returned it, trimmed to the elements the
# renderer reads. Built here rather than loaded from data/nfse so these tests
# describe the document instead of one particular Tuesday at one shop.
NS = 'xmlns="http://www.sped.fazenda.gov.br/nfse"'
CHAVE = "32053092212345678000195000000000007126078915467549"


def nfse(*, tp_amb="1", cpf="", nome="", desc="Lavagem em 2026-07-12",
         p_tot="6.00", chave=CHAVE) -> bytes:
    toma = (f"<toma><CPF>{cpf}</CPF><xNome>{nome}</xNome></toma>"
            if cpf else "")
    # Escaped on the way in, as SEFIN's own response is: the description is
    # operator-set text and the whole point of the test below is what happens
    # to it on the way back OUT.
    desc = escape(desc)
    return f"""<?xml version="1.0" encoding="utf-8"?>
<NFSe versao="1.01" {NS}>
<infNFSe Id="NFS{chave}">
<xLocEmi>Vitória</xLocEmi><xLocPrestacao>Vitória</xLocPrestacao>
<nNFSe>71</nNFSe><cLocIncid>3205309</cLocIncid><xLocIncid>Vitória</xLocIncid>
<xTribNac>Tinturaria e lavanderia.</xTribNac>
<xNBS>Servicos de lavanderia</xNBS>
<ambGer>2</ambGer><tpEmis>1</tpEmis><procEmi>1</procEmi><cStat>100</cStat>
<dhProc>2026-07-12T20:10:09-03:00</dhProc><nDFSe>1997</nDFSe>
<emit><CNPJ>12345678000195</CNPJ><xNome>LAVANDERIA EXEMPLO LTDA</xNome>
<enderNac><xLgr>RUA DAS FLORES</xLgr><nro>815</nro>
<xBairro>CENTRO</xBairro><cMun>3205309</cMun><UF>ES</UF>
<CEP>29000000</CEP></enderNac><fone>2733330000</fone>
<email>DONO@EX.COM</email></emit>
<valores><vLiq>17.90</vLiq><vBC>17.90</vBC><vISSQN>0.00</vISSQN>
<vTotalRet>0.00</vTotalRet><pAliqAplic>2.00</pAliqAplic></valores>
<DPS {NS} versao="1.01">
<infDPS Id="DPS320530921234567800019500001000000000000080">
<tpAmb>{tp_amb}</tpAmb><dhEmi>2026-07-12T20:10:08-03:00</dhEmi>
<serie>1</serie><nDPS>80</nDPS><dCompet>2026-07-12</dCompet><tpEmit>1</tpEmit>
<cLocEmi>3205309</cLocEmi>
<prest><CNPJ>12345678000195</CNPJ><regTrib><opSimpNac>3</opSimpNac>
<regApTribSN>1</regApTribSN><regEspTrib>0</regEspTrib></regTrib></prest>
{toma}
<serv><locPrest><cLocPrestacao>3205309</cLocPrestacao></locPrest>
<cServ><cTribNac>141001</cTribNac><xDescServ>{desc}</xDescServ>
<cNBS>126019000</cNBS></cServ></serv>
<valores><vServPrest><vServ>17.90</vServ></vServPrest>
<trib><tribMun><tribISSQN>1</tribISSQN><tpRetISSQN>1</tpRetISSQN></tribMun>
<totTrib><pTotTribSN>{p_tot}</pTotTribSN></totTrib></trib></valores>
</infDPS></DPS></infNFSe></NFSe>""".encode()


# --- what the spec makes mandatory ------------------------------------------

def test_the_qr_encodes_the_official_consultation_url_and_the_chave():
    """§2.4.3. Someone whose camera fails has to be able to type the same chave
    into the same page, so this URL is byte-for-byte the official one."""
    assert danfse.CONSULTA_PUBLICA == (
        "https://www.nfse.gov.br/ConsultaPublica/?tpc=1&chave=")
    pagina = danfse.render(nfse())
    assert "<svg" in pagina                      # inline, no external request
    assert CHAVE in pagina


def test_homologacao_says_so_in_red_and_producao_does_not():
    """§2.4.3: a test-environment nota must carry "NFS-e SEM VALIDADE
    JURÍDICA". Getting this backwards hands somebody a document that looks
    real and is not."""
    assert "SEM VALIDADE JURÍDICA" in danfse.render(nfse(tp_amb="2"))
    assert "SEM VALIDADE JURÍDICA" not in danfse.render(nfse(tp_amb="1"))


def test_an_absent_tomador_prints_the_prescribed_sentence():
    """§2.3.1 and nota 2 fix this wording. Most of this deployment's notas go
    out sem tomador informado (§4.4b), so it is the common path — and a blank
    block would read as a rendering that lost something."""
    pagina = danfse.render(nfse())
    assert "TOMADOR/ADQUIRENTE DA OPERAÇÃO NÃO IDENTIFICADO NA NFS-e" in pagina
    assert "DESTINATÁRIO DA OPERAÇÃO NÃO IDENTIFICADO NA NFS-e" in pagina
    assert "INTERMEDIÁRIO DA OPERAÇÃO NÃO IDENTIFICADO NA NFS-e" in pagina


def test_an_identified_tomador_is_printed_and_the_sentence_is_not():
    pagina = danfse.render(nfse(cpf="12345678909", nome="FULANO DE TAL"))
    assert "123.456.789-09" in pagina
    assert "FULANO DE TAL" in pagina
    assert "TOMADOR/ADQUIRENTE DA OPERAÇÃO NÃO IDENTIFICADO" not in pagina


def test_the_lei_12741_line_is_always_there():
    """Nota 10 makes it mandatory, whatever else the nota carries."""
    assert "Lei nº 12.741/2012" in danfse.render(nfse())


def test_the_simples_aggregate_is_stated_as_one_number_and_named():
    """The prescribed sentence splits the burden three ways; a Simples Nacional
    ME/EPP nota carries one aggregate and nothing else (§4.4c). Dividing it into
    three would be printing a disclosure the XML does not make."""
    linha = danfse.linha_tributos(_dps(nfse(p_tot="6.00")))
    assert "6,00%" in linha
    assert "Simples Nacional" in linha
    assert "Federais:" not in linha


def test_a_watermark_marks_a_cancelled_nota():
    """§2.5.1. The nota is still served — the client who paid needs to see that
    it was voided, which is exactly what the watermark says."""
    assert "CANCELADA" in danfse.render(nfse(), "cancelada")
    assert "SUBSTITUÍDA" in danfse.render(nfse(), "substituída")
    assert "CANCELADA" not in danfse.render(nfse())


def test_the_page_is_a4_portrait_and_self_contained():
    """§2.2.1, and the reason the logo is inlined: this has to keep printing
    from a copy the client saved."""
    pagina = danfse.render(nfse())
    assert "size: A4 portrait" in pagina
    assert "data:image/png;base64," in pagina
    assert "http://" not in pagina.replace("http://www.sped.fazenda.gov.br", "")


def test_a_phone_fits_the_whole_sheet_instead_of_scrolling_sideways():
    """The sheet is 20,4 cm wide because the spec measures paper, but a phone
    laid that out at 1:1 and made the client pinch through a fiscal document.
    The viewport declares the sheet's own width so the browser fits the page to
    the screen, PDF-style. The number must stay >= the sheet, or the fix
    silently stops working the day the sheet changes."""
    pagina = danfse.render(nfse())
    assert 'name="viewport"' in pagina
    assert "device-width" not in pagina

    largura = int(re.search(r'name="viewport" content="width=(\d+)"', pagina).group(1))
    sheet_cm = float(re.search(r"\.folha \{ width: ([\d.]+)cm", danfse.CSS).group(1))
    assert largura >= sheet_cm / 2.54 * 96

    # And the artefact the spec actually constrains is untouched: the viewport
    # is a screen-only hint, invisible to @media print.
    assert "size: A4 portrait" in pagina
    assert "@media print" in pagina


# --- what it must never do ---------------------------------------------------

def test_it_never_reaches_the_network(monkeypatch):
    """§2.1 says the DANFSe may print only what is in the NFS-e file, and §4.9
    says our surfaces do not probe. Both come to the same thing here: this
    renderer's only input is the XML."""
    import socket
    monkeypatch.setattr(socket, "socket", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("the DANFSe renderer must not open a socket")))
    assert danfse.render(nfse())


def test_an_unsourced_code_is_printed_as_itself_not_invented():
    """§4.4d's rule, on a document a municipality reads. A plausible-looking
    wrong description is authorized just as happily as a right one."""
    assert danfse._desc(danfse.TRIB_ISSQN, "1") == "Operação tributável"
    assert danfse._desc(danfse.TRIB_ISSQN, "3") == "3"
    assert danfse._desc(danfse.TRIB_ISSQN, "") == danfse.TRACO


def test_a_broken_xml_refuses_rather_than_rendering_holes():
    """A DANFSe assembled from half a document is the one outcome worse than
    sending the client to the national consultation."""
    for ruim in (b"", b"nao e xml", b"<NFSe/>"):
        with pytest.raises(danfse.DanfseIndisponivel):
            danfse.render(ruim)


def test_a_chave_that_is_not_fifty_digits_is_refused():
    """The chave is the whole identity of the document and it is printed, put
    in the QR and typed into nfse.gov.br by hand. A wrong one is a client who
    cannot find their own nota."""
    with pytest.raises(danfse.DanfseIndisponivel):
        danfse.render(nfse(chave="123"))


def test_a_missing_archive_refuses_by_name(tmp_path):
    with pytest.raises(danfse.DanfseIndisponivel):
        danfse.render_arquivo(tmp_path / "nao-existe.xml")


def test_the_description_is_escaped_not_injected():
    """xDescServ is operator-set text (§4.4d) that SEFIN copies verbatim, so it
    reaches this page unfiltered from the far end of a form."""
    pagina = danfse.render(nfse(desc="<script>alert(1)</script>"))
    assert "<script>alert(1)</script>" not in pagina
    assert "&lt;script&gt;" in pagina


# --- the values are the nota's -----------------------------------------------

def test_the_money_is_the_notas_money_in_brazilian_notation():
    pagina = danfse.render(nfse())
    assert "17,90" in pagina
    assert "17.90" not in pagina.replace('<?xml version="1.0"', "")


def test_identification_comes_from_the_document():
    pagina = danfse.render(nfse())
    for esperado in ("12.345.678/0001-95", "LAVANDERIA EXEMPLO LTDA",
                     "12/07/2026 20:10:09",       # dhProc, DD/MM/AAAA hh:mm:ss
                     "12/07/2026",                # dCompet
                     "141001", "126019000", "Tinturaria e lavanderia."):
        assert esperado in pagina, esperado


def test_the_real_archived_notas_all_render():
    """Against every NFS-e this deployment has actually archived. A renderer
    that works on a fixture and not on the ledger is not a renderer."""
    arquivos = sorted(Path("data/nfse").glob("*.xml"))
    if not arquivos:
        pytest.skip("no archived NFS-e in this working copy")
    for caminho in arquivos[:40]:
        pagina = danfse.render_arquivo(caminho)
        assert "Documento Auxiliar da NFS-e" in pagina
        assert caminho.stem in pagina


def _dps(xml: bytes):
    from lxml import etree
    root = etree.fromstring(xml)
    return root.find(f"{{{danfse.NFSE_NS}}}infNFSe/{{{danfse.NFSE_NS}}}DPS/"
                     f"{{{danfse.NFSE_NS}}}infDPS")
