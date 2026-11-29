"""The one script on the admin surface, and the hash that permits it.

The panel is script-free by policy — `default-src 'none'`, no `script-src` —
and that is what makes an XSS there unable to execute. "Testar conexão" needed
the single exception: it logs into VendPago and scrapes a token, which takes
seconds, and the page showed nothing until the response arrived. On a phone the
natural response to a dead-looking button is a second press, which lands inside
`conexao.INTERVALO` and answers with a 429 telling the tenant to wait. The
missing feedback was manufacturing the error.

Two properties, and a drift between them fails *silently* in the browser, which
is why they are asserted rather than trusted:

- the policy names a **hash**, never `'unsafe-inline'`, so nothing else runs;
- the hash covers exactly the bytes the page ships.
"""
from __future__ import annotations

import base64
import hashlib
import re
import threading

from washfiscal.admin import audit_view, credenciais, interativo

from .test_admin_auth import get, server  # noqa: F401
from .test_core import make_cfg


def test_the_policy_pins_a_hash_and_never_unsafe_inline(server):
    _, _, resp = get(server, "/entrar")
    csp = resp.headers["Content-Security-Policy"]
    assert "script-src" in csp
    assert interativo.SCRIPT_HASH in csp
    assert "'unsafe-inline'" not in csp.split("script-src")[1].split(";")[0]
    # Everything else stays shut.
    assert "default-src 'none'" in csp
    assert "object-src 'none'" in csp


def test_the_hash_covers_the_bytes_the_page_ships(tmp_path):
    """A stale hash does not widen the policy — it disables the script — but it
    does so with no error anywhere except the browser console, so it is worth a
    test rather than a review."""
    cfg = make_cfg(tmp_path)
    pagina = credenciais.render(cfg, audit_view.CSS,
                                credenciais.valores_atuais(cfg))
    corpo = re.search(r"<script>(.*?)</script>", pagina, re.S).group(1)
    digest = hashlib.sha256(corpo.encode("utf-8")).digest()
    esperado = "'sha256-" + base64.b64encode(digest).decode("ascii") + "'"
    assert esperado == interativo.SCRIPT_HASH


def test_it_is_the_only_script_on_the_surface(tmp_path, monkeypatch):
    """One exception stays one exception. A second script needs a second hash,
    deliberately — the moment this becomes 'unsafe-inline' the guarantee is
    gone for every page here, not only the one that wanted it."""
    from washfiscal.admin import configuracao, solicitar, termo
    from washfiscal.config import aliquota_estado
    cfg = make_cfg(tmp_path)
    paginas = (
        configuracao.render(cfg, audit_view.CSS,
                            configuracao.valores_atuais(cfg)),
        audit_view.render_aliquota(cfg, aliquota_estado(cfg)),
        audit_view.render_certificado(
            cfg, {"cert_days": 90, "cert_titular": "x",
                  "cert_expira": "2027-08-05", "janela": 0}),
        termo.render_pagina(audit_view.CSS, cfg, None),
        solicitar.render_identificar(cfg),
        audit_view.render_login(),
    )
    for pagina in paginas:
        assert "<script" not in pagina


def test_the_page_still_works_with_the_script_blocked(tmp_path):
    """Progressive enhancement in the strict sense: the button is an ordinary
    submit, so a browser that refuses the script still tests the connection."""
    cfg = make_cfg(tmp_path)
    pagina = credenciais.render(cfg, audit_view.CSS,
                                credenciais.valores_atuais(cfg))
    assert 'formaction="/credenciais/testar"' in pagina
    assert 'type="submit"' in pagina
    # Nothing about the probe depends on JavaScript running.
    assert "onclick" not in pagina


def test_the_script_reaches_out_to_nothing(tmp_path):
    """It marks a button busy. A script on this surface that could fetch, store
    or navigate would be worth far more than a spinner is."""
    corpo = interativo.SCRIPT
    for proibido in ("fetch", "XMLHttpRequest", "import", "eval",
                     "localStorage", "document.cookie", "location",
                     "WebSocket", "src="):
        assert proibido not in corpo, proibido


def test_the_script_never_disables_the_submitter():
    """The regression this pins, found on the pilot 2026-08-19.

    Which service to probe is carried as `servico=vendpago` from the pressed
    button's own name and value, and **a disabled control is not submitted**.
    The first version of the spinner set `b.disabled = true` inside the submit
    handler, i.e. before the browser serialised the form — so the field the
    handler dispatches on never arrived and every connection test answered
    *"Serviço desconhecido"* with perfectly good credentials.

    Nothing on the server could have caught it: the request was well-formed and
    the refusal was correct for what it received.
    """
    assert "disabled" not in interativo.SCRIPT


def test_the_double_press_guard_does_not_touch_the_payload(tmp_path):
    """The press it swallows is stopped in the stylesheet, where it cannot
    affect what gets posted."""
    cfg = make_cfg(tmp_path)
    pagina = credenciais.render(cfg, audit_view.CSS,
                                credenciais.valores_atuais(cfg))
    assert "pointer-events:none" in pagina
    assert "button[disabled]" not in pagina


def test_the_button_still_carries_the_service_it_probes(tmp_path):
    """The other half of the same defect: the value has to be on the button,
    because that is what makes one form probe two services."""
    cfg = make_cfg(tmp_path)
    pagina = credenciais.render(cfg, audit_view.CSS,
                                credenciais.valores_atuais(cfg))
    for servico in ("vendpago", "serpro"):
        assert f'name="servico" value="{servico}"' in pagina
