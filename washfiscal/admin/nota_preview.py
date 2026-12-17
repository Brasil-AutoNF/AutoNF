"""Show the operator what their notas will say, before any money is involved.

This renders **example** notas from this deployment's live configuration. It is
the answer to the question a new tenant actually has — "did I set this up
right?" — at the only moment the answer is still cheap. A wrong código de
tributação, a descrição with a dev marker in it or an alíquota left at someone
else's bracket is invisible until a nota is authorized, and an authorized nota
is not edited, it is cancelled and substituted by hand.

Three rules hold it (§4.9):

- **It never emits, and cannot.** The DpsData comes from
  `emission.dps_data_for`, which allocates nothing; the número is the constant
  below. Nothing here opens the database for writing, reserves a number, signs
  anything or speaks to SEFIN.
- **It never probes.** No SEFIN, no ADN, no VendPago — the page is pure
  rendering, so refreshing it costs nothing and reaches nobody.
- **It is not a fiscal document and says so.** A preview has no chave de
  acesso, because a chave is assigned by SEFIN at authorization and there has
  been no authorization. That is a structural difference, not a disclaimer:
  there is no QR code to draw and nothing to verify at nfse.gov.br. It is
  labelled anyway, because someone will print it.

What it must keep being is *the same document*: the fields come from parsing
the XML `build_dps_xml` actually produces, not from a parallel description of
it. A preview that agrees with the emitter only by coincidence is a preview
that will one day reassure an operator about a nota that no longer looks
like that.
"""
from __future__ import annotations

from . import formato

import html
from datetime import date, datetime

from lxml import etree

from ..config import Config
from ..core.emission import dps_data_for
from ..fiscal import dps as dps_mod
from ..fiscal.dps import NFSE_NS, Tomador

# The número is assigned inside the emission transaction (§4.2). Zero is not a
# number this system ever emits, which is the point: it cannot be mistaken for
# a real nota's, and it makes the DPS id below visibly a specimen.
SAMPLE_NUMERO = 0

# An amount that is obviously an example rather than this laundromat's price,
# so nobody reads the preview as a report of what was sold.
SAMPLE_CENTS = 1000

# A document that cannot belong to anyone: CPFs are mod-11 checksummed and
# all-zeros fails, so this can never collide with a real person's. The name is
# the standard Brazilian placeholder. §4.4b's rule — only a Receita legal name
# may become xNome — is about what we *send*; nothing here is sent.
SAMPLE_CPF = "00000000000"
SAMPLE_NOME = "FULANO DE TAL (EXEMPLO)"


def _descricoes(cfg: Config) -> tuple[str, str, str]:
    """The three descriptions, formatted exactly as the emitters format them.

    Mirrors `emit_wash` / `emit_wallet_recharge` — same templates, same
    placeholders. The point of showing these is that SEFIN copies `xDescServ`
    onto the NFS-e verbatim (§6), so whatever is wrong here is wrong on a real
    invoice with no server-side safety net.
    """
    hoje = date.today().isoformat()
    return (
        cfg.descricao_servico.format(
            product="Mastercard", selection="", paid_at=hoje, payer=""),
        cfg.descricao_servico.format(
            product="Mastercard", selection="", paid_at=hoje,
            payer=SAMPLE_NOME),
        cfg.descricao_recarga.format(date=hoje, payer=SAMPLE_NOME),
    )


def samples(cfg: Config) -> list[tuple[str, str, etree._Element]]:
    """(title, explanation, DPS root) for each example nota.

    The anonymous wash comes first because it is the common case: most sales
    have no identified tomador, and an operator who sees only the identified
    example will think something is broken when their real notas say "sem
    tomador informado" (§4.4).
    """
    avulsa, identificada, recarga = _descricoes(cfg)
    tomador = Tomador(nome=SAMPLE_NOME, cpf=SAMPLE_CPF)
    return [
        ("Lavagem — sem tomador informado",
         "O caso comum. Quem paga não está cadastrado, ou está cadastrado sem "
         "nome legal confirmado na Receita — a nota sai sem identificar o "
         "cliente, o que é correto e legal.",
         dps_mod.build_dps_xml(
             dps_data_for(cfg, SAMPLE_NUMERO, None, avulsa, SAMPLE_CENTS))),
        ("Lavagem — cliente identificado",
         "Só quando o cliente pediu e o documento veio de um cadastro dele "
         "(carteira, matrícula no totem ou vínculo manual), com nome legal "
         "confirmado. O nome vai impresso na nota exatamente como enviado.",
         dps_mod.build_dps_xml(
             dps_data_for(cfg, SAMPLE_NUMERO, tomador, identificada,
                          SAMPLE_CENTS))),
        ("Recarga de carteira",
         "A recarga é o fato gerador do dinheiro da carteira. A lavagem paga "
         "com saldo já recarregado não gera nota — o dinheiro dela já foi "
         "declarado aqui.",
         dps_mod.build_dps_xml(
             dps_data_for(cfg, SAMPLE_NUMERO, tomador, recarga,
                          SAMPLE_CENTS))),
    ]


def _text(root: etree._Element, path: str) -> str:
    found = root.find(path, namespaces={None: NFSE_NS})
    return "" if found is None or found.text is None else found.text


def _linhas(root: etree._Element) -> list[tuple[str, str]]:
    """Read the rendered fields back out of the XML that was actually built.

    Deliberately not read off the DpsData: this is the document, and anything
    `build_dps_xml` stops writing must disappear from the page too.
    """
    inf = root.find(f"{{{NFSE_NS}}}infDPS")
    cpf = _text(inf, f"{{{NFSE_NS}}}toma/{{{NFSE_NS}}}CPF")
    cnpj = _text(inf, f"{{{NFSE_NS}}}toma/{{{NFSE_NS}}}CNPJ")
    nome = _text(inf, f"{{{NFSE_NS}}}toma/{{{NFSE_NS}}}xNome")
    if cpf or cnpj:
        tomador = f"{nome} — {'CPF' if cpf else 'CNPJ'} {cpf or cnpj}"
    else:
        tomador = "sem tomador informado"
    serv = f"{{{NFSE_NS}}}serv/{{{NFSE_NS}}}cServ/{{{NFSE_NS}}}"
    val = f"{{{NFSE_NS}}}valores/{{{NFSE_NS}}}"
    return [
        ("prestador (CNPJ)",
         _text(inf, f"{{{NFSE_NS}}}prest/{{{NFSE_NS}}}CNPJ")),
        ("tomador", tomador),
        ("descrição do serviço", _text(inf, f"{serv}xDescServ")),
        ("código de tributação nacional", _text(inf, f"{serv}cTribNac")),
        # The XML carries "10.00" because the schema wants a point; the
        # operator reads a comma. The full document is one <details> below, so
        # nobody has to take this rendering's word for it.
        ("valor do serviço",
         "R$ " + _text(inf, f"{val}vServPrest/{{{NFSE_NS}}}vServ").replace(".", ",")),
        ("tributos aproximados (Simples)",
         _text(inf, f"{val}trib/{{{NFSE_NS}}}totTrib/"
               f"{{{NFSE_NS}}}pTotTribSN") + "%"),
        ("município de prestação", _text(inf, f"{{{NFSE_NS}}}cLocEmi")),
        ("série", _text(inf, f"{{{NFSE_NS}}}serie")),
        ("identificador do DPS", inf.get("Id", "")),
    ]


def _nota(titulo: str, nota: str, root: etree._Element) -> str:
    linhas = "".join(
        f"<tr><th>{html.escape(k)}</th><td>{html.escape(v)}</td></tr>"
        for k, v in _linhas(root))
    xml = html.escape(
        etree.tostring(root, pretty_print=True, encoding="unicode"))
    return f"""<section class="exemplo">
<h3>{html.escape(titulo)}</h3>
<p class="note">{html.escape(nota)}</p>
<table class="dps">{linhas}</table>
<details><summary>XML enviado à SEFIN (sem a assinatura)</summary>
<pre>{xml}</pre></details>
</section>"""


# Shared with /configuracao, which embeds the same example notas under a form
# that is about to change them. One copy, because a preview styled differently
# from the page it is quoted on invites the reading that it is a different
# preview.
EXTRA_CSS = """
.exemplo{margin:1.5rem 0}
table.dps{width:100%;border-collapse:collapse;margin:.5rem 0}
table.dps th{text-align:left;font-weight:500;opacity:.75;width:16rem;
 vertical-align:top;padding:.3rem .6rem .3rem 0}
table.dps td{padding:.3rem 0;overflow-wrap:anywhere}
pre{overflow-x:auto;font-size:.8rem;line-height:1.4}
td.ed{text-align:right;white-space:nowrap;font-size:.78rem;opacity:.55}
/* On a phone the 16rem label column left about 8rem for the value, so every
   field wrapped into a ragged two-line column and the page read as broken.
   Below the breakpoint the rows stack: label above value, full width, which is
   what a definition list would have been if this were not also a table on a
   desktop. `td.ed` (the "editável onde" marker) rides on the same line as the
   label rather than claiming a row of its own. */
@media (max-width: 34rem){
table.dps,table.dps tbody,table.dps tr{display:block;width:100%}
table.dps th,table.dps td{display:block;width:auto;padding:0}
table.dps th{font-size:.75rem;text-transform:uppercase;letter-spacing:.04em;
opacity:.6;padding-top:.7rem}
table.dps td{padding:.1rem 0 .35rem;border-bottom:1px solid var(--linha)}
td.ed{text-align:left;white-space:normal;border-bottom:0;padding-top:0}
pre{font-size:.72rem}
}
"""


def blocos(cfg: Config) -> str:
    """The example notas alone, for a page that supplies its own frame."""
    return "".join(_nota(t, n, r) for t, n, r in samples(cfg))


def _regime(codigo: str) -> str:
    """`regApTribSN` spelled out. The bare digit is meaningless to the person
    checking whether their accountant's answer is what got configured."""
    from ..perfil import OPCOES_REG_AP_TRIB_SN
    for valor, texto in OPCOES_REG_AP_TRIB_SN:
        if valor == codigo:
            return f"{codigo} — {texto}"
    return codigo


def _leiaute(cfg: Config) -> str:
    """Which layout goes out now, and when it flips. SSH-only (§4.9): a wrong
    date rejects every sale with E1235 (§6, two layouts)."""
    desde = cfg.nt009_desde
    agora = datetime.now(dps_mod.TZ)
    if dps_mod.leiaute_em(desde, agora) == dps_mod.LEIAUTE_NT009:
        return f"NT 009 (desde {desde:%d/%m/%Y %H:%M})"
    if desde is None:
        return "09/02/2026 (virada para a NT 009 não definida)"
    return f"09/02/2026 (NT 009 a partir de {desde:%d/%m/%Y %H:%M})"


def _config(cfg: Config) -> str:
    """What this deployment will put on every nota.

    Half of it is read-only and always will be: `AMBIENTE`, `CNPJ`, o município
    de emissão, a série and `EMIT_SINCE` are on §4.9's SSH-only list — the
    first three because they are concatenated into the DPS id (§4.3), the last
    because a form that can silently move the cutover guard is worse than every
    failure in CONTRACT. The other half moved to /configuracao (§4.4d), so the
    marks below say which is which rather than leaving the operator to find out
    by looking for a field that is not there.
    """
    itens = [
        ("CNPJ do prestador", formato.documento(cfg.cnpj), False),
        ("município de emissão (IBGE)", cfg.cod_municipio, False),
        ("série do DPS", cfg.serie_dps, False),
        ("emissão automática desde", cfg.emit_since or "— (não definida)", False),
        ("leiaute do DPS", _leiaute(cfg), False),
        ("código de tributação nacional", cfg.cod_trib_nacional, True),
        ("código NBS", cfg.cod_nbs or "— (não enviado)", True),
        ("município da prestação (IBGE)",
         cfg.cod_municipio_prestacao or "— (o mesmo da emissão)", True),
        ("regime de apuração no Simples", _regime(cfg.reg_ap_trib_sn), True),
        ("alíquota do Simples Nacional", formato.percentual(cfg.aliquota_sn), True),
        ("descrição — lavagem", cfg.descricao_servico, True),
        ("descrição — recarga", cfg.descricao_recarga, True),
    ]
    linhas = "".join(
        f"<tr><th>{html.escape(k)}</th><td>{html.escape(str(v))}</td>"
        f'<td class="ed">{"editável no painel" if editavel else "definido na instalação"}'
        "</td></tr>"
        for k, v, editavel in itens)
    return f'<table class="dps">{linhas}</table>'


def render(cfg: Config, css: str) -> str:
    amb = cfg.ambiente
    banner = (
        '<div class="amb producao">PRODUÇÃO — as notas emitidas aqui têm '
        'valor fiscal real</div>' if amb == "producao" else
        '<div class="amb homologacao">HOMOLOGAÇÃO — ambiente de teste. '
        'As notas emitidas aqui são <b>sem valor fiscal</b>.</div>')
    exemplos = blocos(cfg)
    return f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Painel: emissão</title><style>{css}{EXTRA_CSS}
</style></head><body><main>
<h1>Emissão de notas</h1>
<p class="note"><a href="/configuracao">alterar estes dados</a></p>
{banner}
<div class="erro">Pré-visualização — <b>não é documento fiscal</b>. Nada nesta
página foi emitido, e nenhuma delas tem chave de acesso: a chave só existe
depois que a SEFIN autoriza a nota.</div>
<h2>Como suas notas são emitidas</h2>
{_config(cfg)}
<p class="note">O que está marcado como editável se altera em
<a href="/configuracao">Configuração</a>. O resto foi definido na instalação e
só quem instalou o sistema pode mudar: CNPJ, município de emissão e série
entram no identificador da nota, que é o que impede este sistema de declarar a
mesma venda duas vezes.</p>
<h2>Exemplos</h2>
{exemplos}
<footer>A SEFIN copia a descrição e o nome do tomador para a nota exatamente
como enviados — ela confere o CPF/CNPJ, nunca o texto. O que estiver errado
aqui sai errado numa nota real.</footer>
</main></body></html>"""
