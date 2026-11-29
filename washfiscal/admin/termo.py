"""The tenant's termo de responsabilidade (`docs/termo-responsabilidade.md`).

A franchise install had no artifact recording who decided what. The tenant's
A1 private key sits on a server the fleet operator has root on; NFS-e go to
SEFIN under the tenant's CNPJ, at an alíquota somebody typed once, from a
cutover date set over SSH by a third party. Nothing told the tenant that the
fleet operator does not check those numbers, and nothing recorded that the
tenant had been told.

Four properties, and each one is a line the design document argues at length:

- **It cannot move the tax liability, and does not pretend to.** CTN art. 123:
  private agreements are not opposable to the Fazenda. The contribuinte is
  whoever owns the CNPJ on the nota. What this records is narrower and still
  worth having — *the division of decisions*, so that a later dispute has a
  written answer instead of a recollection.
- **It never gates emission.** A tenant who has not accepted keeps declaring
  tax. Gating the daemon on an acceptance click would be a new way for a
  deployment to stop declaring money silently, which is the failure the
  checklist exists to prevent, inverted. It is a checklist item and nothing
  else.
- **Versioned, not dated.** A termo does not rot on a calendar the way an
  alíquota does; it rots when it is *rewritten*. So `TERMO_VERSAO` sits beside
  the text, and an acceptance of an older version reads as not accepted —
  asking for the new text to be read rather than silently carrying consent
  forward onto words nobody agreed to.
- **The text is hardcoded**, on `/privacidade`'s precedent: the identities vary
  per deployment, the assertions do not. A configurable promise is not a
  promise.

**Where it is accepted is the whole evidentiary point.** The natural place
looks like a page behind the session, and that is where re-acceptance lives —
but a self-hosted tenant has one account, and if the fleet operator mints it
then a marker reading `aceito por <user>` could be the fleet operator's own
click. A signature the counterparty can produce proves nothing. So the first
acceptance rides on `/inscrever`: the person choosing the login is by
construction the tenant, on the one visit where nobody else is holding the
browser. `docs/termo-responsabilidade.md` §5.1 called `/inscrever` a
prerequisite for shipping this for exactly that reason.
"""
from __future__ import annotations

import html
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import auth

log = logging.getLogger(__name__)

TERMO_MARKER = "termo-aceito.json"

# Bump this when the text below changes in substance. Every acceptance of an
# older version stops counting, which is the mechanism: a tenant is asked to
# read what actually changed instead of being held to words they never saw.
TERMO_VERSAO = "1"
TERMO_DATA = "2026-08-13"

from .. import segredo  # noqa: E402
from ..segredo import MODO_SEGREDO  # noqa: E402,F401  (re-exported)

# The fleet operator, named in 6, 7, 8 and 9 because those clauses are
# assertions *by* somebody and an unnamed party cannot make them. Identifying
# both sides in full is ordinary for a Brazilian contract and the audience is a
# handful of franchisees behind a login — this text never reaches the public
# portal, where §4.7 forbids publishing a full document.
#
# Who that is belongs to the deployment, not to the code: it is set by whoever
# runs the server (WASHFISCAL_OPERADOR_NOME / _CPF in .env), never on the
# panel, because the tenant accepting the termo must not be able to rewrite
# who it binds. Unset — a self-hosted install, where nobody else administers
# the server — the clauses say "quem administra o servidor" instead of naming
# anyone.
OPERADOR_NOME_ENV = "WASHFISCAL_OPERADOR_NOME"
OPERADOR_CPF_ENV = "WASHFISCAL_OPERADOR_CPF"


@dataclass(frozen=True)
class Operador:
    """The three ways the clauses refer to the fleet operator."""
    apos_por: str     # "administrado por …"
    sujeito: str      # "… e X atua como"; capitalised where it opens a sentence
    nome_simples: str  # "do servidor administrado por …" in clause 9


def operador() -> Operador:
    nome = os.environ.get(OPERADOR_NOME_ENV, "").strip()
    cpf = os.environ.get(OPERADOR_CPF_ENV, "").strip()
    if nome and cpf:
        ident = f"<strong>{html.escape(nome)}</strong>, CPF {html.escape(cpf)}"
        return Operador(ident, ident, html.escape(nome))
    return Operador("<strong>terceiro</strong>",
                    "<strong>quem administra o servidor</strong>",
                    "terceiro")


@dataclass(frozen=True)
class Aceite:
    versao: str
    aceito_em: str
    aceito_por: str

    def atual(self) -> bool:
        return self.versao == TERMO_VERSAO


def marker_path(data_dir: Path) -> Path:
    return Path(data_dir) / TERMO_MARKER


def ler(data_dir: Path) -> Aceite | None:
    """The acceptance on file, or None. Never raises.

    A damaged marker reads as no acceptance, which is the safe direction here
    and the opposite of `Credentials.load`: there, "no login" locks a tenant
    out of their own panel, so a corrupt file falls back loudly; here it costs
    one re-read of a page, and treating unreadable consent as consent is the
    one outcome this file exists to prevent.
    """
    path = marker_path(data_dir)
    try:
        dados = json.loads(path.read_text(encoding="utf-8"))
        return Aceite(versao=str(dados["versao"]),
                      aceito_em=str(dados["aceito_em"]),
                      aceito_por=str(dados["aceito_por"]))
    except FileNotFoundError:
        return None
    except Exception:
        log.warning("Marcador do termo ilegível em %s; lendo como não aceito",
                    path)
        return None


def registrar(data_dir: Path, quem: str) -> Aceite:
    """Record that `quem` accepted the current version. Atomic, 0600.

    Overwriting a previous acceptance is correct and is the only write here:
    the marker holds *the current state of consent*, and the version it names
    is what makes an older acceptance stop counting. The history of who
    accepted what is the log, which rides into the weekly backup.
    """
    aceite = Aceite(
        versao=TERMO_VERSAO,
        aceito_em=datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        aceito_por=quem,
    )
    path = marker_path(data_dir)
    segredo.gravar_texto(path, json.dumps({"versao": aceite.versao,
                                           "aceito_em": aceite.aceito_em,
                                           "aceito_por": aceite.aceito_por},
                                          ensure_ascii=False, indent=2,
                                          sort_keys=True) + "\n")
    log.info("Termo v%s aceito por %s", aceite.versao, quem)
    return aceite


# --- the text ---------------------------------------------------------------

def _em_nome_de(cfg) -> str:
    """How to name the contribuinte, given how little we may know yet.

    Clause 1 says who owes the tax, so naming *another company* there is worse
    than naming none. At enrolment the fiscal profile has not been through the
    panel, and `Branding.razao_social` has a packaged default that fills in
    silently — which is fine on a portal header and not fine here.

    So this asks whether the razão social was actually *set*, by the panel or by
    the installer, rather than reading `Branding`, which cannot tell a value
    from its own fallback. `Branding.unconfigured` is nearly this test and not
    quite: it goes false as soon as *any* branding variable is set, so a tenant
    who set only their trade name would have had somebody else's razão social
    put in clause 1.
    """
    from ..config import format_cnpj
    from ..perfil import PORTAL
    try:
        gravado = PORTAL.aplicar(cfg.data_dir, cfg.ambiente).get(
            "empresa_razao", "")
    except Exception:
        gravado = ""
    razao = (gravado
             or os.environ.get("WASHFISCAL_EMPRESA_RAZAO", "")).strip()
    cnpj = format_cnpj(cfg.cnpj)
    # The preposition contracts, so the whole fragment is built here rather
    # than dropped into a sentence that reads "em nome de a empresa".
    if not razao:
        return f"em nome da empresa de CNPJ {cnpj}"
    return f"em nome de <strong>{html.escape(razao)}</strong>, CNPJ {cnpj}"


def _maiuscula(fragmento: str) -> str:
    """Capitalise the first letter after any leading tags, for a fragment that
    opens a sentence. A person's name is left as written."""
    i = 0
    while fragmento.startswith("<", i):
        i = fragmento.index(">", i) + 1
    return fragmento[:i] + fragmento[i:i + 1].upper() + fragmento[i + 1:]


def texto(cfg) -> str:
    """The termo itself, as HTML. Hardcoded but for the two identities."""
    quem = _em_nome_de(cfg)
    op = operador()
    return f"""<h2>Termo de responsabilidade</h2>
<p class="note">Versão {TERMO_VERSAO}, de {_br(TERMO_DATA)}.</p>

<h3>1. Quem declara</h3>
<p>As notas fiscais de serviço (NFS-e) emitidas por este sistema saem
{quem}, com o certificado digital A1 dessa empresa e sob a sua
inscrição municipal. Essa empresa é a contribuinte perante o Fisco. A
responsabilidade tributária pelos documentos emitidos é dela e não é
transferida pelo uso deste sistema nem por este termo.</p>

<h3>2. Quais decisões são suas</h3>
<p>O sistema declara aquilo que foi configurado. As decisões abaixo são do
contribuinte e do seu contador. O sistema as registra e as aplica, mas não as
verifica:</p>
<ul>
<li>a <strong>alíquota</strong> divulgada em cada nota, que acompanha a faixa
de receita do Simples Nacional e muda na agenda do seu contador;</li>
<li>o <strong>código de tributação nacional</strong> e demais parâmetros
fiscais;</li>
<li>a <strong>data de início da emissão</strong>: o que foi recebido antes
dela nunca é declarado automaticamente, para não declarar duas vezes o que já
foi declarado à mão;</li>
<li><strong>quando o CPF do cliente vai na nota</strong>, apenas quando o
cliente pediu identificação e a base tem o nome dele tal como consta na
Receita. Fora disso a nota sai sem tomador identificado.</li>
</ul>

<h3>3. O que o sistema não faz</h3>
<p>Não escolhe a alíquota, não confere os seus números com os do seu contador,
não decide quem é o tomador e não substitui a contabilidade da empresa. Não há
qualquer garantia de que a configuração informada corresponda ao regime
tributário correto da empresa.</p>

<h3>4. O que cabe a você acompanhar</h3>
<p>O sistema informa; o acompanhamento é seu:</p>
<ul>
<li>manter o <strong>certificado A1 válido</strong>. Vencido, nada é
emitido;</li>
<li>conferir, no <strong>extrato mensal</strong> do painel, o total
<strong>não declarado</strong>, que é o que já foi recebido e ainda não virou
nota;</li>
<li>conferir o restante do extrato do mês e <strong>guardá-lo</strong>.</li>
</ul>

<h3>5. Guarda dos documentos</h3>
<p>As duas metades do que este sistema registra não correm o mesmo risco, e
vale saber qual é qual:</p>
<ul>
<li><strong>O que já foi declarado está na SEFIN</strong>, que é a autoridade
sobre ele. Os XML autorizados também ficam guardados nesta instalação e, caso a
instalação seja perdida, podem ser obtidos novamente junto à SEFIN. A guarda
fiscal desses documentos pelo prazo legal continua sendo sua obrigação. Peça a
cópia dos XML sempre que precisar entregá-los ao seu contador.</li>
<li><strong>O que ainda não foi declarado só existe aqui.</strong> As recargas
são lidas de um feed que serve apenas o dia corrente: uma recarga já lida e
ainda não faturada, virado o dia, não pode ser reconstruída de nenhuma outra
fonte.</li>
</ul>
<p>Por isso a base local <strong>não é backup</strong>, e o extrato mensal
exportado é o seu registro independente: é o que permite conferir, mês a mês, o
que foi declarado e o que ficou pendente, sem depender desta instalação.</p>

<h3>6. Hospedagem e acesso</h3>
<p>Quando o sistema roda em servidor administrado por {op.apos_por}, essa pessoa possui
acesso administrativo ao servidor e, por consequência, aos dados e ao
<strong>certificado digital A1</strong> ali armazenados. Esse acesso é o
necessário para operar e manter o serviço e não é usado para nenhuma outra
finalidade. Se essa condição não for aceitável para a sua empresa, a instalação
pode ser feita em servidor próprio, mantendo o certificado sob a sua guarda
exclusiva, inclusive migrando uma instalação já existente, na forma do item
9.</p>

<h3>7. Dados pessoais (LGPD)</h3>
<p>Em relação aos dados dos seus clientes, a empresa emitente é a
<strong>controladora</strong> (art. 5º, VI) e {op.sujeito} atua como
<strong>operador</strong> (art. 5º, VII), tratando esses dados exclusivamente
conforme necessário para prestar o serviço e segundo as instruções da
controladora. O portal de consulta ao cliente não usa cookies nem rastreadores
e não registra o documento consultado, conforme a página de privacidade.</p>

<h3>8. Limitação</h3>
<p>O sistema é fornecido no estado em que se encontra, sem garantia de
disponibilidade ininterrupta. {_maiuscula(op.sujeito)} não responde por tributo, multa ou
acréscimo decorrente de parâmetro fiscal informado pelo contribuinte, nem por
indisponibilidade dos sistemas da Receita Federal, da SEFIN Nacional ou da
prefeitura. Nada aqui exclui responsabilidade por <strong>dolo ou culpa
grave</strong>.</p>

<h3>9. Encerramento e migração para servidor próprio</h3>
<p>Você pode, a qualquer momento, encerrar o uso do serviço ou migrar esta
instalação para servidor próprio (item 6). Em qualquer dos dois casos, mediante
pedido seu:</p>
<ul>
<li><strong>Você recebe os seus dados primeiro</strong>, em até
<strong>15 dias</strong>: a base de dados da instalação, os XML autorizados de
todas as notas emitidas e o extrato de todos os meses, em formato aberto.</li>
<li><strong>Depois da entrega, os seus dados são eliminados</strong> do
servidor administrado por {op.nome_simples}, em até <strong>30 dias</strong>,
incluindo o certificado digital A1, as credenciais de acesso e eventuais
cópias. A eliminação é confirmada a você por escrito (LGPD, art. 15 e 16).</li>
<li><strong>A guarda fiscal pelo prazo legal permanece sua</strong> e, a partir
da eliminação, depende apenas dos arquivos entregues. É por isso que a entrega
antecede a eliminação, e não o contrário.</li>
</ul>
<p>Como o certificado digital A1 esteve armazenado em servidor administrado por
terceiro, recomenda-se que, ao migrar, você emita um novo certificado e deixe
de usar o anterior.</p>"""


def _br(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).strftime("%d/%m/%Y")
    except ValueError:
        return iso


# --- the page ---------------------------------------------------------------

def _confirmacao(cfg) -> str:
    """Senha, plus the code only where an authenticator is enrolled.

    Deliberately a local copy of the `form.login` shape rather than an import
    from `audit_view`, which imports this module. The decision itself is not
    duplicated: it is `auth.sem_segundo_fator`, once, for the whole panel.
    """
    senha = ('<label for="s">senha</label>'
             '<input id="s" name="senha" type="password"'
             ' autocomplete="current-password">')
    if auth.sem_segundo_fator(cfg.data_dir):
        return f'<p class="note">{html.escape(auth.SEM_FATOR_NOTA)}</p>{senha}'
    return (senha + '<label for="c">código do aplicativo</label>'
            '<input id="c" name="codigo" inputmode="numeric"'
            ' autocomplete="one-time-code" maxlength="6" pattern="[0-9]*">')


def render_pagina(css: str, cfg, aceite: "Aceite | None", erro: str = "",
                  ok: str = "") -> str:
    """`/termo`, behind the session: read it, and re-accept when it changed.

    Re-acceptance asks for both factors, on `/aliquota`'s reasoning: a stolen
    cookie must not be able to produce a record that the tenant agreed to
    something. Reading it asks for nothing beyond the session — a document
    nobody can re-read without a ceremony is a document nobody re-reads.
    """
    avisos = ""
    if erro:
        avisos += f'<div class="erro">{html.escape(erro)}</div>'
    if ok:
        avisos += f'<div class="okbox">{html.escape(ok)}</div>'

    if aceite is None:
        estado = ('<div class="aviso">Ninguém aceitou este termo nesta '
                  'instalação ainda. Leia abaixo e confirme.</div>')
    elif aceite.atual():
        estado = (f'<div class="okbox">Versão {html.escape(aceite.versao)}, '
                  f'aceita por {html.escape(aceite.aceito_por)} em '
                  f'{_br(aceite.aceito_em[:10])}.</div>')
    else:
        estado = (f'<div class="aviso">Você aceitou a versão '
                  f'{html.escape(aceite.versao)}. O texto mudou desde então e '
                  f'agora está na versão {TERMO_VERSAO}. Leia o texto atual e '
                  f'confirme de novo.</div>')

    return f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>WashFiscal — termo</title><style>{css}</style></head><body><main>
<h1>Termo de responsabilidade</h1>
<p class="note"><a href="/comecar">← voltar para o que falta configurar</a></p>
{avisos}
{estado}
<div class="termo">{texto(cfg)}</div>
<p class="note">Aceitar não muda nada no funcionamento do sistema: as notas
continuam sendo emitidas do mesmo jeito, aceito ou não. O que isto registra é
que você leu quem responde pelo quê.</p>
<form class="login" method="post" action="/termo">
<div class="aceite">
<input type="checkbox" id="aceite" name="aceite" value="1">
<label for="aceite">Li e aceito o termo, versão {TERMO_VERSAO}.</label>
</div>
{_confirmacao(cfg)}
<button type="submit">Registrar o aceite</button>
</form>
</main></body></html>"""
