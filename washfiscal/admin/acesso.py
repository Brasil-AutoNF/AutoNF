"""`/acesso`: the tenant turns the authenticator on or off (AutoNF Windows).

Exists only where `auth.painel_local()` is true — a panel only the tenant's own
PC can reach, where the authenticator is the tenant's choice (operator
2026-12-16). On the box and the VPS the login stays §4.9's SSH-only item and
this page is not served.

Two acts, each narrower than "change the login":

- **Ligar** needs the password and the first code read off the new secret, so
  a secret nobody scanned is never enrolled. It only *adds* a factor: the
  page refuses when one already exists, so it can never replace a working
  authenticator with one the visitor controls.
- **Desligar** needs the password *and* a current code (`Credentials.check`
  demands it because a secret is enrolled), so a stolen session or a stolen
  password alone cannot remove it.

The user and the password hash are copied from the marker unchanged; the
file is written by the same sealed, atomic path as `inscricao.gravar`.
"""
from __future__ import annotations

import html
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path

from .. import segredo
from . import auth

log = logging.getLogger(__name__)

_BASE32 = re.compile(r"[A-Z2-7]{16,64}")


class AcessoRecusado(ValueError):
    """Refused; shown to the tenant verbatim."""


def segredo_valido(texto: str) -> bool:
    return bool(_BASE32.fullmatch(texto or ""))


def trocar_segundo_fator(data_dir, creds: auth.Credentials,
                         totp_secret: str | None) -> Path:
    """Rewrite the login marker with `totp_secret` (None = off)."""
    if not auth.painel_local():
        raise AcessoRecusado("O autenticador desta instalação é configurado "
                             "por quem instalou o sistema.")
    caminho = Path(data_dir) / auth.ADMIN_MARKER
    try:
        atual = json.loads(segredo.ler_texto(caminho))
    except (OSError, ValueError, segredo.SegredoIlegivel) as exc:
        raise AcessoRecusado("O login desta instalação não está no arquivo "
                             "do painel; nada foi alterado.") from exc
    if (atual.get("user") != creds.user
            or atual.get("password_hash") != creds.password_hash):
        raise AcessoRecusado("O login mudou enquanto a página estava aberta; "
                             "entre de novo.")
    if totp_secret is not None and not segredo_valido(totp_secret):
        raise AcessoRecusado("Chave do autenticador inválida.")
    atual["totp_secret"] = totp_secret or ""
    atual["segundo_fator_alterado_em"] = datetime.now(timezone.utc).replace(
        microsecond=0).isoformat()
    segredo.gravar_texto(caminho, json.dumps(atual, ensure_ascii=False,
                                             indent=2, sort_keys=True) + "\n",
                         cifrar=True)
    log.info("Segundo fator %s para %s", "ligado" if totp_secret else
             "desligado", creds.user)
    return caminho


def render(css: str, cfg, creds: auth.Credentials, confirmacao: str, *,
           novo_segredo: str = "", erro: str = "", ok: str = "") -> str:
    from .inscricao import _qr
    avisos = ""
    if erro:
        avisos += f'<div class="erro">{html.escape(erro)}</div>'
    if ok:
        avisos += f'<div class="okbox">{html.escape(ok)}</div>'
    if creds.dois_fatores:
        corpo = f"""<div class="okbox">O aplicativo autenticador está
<strong>ligado</strong>: entrar no painel e cada ação que grava pedem a senha e
o código de 6 números.</div>
<form class="login" method="post" action="/acesso/desligar">
<p>Para desligar, confirme com a senha e o código atual. Depois disso a senha
basta, neste computador.</p>
{confirmacao}
<button type="submit">Desligar o autenticador</button>
</form>"""
    else:
        uri = auth.otpauth_uri(creds.user, novo_segredo, issuer="AutoNF")
        corpo = f"""<div class="aviso">O aplicativo autenticador está
<strong>desligado</strong>: a senha basta para entrar e para cada ação que
grava. Ele é recomendado: com ele, quem descobrir a senha ainda precisa do seu
celular.</div>
<form class="login" method="post" action="/acesso/ligar">
<p>1. No aplicativo autenticador do celular, leia este código QR (ou digite a
chave).</p>
<div class="qrbox">{_qr(uri)}</div>
<p class="note">chave: <code>{html.escape(novo_segredo)}</code></p>
<input type="hidden" name="segredo" value="{html.escape(novo_segredo)}">
<p>2. Digite o código de 6 números que o aplicativo mostra, e a senha.</p>
<label for="n">código do aplicativo</label>
<input id="n" name="codigo_novo" inputmode="numeric" autocomplete="one-time-code"
 maxlength="6" pattern="[0-9]*">
<label for="s">senha</label>
<input id="s" name="senha" type="password" autocomplete="current-password">
<button type="submit">Ligar o autenticador</button>
</form>"""
    return f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Painel: acesso</title><style>{css}</style></head><body><main>
<h1>Acesso ao painel</h1>
<p class="note">Usuário: <strong>{html.escape(creds.user)}</strong>. Este painel
só abre neste computador.</p>
{avisos}
{corpo}
</main></body></html>"""
