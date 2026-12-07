"""The operator login: what it lets through, and — mostly — what it does not.

The must-NOT case is the point of this file. A reporting page that leaks the
shop's whole ledger fails silently: nobody notices being logged in when they
should not be.
"""
from __future__ import annotations

import pytest

from washfiscal.admin import audit_view, auth


SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"  # 160 bits of base32, RFC-shaped


# --- password ---------------------------------------------------------------

def test_password_roundtrips_and_rejects_the_wrong_one():
    stored = auth.hash_password("uma senha bem comprida")
    assert auth.verify_password(stored, "uma senha bem comprida")
    assert not auth.verify_password(stored, "uma senha bem compridA")
    assert not auth.verify_password(stored, "")


def test_the_same_password_hashes_differently_every_time():
    """Salted: two operators picking the same password must not be visibly
    equal in a file that gets copied between deployments."""
    assert auth.hash_password("repetida repetida") != auth.hash_password("repetida repetida")


@pytest.mark.parametrize("broken", [
    "", "naoehumhash", "scrypt$x$8$1$AAAA$AAAA", "bcrypt$1$2$3$AAAA$AAAA",
    "scrypt$32768$8$1$naoehbase64!!$AAAA",
])
def test_a_malformed_hash_refuses_every_password_instead_of_crashing(broken):
    """A typo in the .env must neither take the page down nor open it."""
    assert auth.verify_password(broken, "qualquer coisa") is False


# --- TOTP -------------------------------------------------------------------

def test_totp_matches_the_rfc_reference_vector():
    """RFC 6238 appendix B, SHA-1: T=59 gives 94287082 — truncated to our six
    digits, 287082. If this breaks, every authenticator app disagrees with us."""
    assert auth._totp_at("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", 59 // 30) == "287082"


def test_the_current_code_verifies_and_a_neighbour_does_not():
    now = 1_800_000_000.0
    assert auth.verify_totp(SECRET, auth.totp_now(SECRET, now), now) is not None
    assert auth.verify_totp(SECRET, "000000", now) is None
    assert auth.verify_totp(SECRET, "12345", now) is None      # too short
    assert auth.verify_totp(SECRET, "abcdef", now) is None


def test_one_step_of_drift_is_accepted_and_two_are_not():
    now = 1_800_000_000.0
    for offset in (-30, 0, 30):
        assert auth.verify_totp(SECRET, auth.totp_now(SECRET, now + offset), now)
    for offset in (-90, 90):
        assert auth.verify_totp(SECRET, auth.totp_now(SECRET, now + offset), now) is None


def test_a_code_cannot_be_used_twice():
    """A six-digit code is valid for up to 90 seconds. One read off the
    operator's phone must not log a second person in inside that window."""
    used = auth.UsedCodes()
    step = auth.verify_totp(SECRET, auth.totp_now(SECRET, 1_800_000_000.0),
                            1_800_000_000.0)
    assert used.claim(step)
    assert not used.claim(step)


# --- credentials ------------------------------------------------------------

def creds(**kw):
    return auth.Credentials(user=kw.get("user", "operador"),
                            password_hash=kw.get("password_hash",
                                                 auth.hash_password("senha muito comprida")),
                            totp_secret=kw.get("totp_secret", SECRET))


def test_all_three_factors_are_required():
    c = creds()
    code = auth.totp_now(SECRET)
    assert c.check("operador", "senha muito comprida", code) is not None
    assert c.check("outro", "senha muito comprida", code) is None
    assert c.check("operador", "senha errada", code) is None
    assert c.check("operador", "senha muito comprida", "000000") is None


def test_a_password_alone_serves_the_panel_but_is_not_two_factors():
    """The rule that replaced "half a login is not a login".

    Requiring the authenticator up front put the hardest step of onboarding
    first, on a deployment holding nothing. The requirement did not go away —
    it moved to `exige_segundo_fator`, i.e. to produção — so password-only is
    now *serveable* and still never *two factors*.
    """
    so_senha = creds(totp_secret=None)
    assert so_senha.configured is True
    assert so_senha.dois_fatores is False
    assert creds().configured and creds().dois_fatores


def test_a_code_without_a_password_is_still_not_a_login():
    """The half that did NOT relax. Nothing may be reachable on a TOTP secret
    alone — the password remains the factor that cannot be missing."""
    assert not creds(password_hash=None).configured
    assert not auth.Credentials("operador", None, None).configured
    assert creds(password_hash=None).check("operador", "", "000000") is None


def test_producao_demands_the_second_factor_and_homologacao_does_not():
    assert auth.exige_segundo_fator("producao") is True
    assert auth.exige_segundo_fator("homologacao") is False
    # Anything unrecognised is not produção, so it must not *demand* — the
    # ambiente banner keys the other way (warn unless produção) and these two
    # rules must not both fire on the same unknown string.
    assert auth.exige_segundo_fator("") is False


def test_an_empty_code_never_skips_an_enrolled_second_factor():
    """The attack this gates: if `check` branched on whether a code was sent
    rather than on whether a secret is enrolled, leaving the field blank would
    walk straight past the authenticator."""
    c = creds()                       # TOTP secret IS enrolled
    for tentativa in ("", "   ", "000000", "nao-numerico"):
        assert c.check("operador", "senha muito comprida", tentativa) is None


def test_without_a_second_factor_the_code_is_ignored_and_never_spent():
    """`UsedCodes` must not treat the sentinel as a step: spending it once
    would refuse that tenant every act on the panel for the life of the
    process."""
    c = creds(totp_secret=None)
    step = c.check("operador", "senha muito comprida", "")
    assert step == auth.SEM_SEGUNDO_FATOR
    # Any junk in the code field is equally ignored, and the wrong password is
    # still refused — the password is doing all the work here, as intended.
    assert c.check("operador", "senha muito comprida", "999999") == step
    assert c.check("operador", "senha errada", "") is None

    used = auth.UsedCodes()
    assert used.claim(step) and used.claim(step) and used.claim(step)


def test_unconfigured_credentials_accept_nothing():
    c = auth.Credentials("operador", None, None)
    assert c.check("operador", "", "") is None


# --- sessions ---------------------------------------------------------------

def test_a_session_expires_when_idle_and_at_the_absolute_limit():
    s = auth.Sessions(idle=60, absolute=600)
    t = s.start("operador", now=1000)
    assert s.touch(t, now=1050) == "operador"
    assert s.touch(t, now=1200) is None          # 150 s idle past a 60 s limit

    t = s.start("operador", now=1000)
    for moment in range(1000, 1600, 30):         # kept alive, never idle
        assert s.touch(t, now=moment) == "operador"
    assert s.touch(t, now=1601) is None          # …but 12 h is 12 h


def test_logging_out_kills_the_token():
    s = auth.Sessions()
    t = s.start("operador")
    assert s.touch(t)
    s.end(t)
    assert s.touch(t) is None


def test_an_unknown_or_absent_token_is_nobody():
    s = auth.Sessions()
    assert s.touch(None) is None
    assert s.touch("") is None
    assert s.touch("inventado") is None


# --- throttle ---------------------------------------------------------------

def test_failures_slow_down_and_a_success_clears_them():
    t = auth.Throttle()
    assert t.delay("1.2.3.4", now=0) == 0
    for _ in range(auth.THROTTLE_FREE + 1):
        t.fail("1.2.3.4", now=0)
    assert t.delay("1.2.3.4", now=0) > 0
    t.clear("1.2.3.4")
    assert t.delay("1.2.3.4", now=0) == 0


def test_the_delay_is_capped_and_the_window_forgets():
    t = auth.Throttle(window=900)
    for _ in range(50):
        t.fail("1.2.3.4", now=0)
    assert t.delay("1.2.3.4", now=0) == auth.THROTTLE_MAX_DELAY
    assert t.blocked("1.2.3.4", now=0)
    assert not t.blocked("1.2.3.4", now=1000)   # the window slid past them all


def test_the_ceiling_is_far_above_human_typing():
    """It exists to stop a bot burning CPU on scrypt, not to lock the operator
    out of their own audit page."""
    assert auth.THROTTLE_CEILING >= 20


def test_one_clients_flood_does_not_block_another():
    """The must-NOT of this whole mechanism. Counting the socket instead of the
    address cloudflared reports made this one shared bucket, so anybody on the
    internet could 429 the operator out of their own page — the padlock the
    design says it refuses to build."""
    t = auth.Throttle()
    for _ in range(auth.THROTTLE_CEILING + 5):
        t.fail("203.0.113.9", now=0)
    assert t.blocked("203.0.113.9", now=0)
    assert not t.blocked("192.0.2.7", now=0)
    assert t.delay("192.0.2.7", now=0) == 0


def test_the_global_ceiling_still_catches_a_flood_that_rotates_addresses():
    """The reported address is an unvalidated header, so a per-client ceiling
    alone is one forged header away from unlimited scrypt on a small box."""
    t = auth.Throttle()
    for n in range(auth.THROTTLE_GLOBAL_CEILING):
        t.fail(f"198.51.100.{n % 256}", now=0)      # a fresh bucket every time
    assert t.blocked("198.51.100.99", now=0)
    assert t.blocked("192.0.2.7", now=0)            # everyone, while it lasts
    assert not t.blocked("192.0.2.7", now=auth.THROTTLE_WINDOW + 1)


def test_a_good_login_forgives_the_client_but_not_the_flood():
    t = auth.Throttle()
    for n in range(auth.THROTTLE_GLOBAL_CEILING):
        t.fail(f"198.51.100.{n % 256}", now=0)
    t.clear("198.51.100.5")
    assert t.delay("198.51.100.5", now=0) == 0      # this client is forgiven
    assert t.blocked("192.0.2.7", now=0)            # the flood is still on


# --- cookies ----------------------------------------------------------------

@pytest.mark.parametrize("header,expected", [
    ("wf_admin=abc", "abc"),
    ("outro=1; wf_admin=abc; mais=2", "abc"),
    ('wf_admin="abc"', "abc"),
    ("wf_admin=", None),
    ("outro=1", None),
    ("", None),
    (None, None),
    ("lixo sem igual", None),
])
def test_cookie_parsing_survives_whatever_a_browser_sends(header, expected):
    assert auth.read_cookie(header) == expected


def test_the_session_cookie_is_locked_down():
    c = auth.set_cookie("tok", secure=True)
    assert "HttpOnly" in c and "SameSite=Strict" in c and "Secure" in c
    # …except over an ssh tunnel, where Secure means the browser silently
    # drops it and the login loops with no visible error.
    assert "Secure" not in auth.set_cookie("tok", secure=False)
    assert "Max-Age=0" in auth.clear_cookie(secure=True)


# --- the start-up guard -----------------------------------------------------

@pytest.fixture
def no_creds(monkeypatch):
    for var in ("WASHFISCAL_ADMIN_PASSWORD_HASH", "WASHFISCAL_ADMIN_TOTP_SECRET"):
        monkeypatch.delenv(var, raising=False)


def test_with_no_login_it_serves_enrolment_and_nothing_else(no_creds, tmp_path):
    """This used to be a SystemExit, and the reason it no longer is matters.

    Refusing to start was the right guard while a login could only be minted
    over SSH: it is what kept an unprotected ledger off a public hostname. It
    became the wrong one for a fleet, because it made `/inscrever` unreachable
    on precisely the deployment that needs it (`docs/onboarding.md` §7).

    What the old test was actually protecting is unchanged and is asserted
    here instead: **no host, public or loopback, serves the ledger without a
    login.** Not a thinner page — no page. Only enrolment answers.
    """
    import threading
    from washfiscal.core import db
    from .test_core import make_cfg
    db.connect(tmp_path / "washfiscal.db").close()
    for host in ("0.0.0.0", "127.0.0.1"):
        httpd = audit_view.build(make_cfg(tmp_path), host, 0)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        try:
            assert httpd.RequestHandlerClass.inscricao is not None
            for path in ("/", "/extrato", "/certificado", "/comecar",
                         "/aliquota", "/credenciais", "/entrar"):
                status, body, _ = get(base, path)
                assert status == 503, path
                assert "Movimento" not in body and "Pendências" not in body
                assert "/inscrever" in body
            status, body, _ = get(base, "/inscrever")
            assert status == 200 and "Instalar o WashFiscal" in body
        finally:
            httpd.shutdown()
            httpd.server_close()


def test_sem_login_is_confined_to_loopback(no_creds, tmp_path):
    from .test_core import make_cfg
    with pytest.raises(SystemExit) as exc:
        audit_view.serve(make_cfg(tmp_path), "0.0.0.0", 8393, sem_login=True)
    assert "sem-login" in str(exc.value)


def test_sem_login_ignores_configured_credentials_rather_than_half_using_them(
        monkeypatch, tmp_path):
    from washfiscal.core import db
    from .test_core import make_cfg
    monkeypatch.setenv("WASHFISCAL_ADMIN_PASSWORD_HASH", auth.hash_password("x" * 12))
    monkeypatch.setenv("WASHFISCAL_ADMIN_TOTP_SECRET", SECRET)
    db.connect(tmp_path / "washfiscal.db").close()
    httpd = audit_view.build(make_cfg(tmp_path), "127.0.0.1", 0, sem_login=True)
    try:
        assert not httpd.RequestHandlerClass.creds.configured
    finally:
        httpd.server_close()


# --- the gate, against a real socket ----------------------------------------

@pytest.fixture
def server(monkeypatch, tmp_path):
    """The audit view as `audit-serve` actually wires it, on a spare port."""
    import threading
    from washfiscal.core import db
    from .test_core import make_cfg

    db.connect(tmp_path / "washfiscal.db").close()
    monkeypatch.setenv("WASHFISCAL_ADMIN_USER", "operador")
    monkeypatch.setenv("WASHFISCAL_ADMIN_PASSWORD_HASH",
                       auth.hash_password("senha muito comprida"))
    monkeypatch.setenv("WASHFISCAL_ADMIN_TOTP_SECRET", SECRET)

    httpd = audit_view.build(make_cfg(tmp_path), "127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()


def get(base, path="/", token=None, headers=None):
    import urllib.error
    import urllib.request
    req = urllib.request.Request(base + path, headers=headers or {})
    if token:
        req.add_header("Cookie", f"wf_admin={token}")
    try:
        r = urllib.request.urlopen(req)
        return r.status, r.read().decode(), r
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), e


def post(base, path, fields, headers=None):
    import urllib.error
    import urllib.parse
    import urllib.request

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw):
            return None   # a 303 here is the answer, not a step on the way

    opener = urllib.request.build_opener(NoRedirect)
    req = urllib.request.Request(base + path,
                                 data=urllib.parse.urlencode(fields).encode(),
                                 headers=headers or {})
    try:
        r = opener.open(req)
        return r.status, r.read().decode(), r
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), e


def test_an_anonymous_visitor_never_sees_the_ledger(server):
    """The must-NOT case. Not a 200 with less on it — no ledger page at all."""
    status, body, _ = get(server, "/")
    assert status == 200          # urllib followed the 303 to the login form
    assert "Auditoria fiscal" in body
    assert "Movimento" not in body and "Pendências" not in body
    assert "<form class=\"login\"" in body


def test_a_bad_login_gets_401_and_no_cookie(server):
    status, body, resp = post(server, "/entrar", {
        "usuario": "operador", "senha": "errada",
        "codigo": auth.totp_now(SECRET)})
    assert status == 401
    assert resp.headers.get("Set-Cookie") is None
    assert "inválido" in body


def test_the_right_three_factors_open_the_page_and_sair_closes_it(server):
    status, _, resp = post(server, "/entrar", {
        "usuario": "operador", "senha": "senha muito comprida",
        "codigo": auth.totp_now(SECRET)})
    # Where a good login *lands* is a separate decision and lives in
    # test_pronto.py: an unconfigured deployment goes to `/comecar`, a finished
    # one to the ledger. This test is about the three factors and the session.
    assert status == 303 and resp.headers["Location"] in ("/", "/comecar")
    cookie = resp.headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    token = cookie.split("=", 1)[1].split(";")[0]

    status, body, _ = get(server, "/", token=token)
    assert status == 200
    assert "Precisa de você" in body and "Pendências" in body

    # A token nobody was given stays nobody's.
    status, body, _ = get(server, "/", token="inventado")
    assert "Precisa de você" not in body


def test_secure_follows_the_browsers_scheme_not_the_bind_address(server):
    """The deployment that matters binds 127.0.0.1 and is public https through
    cloudflared. Deciding Secure from the bind address ships the session
    cookie unprotected on exactly that page."""
    fields = {"usuario": "operador", "senha": "senha muito comprida"}
    _, _, tunnelled = post(server, "/entrar",
                           dict(fields, codigo=auth.totp_now(SECRET)),
                           headers={"X-Forwarded-Proto": "https"})
    assert "Secure" in tunnelled.headers["Set-Cookie"]

    # …and over a plain ssh tunnel it must NOT be Secure, or the browser drops
    # the cookie without a word and the login loops forever. The code for the
    # next step is used rather than this one's: the first login just spent it,
    # and the drift window accepts a neighbour.
    import time as _t
    _, _, direct = post(server, "/entrar",
                        dict(fields, codigo=auth.totp_now(SECRET, _t.time() + 30)))
    assert "Secure" not in direct.headers["Set-Cookie"]


def test_a_replayed_code_is_refused_even_with_the_right_password(server):
    fields = {"usuario": "operador", "senha": "senha muito comprida",
              "codigo": auth.totp_now(SECRET)}
    assert post(server, "/entrar", fields)[0] == 303
    assert post(server, "/entrar", dict(fields))[0] == 401


def test_a_strangers_flood_does_not_429_the_operator(server):
    """The same property as the unit test, through the wiring that has to hold
    it: the throttle key comes from the address cloudflared reports, so a
    stranger hammering the login cannot bar the operator from the page."""
    from washfiscal.admin import audit_view
    throttle = audit_view._Handler.throttle
    for _ in range(auth.THROTTLE_CEILING + 5):
        throttle.fail("203.0.113.9")               # no scrypt: straight at the counter

    fields = {"usuario": "operador", "senha": "senha muito comprida",
              "codigo": auth.totp_now(SECRET)}
    status, _, _ = post(server, "/entrar", dict(fields),
                        headers={"Cf-Connecting-Ip": "203.0.113.9"})
    assert status == 429                            # the flooder is refused

    import time as _t
    status, _, resp = post(
        server, "/entrar",
        dict(fields, codigo=auth.totp_now(SECRET, _t.time() + 30)),
        headers={"Cf-Connecting-Ip": "192.0.2.7"})
    assert status == 303 and resp.headers.get("Set-Cookie")


def test_the_request_log_names_the_caller_not_the_tunnel(server, caplog):
    """Behind cloudflared the socket is always 127.0.0.1, so a request log keyed
    on it cannot say where an authenticated session acted from — the half of the
    record that matters once something has gone wrong. The login lines already
    named the caller; the rest of the trail has to agree with them."""
    import logging

    with caplog.at_level(logging.INFO, logger="washfiscal.audit_view"):
        get(server, "/", headers={"Cf-Connecting-Ip": "203.0.113.42"})

    pedidos = [r.getMessage() for r in caplog.records if "GET /" in r.getMessage()]
    assert pedidos, "the request was never logged"
    assert all(m.startswith("203.0.113.42 ") for m in pedidos), pedidos


def test_a_request_too_malformed_to_have_headers_still_logs(server, caplog):
    """`log_error` runs on a bad request line, before `parse_request` has set
    `self.headers`. Falling back to the socket is fine; raising inside the
    logging path while refusing a request is not."""
    import logging
    import socket
    from urllib.parse import urlparse

    alvo = urlparse(server)
    with caplog.at_level(logging.INFO, logger="washfiscal.audit_view"):
        sock = socket.create_connection((alvo.hostname, alvo.port), timeout=5)
        try:
            sock.sendall(b"NOT-A-REQUEST-LINE\r\n\r\n")
            assert sock.recv(64), "the server closed without answering"
        finally:
            sock.close()

    assert any("127.0.0.1" in r.getMessage() for r in caplog.records), \
        [r.getMessage() for r in caplog.records]


def test_the_login_page_never_says_which_factor_was_wrong():
    page = audit_view.render_login("Usuário, senha ou código inválido.")
    lowered = page.lower()
    for leak in ("senha incorreta", "usuário não", "código expirado",
                 "usuario nao existe"):
        assert leak not in lowered


def test_the_login_page_says_where_the_six_digits_come_from():
    """A tenant who has never installed an authenticator gets names and links,
    not just a field labelled 'código do aplicativo'."""
    page = audit_view.render_login()
    campo = page.index('name="codigo"')
    dica = page.index("aplicativo autenticador")
    assert campo < dica < page.index("<button")
    assert len(auth.APLICATIVOS) >= 2
    for nome, url in auth.APLICATIVOS:
        assert nome in page and f'href="{url}"' in page
    assert page.count('target="_blank"') == len(auth.APLICATIVOS)
    assert page.count('rel="noopener"') == len(auth.APLICATIVOS)


def test_the_suggested_apps_do_not_read_as_the_only_ones_that_work():
    """The seed is plain TOTP. A tenant already using another app must not be
    told to install one of ours, and no store link may be platform-specific:
    a Play Store URL is a dead end on an iPhone and vice versa."""
    page = audit_view.render_login()
    assert "Qualquer aplicativo" in page
    for _, url in auth.APLICATIVOS:
        assert url.startswith("https://")
        assert "play.google.com" not in url and "apps.apple.com" not in url


def test_the_hint_is_only_where_someone_is_locked_out(tmp_path, monkeypatch):
    """Every other code field is behind a session — whoever reads it produced
    a code minutes ago. Repeating the hint on four in-panel forms is noise."""
    from .test_core import make_cfg
    monkeypatch.setenv("WASHFISCAL_ADMIN_PASSWORD_HASH", "scrypt$x$y$z")
    monkeypatch.setenv("WASHFISCAL_ADMIN_TOTP_SECRET", SECRET)
    cfg = make_cfg(tmp_path)
    for pagina in (audit_view.render_certificado(
                       cfg,
                       {"cert_days": 90, "cert_titular": "x",
                        "cert_expira": "2027-08-05", "janela": 0}),
                   audit_view.render_aliquota(
                       cfg,
                       {"valor": "5,00", "fonte": "marcador", "dias": 3,
                        "stale": False})):
        assert 'name="codigo"' in pagina
        assert "aplicativo autenticador" not in pagina


# --- /configuracao: the same gate, on the page that changes every nota -------

def _entrar(base) -> str:
    _, _, resp = post(base, "/entrar", {
        "usuario": "operador", "senha": "senha muito comprida",
        "codigo": auth.totp_now(SECRET)})
    cookie = resp.headers["Set-Cookie"]
    return cookie.split("=", 1)[1].split(";")[0]


CONFIG_OK = {
    "cod_trib_nacional": "141001", "cod_nbs": "", "cod_municipio_prestacao": "",
    "reg_ap_trib_sn": "1", "descricao_servico": "Lavagem em {paid_at}",
    "descricao_recarga": "Credito em {date}",
    "empresa_nome": "Lava Bem", "empresa_razao": "Lava Bem Ltda",
    "empresa_cidade": "Vitória/ES", "empresa_titulo": "", "empresa_marca": "",
    "endereco": "", "whatsapp": "", "avaliacao_url": "", "portal_url": "",
}


def _markers(tmp_path):
    from washfiscal import perfil
    return ((tmp_path / perfil.PERFIL_MARKER).exists(),
            (tmp_path / perfil.PORTAL_MARKER).exists())


def test_a_stolen_cookie_alone_cannot_change_what_every_nota_says(
        server, tmp_path):
    """The must-NOT. A session is enough to READ the panel; it is not enough to
    move the código de tributação — same reasoning as the certificate window,
    because a cookie can be stolen and a live authenticator code cannot."""
    token = _entrar(server)
    status, body, _ = post(server, "/configuracao", CONFIG_OK,
                           {"Cookie": f"wf_admin={token}"})
    assert status == 401
    assert "inválido" in body
    assert _markers(tmp_path) == (False, False)


def test_no_session_no_configuration_page(server, tmp_path):
    status, _, resp = post(server, "/configuracao", CONFIG_OK)
    assert status == 303 and resp.headers["Location"] == "/entrar"
    assert _markers(tmp_path) == (False, False)


def test_a_refused_value_does_not_spend_the_authenticator_code(
        server, tmp_path):
    """A code is single-use (§4.9). Claiming it before validating would answer
    the retry with "esse código já foi usado" and make the operator wait out
    the step — on the page whose whole job is to be easy enough to use."""
    import time as _t
    token = _entrar(server)
    # The next step's code: `_entrar` just spent this one, and a code is
    # single-use — which is the thing being tested, one layer down.
    codigo = auth.totp_now(SECRET, _t.time() + 30)
    cabecalho = {"Cookie": f"wf_admin={token}"}
    status, body, _ = post(server, "/configuracao", dict(
        CONFIG_OK, senha="senha muito comprida", codigo=codigo,
        cod_trib_nacional="14"), cabecalho)
    assert status == 400
    assert "6 dígitos" in body or "dígitos" in body
    assert _markers(tmp_path) == (False, False)

    # The same code still works: it was never claimed.
    status, _, _ = post(server, "/configuracao", dict(
        CONFIG_OK, senha="senha muito comprida", codigo=codigo), cabecalho)
    assert status == 200
    assert _markers(tmp_path) == (True, True)


def test_both_factors_save_both_groups(server, tmp_path):
    import time as _t

    from washfiscal import perfil
    token = _entrar(server)
    status, body, _ = post(server, "/configuracao", dict(
        CONFIG_OK, senha="senha muito comprida",
        codigo=auth.totp_now(SECRET, _t.time() + 30),
        cod_trib_nacional="080101"),
        {"Cookie": f"wf_admin={token}"})
    assert status == 200
    assert "Configuração salva" in body
    assert perfil.FISCAL.ler(tmp_path)["cod_trib_nacional"] == "080101"
    assert perfil.PORTAL.ler(tmp_path)["empresa_nome"] == "Lava Bem"


def test_the_preview_needs_the_session_and_nothing_else(server, tmp_path):
    """It reserves no número, writes nothing and reaches nobody, so a second
    factor here would only teach operators to skip the preview."""
    token = _entrar(server)
    status, body, _ = post(server, "/configuracao/previa", dict(
        CONFIG_OK, descricao_servico="Lava Bem — lavagem em {paid_at}"),
        {"Cookie": f"wf_admin={token}"})
    assert status == 200
    assert "Lava Bem — lavagem em" in body
    assert "não são documento fiscal" in body
    # The document itself, not a description of it.
    assert "XML enviado à SEFIN" in body
    assert _markers(tmp_path) == (False, False)


def test_the_preview_is_refused_to_a_visitor_without_a_session(server):
    status, _, resp = post(server, "/configuracao/previa", CONFIG_OK)
    assert status == 303 and resp.headers["Location"] == "/entrar"


def test_a_fresh_install_can_still_see_its_notas(server, tmp_path):
    """The portal section is empty on a new deployment and the fiscal section
    is not. Refusing to show a nota over three blank company fields would block
    the one action that helps, on the page a new tenant opens first."""
    token = _entrar(server)
    sem_empresa = dict(CONFIG_OK, empresa_nome="", empresa_razao="",
                       empresa_cidade="")
    status, body, _ = post(server, "/configuracao/previa", sem_empresa,
                           {"Cookie": f"wf_admin={token}"})
    assert status == 200
    assert "XML enviado à SEFIN" in body            # the nota rendered
    assert "não pode ficar em branco" in body       # ...and they are marked
    assert "antes de salvar" in body
    assert _markers(tmp_path) == (False, False)


def test_a_bad_fiscal_field_does_stop_the_preview(server):
    """The other half: a cTribNac that cannot go on a nota cannot be previewed
    on one either."""
    token = _entrar(server)
    status, body, _ = post(server, "/configuracao/previa",
                           dict(CONFIG_OK, cod_trib_nacional="14"),
                           {"Cookie": f"wf_admin={token}"})
    assert status == 400
    assert "XML enviado à SEFIN" not in body


# --- /credenciais: the same gate, on the page that holds the keys ------------

def test_a_stolen_cookie_alone_cannot_rewrite_the_credentials(server, tmp_path):
    """A session that can rewrite these can point ingestion at another account.

    The guard is on *rewriting*, and since 2026-08-19 that is precise rather
    than incidental: the first save asks for nothing beyond the session
    (`credenciais.primeira_vez`), so this has to establish a credential before
    it can test that one cannot be replaced. See the companion test below for
    the exception, which is deliberate and bounded."""
    from washfiscal import perfil
    from washfiscal.admin import credenciais
    from .test_core import make_cfg
    credenciais.salvar(make_cfg(tmp_path),
                       {"vendpago_username": "certo",
                        "vendpago_password": "segredo"}, "teste")

    token = _entrar(server)
    status, _, _ = post(server, "/credenciais",
                        {"vendpago_username": "outro"},
                        {"Cookie": f"wf_admin={token}"})
    assert status == 401
    guardado = perfil.CREDENCIAIS.aplicar(tmp_path, "homologacao")
    assert guardado["vendpago_username"] == "certo"


def test_the_first_save_is_the_one_the_session_alone_can_make(server, tmp_path):
    """The exception, asserted so it stays visible and stays *one*.

    Operator's decision 2026-08-19. On a deployment that has never saved
    credentials there is nothing for a stolen cookie to rewrite, the tenant
    typed the same password minutes ago to open the panel, and the confirmation
    was landing on the step that decides whether the install works at all. What
    is given up is one act on a deployment that has not yet read a sale; the
    test above is what holds for every act after it."""
    from washfiscal import perfil
    token = _entrar(server)
    status, _, _ = post(server, "/credenciais",
                        {"vendpago_username": "primeiro",
                         "vendpago_password": "segredo"},
                        {"Cookie": f"wf_admin={token}"})
    assert status == 200
    guardado = perfil.CREDENCIAIS.aplicar(tmp_path, "homologacao")
    assert guardado["vendpago_username"] == "primeiro"


def test_no_session_no_credentials_page(server, tmp_path):
    from washfiscal import perfil
    status, _, resp = post(server, "/credenciais", {"vendpago_username": "x"})
    assert status == 303 and resp.headers["Location"] == "/entrar"
    assert not (tmp_path / perfil.CREDENCIAIS_MARKER).exists()

    status, _, resp = post(server, "/credenciais/testar", {"servico": "stone"})
    assert status == 303 and resp.headers["Location"] == "/entrar"


def test_both_factors_save_the_credentials(server, tmp_path):
    import time as _t

    from washfiscal import perfil
    token = _entrar(server)
    status, body, _ = post(server, "/credenciais", {
        "senha": "senha muito comprida",
        "codigo": auth.totp_now(SECRET, _t.time() + 30),
        "vendpago_username": "operador-vp",
        "vendpago_password": "senha-vp",
        "unidade": "op_lava_bem|1234|LAVA BEM CENTRO",
        "serpro_key": "", "serpro_secret": ""},
        {"Cookie": f"wf_admin={token}"})
    assert status == 200
    assert "Credenciais salvas" in body
    guardado = perfil.CREDENCIAIS.ler(tmp_path)
    assert guardado["vendpago_username"] == "operador-vp"
    assert guardado["banco"] == "op_lava_bem"
    assert guardado["oid"] == "1234"
    # The password reached the file and never comes back out of the page.
    assert guardado["vendpago_password"] == "senha-vp"
    assert "senha-vp" not in body


def test_the_shop_is_saved_as_one_indivisible_choice(server, tmp_path):
    """The pair is the unit (§6). Posting them as one field is what makes it
    impossible for a form to set a `banco` that has drifted from its `oid`,
    which addresses either nothing or somebody else's laundromat."""
    import time as _t
    import urllib.parse
    import urllib.request

    from washfiscal import perfil

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw):
            return None

    token = _entrar(server)
    corpo = urllib.parse.urlencode([
        ("senha", "senha muito comprida"),
        ("codigo", auth.totp_now(SECRET, _t.time() + 30)),
        ("vendpago_username", "u"), ("vendpago_password", "p"),
        ("unidade", "op_norte|12|LAVA BEM NORTE"),
    ]).encode()
    req = urllib.request.Request(server + "/credenciais", data=corpo,
                                 headers={"Cookie": f"wf_admin={token}"})
    with urllib.request.build_opener(NoRedirect).open(req) as r:
        assert r.status == 200
    guardado = perfil.CREDENCIAIS.ler(tmp_path)
    assert guardado["banco"] == "op_norte"
    assert guardado["oid"] == "12"
    assert guardado["unidade_nome"] == "LAVA BEM NORTE"


def test_the_test_button_needs_the_session_and_writes_nothing(server, tmp_path):
    """It changes nothing, so a second factor would only stop people checking
    — and it must not leave a marker behind either."""
    from washfiscal import perfil
    token = _entrar(server)
    status, body, _ = post(server, "/credenciais/testar", {
        "servico": "serpro", "serpro_key": "", "serpro_secret": ""},
        {"Cookie": f"wf_admin={token}"})
    assert status == 200
    assert "Preencha" in body            # answered without touching the network
    assert not (tmp_path / perfil.CREDENCIAIS_MARKER).exists()


def test_an_invented_service_is_not_dispatched(server):
    token = _entrar(server)
    status, _, _ = post(server, "/credenciais/testar",
                        {"servico": "http://169.254.169.254/"},
                        {"Cookie": f"wf_admin={token}"})
    assert status == 400


# --- /extrato: the statement, behind the same gate ---------------------------
#
# This page carries the tenant's whole fiscal history — every nota, every
# amount, and the CPFs of clients who asked to be identified. It is the most
# revealing GET in the program, which is why it is tested against the gate
# rather than only as a renderer.

def test_the_statement_is_not_readable_without_a_session(server):
    for path in ("/extrato", "/extrato.csv?mes=2026-07"):
        status, body, resp = get(server, path)
        assert (status, resp.url.endswith("/entrar")) == (200, True), path
        assert "extrato" not in body.lower() or "senha" in body.lower()


def test_the_statement_renders_for_a_logged_in_operator(server):
    token = _entrar(server)
    status, body, _ = get(server, "/extrato", token=token)
    assert status == 200
    assert "Extrato de" in body and "Não declarado" in body


def test_the_csv_downloads_as_a_file_the_tenant_keeps(server):
    token = _entrar(server)
    status, body, resp = get(server, "/extrato.csv?mes=2026-07", token=token)
    assert status == 200
    assert resp.headers["Content-Type"].startswith("text/csv")
    # `attachment` is what makes the browser save it instead of rendering it —
    # the whole point of the export is that it leaves this server.
    disp = resp.headers["Content-Disposition"]
    assert disp.startswith("attachment;") and "2026-07.csv" in disp
    assert body.startswith("﻿")


def test_a_nonsense_month_falls_back_instead_of_erroring(server):
    """A hand-edited URL must not strand the operator; there is nothing to
    protect, since the value reaches SQLite as a bound parameter either way."""
    token = _entrar(server)
    for ruim in ("?mes=2026-13", "?mes=abc", "?mes=", "?mes=%27%20OR%201%3D1--"):
        status, body, _ = get(server, "/extrato" + ruim, token=token)
        assert status == 200, ruim
        assert "Extrato de" in body


# --- content-security-policy -------------------------------------------------
#
# A surface scan of the box on 2026-08-10 flagged `object-src` as unrestricted
# on both public hostnames. It was a false positive — `object-src` falls back to
# `default-src 'none'`, which both surfaces already sent — but checking it
# turned up two directives that genuinely do NOT fall back and were missing
# here: `base-uri` and `frame-ancestors`. These tests pin all four so the next
# scan finds nothing and nobody re-derives the fallback rules to answer it.

CSP_ESPERADO = {
    "default-src": "'none'",
    "object-src": "'none'",      # redundant, and stated so scanners agree
    "base-uri": "'none'",        # does NOT fall back to default-src
    "frame-ancestors": "'none'",  # nor does this
    "form-action": "'self'",
}


def _diretivas(politica: str) -> dict[str, str]:
    saida = {}
    for parte in politica.split(";"):
        nome, _, valor = parte.strip().partition(" ")
        if nome:
            saida[nome] = valor.strip()
    return saida


def test_the_audit_view_pins_every_directive_a_scan_asks_for(server):
    """Parsed into directives rather than matched as a string: the assertion
    has to survive the policy being reordered, which is exactly the edit
    somebody makes while adding one."""
    _, _, resp = get(server, "/entrar")
    diretivas = _diretivas(resp.headers["Content-Security-Policy"])
    for nome, valor in CSP_ESPERADO.items():
        assert diretivas.get(nome) == valor, f"{nome} on the audit view"


def test_the_policy_survives_login(server):
    """The pages worth framing or retargeting are the ones behind the session,
    and `_respond` is shared — so a regression would show up only here."""
    token = _entrar(server)
    for path in ("/", "/certificado", "/credenciais", "/configuracao"):
        _, _, resp = get(server, path, token=token)
        diretivas = _diretivas(resp.headers["Content-Security-Policy"])
        assert diretivas.get("base-uri") == "'none'", path
        assert diretivas.get("frame-ancestors") == "'none'", path
