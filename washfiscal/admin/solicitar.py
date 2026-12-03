"""The two pages a tenant needs and could not reach: `/identificar`, `/cancelar`.

Both record a decision the tenant is the only one able to make, and both were
CLI-only — which on the first deployment was invisible, because the person with
the shell and the person a client asks at the counter are the same person. On a
franchise install they are not, and the consequences diverge:

- **`/identificar`** fills the half of the tomador rule that is not a binding:
  the legal name (§4.4b). Without it a client who asked for their CPF on the
  nota keeps getting anonymous ones and nobody can tell them why.
- **`/cancelar`** records a nota the tenant cancelled *by hand* at the Emissor
  Nacional. SEFIN never reports those back (§4.9), so an unrecorded one leaves
  the extrato counting money the tenant already undeclared — on the very page
  the termo tells them to check and keep.

Neither page writes the database. They write markers that the daemon drains
(`core/solicitacoes.py`); these render the forms and, just as importantly, the
three states a request can be in — because a request that the daemon refuses
must be visible to the person who made it, not only to whoever reads the logs.

Two things the design refuses on purpose:

- **No worklist.** `nome --pending` knows every document transacting without a
  legal name, and putting that list on a page turns "who asked to be
  identified" into "who could be identified" — the bulk-fill affordance whose
  result the operator had to reverse on 2026-07-15, 25 CPFs at a time. The
  form starts from the document the tenant was asked about.
- **`/cancelar` never cancels anything.** It records that a cancellation
  already happened elsewhere. A page that looked like a cancel button would be
  a way to subtract money from a statement while the nota stays live at SEFIN,
  which is the same shape as the duplicate-nota incident, inverted.
"""
from __future__ import annotations

import html

from ..config import Config
from ..core import ledger, solicitacoes
from . import auth

_TIPO_ROTULO = {"cancelamento": "cancelamento", "substituicao": "substituição"}


def _page(titulo: str, corpo: str) -> str:
    from .audit_view import CSS
    return (f'<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,'
            f'initial-scale=1"><title>WashFiscal — {html.escape(titulo)}'
            f'</title><style>{CSS}</style></head><body><main>{corpo}'
            f'</main></body></html>')


def _avisos(erro: str, ok: str) -> str:
    saida = ""
    if erro:
        saida += f'<div class="erro">{html.escape(erro)}</div>'
    if ok:
        saida += f'<div class="okbox">{html.escape(ok)}</div>'
    return saida


def _credenciais(cfg: Config) -> str:
    """The confirmation fields, with the code only where one is enrolled.

    `auth.sem_segundo_fator` is the single source of truth for this across the
    panel; see its docstring for why the rendering and the check are allowed to
    be decided separately.
    """
    senha = ('<label for="s">senha</label>'
             '<input id="s" name="senha" type="password" '
             'autocomplete="current-password">')
    if auth.sem_segundo_fator(cfg.data_dir):
        return f'<p class="note">{html.escape(auth.SEM_FATOR_NOTA)}</p>{senha}'
    return (senha
            + '<label for="c">código do aplicativo</label>'
              '<input id="c" name="codigo" inputmode="numeric" '
              'autocomplete="one-time-code" maxlength="6" pattern="[0-9]*">')


def _lista(cfg: Config) -> str:
    """Everything waiting, everything refused, and the last few applied.

    Refused comes first and is never collapsed: it is the only state that needs
    the tenant to do something, and it exists precisely because the daemon
    disagreed with something they typed after the page had already told them it
    was registered.
    """
    recusadas = solicitacoes.listar(cfg.data_dir, solicitacoes.RECUSADAS, 20)
    pendentes = solicitacoes.listar(cfg.data_dir, solicitacoes.PENDENTES, 20)
    aplicadas = solicitacoes.listar(cfg.data_dir, solicitacoes.APLICADAS, 10)
    if not (recusadas or pendentes or aplicadas):
        return ""

    saida = "<h2>Solicitações</h2>"
    if recusadas:
        saida += ('<div class="erro"><strong>Não foi possível aplicar:</strong>'
                  '<ul>')
        for s in recusadas:
            saida += (f"<li><code>{html.escape(s.chave_natural)}</code> — "
                      f"{html.escape(s.motivo_recusa)}</li>")
        saida += ("</ul><p>Corrija e envie de novo. Nada foi alterado por "
                  "estas.</p></div>")
    if pendentes:
        saida += ('<p class="note"><strong>Aguardando o sistema aplicar</strong>'
                  ' (leva até um ciclo, cerca de um minuto):</p><ul>')
        for s in pendentes:
            saida += (f"<li><code>{html.escape(s.chave_natural)}</code> — "
                      f"{html.escape(s.tipo)}, enviada por "
                      f"{html.escape(s.confirmado_por)}</li>")
        saida += "</ul>"
    if aplicadas:
        saida += '<p class="note">Aplicadas recentemente:</p><ul>'
        for s in aplicadas:
            saida += (f"<li><code>{html.escape(s.chave_natural)}</code> — "
                      f"{html.escape(s.tipo)}, "
                      f"{html.escape(s.confirmado_em[:10])}</li>")
        saida += "</ul>"
    return saida


def render_identificar(cfg: Config, erro: str = "", ok: str = "",
                       form: dict[str, str] | None = None) -> str:
    """The page that puts a client's legal name on their future notas (§4.4b).

    What the tenant typed is echoed back on a refusal, never the stored values:
    sending back a blank form after "esse CPF não é válido" discards the name
    they just read off the Emissor Nacional and makes them fetch it twice.
    """
    f = form or {}
    return _page("identificar cliente", f"""
<h1>Identificar um cliente na nota</h1>
<p class="note"><a href="/">← voltar para a auditoria</a> ·
<a href="/cancelar">registrar nota cancelada à mão</a></p>
{_avisos(erro, ok)}
<div class="erro"><strong>Só preencha esta página a pedido do cliente.</strong>
<p>O CPF de um cliente só vai na nota quando ele pediu para ser identificado.
Estar cadastrado no portal do cartão <em>não</em> é um pedido. Quem não pediu
continua recebendo nota sem tomador identificado e um recibo de atendimento —
esse é o comportamento correto, não uma falha.</p></div>
<h2>Dados do cliente</h2>
<p class="note">O nome precisa ser o <strong>nome legal</strong>, exatamente
como consta na Receita — consulte o CPF/CNPJ no Emissor Nacional e copie de lá.
A SEFIN imprime na nota exatamente o que enviamos, sem conferir: um nome
digitado de memória vira o nome oficial daquele documento fiscal.</p>
<form class="login" method="post" action="/identificar">
<label for="d">CPF ou CNPJ</label>
<input id="d" name="documento" inputmode="numeric" required
 value="{html.escape(f.get('documento', ''))}">
<label for="n">nome legal (como na Receita)</label>
<input id="n" name="nome_legal" required
 value="{html.escape(f.get('nome_legal', ''))}">
<label for="p">como o cliente pediu</label>
<input id="p" name="pedido" required placeholder="pediu no balcão em 12/08"
 value="{html.escape(f.get('pedido', ''))}">
{_credenciais(cfg)}
<button type="submit">Registrar identificação</button>
</form>
{_lista(cfg)}
<footer>Vale para as próximas notas. A nota já emitida sem identificação não
muda — para trocá-la é preciso cancelá-la ou substituí-la à mão no Emissor
Nacional e registrar isso em <a href="/cancelar">/cancelar</a>.</footer>""")


def render_cancelar(cfg: Config, erro: str = "", ok: str = "",
                    form: dict[str, str] | None = None) -> str:
    """Record a cancelamento/substituição already performed at the Emissor.

    The warning leads and is styled as an error box rather than a note, because
    the single most costly misreading of this page is that submitting it
    cancels a nota. It does not reach SEFIN at all.
    """
    f = form or {}
    tipo = f.get("evento", "cancelamento")
    opcoes = "".join(
        f'<option value="{t}"{" selected" if t == tipo else ""}>'
        f'{_TIPO_ROTULO[t]}</option>' for t in ledger.EVENTO_TIPOS)
    return _page("nota cancelada à mão", f"""
<h1>Registrar nota cancelada ou substituída</h1>
<p class="note"><a href="/">← voltar para a auditoria</a> ·
<a href="/identificar">identificar um cliente</a></p>
{_avisos(erro, ok)}
<div class="erro"><strong>Esta página não cancela nada.</strong>
<p>Ela apenas <em>registra</em> um cancelamento ou uma substituição que você já
fez à mão no Emissor Nacional. Faça primeiro lá; depois informe aqui, para que
o extrato pare de contar essa nota. A SEFIN nunca nos avisa desses eventos —
o que estiver registrado aqui é tudo o que o sistema sabe.</p></div>
<h2>A nota</h2>
<form class="login" method="post" action="/cancelar">
<label for="k">chave de acesso (50 caracteres)</label>
<input id="k" name="chave" autocapitalize="characters" required
 value="{html.escape(f.get('chave', ''))}">
<label for="t">o que aconteceu</label>
<select id="t" name="evento">{opcoes}</select>
<label for="sb">chave da nota substituta (só para substituição)</label>
<input id="sb" name="substituta" autocapitalize="characters"
 value="{html.escape(f.get('substituta', ''))}">
<label for="dt">data (AAAA-MM-DD, opcional)</label>
<input id="dt" name="ocorrido_em" placeholder="2026-08-13"
 value="{html.escape(f.get('ocorrido_em', ''))}">
<label for="m">motivo (opcional)</label>
<input id="m" name="motivo" value="{html.escape(f.get('motivo', ''))}">
{_credenciais(cfg)}
<button type="submit">Registrar</button>
</form>
{_lista(cfg)}
<footer>Cancelamento e substituição movem valores diferentes no extrato, e uma
nota só pode ter um dos dois. Se registrar o tipo errado, fale com quem
administra a instalação — corrigir é um comando à parte, de propósito.</footer>""")
