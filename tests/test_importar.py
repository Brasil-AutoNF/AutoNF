""""Preencher a partir de uma nota" (`admin/importar.py`, `docs/onboarding.md` §5).

A new tenant must supply a código de tributação nacional, a regime de apuração
and a município da prestação before one nota can go out, and none of it is
knowledge a laundromat owner has. All of it is already stated on a nota their
accountant issued for them. This reads that nota.

Most of this file is must-NOTs, because a bootstrap is the one place a single
wrong value gets copied into a deployment nobody is watching:

- it must not copy `<tribFed>`, which the Emissor Web emits and we deliberately
  do not send;
- it must not apply an alíquota, least of all a 0,00 one;
- it must not seed a DPS número;
- it must not accept a nota belonging to another CNPJ or another município;
- it must not write anything at all.
"""
from __future__ import annotations

import gzip
from base64 import b64encode

import pytest

from washfiscal.admin import importar

from .test_core import make_cfg

CHAVE = "3" * 50


def nota_xml(*, cnpj="12345678000195", municipio="3205309",
             ctrib="141001", nbs="115011000", municipio_prest="3205309",
             regime="1", aliquota="6.00", numero="45", serie="70000",
             tribfed=True) -> bytes:
    """A nota shaped like the one the probe actually fetched.

    `tribFed` is on by default because the real document has it: the Emissor
    Nacional's web form emits `piscofins` and **we send none** (accountant,
    2026-07-29; `9ba000c` reverted a build that added it). A parser that copied
    the fetched document's tax blocks would put it back, sourced from a nota
    rather than from a decision.
    """
    fed = ("<tribFed><piscofins><CST>00</CST>"
           "<tpRetPisCofins>0</tpRetPisCofins></piscofins></tribFed>"
           if tribfed else "")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<NFSe xmlns="http://www.sped.fazenda.gov.br/nfse">
  <infNFSe Id="NFS{CHAVE}">
    <dhProc>2026-08-10T10:26:00-03:00</dhProc>
    <DPS><infDPS Id="DPS123">
      <tpAmb>1</tpAmb>
      <dhEmi>2026-08-10T10:20:00-03:00</dhEmi>
      <serie>{serie}</serie>
      <nDPS>{numero}</nDPS>
      <dCompet>2026-08-10</dCompet>
      <cLocEmi>{municipio}</cLocEmi>
      <prest><CNPJ>{cnpj}</CNPJ></prest>
      <regTrib><regApTribSN>{regime}</regApTribSN></regTrib>
      <serv>
        <locPrest><cLocPrestacao>{municipio_prest}</cLocPrestacao></locPrest>
        <cServ><cTribNac>{ctrib}</cTribNac><cNBS>{nbs}</cNBS></cServ>
        <xDescServ>Lavagem de roupas em 10/08/2026</xDescServ>
      </serv>
      <valores>
        <vServPrest><vServ>25.00</vServ></vServPrest>
        <trib>{fed}<totTrib><pTotTribSN>{aliquota}</pTotTribSN></totTrib></trib>
      </valores>
    </infDPS></DPS>
  </infNFSe>
</NFSe>""".encode("utf-8")


@pytest.fixture
def cfg(tmp_path):
    """With an A1 file present, because that is the state this step runs in.

    Only presence matters to the renderer (`_tem_certificado`); the bytes are
    never opened there. The tests that care about its *absence* ask for
    `cfg_sem_cert`."""
    c = make_cfg(tmp_path)
    c.pfx_path.parent.mkdir(parents=True, exist_ok=True)
    c.pfx_path.write_bytes(b"nao-e-um-pfx-de-verdade")
    return c


@pytest.fixture
def cfg_sem_cert(tmp_path):
    c = make_cfg(tmp_path)
    if c.pfx_path.exists():
        c.pfx_path.unlink()
    return c


class FakeSefin:
    def __init__(self, status=200, xml=None):
        self.status, self.xml, self.pedidos = status, xml, []

    def get_nfse(self, chave):
        self.pedidos.append(chave)
        if self.xml is None:
            return self.status, ""
        corpo = {"nfseXmlGZipB64":
                 b64encode(gzip.compress(self.xml)).decode("ascii")}
        return self.status, corpo


# --- the chave ---------------------------------------------------------------

@pytest.mark.parametrize("bruto,esperado", [
    (CHAVE, CHAVE),
    (f"{CHAVE[:25]} {CHAVE[25:]}", CHAVE),          # pasted with spaces
    (".".join([CHAVE[:25], CHAVE[25:]]), CHAVE),    # …or with dots
])
def test_the_key_is_cleaned_before_it_costs_a_call(bruto, esperado):
    assert importar.validar_chave(bruto) == esperado


@pytest.mark.parametrize("ruim", ["", "123", "x" * 50, "9" * 49, "9" * 51])
def test_a_typo_never_reaches_sefin(ruim, cfg):
    """The shape check exists only so a typo does not spend an authenticated
    call to a government API."""
    sefin = FakeSefin()
    with pytest.raises(importar.ImportError_):
        importar.importar(cfg, ruim, sefin=sefin)
    assert sefin.pedidos == []


# --- what it reads -----------------------------------------------------------

def test_it_fills_the_fields_the_tenant_cannot_know(cfg):
    p = importar.importar(cfg, CHAVE, sefin=FakeSefin(xml=nota_xml()))
    assert p.campos == {
        "cod_trib_nacional": "141001",
        "cod_nbs": "115011000",
        "cod_municipio_prestacao": "3205309",
        "reg_ap_trib_sn": "1",
    }


def test_it_never_copies_the_federal_tax_block(cfg):
    """The allowlist's whole reason. The probed document carries
    `valores/trib/tribFed/piscofins` because the Emissor Web emits one, and we
    send none — settled by the accountant on 2026-07-29. A parser that took
    "whatever the nota has" would reintroduce it in a tenant nobody watches."""
    p = importar.importar(cfg, CHAVE, sefin=FakeSefin(xml=nota_xml()))
    achatado = " ".join(f"{k}={v}" for k, v in p.campos.items()).lower()
    for proibido in ("cst", "piscofins", "tpretpiscofins", "tribfed"):
        assert proibido not in achatado
    assert set(p.campos) <= {n for n, _ in importar.CAMPOS}


def test_it_never_copies_the_description(cfg):
    """A descrição is a template with placeholders and the nota carries one
    rendered instance — copying it would put a frozen date on every future
    nota."""
    p = importar.importar(cfg, CHAVE, sefin=FakeSefin(xml=nota_xml()))
    assert "descricao_servico" not in p.campos
    assert "descricao_recarga" not in p.campos


def test_it_never_seeds_a_dps_number(cfg):
    """Shown so the tenant can see it is the right document, then discarded.
    Our sequence is local and starts at 1 per ambiente (§4.3); importing
    somebody else's number is the restore-double-declare failure."""
    p = importar.importar(cfg, CHAVE, sefin=FakeSefin(xml=nota_xml()))
    assert p.numero == "45" and p.serie == "70000"
    assert "nDPS" not in p.campos and "serie" not in p.campos
    bloco = importar.render_bloco(cfg, p)
    assert "descartada" in bloco


# --- the alíquota ------------------------------------------------------------

def test_the_aliquota_is_read_but_never_applied(cfg):
    """Operator's decision 2026-08-19: importing a rate does not confirm it.
    What goes stale is the *confirmation*, not the digits."""
    p = importar.importar(cfg, CHAVE, sefin=FakeSefin(xml=nota_xml()))
    assert p.aliquota == "6.00"
    assert "aliquota_sn" not in p.campos
    bloco = importar.render_bloco(cfg, p)
    assert "/aliquota" in bloco


def test_a_zero_aliquota_is_called_out_in_red(cfg):
    """The one value that is both plausible-looking and catastrophic. Produção
    nº 1–18 here disclosed 0,00% and nothing about the deployment looked
    wrong."""
    p = importar.importar(cfg, CHAVE,
                          sefin=FakeSefin(xml=nota_xml(aliquota="0.00")))
    assert p.aliquota_zero
    bloco = importar.render_bloco(cfg, p)
    assert 'class="erro"' in bloco
    assert "isento de tributos" in bloco
    assert "1 a 18" in bloco          # names our own incident


# --- the two fatal mismatches ------------------------------------------------

def test_another_companys_nota_stops_everything(cfg):
    """Not a warning, not a proceed-anyway box: either the chave is not theirs
    or the certificate is not theirs, and both are worth a human."""
    sefin = FakeSefin(xml=nota_xml(cnpj="11222333000181"))
    with pytest.raises(importar.ImportError_, match="outro CNPJ"):
        importar.importar(cfg, CHAVE, sefin=sefin)


def test_another_municipios_nota_stops_everything(cfg):
    sefin = FakeSefin(xml=nota_xml(municipio="3550308"))
    with pytest.raises(importar.ImportError_, match="município"):
        importar.importar(cfg, CHAVE, sefin=sefin)


# --- everything else ---------------------------------------------------------

def test_a_value_the_next_boot_would_reject_is_dropped_not_stored(cfg):
    """Every proposed value goes through the same validator the environment
    goes through, so no value exists that this accepts and the next boot
    refuses."""
    p = importar.importar(cfg, CHAVE,
                          sefin=FakeSefin(xml=nota_xml(ctrib="nao-e-codigo")))
    assert "cod_trib_nacional" not in p.campos
    assert p.ignorados
    assert "Ignorei" in importar.render_bloco(cfg, p)


def test_sefin_saying_no_is_not_the_tenants_password_problem(cfg):
    with pytest.raises(importar.ImportError_, match="não encontrou"):
        importar.importar(cfg, CHAVE, sefin=FakeSefin(status=404))


def test_an_unreachable_sefin_says_so_rather_than_blaming_the_key(cfg):
    class Morto:
        def get_nfse(self, chave):
            raise OSError("connection refused")
    with pytest.raises(importar.ImportError_, match="não diz nada sobre"):
        importar.importar(cfg, CHAVE, sefin=Morto())


def test_importing_writes_nothing(cfg, tmp_path):
    """It proposes. Nothing exists to roll back, and nothing survives a
    restart."""
    antes = sorted(p.name for p in tmp_path.iterdir())
    importar.importar(cfg, CHAVE, sefin=FakeSefin(xml=nota_xml()))
    assert sorted(p.name for p in tmp_path.iterdir()) == antes


def test_it_shows_the_cutover_floor_without_setting_it(cfg):
    """`EMIT_SINCE` is on §4.9's SSH-only list. The page displays the date the
    nota was issued and says who sets the cutover."""
    p = importar.importar(cfg, CHAVE, sefin=FakeSefin(xml=nota_xml()))
    bloco = importar.render_bloco(cfg, p)
    assert "10/08/2026" in bloco
    assert "quem instalou o sistema" in bloco.lower()
    assert "EMIT_SINCE" not in bloco          # tenant-facing wording, no jargon


# --- where it lives ----------------------------------------------------------

def test_it_is_the_first_thing_on_the_configuration_page(cfg):
    """At the top because it is the step that makes the rest of the form
    answerable: everything below it is a code the tenant does not know and the
    nota does. Operator's placement, 2026-08-19."""
    from washfiscal.admin import audit_view, configuracao
    pagina = configuracao.render(cfg, audit_view.CSS,
                                 configuracao.valores_atuais(cfg))
    assert "Preencher a partir de uma nota" in pagina
    assert (pagina.index("Preencher a partir de uma nota")
            < pagina.index("Dados fiscais da nota"))
    assert 'formaction="/configuracao/importar"' in pagina


def test_the_page_says_where_the_values_came_from(cfg):
    """A form that is silently pre-filled is a form the tenant scrolls past,
    and every one of these values is a decision they are meant to check. So it
    is labelled "what your nota says", never "this is correct"."""
    from washfiscal.admin import audit_view, configuracao
    p = importar.importar(cfg, CHAVE, sefin=FakeSefin(xml=nota_xml()))
    valores = {**configuracao.valores_atuais(cfg), **p.campos}
    pagina = configuracao.render(cfg, audit_view.CSS, valores, proposta=p)
    assert "ela diz" in pagina
    assert "está correto" not in pagina
    assert 'value="141001"' in pagina        # actually pre-filled


# --- the real client (the half no fake covers) ------------------------------

def test_a_missing_certificate_says_so_instead_of_check_the_logs(cfg_sem_cert):
    """Found on the pilot 2026-08-20. Without this branch a deployment with no
    A1 met an unhandled exception and the page said *"verifique os logs"* — the
    one thing the panel exists to spare a tenant, and on a fleet install
    something they cannot do."""
    with pytest.raises(importar.ImportError_, match="certificado digital"):
        importar.importar(cfg_sem_cert, CHAVE)


def test_the_client_is_built_the_way_SefinClient_actually_takes_it(cfg,
                                                                  monkeypatch):
    """The regression this pins: the call passed a path and a password where a
    loaded `Certificate` belongs, so every real import died with a `TypeError`
    before reaching the network. Every other test here injects a fake client,
    which is exactly why the one line touching the real one was uncovered."""
    import inspect

    from washfiscal.fiscal.client import SefinClient

    capturado = {}

    class CertFalso:
        cert_file, key_file = "/tmp/c.pem", "/tmp/k.pem"

    monkeypatch.setattr("washfiscal.fiscal.certificate.load_pfx",
                        lambda path, senha: CertFalso())
    monkeypatch.setattr(
        "washfiscal.fiscal.client.SefinClient.__init__",
        lambda self, base_url, cert, timeout=60: capturado.update(
            base_url=base_url, cert=cert, timeout=timeout))

    importar._cliente(cfg)
    assert capturado["cert"].__class__ is CertFalso
    # …and the arguments still match the real signature.
    assert list(inspect.signature(SefinClient.__init__).parameters)[1:] == [
        "base_url", "cert", "timeout"]


def test_it_reads_producao_whatever_ambiente_this_install_runs_in(cfg,
                                                                  monkeypatch):
    """The nota being read is a real document the tenant issued by hand, and
    real documents exist only in produção. A new install spends its first weeks
    in homologação, so consulting `cfg.sefin_base_url` would 404 on every
    genuine nota — unusable at exactly the moment the feature is for."""
    from washfiscal.config import SEFIN_BASE_URLS

    capturado = {}

    class CertFalso:
        cert_file, key_file = "/tmp/c.pem", "/tmp/k.pem"

    monkeypatch.setattr("washfiscal.fiscal.certificate.load_pfx",
                        lambda path, senha: CertFalso())
    monkeypatch.setattr(
        "washfiscal.fiscal.client.SefinClient.__init__",
        lambda self, base_url, cert, timeout=60: capturado.update(
            base_url=base_url))

    assert cfg.ambiente == "homologacao"
    importar._cliente(cfg)
    assert capturado["base_url"] == SEFIN_BASE_URLS["producao"]
    assert capturado["base_url"] != cfg.sefin_base_url


# --- the prerequisite, stated before the field ------------------------------

def test_without_a_certificate_the_page_says_so_before_asking_for_the_key(
        cfg_sem_cert):
    """A prerequisite a form does not state is one the form teaches by failing.
    The A1 has to come first (`docs/onboarding.md` §4) and the checklist already
    orders `certificado` ahead of `fiscal`, but this page never mentioned the
    dependency — so the only way to find out was to paste 50 digits and be
    refused (pilot, 2026-08-20)."""
    from washfiscal.admin import audit_view, configuracao

    pagina = configuracao.render(cfg_sem_cert, audit_view.CSS,
                                 configuracao.valores_atuais(cfg_sem_cert))
    assert "Antes deste passo" in pagina
    assert 'href="/certificado"' in pagina
    # …and the field is not offered at all, rather than offered and then
    # refused.
    assert 'name="chave"' not in pagina


def test_with_a_certificate_the_field_appears(cfg):
    from washfiscal.admin import audit_view, configuracao

    pagina = configuracao.render(cfg, audit_view.CSS,
                                 configuracao.valores_atuais(cfg))
    assert 'name="chave"' in pagina
    assert "Antes deste passo" not in pagina
    # The A1's role is still named, so the tenant knows what is being used.
    assert "certificado digital" in pagina


def test_presence_is_checked_without_opening_the_pfx(cfg, monkeypatch):
    """`load_pfx` is a 94 ms PKCS#12 decrypt (§4.9) and this runs on every
    render of `/configuracao`. Validity is a different message, given by
    `_cliente` at the moment it matters."""
    def nao(*a, **k):
        raise AssertionError("render must not open the certificate")

    monkeypatch.setattr("washfiscal.fiscal.certificate.load_pfx", nao)
    importar.render_bloco(cfg)


def test_a_nota_in_the_nt009_layout_reads_the_same(cfg):
    """From the produção switch to NT 009 (§6, two layouts) the tenant's hand-
    issued notas carry `finNFSe` and put `cNBS` before `xDescServ`. The
    reader is xpath-based and allowlisted, so neither the order nor the new
    element may change what it proposes, and `finNFSe` is the builder's,
    never a value to import."""
    nt009 = nota_xml().replace(
        b"<dCompet>2026-08-10</dCompet>",
        b"<dCompet>2026-08-10</dCompet><tpEmit>1</tpEmit><finNFSe>0</finNFSe>"
    ).replace(
        b"<cServ><cTribNac>141001</cTribNac><cNBS>115011000</cNBS></cServ>\n"
        b"        <xDescServ>Lavagem de roupas em 10/08/2026</xDescServ>",
        b"<cServ><cTribNac>141001</cTribNac><cNBS>115011000</cNBS>"
        b"<xDescServ>Lavagem de roupas em 10/08/2026</xDescServ></cServ>")
    assert b"<finNFSe>" in nt009 and b"</cNBS><xDescServ>" in nt009
    p = importar.importar(cfg, CHAVE, sefin=FakeSefin(xml=nt009))
    assert p.campos == importar.importar(
        cfg, CHAVE, sefin=FakeSefin(xml=nota_xml())).campos
