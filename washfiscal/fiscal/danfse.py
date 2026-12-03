"""The DANFSe, rendered from our own authorized NFS-e XML (NT 008/2026).

The ADN's DANFSe generation API was "sobrestada (suspensa)" on 03/08/2026 by
NT 008/2026 §1, which hands rendering to emitters. Measured on the day itself,
it answered 6 of 30 probes over an hour; the rest were HTTP 502. So the portal's
`/danfse/{chave}` stopped being a proxy for somebody else's PDF and became this.

**It renders the document, not a description of it.** Every field is read out of
the NFS-e XML the SEFIN authorized and we archived under `data/nfse/{chave}.xml`
— the same discipline `nota_preview` is held to, and for the same reason: a
DANFSe that agrees with the nota only by coincidence is worse than no DANFSe.
NT 008/2026 §2.1 says it outright: *"Não poderão ser impressas informações que
não constem do arquivo da NFS-e."* Nothing here reads `Config`, opens a
database or makes a network call — the only inputs are the XML and whether the
nota was later cancelled or substituted.

**Where the spec is followed to the millimetre**, because these are the parts a
municipality checks: A4 portrait single page (§2.2, §2.2.1), 20,40 cm of content
inside a 1 pt page border with 0,5 pt block rules (§2.2.3), block labels 7 pt
bold uppercase and field labels 6 pt bold (§2.4.1–2.4.2), the block order and
positions of Anexo I (§2.2.4), the QR code at X 17,48 cm / Y 1,67 cm sized at
least 1,52 cm encoding the national consultation URL plus the chave (§2.4.3),
the three-line legend under it, "NFS-e SEM VALIDADE JURÍDICA" in red for
`tpAmb=2` (§2.4.3), the suppression sentences for absent tomador/destinatário/
intermediário (§2.3.1, notas 2–4), the diagonal ≥50 pt grey watermark for a
cancelled or substituted nota (§2.5.1–2.5.2), the dash for an absent field
(nota 12) and the mandatory "Totais Aproximados dos Tributos" line (nota 10).

**Two deliberate departures, both stated rather than hidden.**

1. *HTML, not PDF.* The spec constrains the printed artefact — paper, margins,
   font sizes, one page — not the file that produces it. A PDF writer here
   would mean a headless browser or a new dependency shipped to every tenant's
   container, to gain nothing a browser's "print to PDF" does not already do
   from a page whose `@page` rules are the spec's own measurements.
2. *No canhoto.* Optional (§2.1.13, nota 11), and it is a signature line for
   handing paper to a person — which is not what a self-service laundromat's
   customer downloading their nota on a phone is doing.

**And one honest gap, which is the operator's to close, not ours** (§8.4).
Nota 10 fixes the wording "Federais: ...; Estaduais: ...; Municipais: ...", and
a Simples Nacional ME/EPP nota carries a single `pTotTribSN` — one aggregate
percentage, by design (§4.4c: it is the *whole* disclosure, which is why we
send no `<tribFed>`). Splitting one number three ways would be inventing a
disclosure the XML does not make. So the line states the aggregate and says
which regime it comes from, and the code below says so out loud rather than
letting a reader assume the three-way split was forgotten.

Descriptions for enumerated codes follow §4.4d's rule exactly: a code is
spelled out only where the description is *sourced*, and otherwise printed as
the digit the XML actually contains. A plausible-looking wrong description on a
fiscal document is the failure mode that section exists to prevent.
"""
from __future__ import annotations

import base64
import html
import re
from pathlib import Path

from lxml import etree

from . import chave_acesso

NFSE_NS = "http://www.sped.fazenda.gov.br/nfse"

# NT 008/2026 §2.4.3: the exact URL the QR code must encode. Byte-for-byte the
# official one — someone whose camera fails has to be able to type the same
# chave into the same page.
CONSULTA_PUBLICA = "https://www.nfse.gov.br/ConsultaPublica/?tpc=1&chave="

# §2.4.3: "no canto esquerdo, a logomarca da NFS-e". The official horizontal
# logo, downscaled to 480 px (4,00 cm at ~300 dpi is 472 px) so it is inlined
# rather than fetched — this page must print from a saved copy, and §4.9's
# "never probes" does not stop at the admin surface.
_LOGO = Path(__file__).with_name("nfse-logo.png")

# --- code tables -------------------------------------------------------------
#
# Only descriptions we can source. Everything we actually emit is here; a code
# we do not have wording for is printed as itself, which is both true and what
# the XML says. See §4.4d for why the alternative — a plausible description
# nobody checked — is the expensive kind of wrong on a document a municipality
# reads.

TP_EMIT = {"1": "Prestador"}                       # NT §2.4.5, "Ex.: Prestador"
C_STAT = {"100": "NFS-e gerada com sucesso"}       # the only one we archive
OP_SIMP_NAC = {
    "1": "Não Optante",                            # NT §2.4.5, "Ex.: Não Optante"
    "3": "Optante — Microempresa ou Empresa de Pequeno Porte (ME/EPP)",
}
REG_AP_TRIB_SN = {
    "1": "Tributos federais e municipal (ISSQN) apurados pelo Simples Nacional",
    "2": "Tributos federais pelo Simples Nacional e ISSQN por fora dele",
    "3": "Tributos federais e municipal apurados por fora do Simples Nacional",
}
REG_ESP_TRIB = {"0": "Nenhum"}
TRIB_ISSQN = {"1": "Operação tributável"}          # NT §2.4.5, "Ex.: Operação Tributável"
TP_RET_ISSQN = {"1": "Não Retido"}                 # NT §2.4.5, "Ex.: Não Retido"
TP_AMB = {"1": "Produção", "2": "Produção Restrita (Homologação)"}
AMB_GER = {"1": "Prefeitura", "2": "Sistema Nacional NFS-e"}

TRACO = "-"          # NT §2.4.5 nota 12: absent fields print a dash

NAO_IDENTIFICADO = {
    "toma": "TOMADOR/ADQUIRENTE DA OPERAÇÃO NÃO IDENTIFICADO NA NFS-e",
    "dest": "DESTINATÁRIO DA OPERAÇÃO NÃO IDENTIFICADO NA NFS-e",
    "interm": "INTERMEDIÁRIO DA OPERAÇÃO NÃO IDENTIFICADO NA NFS-e",
}


class DanfseIndisponivel(ValueError):
    """The XML is missing or unreadable, so there is nothing to render.

    Deliberately not a rendering with holes in it: §2.1 forbids printing what
    is not in the file, and a DANFSe assembled from half a document is the one
    outcome worse than sending the client to the national consultation.
    """


# --- reading the document ----------------------------------------------------

def _t(node, path: str) -> str:
    """Text at `path`, or "" — never None, so every caller can format it."""
    if node is None:
        return ""
    found = node.find(path, namespaces={None: NFSE_NS})
    return "" if found is None or found.text is None else found.text.strip()


def _desc(tabela: dict[str, str], codigo: str) -> str:
    """The sourced description, or the code itself. Never an invented one."""
    if not codigo:
        return TRACO
    return tabela.get(codigo, codigo)


def _cnpj_cpf(node) -> str:
    cnpj, cpf, nif = _t(node, "CNPJ"), _t(node, "CPF"), _t(node, "NIF")
    if cnpj and len(cnpj) == 14:
        return f"{cnpj[:2]}.{cnpj[2:5]}.{cnpj[5:8]}/{cnpj[8:12]}-{cnpj[12:]}"
    if cpf and len(cpf) == 11:
        return f"{cpf[:3]}.{cpf[3:6]}.{cpf[6:9]}-{cpf[9:]}"
    return cnpj or cpf or nif or TRACO


def _cep(valor: str) -> str:
    return (f"{valor[:2]}.{valor[2:5]}-{valor[5:]}"
            if len(valor) == 8 and valor.isdigit() else valor)


def _data_hora(iso: str) -> str:
    """`2026-07-12T20:10:09-03:00` → `12/07/2026 20:10:09` (NT §2.4.5)."""
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}:\d{2}:\d{2})", iso or "")
    return f"{m.group(3)}/{m.group(2)}/{m.group(1)} {m.group(4)}" if m else TRACO


def _data(iso: str) -> str:
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", iso or "")
    return f"{m.group(3)}/{m.group(2)}/{m.group(1)}" if m else TRACO


def _reais(valor: str) -> str:
    """`17.90` → `17,90`. The XML writes a point because the schema wants one;
    a document printed in Brazil writes a comma."""
    if not valor:
        return TRACO
    try:
        return f"{float(valor):,.2f}".replace(",", " ").replace(".", ",")
    except ValueError:
        return valor


def _pct(valor: str) -> str:
    if not valor:
        return TRACO
    try:
        return f"{float(valor):.2f}".replace(".", ",") + "%"
    except ValueError:
        return valor


def _endereco(node) -> str:
    """§2.4.5: "Concatenar todos os campos do endereço"."""
    partes = [_t(node, "xLgr"), _t(node, "nro"), _t(node, "xCpl"),
              _t(node, "xBairro")]
    return ", ".join(p for p in partes if p) or TRACO


def _qr_svg(chave: str) -> str:
    """The QR as inline SVG — no external request, no image file to lose.

    `segno` is already a dependency (the /cartaz poster, which uses the same
    call). Error correction M and a quiet zone of 2 modules: the spec fixes the
    printed size at 1,52 cm, so the margin has to come out of the drawing
    rather than out of the layout, and `omitsize` lets the CSS set that size in
    centimetres — the unit the spec is written in.
    """
    import segno
    return segno.make(CONSULTA_PUBLICA + chave, error="m").svg_inline(
        scale=1, border=2, omitsize=True)


def _logo_data_uri() -> str:
    dados = base64.b64encode(_LOGO.read_bytes()).decode("ascii")
    return f"data:image/png;base64,{dados}"


# --- the blocks --------------------------------------------------------------

def _campo(rotulo: str, valor: str, largura: int = 1, forte: bool = False,
           sombreado: bool = False) -> str:
    """One labelled cell. `largura` counts 5,09 cm columns (NT §2.4.5)."""
    classes = ["c", f"w{largura}"]
    if sombreado:
        classes.append("sombra")
    rot = (f'<div class="rot">{html.escape(rotulo)}</div>' if rotulo else "")
    val = f'<div class="val{" forte" if forte else ""}">{html.escape(valor)}</div>'
    return f'<div class="{" ".join(classes)}">{rot}{val}</div>'


def _titulo(texto: str, largura: int = 1) -> str:
    """A block title: 7 pt, bold, uppercase, shaded (§2.4.1, §2.2.3)."""
    return (f'<div class="c w{largura} sombra bloco">'
            f'{html.escape(texto)}</div>')


def _linha(*celulas: str) -> str:
    return f'<div class="linha">{"".join(celulas)}</div>'


def _pessoa(titulo: str, node, chave_ausente: str, *, com_im: bool = True,
            com_endereco: bool = True) -> str:
    """A prestador/tomador/destinatário/intermediário block.

    Absent collapses to the one sentence NT §2.3.1 and notas 2–4 prescribe,
    verbatim — not "não informado", not a blank block. Most of this
    deployment's notas go out sem tomador informado (§4.4b), so this is the
    common path, not the edge case.
    """
    if node is None:
        return _linha(_titulo(titulo, 1),
                      f'<div class="c w3"><div class="val">'
                      f'{html.escape(chave_ausente)}</div></div>')
    end = node.find("end", namespaces={None: NFSE_NS})
    nac = None if end is None else end.find("endNac",
                                            namespaces={None: NFSE_NS})
    cmun = _t(nac, "cMun")
    linhas = [_linha(
        _titulo(titulo, 1),
        _campo("CNPJ / CPF / NIF", _cnpj_cpf(node)),
        _campo("Indicador Municipal (Inscrição)",
               _t(node, "IM") or TRACO) if com_im else _campo("", TRACO),
        _campo("Telefone", _t(node, "fone") or TRACO),
    ), _linha(
        _campo("Nome / Nome Empresarial", _t(node, "xNome") or TRACO, 2),
        _campo("Município / Sigla UF",
               f"{cmun} / {_t(nac, 'UF')}" if cmun else TRACO),
        _campo("Código IBGE / CEP",
               f"{cmun} / {_cep(_t(nac, 'CEP'))}" if cmun else TRACO),
    )]
    if com_endereco:
        linhas.append(_linha(
            _campo("Endereço", _endereco(nac), 2),
            _campo("E-mail", _t(node, "email") or TRACO, 2),
        ))
    return "".join(linhas)


def _prestador(inf, dps) -> str:
    """Prestador, plus the two Simples Nacional rows that follow it (§2.1.3).

    The identity comes from `infNFSe/emit` — SEFIN's own copy of the Receita
    registration, which is what the printed document should carry — while the
    regime comes from the DPS we sent, because that is what was declared.
    """
    emit = inf.find("emit", namespaces={None: NFSE_NS})
    prest = dps.find("prest", namespaces={None: NFSE_NS})
    reg = None if prest is None else prest.find("regTrib",
                                                namespaces={None: NFSE_NS})
    nac = None if emit is None else emit.find("enderNac",
                                              namespaces={None: NFSE_NS})
    cmun = _t(nac, "cMun")
    return "".join([
        _linha(
            _titulo("PRESTADOR / FORNECEDOR", 1),
            _campo("CNPJ / CPF / NIF", _cnpj_cpf(emit)),
            _campo("Indicador Municipal (Inscrição)", _t(emit, "IM") or TRACO),
            _campo("Telefone", _t(emit, "fone") or TRACO),
        ),
        _linha(
            _campo("Nome / Nome Empresarial", _t(emit, "xNome") or TRACO, 2),
            _campo("Município / Sigla UF",
                   f"{_t(inf, 'xLocEmi')} / {_t(nac, 'UF')}"
                   if _t(inf, "xLocEmi") else TRACO),
            _campo("Código IBGE / CEP",
                   f"{cmun} / {_cep(_t(nac, 'CEP'))}" if cmun else TRACO),
        ),
        _linha(
            _campo("Endereço", _endereco(nac), 2),
            _campo("E-mail", _t(emit, "email") or TRACO, 2),
        ),
        _linha(
            _campo("Simples Nacional na Data de Competência",
                   _desc(OP_SIMP_NAC, _t(reg, "opSimpNac"))),
            _campo("Regime de Apuração Tributária pelo SN",
                   _desc(REG_AP_TRIB_SN, _t(reg, "regApTribSN")), 3),
        ),
    ])


def _servico(inf, dps) -> str:
    serv = dps.find("serv", namespaces={None: NFSE_NS})
    cserv = None if serv is None else serv.find("cServ",
                                                namespaces={None: NFSE_NS})
    loc = None if serv is None else serv.find("locPrest",
                                              namespaces={None: NFSE_NS})
    trib_mun = _t(inf, "xTribMun")
    # §2.4.5: "SE xTribMun <> '' ENTAO Descrição Municipal SENAO Descrição
    # Nacional" — the municipality's own wording wins over the national table.
    descricao_codigo = trib_mun or _t(inf, "xTribNac")
    return "".join([
        _linha(
            _titulo("SERVIÇO PRESTADO", 1),
            _campo("Código de Tributação Nacional / Municipal",
                   " / ".join(p for p in (_t(cserv, "cTribNac"),
                                          _t(cserv, "cTribMun")) if p)
                   or TRACO),
            _campo("Código da NBS", _t(cserv, "cNBS") or TRACO),
            _campo("Local da Prestação / Sigla UF / País",
                   _t(inf, "xLocPrestacao") or TRACO),
        ),
        # No label on this one — NT §2.4.5, "Obs.: Não há título (label) deste
        # campo no DANFSe".
        _linha(_campo("", descricao_codigo or TRACO, 4)),
        _linha(f'<div class="c w4 alto"><div class="rot">Descrição do '
               f'Serviço</div><div class="val">'
               f'{html.escape(_t(cserv, "xDescServ") or TRACO)}</div></div>'),
    ])


def _issqn(inf, dps) -> str:
    valores_dps = dps.find("valores", namespaces={None: NFSE_NS})
    trib = None if valores_dps is None else valores_dps.find(
        "trib", namespaces={None: NFSE_NS})
    mun = None if trib is None else trib.find("tribMun",
                                              namespaces={None: NFSE_NS})
    prest = dps.find("prest", namespaces={None: NFSE_NS})
    reg = None if prest is None else prest.find("regTrib",
                                                namespaces={None: NFSE_NS})
    valores = inf.find("valores", namespaces={None: NFSE_NS})
    return "".join([
        _linha(
            _titulo("TRIBUTAÇÃO MUNICIPAL (ISSQN)", 1),
            _campo("Tipo de Tributação do ISSQN",
                   _desc(TRIB_ISSQN, _t(mun, "tribISSQN"))),
            _campo("Município / Sigla UF / País da Incidência do ISSQN",
                   _t(inf, "xLocIncid") or TRACO, 2),
        ),
        _linha(
            _campo("Regime Especial de Tributação do ISSQN",
                   _desc(REG_ESP_TRIB, _t(reg, "regEspTrib"))),
            _campo("Tipo de Imunidade do ISSQN", TRACO),
            _campo("Suspensão da Exigibilidade do ISSQN", TRACO),
            _campo("Número Processo Suspensão", TRACO),
        ),
        _linha(
            _campo("BC ISSQN", _reais(_t(valores, "vBC"))),
            _campo("Alíquota Aplicada", _pct(_t(valores, "pAliqAplic"))),
            _campo("Retenção do ISSQN",
                   _desc(TP_RET_ISSQN, _t(mun, "tpRetISSQN"))),
            _campo("ISSQN Apurado", _reais(_t(valores, "vISSQN"))),
        ),
    ])


def _federal(dps) -> str:
    """§2.1.9. Every field is a dash on our notas, and that is correct.

    A Simples Nacional ME/EPP nota carries no `<tribFed>` at all — settled with
    the accountant on 2026-07-29 and recorded in §4.4c, after a build that added
    one was reverted. Nota 12 says an absent field prints a dash, so this block
    is a row of dashes on purpose: it is the document stating that nothing was
    withheld, not a rendering that failed to find something.
    """
    trib = dps.find("valores/trib/tribFed", namespaces={None: NFSE_NS})
    return "".join([
        _linha(
            _titulo("TRIBUTAÇÃO FEDERAL (EXCETO CBS)", 1),
            _campo("IRRF", _reais(_t(trib, "vRetIRRF"))),
            _campo("Contribuição Previdenciária - Retida",
                   _reais(_t(trib, "vRetCP"))),
            _campo("Contribuições Sociais - Retidas",
                   _reais(_t(trib, "vRetCSLL"))),
        ),
        _linha(
            _campo("PIS - Débito Apuração Própria", TRACO),
            _campo("COFINS - Débito Apuração Própria", TRACO),
            _campo("Descrição Contrib. Sociais - Retidas", TRACO, 2),
        ),
    ])


def _totais(inf, dps) -> str:
    valores = inf.find("valores", namespaces={None: NFSE_NS})
    vserv = dps.find("valores/vServPrest", namespaces={None: NFSE_NS})
    return "".join([
        _linha(
            _titulo("VALOR TOTAL DA NFS-E", 1),
            _campo("Valor da Operação / Serviço", _reais(_t(vserv, "vServ")),
                   forte=True),
            _campo("Desconto Incondicionado", TRACO),
            _campo("Desconto Condicionado", TRACO),
        ),
        _linha(
            _campo("Total das Retenções (ISSQN / Federais)",
                   _reais(_t(valores, "vTotalRet"))),
            _campo("VALOR LÍQUIDO DA NFS-e", _reais(_t(valores, "vLiq")),
                   forte=True),
            _campo("Total do IBS/CBS", TRACO),
            _campo("VALOR LÍQUIDO DA NFS-e + IBS/CBS",
                   _reais(_t(valores, "vLiq")), forte=True, sombreado=True),
        ),
    ])


def linha_tributos(dps) -> str:
    """The Lei 12.741/2012 line — mandatory, fixed wording (NT nota 10).

    The prescribed sentence splits the burden three ways. A Simples Nacional
    ME/EPP nota states one aggregate percentage and nothing else, deliberately
    (§4.4c — `pTotTribSN` *is* the whole disclosure, which is why we send no
    `<tribFed>`). Dividing that number into three would be printing a
    disclosure the XML does not make, so the aggregate is stated and named. If
    the operator's accountant wants the three-way split, it has to start in the
    DPS, not here.
    """
    tot = dps.find("valores/trib/totTrib", namespaces={None: NFSE_NS})
    sn = _t(tot, "pTotTribSN")
    if sn:
        return ("Totais Aproximados dos Tributos cfe. Lei nº 12.741/2012: "
                f"{_pct(sn)} (Simples Nacional — percentual único apurado "
                "sobre o valor do serviço)")
    fed, est, mun = (_t(tot, "pTotTribFed"), _t(tot, "pTotTribEst"),
                     _t(tot, "pTotTribMun"))
    if fed or est or mun:
        return ("Totais Aproximados dos Tributos cfe. Lei nº 12.741/2012: "
                f"Federais: {_pct(fed)}; Estaduais: {_pct(est)}; "
                f"Municipais: {_pct(mun)}")
    return ("Totais Aproximados dos Tributos cfe. Lei nº 12.741/2012: "
            "não informados na NFS-e")


def _complementares(dps) -> str:
    serv = dps.find("serv", namespaces={None: NFSE_NS})
    info = None if serv is None else serv.find("infoCompl",
                                               namespaces={None: NFSE_NS})
    partes = []
    if _t(info, "xInfComp"):
        partes.append("Inf. Cont.: " + _t(info, "xInfComp"))
    substituida = _t(dps, "subst/chSubstda")
    if substituida:
        partes.append("NFS-e Subst.: " + substituida)
    # Nota 10: this one is fixed and always present, whatever else is.
    partes.append(linha_tributos(dps))
    return _linha(
        f'<div class="c w4 compl"><div class="rot">INFORMAÇÕES '
        f'COMPLEMENTARES</div><div class="val">'
        f'{html.escape(" | ".join(partes))}</div></div>')


# --- the page ----------------------------------------------------------------

# The sheet is a fixed 20,4 cm wide because NT 008/2026 measures it in
# centimetres, and 20,4 cm is 771 CSS px — nearly twice a phone's viewport. With
# `width=device-width` the browser laid that out at 1:1 and left the client
# pinching and scrolling sideways through a fiscal document. Declaring the sheet
# width as the viewport instead makes the phone fit the whole page to the screen,
# which is exactly what it does with a PDF: no horizontal scroll, the full
# document visible, pinch to read the 7 pt fields. Desktop browsers ignore the
# tag entirely, and @media print never sees it — the printed artefact the spec
# actually constrains is untouched (§6, "the spec constrains the printed
# artefact ... not the file that produces it").
#
# 20,4 cm ÷ 2,54 cm/in × 96 px/in = 771 px, plus the 1 pt border and a little
# air so the sheet does not touch the screen edge.
VIEWPORT = '<meta name="viewport" content="width=780">'

CSS = """
@page { size: A4 portrait; margin: 0.2cm; }
* { box-sizing: border-box; }
body { margin: 0; background: #f2f3f5;
  font-family: "Microsoft Sans Serif", "Liberation Sans", Arial, sans-serif;
  color: #000; }
.folha { width: 20.4cm; margin: 0.6cm auto; background: #fff;
  border: 1pt solid #000; position: relative; overflow: hidden; }
@media print {
  body { background: #fff; }
  .folha { margin: 0; width: auto; }
}
.linha { display: flex; }
.c { border-top: 0.5pt solid #000; border-left: 0.5pt solid #000;
  padding: 0.03cm 0.08cm; min-height: 0.63cm; overflow: hidden; }
.c:last-child { border-right: 0; }
.w1 { width: 25%; } .w2 { width: 50%; } .w3 { width: 75%; } .w4 { width: 100%; }
/* The identification block is 15,30cm wide beside the 5,09cm QR column, and
   the spec puts three 5,09cm fields across it — thirds of this container, not
   quarters of the page (NT 008/2026 §2.4.5). */
.chave .campos .w1 { width: 33.333%; }
.chave .campos .w2 { width: 66.666%; }
.rot { font-family: Arial, "Liberation Sans", sans-serif; font-size: 6pt;
  font-weight: bold; line-height: 1.15; }
.val { font-size: 7pt; line-height: 1.2; overflow-wrap: anywhere; }
.val.forte { font-weight: bold; }
.sombra { background: #f2f2f2; }
.bloco { font-family: Arial, "Liberation Sans", sans-serif; font-size: 7pt;
  font-weight: bold; text-transform: uppercase; display: flex;
  align-items: center; }
.alto { min-height: 2.2cm; }
.compl { min-height: 1.6cm; }
.cabeca { display: flex; align-items: stretch; min-height: 1.16cm; }
.cabeca .logo { width: 5.1cm; display: flex; align-items: center;
  padding: 0.1cm 0.2cm; }
.cabeca .logo img { width: 4cm; height: auto; }
.cabeca .titulo { flex: 1; text-align: center; padding: 0.12cm 0;
  font-family: Arial, "Liberation Sans", sans-serif; font-size: 9pt;
  font-weight: bold; line-height: 1.25; }
.cabeca .amb { width: 5.09cm; padding: 0.1cm 0.15cm; font-size: 6pt;
  line-height: 1.3; border-left: 0.5pt solid #000; }
.cabeca .amb .mun { font-size: 8pt; }
.sem-valor { color: #e60000; font-family: Arial, "Liberation Sans", sans-serif;
  font-size: 9pt; font-weight: bold; }
.chave { display: flex; }
.chave .campos { width: 15.3cm; }
.chave .qr { width: 5.1cm; border-top: 0.5pt solid #000;
  border-left: 0.5pt solid #000; padding: 0.1cm; text-align: center; }
.chave .qr svg { width: 1.52cm; height: 1.52cm; }
.chave .qr p { margin: 0.08cm 0 0; font-size: 6pt; line-height: 1.25; }
.chave .campos .rot { font-size: 7pt; text-transform: uppercase; }
.marca { position: absolute; top: 45%; left: 0; width: 100%;
  transform: rotate(-30deg); text-align: center; font-family: Arial, sans-serif;
  font-size: 60pt; color: rgba(0,0,0,0.35); pointer-events: none;
  letter-spacing: 0.1em; }
.aviso-tela { width: 20.4cm; margin: 0.6cm auto 0; font-size: 8pt;
  color: #444; }
@media print { .aviso-tela { display: none; } }
"""


def render(xml: bytes, situacao: str = "") -> str:
    """The DANFSe for one authorized NFS-e, as a print-ready HTML page.

    `situacao` is `"cancelada"` or `"substituida"` when the ledger has an event
    for this chave (§4.6) — the watermark NT §2.5.1–2.5.2 requires. It is a
    parameter rather than something read here because the *nota* does not know:
    a cancellation is a later act recorded against it, and the archived XML is
    the document as authorized.
    """
    try:
        root = etree.fromstring(xml)
    except Exception as exc:
        raise DanfseIndisponivel(f"NFS-e XML não pôde ser lido: {exc}") from exc
    inf = root.find(f"{{{NFSE_NS}}}infNFSe")
    if inf is None:
        raise DanfseIndisponivel("XML sem bloco infNFSe")
    dps = inf.find(f"{{{NFSE_NS}}}DPS/{{{NFSE_NS}}}infDPS")
    if dps is None:
        raise DanfseIndisponivel("XML sem a DPS que originou a nota")

    # "Informar o id da NFS-e sem o prefixo 'NFS'" (§2.4.5).
    chave = (inf.get("Id") or "").removeprefix("NFS")
    if not chave_acesso.valida(chave):
        raise DanfseIndisponivel(f"chave de acesso inesperada: {chave!r}")

    tp_amb = _t(dps, "tpAmb")
    sem_valor = ('<div class="sem-valor">NFS-e SEM VALIDADE JURÍDICA</div>'
                 if tp_amb == "2" else "")
    marca = (f'<div class="marca">{html.escape(situacao.upper())}</div>'
             if situacao else "")

    toma = dps.find("toma", namespaces={None: NFSE_NS})
    interm = dps.find("interm", namespaces={None: NFSE_NS})

    corpo = "".join([
        f"""<div class="cabeca">
<div class="logo"><img src="{_logo_data_uri()}" alt="NFS-e"></div>
<div class="titulo">DANFSe v2.0<br>Documento Auxiliar da NFS-e{sem_valor}</div>
<div class="amb">
<div class="mun">Município: {html.escape(_t(inf, "xLocEmi") or TRACO)}</div>
<div>Ambiente Gerador: {html.escape(_desc(AMB_GER, _t(inf, "ambGer")))}</div>
<div>Tipo de Ambiente: {html.escape(_desc(TP_AMB, tp_amb))}</div>
</div></div>""",
        f"""<div class="chave"><div class="campos">
{_linha(_campo("CHAVE DE ACESSO DA NFS-E", chave, 4))}
{_linha(
    _campo("NÚMERO DA NFS-E", _t(inf, "nNFSe") or TRACO),
    _campo("COMPETÊNCIA DA NFS-E", _data(_t(dps, "dCompet"))),
    _campo("DATA E HORA DA EMISSÃO DA NFS-E", _data_hora(_t(inf, "dhProc"))),
)}
{_linha(
    _campo("NÚMERO DA DPS", _t(dps, "nDPS") or TRACO),
    _campo("SÉRIE DA DPS", _t(dps, "serie") or TRACO),
    _campo("DATA E HORA DA EMISSÃO DA DPS", _data_hora(_t(dps, "dhEmi"))),
)}
{_linha(
    _campo("EMITENTE DA NFS-E", _desc(TP_EMIT, _t(dps, "tpEmit")),
           sombreado=True),
    _campo("SITUAÇÃO DA NFS-E",
           situacao.capitalize() if situacao
           else _desc(C_STAT, _t(inf, "cStat"))),
    _campo("FINALIDADE", TRACO),
)}
</div>
<div class="qr">{_qr_svg(chave)}
<p>A autenticidade desta NFS-e pode ser verificada pela leitura deste código QR
ou pela consulta da chave de acesso no portal nacional da NFS-e</p></div></div>""",
        _prestador(inf, dps),
        _pessoa("TOMADOR / ADQUIRENTE", toma, NAO_IDENTIFICADO["toma"]),
        # We emit no IBS/CBS block, so there is never a separate destinatário —
        # the sentence NT nota 2 prescribes is the whole block.
        _linha(_titulo("DESTINATÁRIO DA OPERAÇÃO", 1),
               f'<div class="c w3"><div class="val">'
               f'{html.escape(NAO_IDENTIFICADO["dest"])}</div></div>'),
        _pessoa("INTERMEDIÁRIO DA OPERAÇÃO", interm,
                NAO_IDENTIFICADO["interm"]),
        _servico(inf, dps),
        _issqn(inf, dps),
        _federal(dps),
        _linha(_titulo("TRIBUTAÇÃO IBS / CBS", 1),
               _campo("CST / cClassTrib", TRACO),
               _campo("Indicador de Operação / Código IBGE Incidência / "
                      "Município Incidência / Sigla UF", TRACO, 2)),
        _totais(inf, dps),
        _complementares(dps),
    ])

    return f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
{VIEWPORT}
<title>DANFSe {html.escape(_t(inf, "nNFSe"))} — NFS-e {html.escape(chave)}</title>
<style>{CSS}</style></head><body>
<div class="folha">{marca}{corpo}</div>
<p class="aviso-tela">Documento Auxiliar da NFS-e. Para guardar em PDF, use a
impressão do navegador (Ctrl+P) e escolha “Salvar como PDF” — a página já está
formatada em A4.</p>
</body></html>"""


def render_arquivo(path: Path, situacao: str = "") -> str:
    """Same, from the archived XML. Raises `DanfseIndisponivel` if it is gone —
    the DR rebuild refetches these, so a missing file is recoverable, and a
    partial render never is."""
    try:
        return render(path.read_bytes(), situacao)
    except OSError as exc:
        raise DanfseIndisponivel(f"NFS-e não arquivada: {path.name}") from exc
