"""Connecting the owner's AI (the Muse) to `mcp-serve`, over OAuth (§4.9b).

The Muse — like Claude's web connectors — will not take a bearer token typed
by hand: it registers itself (RFC 7591), sends the owner's browser to an
authorization page, and swaps the code for a token with PKCE S256. This module
is that small authorization server's state, and the `/muse` panel page.

The "senha de conexão" is what the owner types on the authorization page. It
is generated here (never chosen), shown on the panel behind the login, and
sealed at rest (`muse-conexao.json`, DPAPI on Windows). Issued tokens are kept
**as SHA-256 only** in `muse-tokens.json`; a new password or switching the
connection off revokes every one of them.

What the connection reaches does not change: `mcp.py`'s five read-only,
masked tools (§4.9b's four rules). That is why one factor is enough here.

The public address is a Cloudflare quick tunnel the AutoNF service starts
while the connection is on (`muse-tunel.json`, written by the service). It
points at `mcp-serve` only, never at the panel. **A quick tunnel's address
changes every time it restarts** (a reboot, the service restarting), and the
connector in the Muse must then be edited to the new address: fine for a
demonstration, not for daily use. A named tunnel on the tenant's own domain is
the fix, and is not built.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .. import segredo

log = logging.getLogger(__name__)

CONEXAO = "muse-conexao.json"
TOKENS = "muse-tokens.json"
TUNEL = "muse-tunel.json"

ESCOPO = "auditoria"
ACESSO_VALIDADE = 3600
RENOVACAO_VALIDADE = 30 * 86400
CODIGO_VALIDADE = 300
MAX_CLIENTES = 20
# Where an authorization may send the code back. Exact match only.
RETORNOS = (
    "https://agent.meta.ai/api/hatch/oauth/callback",
    "https://muse.ai/api/hatch/oauth/callback",
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
)


def _hash(valor: str) -> str:
    return hashlib.sha256(valor.encode()).hexdigest()


def pkce(verificador: str) -> str:
    return base64.urlsafe_b64encode(
        hashlib.sha256(verificador.encode()).digest()).rstrip(b"=").decode()


def nova_senha() -> str:
    """Easy to read aloud and to type on a phone: 4 groups of 4."""
    alfabeto = "abcdefghjkmnpqrstuvwxyz23456789"
    return "-".join("".join(secrets.choice(alfabeto) for _ in range(4))
                    for _ in range(4))


# --- the connection ----------------------------------------------------------

def ler_conexao(data_dir) -> dict | None:
    try:
        dados = json.loads(segredo.ler_texto(Path(data_dir) / CONEXAO))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, segredo.SegredoIlegivel) as exc:
        log.error("muse: %s ilegível: %s", CONEXAO, exc)
        return None
    return dados if isinstance(dados, dict) else None


def ligado(data_dir) -> bool:
    c = ler_conexao(data_dir)
    return bool(c and c.get("ligado") and c.get("senha"))


def senha_confere(data_dir, tentativa: str) -> bool:
    c = ler_conexao(data_dir)
    if not c or not c.get("ligado") or not c.get("senha"):
        return False
    return hmac.compare_digest(tentativa.strip().encode(),
                               str(c["senha"]).encode())


def gravar_conexao(data_dir, *, ligar: bool, nova: bool, quem: str) -> dict:
    """On/off, and a new password when asked (or when there is none yet).

    Any change that is not "on, same password" revokes every token issued."""
    atual = ler_conexao(data_dir) or {}
    senha = atual.get("senha") if not nova else None
    senha = senha or nova_senha()
    dados = {"ligado": ligar, "senha": senha,
             "alterado_em": datetime.now().astimezone().isoformat(
                 timespec="seconds"), "alterado_por": quem}
    segredo.gravar_texto(Path(data_dir) / CONEXAO,
                         json.dumps(dados, ensure_ascii=False) + "\n",
                         cifrar=True)
    if nova or not ligar:
        EstadoOAuth(data_dir).revogar()
    return dados


def senha_preparada(data_dir) -> str:
    """The connection password, made (switched off) on the first visit.

    The 0.1.6 test expected the page to show it before the tunnel is on, so
    the owner can set the Muse up with it in hand. A password on a switched-off
    connection opens nothing: `senha_confere` refuses while `ligado` is false.
    """
    conexao = ler_conexao(data_dir)
    if conexao and conexao.get("senha"):
        return str(conexao["senha"])
    return str(gravar_conexao(data_dir, ligar=False, nova=False,
                              quem="painel")["senha"])


def ler_tunel(data_dir) -> dict | None:
    try:
        dados = json.loads((Path(data_dir) / TUNEL).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return dados if isinstance(dados, dict) else None


def url_publica(data_dir) -> str | None:
    t = ler_tunel(data_dir) or {}
    url = str(t.get("url") or "")
    return url.rstrip("/") if url.startswith("https://") else None


# --- OAuth state (hashes only on disk) ----------------------------------------

@dataclass
class Codigo:
    cliente: str
    retorno: str
    desafio: str
    vence: float


class EstadoOAuth:
    """Clients and tokens of the authorization server, in one private file.

    One lock per process; `mcp-serve` is the only writer while it runs (the
    panel only revokes, which is a whole-file replace)."""

    _trava = threading.Lock()

    def __init__(self, data_dir) -> None:
        self.caminho = Path(data_dir) / TOKENS

    def _ler(self) -> dict:
        try:
            dados = json.loads(self.caminho.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            dados = {}
        if not isinstance(dados, dict):
            dados = {}
        for chave in ("clientes", "tokens", "renovacoes"):
            if not isinstance(dados.get(chave), dict):
                dados[chave] = {}
        return dados

    def _gravar(self, dados: dict) -> None:
        segredo.gravar_texto(self.caminho, json.dumps(dados) + "\n")

    def registrar_cliente(self, nome: str, retornos: list[str]) -> str:
        with self._trava:
            dados = self._ler()
            cid = "muse-" + secrets.token_urlsafe(12)
            clientes = dados["clientes"]
            clientes[cid] = {"nome": nome[:80], "retornos": retornos,
                             "criado": time.time()}
            for velho in sorted(clientes, key=lambda c: clientes[c]["criado"])[
                    :max(0, len(clientes) - MAX_CLIENTES)]:
                del clientes[velho]
            self._gravar(dados)
            return cid

    def retornos(self, cid: str) -> list[str] | None:
        c = self._ler()["clientes"].get(cid)
        return list(c.get("retornos") or []) if c else None

    def emitir(self, cid: str, agora: float) -> dict:
        acesso, renovacao = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with self._trava:
            dados = self._ler()
            dados["tokens"] = {h: t for h, t in dados["tokens"].items()
                               if t.get("vence", 0) > agora}
            dados["renovacoes"] = {h: t for h, t in dados["renovacoes"].items()
                                   if t.get("vence", 0) > agora}
            dados["tokens"][_hash(acesso)] = {"cliente": cid,
                                              "vence": agora + ACESSO_VALIDADE}
            dados["renovacoes"][_hash(renovacao)] = {
                "cliente": cid, "vence": agora + RENOVACAO_VALIDADE}
            self._gravar(dados)
        return {"access_token": acesso, "token_type": "Bearer",
                "expires_in": ACESSO_VALIDADE, "refresh_token": renovacao,
                "scope": ESCOPO}

    def trocar_renovacao(self, renovacao: str, agora: float) -> str | None:
        with self._trava:
            dados = self._ler()
            r = dados["renovacoes"].pop(_hash(renovacao), None)
            self._gravar(dados)
        if not r or r.get("vence", 0) <= agora:
            return None
        return str(r.get("cliente") or "") or None

    def token_valido(self, acesso: str, agora: float) -> bool:
        t = self._ler()["tokens"].get(_hash(acesso))
        return bool(t and t.get("vence", 0) > agora)

    def revogar(self) -> None:
        with self._trava:
            self._gravar({"clientes": {}, "tokens": {}, "renovacoes": {}})


# --- the panel page --------------------------------------------------------------

def _copiavel(ident: str, rotulo: str, valor: str) -> str:
    v = html.escape(valor)
    return (f'<label for="{ident}">{rotulo}</label>\n'
            f'<div class="copiar"><input id="{ident}" readonly value="{v}">'
            f'<button type="button" data-copiar="{ident}">Copiar</button></div>')


def render(css: str, cfg, confirmacao: str, *, erro: str = "",
           ok: str = "") -> str:
    from . import interativo
    conexao = ler_conexao(cfg.data_dir) or {}
    on = bool(conexao.get("ligado"))
    url = url_publica(cfg.data_dir)
    tunel = ler_tunel(cfg.data_dir) or {}
    avisos = ""
    if erro:
        avisos += f'<div class="erro">{html.escape(erro)}</div>'
    if ok:
        avisos += f'<div class="okbox">{html.escape(ok)}</div>'
    if not on:
        estado = ('<div class="aviso">A conexão com o Muse está '
                  '<strong>desligada</strong>. Nada deste computador fica '
                  'acessível pela internet.</div>')
        acoes = f"""<form class="login" method="post" action="/muse/ligar">
{confirmacao}
<button type="submit">Ligar a conexão</button>
</form>"""
        # The address of a quick tunnel only exists once it runs (it is made
        # by Cloudflare at each start), so it is named and explained here, not
        # invented; the password is ready now (`senha_preparada`).
        dados = ('<label for="u">endereço do conector</label>\n'
                 '<p class="note" id="u">Aparece aqui assim que a conexão for '
                 'ligada: o endereço é criado pela Cloudflare quando o túnel '
                 'abre, e muda a cada reinício do computador ou do serviço.'
                 '</p>\n'
                 + _copiavel("p", "senha de conexão",
                             senha_preparada(cfg.data_dir))
                 + '\n<p class="note">A senha só passa a valer com a conexão '
                 'ligada.</p>')
    else:
        if url:
            endereco = _copiavel("u", "endereço do conector", url + "/mcp")
        elif tunel.get("erro"):
            endereco = (f'<div class="erro">O túnel não abriu: '
                        f'{html.escape(str(tunel["erro"]))}</div>')
        else:
            endereco = ('<div class="aviso">Abrindo o túnel… recarregue a '
                        'página em alguns segundos.</div>')
        estado = ('<div class="okbox">A conexão com o Muse está '
                  '<strong>ligada</strong>. O endereço abaixo leva só às '
                  'perguntas de leitura sobre as notas, nunca a este '
                  'painel.</div>')
        dados = (endereco + "\n"
                 + _copiavel("p", "senha de conexão", str(conexao.get("senha") or ""))
                 + """
<form method="post" action="/muse/testar"><button type="submit">Testar conexão</button></form>
<p class="note">O endereço muda quando o computador ou o serviço do AutoNF
reinicia (túnel rápido da Cloudflare). Se o Muse parar de responder, abra esta
página, copie o endereço novo e edite o conector no Muse.</p>""")
        acoes = f"""<form class="login" method="post" action="/muse/nova-senha">
<p>Gerar uma senha nova desconecta o Muse (e qualquer outro aplicativo que
tenha sido conectado); depois é só conectar de novo com a senha nova.</p>
{confirmacao}
<button type="submit">Gerar nova senha</button>
<button type="submit" formaction="/muse/desligar">Desligar a conexão</button>
</form>"""
    return f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Painel: conectar ao Muse</title><style>{css}
.copiar{{display:flex;gap:.5em}}.copiar input{{flex:1}}</style></head>
<body>{interativo.tag()}<main>
<h1>Conectar ao Muse</h1>
<p>O Muse (o assistente da Meta) pode responder perguntas sobre as suas notas:
quanto foi declarado no mês, se tem venda sem nota, achar a nota de um
cliente. Ele só <strong>lê</strong>: não emite, não cancela e não muda nada.
CPF, CNPJ e nomes chegam a ele mascarados.</p>
{avisos}
{estado}
{dados}
{acoes}
<h2>Como adicionar no Muse</h2>
<ol>
<li>Ligue a conexão aqui e espere o endereço aparecer.</li>
<li>No Muse, abra as configurações de <strong>conectores</strong> e escolha
adicionar um <strong>conector personalizado (MCP)</strong>.</li>
<li>Dê o nome <em>AutoNF</em> e cole o <strong>endereço do conector</strong>.</li>
<li>O Muse abre uma página "Conectar o AutoNF": cole a <strong>senha de
conexão</strong> e toque em Autorizar.</li>
<li>Pergunte, por exemplo: "está tudo declarado este mês?"</li>
</ol>
</main></body></html>"""


def testar(cfg, abrir=None) -> tuple[bool, str]:
    """The button: one GET to the public address's discovery document."""
    import urllib.request
    url = url_publica(cfg.data_dir)
    if not url:
        return False, "O túnel ainda não tem endereço."
    abrir = abrir or urllib.request.urlopen
    try:
        with abrir(f"{url}/.well-known/oauth-protected-resource",
                   timeout=15) as r:
            corpo = json.loads(r.read(16384))
        if corpo.get("resource") == url + "/mcp":
            return True, "Conexão funcionando: o endereço responde pela internet."
        return False, "O endereço respondeu, mas não é este AutoNF."
    except Exception as exc:     # the tenant needs the reason, not a 500
        return False, f"O endereço não respondeu: {type(exc).__name__}"
