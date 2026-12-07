""""Preencher a partir de uma nota" — bootstrap the fiscal profile from a nota
the tenant already issued by hand (`docs/onboarding.md` §5).

A new tenant has to supply a código de tributação nacional, a regime de
apuração and a município da prestação before a single nota can go out, and
none of it is knowledge a laundromat owner has. All of it is already stated,
authoritatively, on a nota their accountant issued for them last month. So this
reads that nota and fills the form in.

**It sits at the top of `/configuracao` rather than on a route of its own.**
`docs/onboarding.md` §5 specced three routes and a proposal held in memory
keyed to the session; putting it on the form it fills makes all of that
unnecessary. A proposal *is* a pre-filled form, the tenant reviews it in place
against the live nota preview below, and the existing "Salvar configuração"
(password + code) is already the confirmation step. Nothing new is stored, and
there is no half-state that can outlive a restart.

Four rules, and the first two are why this is safe to industrialise:

- **It proposes; a human confirms.** Every value lands pre-filled and labelled
  *"é isto que a sua nota nº N de DD/MM diz"*, never *"isto está correto"*. The
  nota may be wrong: produção nº 1–18 here disclosed `pTotTribSN` 0,00%, and a
  bootstrap that applied silently would have copied that into a new tenant with
  a straight face. That value is called out in red, naming our own incident.
- **It reads an allowlist, never "whatever the nota has".** The probed document
  carries `valores/trib/tribFed/piscofins`, because the Emissor Nacional's web
  form emits one and **we deliberately send none** (accountant, 2026-07-29; a
  build that added it was reverted in `9ba000c`). A parser that copied the
  fetched document's tax blocks would reintroduce that sourced from a nota
  rather than from a decision, in a tenant nobody is watching. So the fields
  are named here and every other element is ignored, including ones added to
  the leiaute later.
- **A CNPJ or município mismatch stops everything.** Not a warning, not a
  proceed-anyway box. Either the chave is not theirs or the certificate is not
  theirs, and both are worth a human. The fetch is an authenticated SEFIN call
  with the tenant's own A1, so success is itself evidence the two belong
  together.
- **It never seeds a DPS number.** `nDPS` and `série` are shown, so the tenant
  can see we read the document they meant, and then discarded. Our sequence is
  local and starts at 1 per ambiente (§4.3); importing someone else's number is
  the restore-double-declare failure.

Two things it deliberately does not fill. The **descrições** are templates with
placeholders and a nota carries one rendered instance — copying it would put a
frozen date on every future nota. And the **alíquota** is displayed but never
applied: the tenant makes a separate trip to `/aliquota` and confirms it there
(operator's decision, 2026-08-19), because what goes stale is the
*confirmation*, not the digits, and a rate that arrived by import has never
been confirmed by anyone who was asked whether it is still their Simples
bracket.
"""
from __future__ import annotations

import gzip
import html
import logging
import re
from base64 import b64decode
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from lxml import etree

from ..config import Config
from ..fiscal import chave_acesso

log = logging.getLogger(__name__)

NFSE_NS = "http://www.sped.fazenda.gov.br/nfse"

# Per session, per process, on `conexao.INTERVALO`'s reasoning: this reaches
# the Receita's own infrastructure with the tenant's certificate.
INTERVALO = 20.0

# The allowlist. Nothing outside it is read, whatever the nota carries.
CAMPOS = (
    ("cod_trib_nacional", ".//n:infDPS/n:serv/n:cServ/n:cTribNac"),
    ("cod_nbs", ".//n:infDPS/n:serv/n:cServ/n:cNBS"),
    ("cod_municipio_prestacao", ".//n:infDPS/n:serv/n:locPrest/n:cLocPrestacao"),
    ("reg_ap_trib_sn", ".//n:infDPS/n:regTrib/n:regApTribSN"),
)


class ImportError_(ValueError):
    """Refused. The message is shown to the tenant verbatim."""


@dataclass
class Proposta:
    """What the nota says, ready to be dropped into the form."""
    campos: dict[str, str] = field(default_factory=dict)
    numero: str = ""
    serie: str = ""
    emitida_em: str = ""
    aliquota: str = ""
    chave: str = ""
    ignorados: tuple[str, ...] = ()

    @property
    def aliquota_zero(self) -> bool:
        try:
            return Decimal(self.aliquota or "0") == 0
        except InvalidOperation:
            return False

    def resumo(self) -> str:
        quando = _data_br(self.emitida_em)
        if self.numero and quando:
            return f"sua nota nº {self.numero} de {quando}"
        if self.numero:
            return f"sua nota nº {self.numero}"
        return "a nota consultada"


def validar_chave(bruto: str) -> str:
    """Exactly a chave, or a message the tenant can act on.

    Only the shape: nothing is parsed out of it, because the field layout is
    SEFIN's and the XML states those values authoritatively. The check exists
    so a typo does not spend an authenticated call to a government API.
    """
    limpo = chave_acesso.limpar(bruto)
    if not limpo:
        raise ImportError_("Cole a chave de acesso da nota (50 caracteres).")
    if not chave_acesso.valida(limpo):
        raise ImportError_(
            "A chave de acesso tem 50 caracteres (números e, nas notas novas, "
            f"também letras); esta tem {len(limpo)}. "
            "Ela aparece na consulta do nfse.gov.br e no DANFSe da nota.")
    return limpo


def importar(cfg: Config, chave: str, sefin=None) -> Proposta:
    """Fetch one nota and read the allowlist off it. Stores nothing."""
    chave = validar_chave(chave)
    if sefin is None:
        sefin = _cliente(cfg)
    try:
        status, body = sefin.get_nfse(chave)
    except Exception as exc:
        log.warning("Import fetch failed: %s", exc)
        raise ImportError_(
            "Não consegui falar com a SEFIN agora. Isso não diz nada sobre a "
            "sua nota — tente de novo em alguns minutos.") from exc
    if status == 404:
        raise ImportError_(
            "A SEFIN não encontrou nenhuma nota com essa chave. Confira os "
            "50 caracteres.")
    if status != 200:
        log.warning("Import fetch returned %s", status)
        raise ImportError_(
            f"A SEFIN respondeu {status} a essa consulta. Se repetir, avise "
            "quem instalou o sistema.")
    xml = _xml(body)
    if xml is None:
        raise ImportError_(
            "A SEFIN respondeu, mas sem o XML da nota. Não dá para ler os "
            "dados dela com segurança.")
    return ler(cfg, xml, chave)


def _cliente(cfg: Config):
    """A SEFIN client on the tenant's own A1, or a message they can act on.

    Two things were wrong here on the day this shipped, and the second is the
    one worth keeping in mind.

    The signature was simply wrong: `SefinClient` takes a loaded `Certificate`,
    not a path and a password, so every real import died with a `TypeError`
    before it reached the network. Every test passed a fake client, so the one
    line that touches the real one was the one line nothing covered.

    And **a missing certificate is a known state, not an accident.** Without
    this branch it arrives as an unhandled exception and the page tells the
    tenant to "check the logs" — which is exactly what the panel exists to
    spare them, and on a fleet install they have no way to do. The A1 has to
    come first anyway (`docs/onboarding.md` §4): this call is authenticated
    with it, and that it succeeds is itself the evidence the certificate
    belongs to the CNPJ that issued the nota.
    """
    from ..fiscal.certificate import load_pfx
    from ..fiscal.client import SefinClient
    try:
        cert = load_pfx(cfg.pfx_path, cfg.pfx_password)
    except FileNotFoundError:
        raise ImportError_(
            "Ainda não há certificado digital instalado, e é com ele que o "
            "sistema pergunta à SEFIN pela sua nota. Instale o certificado "
            "A1 na página Certificado e volte aqui.") from None
    except Exception as exc:
        log.warning("Import could not load the certificate: %s", exc)
        raise ImportError_(
            "Não consegui abrir o certificado digital instalado. Confira a "
            "senha dele na página Certificado.") from None
    # **Always produção, whatever ambiente this deployment runs in.** The nota
    # being read is a real fiscal document the tenant issued by hand at the
    # Emissor Nacional, and real documents exist only in produção. A new
    # install spends its first weeks in homologação, so pointing this at
    # `cfg.sefin_base_url` would 404 on every genuine nota — the feature would
    # be unusable at exactly the moment it exists for.
    #
    # Safe because of what this call is: one authenticated `GET /nfse/{chave}`
    # with the tenant's own A1. It emits nothing, reserves no número, writes
    # nothing, and the proposal it produces is form values a human still has to
    # confirm. Reading produção is not emitting into it, and nothing here can
    # become a document.
    from ..config import SEFIN_BASE_URLS
    return SefinClient(SEFIN_BASE_URLS["producao"], cert, timeout=30)


def ler(cfg: Config, xml: bytes, chave: str = "") -> Proposta:
    """Parse the allowlist out of an authorized NFS-e. No I/O."""
    from .. import perfil
    try:
        root = etree.fromstring(xml)
    except etree.XMLSyntaxError as exc:
        raise ImportError_("O documento devolvido não é um XML válido.") from exc
    ns = {"n": NFSE_NS}

    def texto(caminho: str) -> str:
        el = root.find(caminho, ns)
        return (el.text or "").strip() if el is not None else ""

    # Fatal, both of them, and checked before anything is proposed.
    cnpj = re.sub(r"\D", "", texto(".//n:infDPS/n:prest/n:CNPJ"))
    nosso = re.sub(r"\D", "", cfg.cnpj or "")
    if cnpj and nosso and cnpj != nosso:
        raise ImportError_(
            "Essa nota foi emitida por outro CNPJ. Use uma nota da mesma "
            "empresa que este sistema declara.")
    municipio = texto(".//n:infDPS/n:cLocEmi")
    if municipio and cfg.cod_municipio and municipio != cfg.cod_municipio:
        raise ImportError_(
            f"Essa nota foi emitida no município {municipio} e este sistema "
            f"emite no {cfg.cod_municipio}. Use uma nota da mesma "
            "lavanderia.")

    campos: dict[str, str] = {}
    ignorados: list[str] = []
    for nome, caminho in CAMPOS:
        valor = texto(caminho)
        if not valor:
            continue
        # The same validator the environment goes through, so no value exists
        # that this page accepts and the next boot rejects.
        try:
            campos[nome] = perfil.FISCAL.validar(nome, valor, cfg.ambiente)
        except perfil.PerfilInvalido as exc:
            log.info("Import skipped %s: %s", nome, exc)
            ignorados.append(perfil.FISCAL.por_nome[nome].rotulo)

    return Proposta(
        campos=campos,
        numero=texto(".//n:infDPS/n:nDPS"),
        serie=texto(".//n:infDPS/n:serie"),
        emitida_em=texto(".//n:dhProc") or texto(".//n:infDPS/n:dhEmi"),
        aliquota=texto(".//n:infDPS/n:valores/n:trib/n:totTrib/n:pTotTribSN"),
        chave=chave or (root.find(".//n:infNFSe", ns).get("Id", "")
                        if root.find(".//n:infNFSe", ns) is not None else ""),
        ignorados=tuple(ignorados),
    )


def _xml(body) -> bytes | None:
    """The NFS-e XML out of whatever the consultation returned."""
    if isinstance(body, str):
        return body.encode("utf-8") if body.lstrip().startswith("<") else None
    if not isinstance(body, dict):
        return None
    b64 = body.get("nfseXmlGZipB64")
    if b64:
        try:
            return gzip.decompress(b64decode(b64))
        except Exception:
            return None
    return None


def _data_br(iso: str) -> str:
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", iso or "")
    return f"{m.group(3)}/{m.group(2)}/{m.group(1)}" if m else ""


# --- the block at the top of /configuracao -----------------------------------

def render_bloco(cfg: Config, proposta: Proposta | None = None,
                 erro: str = "", chave: str = "") -> str:
    """The importer, as the first thing on the configuration page.

    It is first because it is the step that makes the rest of the form
    answerable: everything below it is a code the tenant does not know and the
    nota does.
    """
    intro = """<h2>Preencher a partir de uma nota que você já emitiu</h2>
<p class="note">Se a sua empresa já emitiu alguma NFS-e à mão, cole a chave de
acesso dela aqui. O sistema pergunta por ela à SEFIN <strong>usando o seu
certificado digital</strong> e preenche os campos abaixo com o que a nota diz,
para você conferir. <strong>Nada é salvo por aqui</strong>: depois de conferir,
você salva no fim da página como sempre.</p>"""

    # Said before the tenant types 50 characters, not after. The A1 has to come
    # first anyway (`docs/onboarding.md` §4) and the checklist already orders
    # `certificado` ahead of `fiscal` — but this page never mentioned the
    # dependency, so the only way to discover it was to fill the field in and
    # be refused. A prerequisite a form does not state is a prerequisite the
    # form teaches by failing.
    if not _tem_certificado(cfg):
        return intro + """<div class="bloco">
<div class="aviso"><strong>Antes deste passo: instale o certificado
digital.</strong>
<p class="note">É com ele que o sistema pergunta à SEFIN pela sua nota, e é
também o que prova que a nota é mesmo da sua empresa. Sem ele não há como ler
nada aqui.</p>
<p><a href="/certificado">Instalar o certificado A1 →</a></p></div>
<p class="ajuda">Depois de instalar, volte a esta página e a leitura da nota
fica disponível aqui.</p>
</div>"""

    avisos = ""
    if erro:
        avisos = f'<div class="erro">{html.escape(erro)}</div>'
    elif proposta is not None:
        avisos = _lido(cfg, proposta)
    return intro + f"""<div class="bloco">
{avisos}
<div class="campo"><label for="chave">chave de acesso (50 caracteres)</label>
<input id="chave" name="chave" autocapitalize="characters" autocomplete="off"
 value="{html.escape(chave)}"
 placeholder="{'0' * 8}…"></div>
<div class="acoes">
<button class="sec" type="submit" formaction="/configuracao/importar"
 formnovalidate>Ler a nota</button>
</div>
</div>"""


def _tem_certificado(cfg: Config) -> bool:
    """Is there an A1 file at all.

    Presence, not validity: opening the .pfx is a 94 ms PKCS#12 decrypt (§4.9)
    and this runs on every render of `/configuracao`. An expired or
    wrong-password certificate is a different message, and `_cliente` gives it
    at the moment it actually matters.
    """
    try:
        return cfg.pfx_path.exists()
    except OSError:
        return False


def _lido(cfg: Config, p: Proposta) -> str:
    from .. import perfil
    linhas = "".join(
        f"<li><b>{html.escape(perfil.FISCAL.por_nome[n].rotulo)}:</b> "
        f"{html.escape(v)}</li>"
        for n, v in p.campos.items())
    if not linhas:
        linhas = ("<li>Nenhum dos campos desta página estava preenchido nessa "
                  "nota.</li>")

    aliquota = ""
    if p.aliquota and p.aliquota_zero:
        aliquota = f"""<div class="erro"><strong>Atenção: essa nota declara
alíquota de {html.escape(p.aliquota)}%.</strong> Uma nota com 0,00% declara o
serviço como isento de tributos. Isso já aconteceu aqui — as notas nº 1 a 18
saíram assim e precisaram ser substituídas. Confirme a alíquota do seu Simples
com o seu contador antes de usá-la.</div>"""
    elif p.aliquota:
        aliquota = f"""<p class="note">Essa nota declara alíquota de
<strong>{html.escape(p.aliquota)}%</strong>. Ela <strong>não</strong> foi
aplicada aqui: a alíquota se confirma na página
<a href="/aliquota">Alíquota</a>, que é onde fica registrado quem conferiu e
quando.</p>"""

    ignorados = ""
    if p.ignorados:
        ignorados = (f'<p class="note">Ignorei estes campos porque o valor da '
                     f'nota não é aceito aqui: {html.escape(", ".join(p.ignorados))}.</p>')

    corte = ""
    quando = _data_br(p.emitida_em)
    if quando:
        corte = f"""<p class="note">Essa nota é de <strong>{quando}</strong>.
A data de início da emissão automática precisa ser igual ou posterior a ela,
senão o sistema declara de novo o que você já declarou à mão.
Quem instalou o sistema é quem define essa data.
Se você emitiu outras notas à mão depois desta, use a data da última
delas.</p>"""

    return f"""<div class="okbox">Li {html.escape(p.resumo())}. Os campos
abaixo foram preenchidos com o que <strong>ela diz</strong> — confira cada um
antes de salvar.</div>
<ul class="lidos">{linhas}</ul>
{aliquota}
{ignorados}
{corte}
<p class="note">A numeração dela (série {html.escape(p.serie or "?")},
nº {html.escape(p.numero or "?")}) foi lida só para você ver que é a nota
certa, e descartada: a numeração deste sistema é própria e começa do 1.</p>"""


EXTRA_CSS = """
ul.lidos{list-style:none;margin:.6rem 0;padding:0}
ul.lidos li{padding:.25rem 0;border-bottom:1px solid var(--linha);font-size:.9rem}
ul.lidos li b{color:var(--suave);font-weight:600}
"""
