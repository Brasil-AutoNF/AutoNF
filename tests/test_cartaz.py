"""The QR poster (`admin/cartaz.py`).

The URL on this poster gets laminated and glued to a wall, and is discovered to
be wrong by customers who conclude the invoicing is broken. So the tests that
matter are the refusals: no configured URL means no poster, and a hostname
mismatch is shouted rather than quietly rendered.
"""
from __future__ import annotations

import re
from dataclasses import replace

import pytest

from washfiscal.admin import cartaz
from washfiscal.config import Branding

from .test_core import make_cfg

URL = "nfse.lavanderiax.com.br"


@pytest.fixture
def branding(tmp_path):
    return Branding(
        nome="Lavanderia X", titulo="Lavanderia X", marca="LAVANDERIA X",
        razao_social="Lavanderia X Ltda", cidade="Vitória/ES",
        cnpj="11.222.333/0001-81", whatsapp="", avaliacao_url="",
        logo_path=tmp_path / "logo.webp", portal_url=URL)


# --- must NOT: a poster is printed, so a wrong one is expensive -------------

def test_without_a_configured_url_there_is_no_poster(branding):
    """A missing poster costs a support call. A poster pointing at whoever
    shipped the template costs every customer who scans it."""
    body = cartaz.render(replace(branding, portal_url=""), ambiente="producao")
    assert "Cartaz indisponível" in body
    assert "WASHFISCAL_PORTAL_URL" in body
    assert "<svg" not in body          # nothing scannable was generated


def test_the_qr_never_comes_from_the_request(branding):
    """The Host header is caller-controlled. If it fed the QR, anyone could
    mint a poster pointing elsewhere and hand it to an operator to print."""
    body = cartaz.render(branding, host_visto="atacante.exemplo.com", ambiente="producao")
    assert "atacante.exemplo.com" not in _qr_payload(body)
    assert _qr_payload(body) == f"https://{URL}"


def test_a_hostname_mismatch_is_shouted_not_rendered_quietly(branding):
    body = cartaz.render(branding, host_visto="outra-coisa.com.br", ambiente="producao")
    assert "Não imprima este cartaz ainda" in body
    assert "outra-coisa.com.br" in body
    assert "WASHFISCAL_PORTAL_URL" in body


def test_the_warning_is_not_hidden_from_the_printer(branding):
    """Hiding it on paper would turn "operator ignores a red box" into
    "operator holds a clean poster with the wrong QR" — the silent failure the
    page exists to prevent.

    `\\.aviso(?![-\\w])` and not `\\.aviso`: the ambiente banner is `.aviso
    .aviso-amb` and *is* print-hidden on purpose, so the loose pattern this
    replaces could no longer tell the two apart. The rule being guarded is
    about the mismatch banner specifically.
    """
    body = cartaz.render(branding, host_visto="outra-coisa.com.br", ambiente="producao")
    assert not re.search(r"@media\s+print[^}]*\.aviso(?![-\w])[^}]*display:\s*none",
                         body)


def test_the_matching_hostname_prints_clean(branding):
    body = cartaz.render(branding, host_visto=URL, ambiente="producao")
    assert "Não imprima" not in body
    assert "Precisa da Nota Fiscal?" in body


def test_a_port_on_the_host_header_is_not_a_mismatch(branding):
    """The `ssh -L` case: a browser sends "host:8392" and the configured value
    never carries a port. Crying wolf here trains the operator to ignore it."""
    body = cartaz.render(branding, host_visto=f"{URL}:8392", ambiente="producao")
    assert "Não imprima" not in body


def test_no_host_header_at_all_renders_clean(branding):
    """HTTP/1.0 and curl without a Host: there is nothing to disagree with, so
    there is nothing to warn about."""
    assert "Não imprima" not in cartaz.render(branding, host_visto="", ambiente="producao")


# --- ambiente (§4.7) --------------------------------------------------------

def test_outside_producao_the_page_says_so(branding):
    """Onboarding puts tenants in homologação with the QR poster already on the
    wall. This is the page where the operator finds out."""
    body = cartaz.render(branding, ambiente="homologacao")
    assert "ambiente de teste" in body
    # Since §4.2c the warning is stronger than "these notas are not valid":
    # there are no notas at all, so a poster hung now sends customers to an
    # empty portal. The page has to say the thing that is actually true.
    assert "nenhuma nota é emitida" in body
    assert "encontrar nada no portal" in body


def test_in_producao_the_page_is_clean(branding):
    body = cartaz.render(branding, ambiente="producao")
    assert "ambiente de teste" not in body


def test_an_unknown_ambiente_warns_rather_than_going_quiet(branding):
    """Keyed on *not* produção, never on == "homologacao" (§4.7): a third
    ambiente must not fall through to "this poster is live"."""
    assert "ambiente de teste" in cartaz.render(branding, ambiente="")
    assert "ambiente de teste" in cartaz.render(branding, ambiente="staging")


def test_the_ambiente_warning_does_not_print(branding):
    """The opposite call from the hostname banner, and for the opposite reason:
    this poster is *correct* — same QR, same hostname before and after the
    cutover — so the sheet outlives the test and must not carry a warning that
    ages out on a wall nobody revisits."""
    body = cartaz.render(branding, ambiente="homologacao")
    assert re.search(r"@media\s+print[^}]*\.aviso-amb[^}]*display:\s*none", body)


def test_the_ambiente_is_required_so_no_call_site_goes_silently_unlabelled(branding):
    """A default would have to be produção (§4.7's `_page` precedent)."""
    with pytest.raises(TypeError):
        cartaz.render(branding)


def test_both_warnings_can_be_shown_at_once(branding):
    """A half-provisioned tenant in homologação hits both; neither may swallow
    the other."""
    body = cartaz.render(branding, host_visto="outra-coisa.com.br",
                         ambiente="homologacao")
    assert "Não imprima" in body
    assert "ambiente de teste" in body


# --- what it puts on the wall ----------------------------------------------

def _qr_payload(body: str) -> str:
    """Decode the rendered SVG back into the string it encodes.

    The whole poster is one URL wrapped in decoration, so the only assertion
    worth making is on what a phone actually reads — not on the markup around
    it. Round-trips through segno's own matrix.
    """
    import segno
    svg = body[body.index("<svg"):body.index("</svg>") + 6]
    for candidate in (f"https://{URL}", f"http://{URL}", URL):
        if segno.make(candidate, error="m").svg_inline(
                scale=1, border=cartaz.BORDER, omitsize=True) == svg:
            return candidate
    return "<no match>"


def test_a_scheme_is_added_when_the_operator_omits_one(branding):
    """A camera reads a bare hostname as text and offers a web search, which on
    a wall poster is indistinguishable from the QR being broken."""
    assert _qr_payload(cartaz.render(branding, ambiente="producao")) == f"https://{URL}"


def test_a_configured_scheme_is_respected(branding):
    b = replace(branding, portal_url="https://nfse.lavanderiax.com.br/")
    assert b.cartaz_url == "https://nfse.lavanderiax.com.br"
    assert b.cartaz_host == "nfse.lavanderiax.com.br"


def test_the_hostname_is_printed_for_whoever_cannot_scan(branding):
    assert URL in cartaz.render(branding, ambiente="producao")


def test_no_third_party_assets(branding):
    """§4.7: the portal discloses no visitor IP to anyone else's server. The
    hand-made posters in docs/ pull Sora from Google Fonts; this one must not."""
    body = cartaz.render(branding, ambiente="producao")
    assert "googleapis" not in body
    assert "gstatic" not in body
    assert "//" not in body.split("<style>")[1].split("</style>")[0].replace(
        "https://", "")     # no protocol-relative or absolute asset URLs in CSS
    assert "src=\"/logo\"" in body
    assert "url('/font')" in body


def test_the_qr_is_vector_so_it_survives_being_enlarged(branding):
    body = cartaz.render(branding, ambiente="producao")
    assert "<svg" in body
    assert "viewBox" in body
    assert "data:image/png" not in body


@pytest.mark.parametrize("formato,largura", [("a5", "148.0mm"), ("a6", "105.0mm")])
def test_both_paper_sizes_render(branding, formato, largura):
    body = cartaz.render(branding, formato, ambiente="producao")
    assert largura in body
    assert f"size: {formato.upper()} portrait" in body


def test_an_unknown_format_falls_back_rather_than_failing(branding):
    """A typo in a query string must not cost the operator their poster."""
    body = cartaz.render(branding, "a3", ambiente="producao")
    assert "148.0mm" in body


# --- the config layer -------------------------------------------------------

def test_the_portal_url_has_no_default(monkeypatch):
    """The one setting that must never be inherited: a default would point a
    new tenant's poster at whoever shipped the template."""
    monkeypatch.delenv("WASHFISCAL_PORTAL_URL", raising=False)
    assert Branding.from_env("11222333000181").portal_url == ""


def test_setting_only_the_url_still_warns_about_the_unset_name(monkeypatch):
    """A tenant who set their URL but not their name is exactly who most needs
    the "this page still shows the placeholder" warning — so PORTAL_URL is kept out
    of the vars that decide `unconfigured`."""
    for var in ("WASHFISCAL_EMPRESA_NOME", "WASHFISCAL_EMPRESA_TITULO",
                "WASHFISCAL_EMPRESA_MARCA", "WASHFISCAL_EMPRESA_RAZAO",
                "WASHFISCAL_EMPRESA_CIDADE", "WASHFISCAL_WHATSAPP",
                "WASHFISCAL_AVALIACAO_URL", "WASHFISCAL_LOGO_PATH"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("WASHFISCAL_PORTAL_URL", URL)
    b = Branding.from_env("11222333000181")
    assert b.portal_url == URL
    assert b.unconfigured is True


# --- over HTTP --------------------------------------------------------------

@pytest.fixture
def http(tmp_path, monkeypatch):
    """The real portal, with a portal_url configured, on a loopback port."""
    import threading
    from http.server import ThreadingHTTPServer

    from washfiscal.admin import portal
    from washfiscal.core import db

    cfg = make_cfg(tmp_path)
    db.connect(cfg.db_path).close()
    monkeypatch.setenv("WASHFISCAL_PORTAL_URL", URL)
    portal._Handler.cfg = cfg
    portal._Handler.branding = Branding.from_env(cfg.cnpj)
    portal._Handler.limiter = portal.RateLimiter()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), portal._Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_the_route_is_public_and_answers_html(http):
    """A poster on a wall is public, and the page carries nothing else — no
    document, no query, nothing rate-limiting protects."""
    from .test_portal import get

    status, raw, headers = get(f"{http}/cartaz")
    assert status == 200
    assert headers["Content-Type"].startswith("text/html")
    body = raw.decode()
    assert "Precisa da Nota Fiscal?" in body
    assert URL in body


def test_the_served_page_verifies_its_own_hostname(http):
    """Loading it over 127.0.0.1 is a genuine mismatch with the configured
    hostname, so the real server must say so — this is the self-check working,
    not a test artefact."""
    from .test_portal import get

    _, raw, _ = get(f"{http}/cartaz")
    assert "Não imprima este cartaz ainda" in raw.decode()


def test_the_format_comes_through_the_query_string(http):
    from .test_portal import get

    _, raw, _ = get(f"{http}/cartaz?formato=a6")
    assert "size: A6 portrait" in raw.decode()
