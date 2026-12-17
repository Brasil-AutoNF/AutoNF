"""The only script the admin surface may run, and the hash that permits it.

The panel's CSP is `default-src 'none'` with no `script-src` at all, so this
surface has been script-free since it existed. That is worth keeping: it fronts
the certificate upload window and the tenant's whole ledger, and a surface with
no script cannot have an XSS that executes.

One page needed an exception. "Testar conexão" is a full form POST that logs
into VendPago's ERP and scrapes a token, which takes seconds — and the page
gives no sign it is working, because the response *is* the feedback and it has
not arrived yet. On a phone the browser's own progress bar is easy to miss, so
the natural response is to press again. That second press lands inside
`conexao.INTERVALO`, and the tenant's reward for pressing a button that looked
dead is a 429 telling them to wait 20 seconds. The missing feedback was
manufacturing the error.

**The exception is a hash, never `'unsafe-inline'`.** `script-src` permits
exactly the bytes below and nothing else: an injected `<script>` does not match
the digest and does not run, so the property "no attacker-supplied script
executes here" survives intact. The hash is computed from the constant at
import, so the two cannot drift — editing the script updates the header in the
same breath, and a stale hash would disable the script rather than widen the
policy.

The same script also carries the "Copiar" buttons of AutoNF's local pages
(`data-copiar`, §4.9c): a click copies the named read-only field. One script,
one hash; adding a handler to it changes the hash with it.

Keep it this way. If a second script ever seems necessary, add a second hash;
the moment this becomes `'unsafe-inline'` the guarantee is gone for every page
on the surface, not just the one that wanted it.
"""
from __future__ import annotations

import base64
import hashlib

# No external state, no network, no storage: it marks the pressed button busy
# and lets the browser submit. Progressive enhancement in the strict sense —
# with the script blocked, the form still posts and the page still works.
#
# **It must never set `disabled` on the submitter, and that is not a style
# preference.** Which button was pressed is carried as `servico=vendpago` from
# that button's own name and value, and a *disabled control is not submitted* —
# so disabling it inside the submit handler, before the browser serialises the
# form, silently drops the one field the handler dispatches on. The first
# version of this did exactly that, and every connection test answered
# "Serviço desconhecido" with perfectly good credentials (2026-08-19). The
# double-press it was trying to prevent is handled by `pointer-events` in the
# stylesheet instead, which changes nothing about what gets posted.
SCRIPT = """
document.addEventListener('submit', function (e) {
  var b = e.submitter;
  if (!b || b.formAction.indexOf('/credenciais/testar') === -1) return;
  b.textContent = 'Testando…';
  b.parentNode.classList.add('testando');
}, true);
document.addEventListener('click', function (e) {
  var b = e.target.closest('button[data-copiar]');
  if (!b) return;
  var campo = document.getElementById(b.getAttribute('data-copiar'));
  if (!campo) return;
  campo.select();
  if (navigator.clipboard) { navigator.clipboard.writeText(campo.value); }
  b.textContent = 'Copiado';
});
"""


def _hash(corpo: str) -> str:
    digest = hashlib.sha256(corpo.encode("utf-8")).digest()
    return "'sha256-" + base64.b64encode(digest).decode("ascii") + "'"


# What `script-src` has to name for SCRIPT to be allowed to run.
SCRIPT_HASH = _hash(SCRIPT)


def tag() -> str:
    """The `<script>` element, byte-identical to what the hash covers.

    The digest is over the element's *content*, so nothing may be added here —
    not a newline, not an attribute that changes the text node.
    """
    return f"<script>{SCRIPT}</script>"
