"""First-run enrolment — the tenant sets their own login (§4.9, `docs/onboarding.md` §7).

Until this existed, a tenant's login was minted by whoever held the shell:
`washfiscal admin-senha` prints two lines, somebody pastes them into that
tenant's `.env`, and the container is restarted. That works for one box whose
operator wrote the program. It does not work for a laundromat per container,
where the person who needs the panel has a browser and nothing else.

**This is the one narrow exception to §4.9's SSH-only list**, and the shape of
the exception is what keeps the rule intact:

- **The page requires the *absence* of a login, and a session is proof of its
  presence.** The property §4.9 protects is that a stolen session must never be
  able to change the login. That is untouched here, because the two states are
  mutually exclusive *by construction* rather than by a check somebody could
  forget: `/inscrever` is served only while `Credentials.load` finds nothing,
  and the moment it writes one the route stops existing for the life of the
  deployment. There is no edit path, no reset, no "forgot my password" — losing
  the login is still an SSH problem, exactly as it was.
- **A bootstrap token gates it.** An unenrolled deployment with a published
  admin hostname is reachable by strangers, and §4.9 is explicit that telling
  an anonymous visitor a deployment is one password away is an invitation. The
  token is the answer: it is printed to the container log at startup, so
  whoever deployed the tenant reads it with `docker logs` and hands it over,
  and it cannot be reached from the internet. It is single-use, expires in 24
  hours, and a fresh one is printed on every restart while the deployment stays
  unenrolled — so "I lost the code" is a restart, not a support call.
- **It is throttled exactly like the login**, on the same `auth.Throttle` and
  the same `_who` key, because an unenrolled hostname is the one moment this
  deployment is worth guessing at.

The second factor follows `auth.exige_segundo_fator` rather than the original
§7 sketch, which predated `5c62e2b` and required TOTP unconditionally. Produção
must enrol it — the panel there refuses to start on a password alone, so
letting a tenant skip it would mint a login that cannot open the page it was
just created for. Homologação may skip it, for the reason that relaxation
exists: moving a base32 seed onto a phone is the hardest step of onboarding and
this is the deployment somebody is trying to get working for the first time.
The page offers it either way and says which ambiente it is in.
"""
from __future__ import annotations

import hmac
import json
import logging
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import segno

from . import auth

log = logging.getLogger("washfiscal.inscricao")

# Long enough that a token handed over at the end of one working day still
# works the next morning; short enough that a forgotten unenrolled container
# does not keep a live enrolment path open for the rest of the year.
TOKEN_TTL = 24 * 60 * 60

# The password the tenant chooses guards the same panel as the operator's, so
# it gets the same floor `admin-senha` enforces.
SENHA_MINIMA = 12

from .. import segredo  # noqa: E402
from ..segredo import MODO_SEGREDO  # noqa: E402,F401  (re-exported)


def novo_token() -> str:
    """Three hyphenated groups — 48 bits, and readable down a phone line.

    Shaped rather than raw hex because the realistic delivery is a human
    reading it off `docker logs` to another human. 48 bits is far past what the
    throttle and the global ceiling let anyone search, and the token's real job
    is to keep a stranger who finds an unenrolled hostname from walking in, not
    to resist an offline attack — there is nothing here to take offline.
    """
    raw = secrets.token_hex(6)
    return f"{raw[0:4]}-{raw[4:8]}-{raw[8:12]}"


@dataclass(frozen=True)
class Proposta:
    """A half-finished enrolment: the password is settled, the factor is not.

    Held in memory on the `Inscricao`, never written and never put in a hidden
    form field. The continuation token is what the second step presents, so the
    password hash and the candidate TOTP secret never travel back through the
    browser — the secret does, once, as a QR the tenant is meant to scan, but
    the hash never does.
    """
    user: str
    password_hash: str
    totp_secret: str
    continuacao: str
    # The termo version the tenant ticked on the way here, or empty. Carried
    # rather than assumed: the acceptance is written at the same instant as the
    # login, and a future caller that proposed without an acceptance must not
    # end up minting a marker saying somebody agreed to something.
    termo_versao: str = ""


class Inscricao:
    """The enrolment window for one unenrolled deployment.

    One deployment enrols once, so this holds a single token and at most one
    pending proposal. It is created only when there is no login to protect, and
    the server drops it the moment one exists.
    """

    def __init__(self, ttl: float = TOKEN_TTL):
        self._lock = threading.Lock()
        self._ttl = ttl
        self._token = novo_token()
        self._expira = time.time() + ttl
        self._pendente: Proposta | None = None

    @property
    def token(self) -> str:
        """For the startup log line and for tests. Never rendered on a page."""
        return self._token

    def expirado(self, now: float | None = None) -> bool:
        return (now if now is not None else time.time()) >= self._expira

    def token_valido(self, oferecido: str, now: float | None = None) -> bool:
        """Constant-time, and expiry is checked first so a stale token cannot
        be distinguished from a wrong one by timing."""
        if self.expirado(now):
            return False
        return hmac.compare_digest(oferecido.strip(), self._token)

    def propor(self, user: str, password_hash: str,
               termo_versao: str = "") -> Proposta:
        """Settle the password, mint a candidate second factor, and hand back a
        continuation the second step can present.

        Replaces any previous proposal: a tenant who typed their password, went
        away and came back should get a clean second step rather than a stale
        one, and only the most recent can be completed anyway.
        """
        p = Proposta(user=user, password_hash=password_hash,
                     totp_secret=auth.new_totp_secret(),
                     continuacao=secrets.token_urlsafe(24),
                     termo_versao=termo_versao)
        with self._lock:
            self._pendente = p
        return p

    def pendente(self, continuacao: str) -> Proposta | None:
        with self._lock:
            p = self._pendente
        if p is None or not continuacao:
            return None
        return p if hmac.compare_digest(continuacao, p.continuacao) else None

    def descartar(self) -> None:
        with self._lock:
            self._pendente = None


def gravar(data_dir: Path, user: str, password_hash: str,
           totp_secret: str | None) -> Path:
    """Write the login marker, 0600, atomically, and never over an existing one.

    The refusal on an existing file is belt and braces — the route is only
    served while `Credentials.load` finds nothing — but it is the check that
    makes "this can never overwrite a login" true of the *function* rather than
    only of its one caller. A future second caller inherits the guarantee.

    Nothing here is logged but the names and whether each is set, on the same
    reasoning as `perfil.Grupo.gravar`: the log is a file in /data that rides
    into the weekly backup (§7).
    """
    path = Path(data_dir) / auth.ADMIN_MARKER
    if path.exists():
        raise FileExistsError(
            f"{path} already holds a login; enrolment cannot replace one")
    payload = json.dumps(
        {
            "user": user,
            "password_hash": password_hash,
            "totp_secret": totp_secret or "",
            "inscrito_em": datetime.now(timezone.utc).replace(
                microsecond=0).isoformat(),
        },
        ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    # Protected before it is filled and before the rename, so the file is
    # never briefly readable under its final name; sealed on Windows.
    segredo.gravar_texto(path, payload, cifrar=True)
    log.info("Login inscrito: user=%s, segundo_fator=%s", user,
             "sim" if totp_secret else "nao")
    return path


def aviso_inicial(token: str, port: int) -> str:
    """The startup line whoever deploys the tenant reads out of `docker logs`.

    It names the port rather than a hostname because this process does not know
    one: the admin hostname is a Traefik label or a tunnel route, decided
    outside the container.
    """
    return (
        "INSCRIÇÃO: nenhum login configurado. O painel está servindo apenas "
        f"/inscrever na porta {port}.\n"
        "Abra https://<hostname-admin>/inscrever e informe o código: "
        f"{token}\n"
        "O código vale 24 h, serve uma vez só, e um novo é impresso a cada "
        "reinício enquanto não houver login."
    )


# --- pages ------------------------------------------------------------------

def _qr(uri: str) -> str:
    """Inline SVG, so it is markup rather than a fetch — the admin CSP is
    `default-src 'none'` and an external or data: image would need a directive
    this surface deliberately does not send."""
    return segno.make(uri, error="m").svg_inline(scale=3, border=2,
                                                 omitsize=True)


def _pagina(css: str, titulo: str, corpo: str) -> str:
    return f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>WashFiscal — {titulo}</title><style>{css}</style></head><body>
{corpo}
</body></html>"""


# What a tenant has to have in hand before any of this works. It is on the
# first page rather than discovered one step at a time because every one of
# these comes from somewhere else — an accountant, a certificadora, another
# company's portal — and finding out about the third one at step three means
# an install abandoned half-done, with a login minted and nothing behind it.
#
# The A1 is named as a file on purpose. An A3 *cannot* work here: its private
# key is non-exportable by design, and this program needs the key in memory to
# sign the DPS and to open mTLS to SEFIN. A tenant who buys the wrong
# certificate finds out after paying for it.
PRE_REQUISITOS = (
    ("O código de inscrição",
     "Quem instalou o sistema tem esse código. Ele vale por 24 horas."),
    ("O certificado digital A1 da empresa, em arquivo, e a senha dele",
     "É o arquivo .pfx ou .p12 que a certificadora entrega. Precisa ser A1: "
     "o certificado A3, aquele em cartão ou token, não serve aqui."),
    ("O login e a senha da VendPago",
     "Os mesmos que você usa no site deles. É por aí que o sistema lê as "
     "vendas da lavanderia; sem isso nada aparece e nenhuma nota sai."),
    # Named in the future tense on purpose: `/importar` (`docs/onboarding.md`
    # §5) is designed and not built, so the chave is something the tenant needs
    # *to hand* rather than something a page consumes today. Promising the
    # automation before it exists would make the first page of the product a
    # page that lies.
    ("A chave de acesso de uma nota que você já emitiu à mão",
     "São os 50 caracteres de uma NFS-e desta mesma empresa, emitida antes de "
     "instalar o sistema. É dela que saem os seus dados fiscais, e é a data "
     "dela que diz a partir de quando este sistema pode emitir sem declarar "
     "de novo o que você já declarou à mão."),
    ("Um celular com aplicativo autenticador",
     "Para o segundo fator do seu login. Serve qualquer um dos aplicativos "
     "de código de verificação."),
)


def render_inicio(css: str, erro: str = "") -> str:
    """Step one: what this is, what you need, and the code.

    It says nothing about *which* deployment this is. A stranger who finds this
    hostname learns that a WashFiscal install here has not been set up yet,
    which is unavoidable — the page has to exist for the tenant to use it. What
    they must not also learn is whose it is, so there is no company name, no
    CNPJ and no ambiente here, and the termo, which names both parties, waits
    behind the code.

    The explanation and the prerequisites are the page's real work. Before
    them this was a bare password form on a hostname somebody had been handed
    over WhatsApp, which asked a laundromat owner to invent a credential for a
    system nobody had described to them.
    """
    aviso = f'<div class="erro">{_escape(erro)}</div>' if erro else ""
    passos = "".join(
        f"<li><b>{_escape(t)}</b><span>{_escape(d)}</span></li>"
        for t, d in PRE_REQUISITOS)
    return _pagina(css, "instalação", f"""<form class="login largo" method="post"
 action="/inscrever">
<h1>Instalar o WashFiscal</h1>
<p class="note">Este sistema emite as notas fiscais de serviço da sua
lavanderia sozinho. Ele lê as vendas no portal da VendPago, emite cada nota na
SEFIN com o certificado digital da sua empresa e publica para o cliente uma
página onde ele consulta a nota dele pelo CPF. Você acompanha tudo por este
painel: o que já foi declarado, o que ainda não foi, e quanto falta para o
certificado vencer.</p>
<p class="note">Ele <strong>não</strong> escolhe a sua alíquota nem substitui a
sua contabilidade. Essas decisões continuam suas e do seu contador, e o termo
na próxima página diz exatamente quais são.</p>

<h2>O que você vai precisar</h2>
<ul class="passos">{passos}</ul>
<p class="note">Não precisa ter tudo agora para criar o acesso. Depois de
entrar, o painel mostra a lista do que ainda falta e leva você a cada
passo.</p>

<h2>Começar</h2>
{aviso}
<label for="t">código de inscrição</label>
<input id="t" name="token" autocomplete="off" autofocus
 placeholder="0000-0000-0000">
<button type="submit">Continuar</button>
</form>""")


def render_termo(css: str, cfg, token: str, erro: str = "") -> str:
    """Step two: the termo, then the login.

    Both on one page, and in that order, because this is the moment the
    acceptance is worth anything (`admin/termo.py`): the person choosing the
    login is by construction the tenant. Writing the acceptance is deferred to
    the same instant as the login itself, so an enrolment abandoned here leaves
    no marker claiming somebody agreed to something.

    The token rides in a hidden field rather than being exchanged for a
    continuation. It is the same browser that typed it a moment ago, the token
    is not consumed until the enrolment completes, and the alternative is a
    second piece of server state whose expiry is one more thing to get wrong.
    """
    from . import termo as _termo
    aviso = f'<div class="erro">{_escape(erro)}</div>' if erro else ""
    return _pagina(css, "termo e acesso", f"""<form class="login largo"
 method="post" action="/inscrever/acesso">
<h1>Termo e criação do acesso</h1>
<input type="hidden" name="token" value="{_escape(token)}">
<p class="note">Leia o termo abaixo. Ele descreve quem responde pelo quê: o
imposto é declarado em nome da sua empresa, e as decisões fiscais continuam
sendo suas.</p>
<div class="termo">{_termo.texto(cfg)}</div>
<div class="aceite">
<input type="checkbox" id="aceite" name="aceite" value="1">
<label for="aceite">Li e aceito o termo de responsabilidade, versão
{_termo.TERMO_VERSAO}.</label>
</div>

<h2>Criar o seu acesso</h2>
{aviso}
<label for="u">escolha um nome de usuário</label>
<input id="u" name="usuario" autocomplete="username" value="operador">
<label for="s">escolha uma senha</label>
<input id="s" name="senha" type="password" autocomplete="new-password">
<label for="s2">repita a senha</label>
<input id="s2" name="senha2" type="password" autocomplete="new-password">
<p class="note">Mínimo de {SENHA_MINIMA} caracteres. Esta senha abre o painel
que instala o certificado, define a alíquota das notas e mostra o faturamento.
Guarde-a onde você guarda as suas senhas.</p>
<button type="submit">Continuar</button>
</form>""")


def render_indisponivel(css: str) -> str:
    """Every route but `/inscrever` while this deployment is unenrolled.

    503 rather than 404: the pages exist, they are just not being served yet,
    and a tenant who bookmarked the panel deserves to be told which way to go
    instead of meeting a bare not-found. It carries no data of any kind, which
    is what makes answering an anonymous request with a real page acceptable.
    """
    return _pagina(css, "ainda não configurado", """<main>
<h1>Ainda não configurado</h1>
<p class="note">Este sistema ainda não tem um login, e por isso nenhuma outra
página está sendo servida. Quem instalou o sistema tem o código de
inscrição.</p>
<p><a href="/inscrever">Criar o acesso →</a></p>
</main>""")


def render_segundo_fator(css: str, cfg, proposta: Proposta,
                         erro: str = "") -> str:
    """Step two: the authenticator, required in produção and offered elsewhere.

    The secret is shown as a QR *and* as text. The QR is the desktop path; the
    text is the phone path, because a tenant reading this page on the phone
    that would do the scanning cannot scan it, and telling them to find a
    second device is how this step gets skipped.
    """
    exige = auth.exige_segundo_fator(cfg.ambiente)
    uri = auth.otpauth_uri(proposta.user, proposta.totp_secret)
    aviso = f'<div class="erro">{_escape(erro)}</div>' if erro else ""
    if exige:
        nota_pular = """<p class="note">Em produção o segundo fator é
obrigatório: o painel se recusa a abrir sem ele. A emissão das notas não
depende disto — o daemon continua declarando normalmente.</p>"""
        botao_pular = ""
    else:
        nota_pular = """<p class="note">Você pode deixar para depois: em
homologação o painel abre só com a senha. <strong>Antes do corte para
produção</strong> o autenticador passa a ser obrigatório, ou o painel para de
abrir no dia em que a lavanderia entra em operação.</p>"""
        botao_pular = ('<button type="submit" name="pular" value="1" '
                       'class="secundario">Deixar para depois</button>')
    return _pagina(css, "segundo fator", f"""<form class="login" method="post"
 action="/inscrever/concluir">
<h1>Segundo fator</h1>
<p class="note">Aponte o seu aplicativo autenticador para o código abaixo, ou
digite a chave à mão.</p>
{aviso}
<input type="hidden" name="continuacao" value="{_escape(proposta.continuacao)}">
<div class="qrbox">{_qr(uri)}</div>
<p class="note">chave: <code>{_escape(proposta.totp_secret)}</code></p>
{auth_dica()}
<label for="c">código do aplicativo</label>
<input id="c" name="codigo" inputmode="numeric" autocomplete="one-time-code"
 maxlength="6" pattern="[0-9]*">
{nota_pular}
<button type="submit">Concluir</button>
{botao_pular}
</form>""")


def auth_dica() -> str:
    """The same suggestion the login page makes, from the same list."""
    apps = " · ".join(
        f'<a href="{url}" rel="noreferrer">{nome}</a>'
        for nome, url in auth.APLICATIVOS)
    return (f'<p class="note">Qualquer aplicativo de código de verificação '
            f'serve — por exemplo {apps}. Se você já usa um, cadastre este '
            f'sistema nele.</p>')


def _escape(s: str) -> str:
    import html
    return html.escape(s, quote=True)
