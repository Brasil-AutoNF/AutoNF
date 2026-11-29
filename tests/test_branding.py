"""Per-deployment portal branding (config.Branding + admin/portal.py).

One container image serves every client, so everything that names the
operating company comes from the environment. Two things are load-bearing
here and each has a test below:

  * the packaged defaults are placeholders that name nobody, and a deployment
    that has set nothing is flagged, never silently published;
  * a client who configures their own identity must not inherit ANY of the
    placeholders, least of all as the LGPD controller (§4.7).
"""
from __future__ import annotations

import threading
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from washfiscal import perfil
from washfiscal.admin import portal
from washfiscal.config import Branding, format_cnpj, format_phone
from washfiscal.core import db

from .test_core import make_cfg
from .test_portal import CPF, get, insert_invoice

BRANDING_VARS = (
    "WASHFISCAL_EMPRESA_NOME", "WASHFISCAL_EMPRESA_TITULO",
    "WASHFISCAL_EMPRESA_MARCA", "WASHFISCAL_EMPRESA_RAZAO",
    "WASHFISCAL_EMPRESA_CIDADE", "WASHFISCAL_WHATSAPP",
    "WASHFISCAL_AVALIACAO_URL", "WASHFISCAL_LOGO_PATH",
)

OUTRO_CNPJ = "11222333000181"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """A stray WASHFISCAL_EMPRESA_* in the developer's shell must not decide
    whether these tests pass."""
    for var in BRANDING_VARS:
        monkeypatch.delenv(var, raising=False)


# --- formatting --------------------------------------------------------------

def test_cnpj_is_formatted_for_display():
    assert format_cnpj(OUTRO_CNPJ) == "11.222.333/0001-81"
    assert format_cnpj("11.222.333/0001-81") == "11.222.333/0001-81"


def test_a_cnpj_that_is_not_14_digits_is_passed_through_untouched():
    # Never crash a page over a malformed setting; show what was configured.
    assert format_cnpj("123") == "123"
    assert format_cnpj("") == ""


@pytest.mark.parametrize("raw,expected", [
    ("5527999990000", "(27) 99999-0000"),   # with country code
    ("27999990000", "(27) 99999-0000"),     # without
    ("(27) 99999-0000", "(27) 99999-0000"), # already formatted
    ("2733211234", "(27) 3321-1234"),       # landline, 8 digits
])
def test_phone_formatting(raw, expected):
    assert format_phone(raw) == expected


@pytest.mark.parametrize("raw", ["", "123", "abc", "5527"])
def test_an_unparseable_phone_yields_empty_not_a_half_number(raw):
    # The caller drops the whole contact block on '', which is the point:
    # a mangled number on a client-facing page is worse than none.
    assert format_phone(raw) == ""


# --- defaults ----------------------------------------------------------------

def test_the_packaged_defaults_name_nobody():
    """Unset is a placeholder that reads as unconfigured, never a real
    company: the first deployment's identity was the default once, and every
    new install would have introduced itself under it."""
    b = Branding.from_env(OUTRO_CNPJ)
    assert b.nome == "Lavanderia"
    assert b.titulo == "Lavanderia"
    assert b.marca == "LAVANDERIA"
    assert b.razao_social == "Razão social não informada"
    assert b.cidade == "Cidade não informada"
    assert b.cnpj == "11.222.333/0001-81"
    assert b.whatsapp == "" and not b.tem_contato
    assert b.avaliacao_url == ""
    assert b.logo_path.name == "logo.svg"
    assert b.logo_path.is_file()


def test_the_header_drops_the_uf_from_the_city(monkeypatch):
    monkeypatch.setenv("WASHFISCAL_EMPRESA_CIDADE", "Vitória/ES")
    assert Branding.from_env(OUTRO_CNPJ).cidade_curta == "Vitória"


def test_a_deployment_that_sets_every_value_gets_exactly_those(monkeypatch):
    """How an existing deployment keeps its identity across the change of
    defaults: every value explicit in its .env, nothing left to a fallback."""
    valores = {
        "WASHFISCAL_EMPRESA_NOME": "Lava Bem Lavanderias",
        "WASHFISCAL_EMPRESA_TITULO": "Lava Bem Centro",
        "WASHFISCAL_EMPRESA_RAZAO": "Lava Bem Servicos Ltda",
        "WASHFISCAL_EMPRESA_CIDADE": "Vitória/ES",
        "WASHFISCAL_WHATSAPP": "5527999990000",
        "WASHFISCAL_AVALIACAO_URL":
            "https://search.google.com/local/writereview?placeid=X",
        "WASHFISCAL_LOGO_PATH": "/share/washfiscal/logo.webp",
    }
    for k, v in valores.items():
        monkeypatch.setenv(k, v)
    b = Branding.from_env(OUTRO_CNPJ)
    assert (b.nome, b.titulo, b.marca, b.razao_social, b.cidade) == (
        "Lava Bem Lavanderias", "Lava Bem Centro", "LAVA BEM LAVANDERIAS",
        "Lava Bem Servicos Ltda", "Vitória/ES")
    assert b.whatsapp_display == "(27) 99999-0000"
    assert b.avaliacao_url.endswith("placeid=X")
    assert b.logo_path == Path("/share/washfiscal/logo.webp")
    assert b.unconfigured is False


# --- a client's own identity -------------------------------------------------

def test_the_trade_name_alone_drives_letterhead_and_title(monkeypatch):
    """The onboarding trap this guards: a client sets the obvious variable and
    silently keeps the previous tenant's name somewhere they never look."""
    monkeypatch.setenv("WASHFISCAL_EMPRESA_NOME", "Lava Bem Vitória")
    b = Branding.from_env(OUTRO_CNPJ)
    assert b.nome == "Lava Bem Vitória"
    assert b.titulo == "Lava Bem Vitória"
    assert b.marca == "LAVA BEM VITÓRIA"
    assert "Lavanderia" not in (b.nome + b.titulo + b.marca)


def test_title_and_letterhead_can_still_be_overridden(monkeypatch):
    monkeypatch.setenv("WASHFISCAL_EMPRESA_NOME", "Lava Bem")
    monkeypatch.setenv("WASHFISCAL_EMPRESA_TITULO", "Lava Bem Praia do Canto")
    monkeypatch.setenv("WASHFISCAL_EMPRESA_MARCA", "Lava Bem®")
    b = Branding.from_env(OUTRO_CNPJ)
    assert (b.nome, b.titulo, b.marca) == (
        "Lava Bem", "Lava Bem Praia do Canto", "Lava Bem®")


def test_the_cnpj_comes_from_the_fiscal_config_not_its_own_variable():
    # One source of truth: the CNPJ on the portal is the CNPJ that invoices.
    assert Branding.from_env(OUTRO_CNPJ).cnpj == "11.222.333/0001-81"


# --- the "still unconfigured" warning ---------------------------------------

def test_packaged_text_is_flagged_whatever_the_cnpj():
    """No CNPJ is special any more: unset is unconfigured everywhere."""
    assert Branding.from_env(OUTRO_CNPJ).unconfigured is True
    assert Branding.from_env("94580730000152").unconfigured is True


def test_a_configured_client_is_not_flagged(monkeypatch):
    monkeypatch.setenv("WASHFISCAL_EMPRESA_NOME", "Lava Bem")
    assert Branding.from_env(OUTRO_CNPJ).unconfigured is False


# --- rendering ---------------------------------------------------------------

@pytest.fixture
def server(tmp_path, request):
    cfg = make_cfg(tmp_path)
    conn = db.connect(cfg.db_path)
    portal._Handler.cfg = cfg
    portal._Handler.branding = Branding.from_env(
        getattr(request, "param", None) or cfg.cnpj)
    portal._Handler.limiter = portal.RateLimiter()
    portal._Handler.fetch_danfse = staticmethod(lambda chave: (200, b"%PDF-"))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), portal._Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield cfg, conn, f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def _consulta(base: str, doc: str) -> str:
    data = urllib.parse.urlencode({"doc": doc}).encode()
    req = urllib.request.Request(f"{base}/consulta", data=data)
    with urllib.request.urlopen(req) as resp:
        return resp.read().decode()


def test_a_clients_pages_carry_their_name_and_never_the_previous_tenants(
        monkeypatch, tmp_path):
    monkeypatch.setenv("WASHFISCAL_EMPRESA_NOME", "Lava Bem Vitória")
    monkeypatch.setenv("WASHFISCAL_EMPRESA_RAZAO", "Lava Bem Servicos Ltda")
    monkeypatch.setenv("WASHFISCAL_EMPRESA_CIDADE", "Vitória/ES")
    monkeypatch.setenv("WASHFISCAL_WHATSAPP", "5527333222111")
    cfg = make_cfg(tmp_path)
    db.connect(cfg.db_path)
    portal._Handler.cfg = cfg
    portal._Handler.branding = Branding.from_env(OUTRO_CNPJ)
    portal._Handler.limiter = portal.RateLimiter()
    portal._Handler.fetch_danfse = staticmethod(lambda chave: (200, b"%PDF-"))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), portal._Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        for path in ("/", "/privacidade"):
            body = get(base + path)[1].decode()
            assert "Lava Bem" in body
            assert "não informada" not in body
            assert "99999-0000" not in body
        privacidade = get(base + "/privacidade")[1].decode()
        # The LGPD controller must be the client, not us (§4.7).
        assert "Lava Bem Servicos Ltda" in privacidade
        assert "11.222.333/0001-81" in privacidade
        # Rendered with a non-breaking space, as the original page always was.
        assert "(27)&nbsp;33322-2111" in privacidade
        assert "wa.me/5527333222111" in privacidade
    finally:
        httpd.shutdown()


def test_the_privacy_promises_are_not_configurable(monkeypatch, server):
    """Identity varies per client; the assertions on that page do not (§4.7)."""
    _, _, base = server
    body = get(base + "/privacidade")[1].decode()
    assert "não utiliza cookies" in body
    assert "não é gravado por esta consulta" in body


def test_without_a_whatsapp_the_pages_still_route_the_client_somewhere(
        monkeypatch, tmp_path):
    monkeypatch.setenv("WASHFISCAL_EMPRESA_NOME", "Lava Bem")
    monkeypatch.setenv("WASHFISCAL_WHATSAPP", "")
    cfg = make_cfg(tmp_path)
    conn = db.connect(cfg.db_path)
    insert_invoice(conn, cpf=CPF)
    portal._Handler.cfg = cfg
    portal._Handler.branding = Branding.from_env(OUTRO_CNPJ)
    portal._Handler.limiter = portal.RateLimiter()
    portal._Handler.fetch_danfse = staticmethod(lambda chave: (200, b"%PDF-"))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), portal._Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        for body in (get(base + "/privacidade")[1].decode(),
                     _consulta(base, CPF)):
            assert "wa.me" not in body        # no dangling half-built link
            assert "WhatsApp" not in body
            assert "balcão" in body           # still told where to go
    finally:
        httpd.shutdown()


def test_no_review_url_hides_the_button(monkeypatch, tmp_path):
    monkeypatch.setenv("WASHFISCAL_AVALIACAO_URL", "")
    b = Branding.from_env(OUTRO_CNPJ)
    assert portal._avaliar(b) == ""
    assert "Avaliar no Google" not in portal.render_home(b, ambiente="producao")


# --- the logo ----------------------------------------------------------------

def test_a_client_logo_is_served_from_the_configured_path(
        monkeypatch, tmp_path, server):
    logo = tmp_path / "marca.png"
    logo.write_bytes(b"\x89PNG\r\n\x1a\n fake")
    monkeypatch.setenv("WASHFISCAL_LOGO_PATH", str(logo))
    _, _, base = server
    portal._Handler.branding = Branding.from_env(OUTRO_CNPJ)
    status, body, headers = get(base + "/logo")
    assert status == 200
    assert body == b"\x89PNG\r\n\x1a\n fake"
    assert headers["Content-Type"] == "image/png"


def test_a_missing_logo_costs_the_image_not_the_portal(
        monkeypatch, tmp_path, server):
    monkeypatch.setenv("WASHFISCAL_LOGO_PATH", str(tmp_path / "nao-existe.webp"))
    _, _, base = server
    portal._Handler.branding = Branding.from_env(OUTRO_CNPJ)
    assert get(base + "/logo")[0] == 404
    # The page itself must still render — a typo in a path is not an outage.
    assert get(base + "/")[0] == 200


# --- picking up a change made on the admin panel (§4.4d) ---------------------

@pytest.fixture
def portal_ao_vivo(tmp_path, monkeypatch):
    """A portal wired the way `serve` wires it, reload armed.

    The flag is what `serve` sets and nothing else does: `_Handler` state is
    class-level and shared by every test in the process, so a handler that
    reloads without a baseline would rewrite branding another test had just
    handed it.
    """
    cfg = make_cfg(tmp_path)
    db.connect(cfg.db_path)
    portal._Handler.cfg = cfg
    portal._Handler.branding = Branding.from_env(cfg.cnpj, cfg.data_dir,
                                                 cfg.ambiente)
    portal._Handler.limiter = portal.RateLimiter()
    portal._Handler.fetch_danfse = staticmethod(lambda chave: (200, b"%PDF-"))
    portal._Handler._recarrega = True
    portal._Handler._portal_stamp = perfil.PORTAL.stamp(cfg.data_dir)
    portal._Handler._endereco_env = None
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), portal._Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield cfg, f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        portal._Handler._recarrega = False
        portal._Handler._portal_stamp = None


def test_a_name_set_on_the_panel_reaches_the_portal_without_a_restart(
        portal_ao_vivo):
    """The daemon restarts itself when the fiscal profile moves; the portal
    cannot do that — killing it to change a phone number takes the
    client-facing page down. So it reloads, and until it does, the operator
    has set their name, seen it accepted, and is still introducing their
    customers to the previous tenant."""
    cfg, base = portal_ao_vivo
    assert "Cidade não informada" in get(base + "/")[1].decode()

    perfil.PORTAL.gravar(cfg.data_dir,
                         {"empresa_nome": "Lava Bem Vitória",
                          "empresa_razao": "Lava Bem Servicos Ltda",
                          "empresa_cidade": "Vitória/ES"},
                         "op", cfg.ambiente)

    corpo = get(base + "/")[1].decode()
    assert "Lava Bem Vitória" in corpo
    assert "Cidade não informada" not in corpo
    # ...including the LGPD controller, which is the one that is not cosmetic.
    privacidade = get(base + "/privacidade")[1].decode()
    assert "Lava Bem Servicos Ltda" in privacidade
    assert "Razão social não informada" not in privacidade


def test_an_unchanged_marker_does_not_rebuild_the_identity(portal_ao_vivo):
    """Compared by (mtime, size), like the certificate. The stat happens on
    every request — that is the cheap half; what must not happen on every
    request is re-deriving Branding on a page open to public traffic."""
    cfg, base = portal_ao_vivo
    perfil.PORTAL.gravar(cfg.data_dir, {"empresa_nome": "Lava Bem"}, "op",
                         cfg.ambiente)
    get(base + "/")
    depois = portal._Handler._portal_stamp
    get(base + "/")
    get(base + "/")
    assert portal._Handler._portal_stamp is depois


def test_no_deployment_inherits_a_contact_or_review_link():
    """Until 2026-11-27 every deployment defaulted to the first shop's WhatsApp
    and Google review page. Those are not labels: the WhatsApp is the LGPD art.
    18 channel, so another laundromat's customers would have sent their data
    requests to a different company, and rated a shop they never visited.
    Unset means empty, on every CNPJ."""
    b = Branding.from_env(OUTRO_CNPJ)
    assert b.whatsapp == ""
    assert not b.tem_contato
    assert b.avaliacao_url == ""


def test_a_tenant_can_still_set_both_explicitly(monkeypatch):
    monkeypatch.setenv("WASHFISCAL_WHATSAPP", "5511988887777")
    monkeypatch.setenv("WASHFISCAL_AVALIACAO_URL",
                       "https://search.google.com/local/writereview?placeid=X")
    b = Branding.from_env(OUTRO_CNPJ)
    assert b.whatsapp == "5511988887777"
    assert b.avaliacao_url.endswith("placeid=X")
