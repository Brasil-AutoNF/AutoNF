"""The page where a tenant sets up their own deployment (§4.4d).

Everything a franchisee's accountant decides used to live in a `.env` the
franchisee cannot reach. On the first deployment that was invisible — the person
with the shell and the person who knows the código de tributação are the same
person. On a self-hosted install they are not, and the failure mode is not an
error: an install left on the template's values emits perfectly valid notas
classified under somebody else's service code, disclosing somebody else's
Simples bracket, over a portal introducing the customers to another laundromat.

Two things make this page different from the alíquota's, which it otherwise
copies exactly:

- **It shows the nota before it writes anything.** The fields here are not
  independently checkable — a valid six-digit `cTribNac` is valid whether or
  not it is *this* business's, and nothing downstream will ever complain. So
  the preview is built by running the pending values through
  `emission.dps_data_for` and `build_dps_xml`, the same two calls the emitter
  uses, and showing the document that comes out. Not a description of it: the
  document. A preview that agrees with the emitter by coincidence is one that
  will one day reassure an operator about a nota that no longer looks like
  that.
- **It writes two markers, not one.** The fiscal group changes what documents
  declare; the portal group changes what a web page says. `perfil.py` explains
  why they are separate files; here they are separate sections, because the
  question "what happens if I get this wrong" has two very different answers
  and the operator deserves to know which one they are in.

Preview and save are deliberately different acts. Preview needs only the
session: it writes nothing, reserves nothing (`SAMPLE_NUMERO` is 0, which this
system never emits) and reaches nobody, so making it cost an authenticator code
would only teach operators to skip it. Saving asks for the password and a fresh
code, on the certificate's reasoning: a stolen cookie must not be able to
change what every future nota says.
"""
from __future__ import annotations

import html
import os
from dataclasses import replace

from .. import perfil
from ..config import Branding, Config, aliquota_estado
from . import auth, formulario, importar, nota_preview

# Which Branding attribute each portal field ends up in. Only for the "what is
# it right now" column: the marker is keyed by the names below, and `Branding`
# has its own (`nome`, `razao_social`) that would be far too vague in a file.
_DO_BRANDING = {
    "empresa_nome": "nome",
    "empresa_razao": "razao_social",
    "empresa_cidade": "cidade",
    "empresa_titulo": "titulo",
    "empresa_marca": "marca",
    "whatsapp": "whatsapp",
    "avaliacao_url": "avaliacao_url",
    "portal_url": "portal_url",
}


def valores_atuais(cfg: Config) -> dict[str, str]:
    """What every field holds right now, marker over environment.

    Read from disk rather than from `cfg`, for the reason `aliquota.anterior`
    records: the admin server's `Config` was built at startup and is never
    reloaded, so after the first save it holds values nothing uses any more —
    and this dict is what the form is pre-filled with, i.e. what an operator
    would re-submit unchanged while believing they had left things alone.

    The portal group falls back to the raw environment rather than to
    `Branding`'s resolved values on purpose. Blank there means "not set, so the
    portal is using the packaged default", which is both true and the thing the
    warning above the section is about; pre-filling the derived value would
    turn "título follows the trade name" into "título is pinned to whatever it
    happened to be the day someone opened this page".
    """
    valores: dict[str, str] = {}
    fiscal = perfil.FISCAL.aplicar(cfg.data_dir, cfg.ambiente)
    for campo in perfil.CAMPOS_FISCAL:
        valores[campo.nome] = fiscal.get(campo.nome,
                                         str(getattr(cfg, campo.nome, "")))
    portal = perfil.PORTAL.aplicar(cfg.data_dir, cfg.ambiente)
    for campo in perfil.CAMPOS_PORTAL:
        valores[campo.nome] = portal.get(
            campo.nome, os.environ.get(campo.env, "").strip())
    return valores


def do_formulario(form: dict[str, str]) -> dict[str, str]:
    """Only the fields we published, and every one of them.

    Absent keys become empty strings rather than being skipped: a browser omits
    an unchecked control and an operator clears a field by emptying it, and
    those two must not arrive here looking the same as "leave it alone". An
    empty required field is then refused by name, which is the message that
    actually helps.
    """
    return {c.nome: form.get(c.nome, "")
            for grupo in perfil.GRUPOS for c in grupo.campos}


def conferir(valores: dict[str, str], ambiente: str,
             grupos=None) -> tuple[dict[str, str], dict[str, str]]:
    """`(normalizados, {campo: mensagem})`. Never raises.

    Every field is checked, not just the first bad one: this form has fifteen
    inputs and answering "the NBS code is wrong" three times in a row, once per
    round trip, is how a setup page becomes the thing a tenant gives up on.
    """
    limpos: dict[str, str] = {}
    erros: dict[str, str] = {}
    for grupo in grupos or perfil.GRUPOS:
        for campo in grupo.campos:
            try:
                limpos[campo.nome] = grupo.validar(
                    campo.nome, valores.get(campo.nome, ""), ambiente)
            except perfil.PerfilInvalido as exc:
                erros[campo.nome] = str(exc)
    return limpos, erros


def validar(valores: dict[str, str], ambiente: str,
            grupos=None) -> dict[str, str]:
    """Normalised values, or `Recusado` carrying every problem at once.

    `grupos` narrows the check, and the preview is the reason it exists: a
    fresh install has no company details yet, and refusing to *show a nota*
    over three blank fields on the portal section blocks the one action that
    would help — on the page a new tenant opens first.
    """
    limpos, erros = conferir(valores, ambiente, grupos)
    if erros:
        raise Recusado(erros)
    return limpos


class Recusado(ValueError):
    def __init__(self, erros: dict[str, str]):
        super().__init__("; ".join(f"{k}: {v}" for k, v in erros.items()))
        self.erros = erros


def salvar(cfg: Config, valores: dict[str, str], quem: str) -> dict[str, str]:
    """Validate everything, then write both markers. Returns the clean values.

    Validation covers both groups before either file is touched, so the
    ordinary failure — a typo — leaves nothing changed. The remaining window is
    a crash between the two `os.replace` calls; the portal group goes first, so
    what survives that is a deployment whose *documents* still say exactly what
    the operator last confirmed.
    """
    limpos = validar(valores, cfg.ambiente)
    perfil.PORTAL.gravar(
        cfg.data_dir,
        {c.nome: limpos[c.nome] for c in perfil.CAMPOS_PORTAL},
        quem, cfg.ambiente)
    perfil.FISCAL.gravar(
        cfg.data_dir,
        {c.nome: limpos[c.nome] for c in perfil.CAMPOS_FISCAL},
        quem, cfg.ambiente)
    return limpos


def cfg_pendente(cfg: Config, limpos: dict[str, str]) -> Config:
    """`cfg` as it would be with these values — for the preview, nothing else.

    The alíquota is re-read from its own marker rather than carried over from
    `cfg`: it is not a field on this page, but it is printed on every nota in
    the preview, and this server's `Config` holds whatever it was at startup.
    A preview quoting a rate the deployment left behind is a preview that lies
    about the one number this system already got wrong once (notas nº 1–18).
    """
    fiscais = {c.nome: limpos[c.nome] for c in perfil.CAMPOS_FISCAL
               if c.nome in limpos}
    return replace(cfg, aliquota_sn=aliquota_estado(cfg)["valor"], **fiscais)


# --- rendering ---------------------------------------------------------------

def _campo_html(campo: perfil.Campo, valor: str, erro: str) -> str:
    ident = f"c_{campo.nome}"
    if campo.opcoes:
        opcoes = "".join(
            f'<option value="{html.escape(codigo)}"'
            f'{" selected" if codigo == valor else ""}>'
            f'{html.escape(codigo)} — {html.escape(texto)}</option>'
            for codigo, texto in campo.opcoes)
        entrada = (f'<select id="{ident}" name="{campo.nome}">{opcoes}</select>')
    else:
        # `required` is a courtesy, never the check: the browser is not where
        # this is decided, and the preview button carries `formnovalidate` so a
        # fresh install can still see its notas with the company fields empty.
        entrada = (f'<input id="{ident}" name="{campo.nome}" '
                   f'value="{html.escape(valor)}" autocomplete="off"'
                   f'{" required" if campo.obrigatorio else ""}>')
    marca = "" if campo.obrigatorio else '<span class="opt">opcional</span>'
    aviso = f'<p class="erro-campo">{html.escape(erro)}</p>' if erro else ""
    return (f'<div class="campo{" ruim" if erro else ""}">'
            f'<label for="{ident}">{html.escape(campo.rotulo)}{marca}</label>'
            f'{entrada}'
            f'<p class="ajuda">{html.escape(campo.ajuda)}</p>{aviso}</div>')


def _secao(campos, valores: dict[str, str], erros: dict[str, str]) -> str:
    return "".join(_campo_html(c, valores.get(c.nome, ""), erros.get(c.nome, ""))
                   for c in campos)


# The shared half now lives in `formulario.py`; see its docstring for why.
EXTRA_CSS = formulario.CSS


def _cartaz(valores: dict[str, str]) -> str:
    """Where to get the poster for the wall.

    It has existed on the client portal since the portal did, and **nothing on
    this panel ever mentioned it** — so a tenant filled in the portal address
    below and had no way to learn that the thing customers actually scan is one
    click away. Reported 2026-08-19.

    The link points at the *portal* hostname, never this one: loading it there
    is itself proof that the address in the QR resolves, routes and reaches
    this container, which is the last cheap moment to catch a provisioning
    mistake before the poster is laminated and glued to a wall.
    """
    url = (valores.get("portal_url") or "").strip()
    if not url:
        return ('<p class="ajuda">Preencha o endereço do portal acima para '
                'poder imprimir o cartaz com o QR que os seus clientes '
                'escaneiam.</p>')
    base = url if url.startswith("http") else f"https://{url}"
    base = base.rstrip("/")
    return f"""<p class="ajuda"><strong>Cartaz para a parede.</strong>
É a folha com o QR que o cliente aponta a câmera para consultar a nota dele.
Abra, confira e use <em>imprimir</em> do navegador para gerar o PDF:
<a href="{html.escape(base)}/cartaz?formato=a5" target="_blank"
 rel="noopener">A5 (meia folha)</a> ·
<a href="{html.escape(base)}/cartaz?formato=a6" target="_blank"
 rel="noopener">A6 (quarto de folha)</a>.</p>"""


def _confirmacao(cfg: Config) -> str:
    """The senha (and code) fields — the code only when one is enrolled.

    Same rule and same source of truth as `/credenciais`
    (`auth.sem_segundo_fator`): a password-only tenant must not be shown a
    field they cannot fill, because it reads as a wall on a page that would
    have accepted the password alone.
    """
    if auth.sem_segundo_fator(cfg.data_dir):
        return (f'<p class="note">{html.escape(auth.nota_sem_fator())}</p>'
                '<div class="campo"><label for="s">senha</label>'
                '<input id="s" name="senha" type="password" '
                'autocomplete="current-password"></div>')
    return ('<div class="dupla">'
            '<div class="campo"><label for="s">senha</label>'
            '<input id="s" name="senha" type="password" '
            'autocomplete="current-password"></div>'
            '<div class="campo"><label for="c">código do aplicativo</label>'
            '<input id="c" name="codigo" inputmode="numeric" '
            'autocomplete="one-time-code" maxlength="6" pattern="[0-9]*">'
            '</div></div>')


def render(cfg: Config, css: str, valores: dict[str, str],
           erros: dict[str, str] | None = None, erro: str = "", ok: str = "",
           previa: str = "", proposta=None, erro_importar: str = "",
           chave: str = "") -> str:
    """The whole page. `previa` is pre-rendered HTML or empty.

    `proposta` is what a nota said (`admin/importar.py`), already merged into
    `valores` by the caller. It is passed separately so the page can say *where
    those values came from* — a form that is silently pre-filled is a form the
    tenant will scroll past, and every one of these values is a decision they
    are supposed to be checking.
    """
    erros = erros or {}
    amb = cfg.ambiente
    banner = (
        # `manter`: in produção this says something the strip does not
        # (what is saved here reaches real notas), so the frame keeps it.
        '<div class="amb producao manter">PRODUÇÃO — o que for salvo aqui vale para '
        'notas com valor fiscal real</div>' if amb == "producao" else
        '<div class="amb homologacao">HOMOLOGAÇÃO — ambiente de teste. '
        'As notas emitidas aqui são <b>sem valor fiscal</b>.</div>')

    avisos = ""
    if erro:
        avisos += f'<div class="erro">{html.escape(erro)}</div>'
    if erros and previa:
        # The preview rendered anyway, so the honest message is "not yet
        # saveable", not "something failed" — the operator asked to see a nota
        # and is looking at one.
        avisos += ('<div class="erro">A nota abaixo está montada com estes '
                   'valores. Os campos marcados ainda precisam ser corrigidos '
                   'antes de salvar.</div>')
    elif erros:
        avisos += ('<div class="erro">Confira os campos marcados abaixo — '
                   'nada foi salvo.</div>')
    if ok:
        avisos += f'<div class="okbox">{html.escape(ok)}</div>'

    # The packaged identity is a real hazard, not a styling note: unconfigured
    # means this deployment's portal is currently telling its own customers it
    # is somebody else's company, with the wrong razão social on the LGPD line.
    marca = Branding.from_env(cfg.cnpj, cfg.data_dir, cfg.ambiente)
    if marca.unconfigured:
        avisos += ('<div class="erro"><strong>O portal ainda usa os dados de '
                   'exemplo.</strong> Enquanto esta seção não for preenchida, '
                   'seus clientes veem o nome, a razão social e o contato de '
                   'outra empresa.</div>')

    previa_html = ""
    if previa:
        previa_html = f"""<h2>Pré-visualização</h2>
<div class="erro">Estes exemplos foram montados com os valores que estão no
formulário agora — <b>ainda não salvos</b>, e <b>não são documento fiscal</b>.
Nenhum deles tem chave de acesso: a chave só existe depois que a SEFIN
autoriza.</div>
{previa}"""

    return f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Painel: configuração</title>
<style>{css}{nota_preview.EXTRA_CSS}{importar.EXTRA_CSS}{EXTRA_CSS}</style></head><body><main>
<h1>Configuração</h1>
<p class="note"><a href="/emissao">ver como as notas saem hoje</a> ·
<a href="/aliquota">alíquota</a> · <a href="/credenciais">credenciais</a></p>
{banner}
{avisos}
<form method="post" action="/configuracao">
{importar.render_bloco(cfg, proposta, erro_importar, chave)}
<h2>Dados fiscais da nota</h2>
<p class="note">Decisões do seu contador. Valem a partir das próximas notas —
as já emitidas não mudam, porque uma nota autorizada só se corrige por
cancelamento ou substituição.</p>
<div class="bloco">{_secao(perfil.CAMPOS_FISCAL, valores, erros)}</div>

<h2>Dados da empresa (portal do cliente)</h2>
<p class="note">Isto muda o que a página do cliente e o recibo dizem sobre sua
empresa. Não altera nenhuma nota: o CNPJ do prestador vem do certificado e da
instalação, nunca daqui.</p>
<div class="bloco">{_secao(perfil.CAMPOS_PORTAL, valores, erros)}
{_cartaz(valores)}</div>

<h2>Conferir e salvar</h2>
<p class="note">Veja uma nota de exemplo com estes valores antes de salvar.
Pré-visualizar não grava nada e não emite nada.</p>
<div class="bloco">
{_confirmacao(cfg)}
<div class="acoes">
<button class="sec" type="submit" formaction="/configuracao/previa"
 formnovalidate>Pré-visualizar</button>
<button class="prim" type="submit">Salvar configuração</button>
</div>
</div>
</form>
{previa_html}
<footer>A SEFIN copia a descrição para a nota exatamente como enviada — ela
confere o CPF/CNPJ, nunca o texto. O que estiver errado aqui sai errado numa
nota real. O sistema reinicia sozinho em alguns segundos para passar a usar o
que você salvar.</footer>
</main></body></html>"""

