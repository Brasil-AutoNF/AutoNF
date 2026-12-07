"""Build the DPS (Declaração de Prestação de Serviços) XML, layout v1.01.

Field order follows the national NFS-e schema (namespace
http://www.sped.fazenda.gov.br/nfse). Only the subset needed for a
Simples Nacional ME/EPP prestador with optional tomador is emitted.
"""

from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from lxml import etree

NFSE_NS = "http://www.sped.fazenda.gov.br/nfse"
DPS_VERSION = "1.01"
VER_APLIC = "GovAPI-0.1.0"
TZ = ZoneInfo("America/Sao_Paulo")

# The two DPS layouts SEFIN has accepted under DPS_VERSION 1.01. Produção kept
# the 09/02/2026 one after produção restrita moved to NT SE/CGNFS-e 009 (XSD of
# 20/10/2026), and no document is valid under both: NT 009 makes `finNFSe`
# mandatory and the older schema rejects it as an unexpected element. So the
# layout cannot be adopted early; it has to flip at the moment SEFIN does.
LEIAUTE_ANTERIOR = "20260209"
LEIAUTE_NT009 = "nt009"


def leiaute_em(nt009_desde: datetime | None, emissao: datetime) -> str:
    """Which layout a DPS issued at `emissao` must be built in.

    Decided from the very instant that becomes `dhEmi`, so the layout and the
    timestamp inside one document can never disagree. `None` means no switch
    date is known, which keeps the older layout.
    """
    if nt009_desde is not None and emissao >= nt009_desde:
        return LEIAUTE_NT009
    return LEIAUTE_ANTERIOR


@dataclass
class Tomador:
    """Service taker. Exactly one of cnpj/cpf must be set.

    `nome` must be the LEGAL name held by the Receita for that document, never
    a self-typed display name: xNome is mandatory in the schema (omitting it is
    rejected with E1235) and SEFIN copies it onto the NFS-e verbatim without
    ever consulting the registry — whatever we send is what the invoice says.
    """

    nome: str
    cnpj: str | None = None
    cpf: str | None = None


@dataclass
class DpsData:
    tp_amb: str  # 1 producao, 2 homologacao
    serie: str
    numero: int
    cnpj_prestador: str
    cod_municipio: str
    cod_trib_nacional: str
    descricao: str
    valor: str  # "1234.56"
    aliquota_sn: str  # pTotTribSN, percent ("6.00") — 0.00 would declare no tax
    cod_nbs: str = ""
    tomador: Tomador | None = None
    emissao: datetime | None = None

    # The fiscal profile. These six were literals inside `build_dps_xml` until
    # they became fields here, and the defaults are exactly the literals they
    # replaced — every existing caller builds a byte-identical document, which
    # is asserted in the tests. They are fields because they are what differs
    # between one tenant's accountant and another's (§4.4d); the values above
    # them are not, because `cod_municipio`, `cnpj_prestador` and `serie` are
    # concatenated into the DPS id (§4.3) and `numero` is reserved in `_emit`
    # (§4.2).
    #
    # `op_simp_nac` is declared rather than assumed, but only "3" is accepted:
    # everything else in this document — `pTotTribSN` instead of
    # indTotTrib/vTotTrib, the absent <tribFed> (§4.4c) — is the ME/EPP shape,
    # so a different regime is a different document, not a different constant.
    op_simp_nac: str = "3"            # Optante Simples Nacional ME/EPP
    reg_ap_trib_sn: str = "1"         # tributos federais e municipal pelo SN
    reg_esp_trib: str = "0"           # nenhum regime especial
    trib_issqn: str = "1"             # operação tributável
    tp_ret_issqn: str = "1"           # ISSQN não retido
    # Empty means "rendered where it is emitted", which is every laundromat we
    # have. Kept separate from `cod_municipio` because only the latter is in
    # the DPS id: this one can move without re-minting a single identifier.
    cod_municipio_prestacao: str = ""

    # When SEFIN starts requiring the NT 009 layout (`Config.nt009_desde`).
    # None keeps every document in the older layout, byte for byte.
    nt009_desde: datetime | None = None


def make_dps_id(cod_municipio: str, cnpj_prestador: str, serie: str,
                numero: int) -> str:
    """"DPS" + cLocEmi(7) + tipo inscrição(1: 2=CNPJ) + inscrição(14) + série(5) + número(15).

    Deterministic given the fiscal profile and the número — which is what lets
    disaster recovery enumerate every DPS ever emitted by walking números
    (core/dr.py) without any listing endpoint on the SEFIN side."""
    return (
        "DPS"
        + cod_municipio.zfill(7)
        + "2"
        + cnpj_prestador.zfill(14)
        + serie.zfill(5)
        + str(numero).zfill(15)
    )


def dps_id(data: DpsData) -> str:
    return make_dps_id(data.cod_municipio, data.cnpj_prestador, data.serie,
                       data.numero)


def build_dps_xml(data: DpsData) -> etree._Element:
    emissao = data.emissao or datetime.now(TZ)
    nt009 = leiaute_em(data.nt009_desde, emissao) == LEIAUTE_NT009

    def el(parent: etree._Element, tag: str, text: str | None = None) -> etree._Element:
        child = etree.SubElement(parent, f"{{{NFSE_NS}}}{tag}")
        if text is not None:
            child.text = text
        return child

    root = etree.Element(f"{{{NFSE_NS}}}DPS", versao=DPS_VERSION, nsmap={None: NFSE_NS})
    inf = etree.SubElement(root, f"{{{NFSE_NS}}}infDPS", Id=dps_id(data))

    el(inf, "tpAmb", data.tp_amb)
    el(inf, "dhEmi", emissao.isoformat(timespec="seconds"))
    el(inf, "verAplic", VER_APLIC)
    el(inf, "serie", data.serie)
    el(inf, "nDPS", str(data.numero))
    el(inf, "dCompet", emissao.strftime("%Y-%m-%d"))
    el(inf, "tpEmit", "1")  # emitted by the prestador
    if nt009:
        # 0 = NFS-e regular. Mandatory from NT 009, and the only value that
        # layout allows; the older schema has no such element.
        el(inf, "finNFSe", "0")
    el(inf, "cLocEmi", data.cod_municipio)

    prest = el(inf, "prest")
    el(prest, "CNPJ", data.cnpj_prestador)
    reg = el(prest, "regTrib")
    el(reg, "opSimpNac", data.op_simp_nac)
    el(reg, "regApTribSN", data.reg_ap_trib_sn)
    el(reg, "regEspTrib", data.reg_esp_trib)

    if data.tomador is not None:
        toma = el(inf, "toma")
        if data.tomador.cnpj:
            el(toma, "CNPJ", data.tomador.cnpj)
        elif data.tomador.cpf:
            el(toma, "CPF", data.tomador.cpf)
        else:
            raise ValueError("Tomador requires cnpj or cpf")
        el(toma, "xNome", data.tomador.nome)

    if nt009:
        # 0 = the one who receives the service is the buyer on the nota (or,
        # with no tomador, the anonymous buyer). Mandatory from the produção
        # restrita XSD of 24/11/2026, right before serv; 0 forbids the `dest`
        # group (E0908), 1 would require it (E0910). Operator, 2026-12-07.
        el(inf, "indDest", "0")

    serv = el(inf, "serv")
    loc = el(serv, "locPrest")
    el(loc, "cLocPrestacao", data.cod_municipio_prestacao or data.cod_municipio)
    cserv = el(serv, "cServ")
    el(cserv, "cTribNac", data.cod_trib_nacional)
    # NT 009 moved cNBS ahead of xDescServ; the older schema wants it after.
    if nt009 and data.cod_nbs:
        el(cserv, "cNBS", data.cod_nbs)
    el(cserv, "xDescServ", data.descricao)
    if not nt009 and data.cod_nbs:
        el(cserv, "cNBS", data.cod_nbs)

    valores = el(inf, "valores")
    vserv = el(valores, "vServPrest")
    el(vserv, "vServ", data.valor)
    trib = el(valores, "trib")
    tribmun = el(trib, "tribMun")
    el(tribmun, "tribISSQN", data.trib_issqn)
    el(tribmun, "tpRetISSQN", data.tp_ret_issqn)
    # No <tribFed> block: the accountant confirmed (2026-07-29) that a Simples
    # Nacional ME/EPP declares nothing there — see §4.4c. Do not add one.
    # For ME/EPP, indTotTrib is forbidden (rule E0712); the schema still
    # requires totTrib, so use the Simples Nacional percentage variant. This is
    # the "valor aproximado dos tributos" the NFS-e must disclose (Lei
    # 12.741/2012) — the prestador's own Simples alíquota, not zero.
    tottrib = el(trib, "totTrib")
    el(tottrib, "pTotTribSN", data.aliquota_sn)

    return root
