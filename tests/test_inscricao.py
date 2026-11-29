"""First-run enrolment — `/inscrever` (§4.9, `docs/onboarding.md` §7).

This page is the one narrow exception to §4.9's rule that the login is never
web-editable, so the must-NOT half is most of this file: it must not be
reachable once a login exists, must not be walked past without the bootstrap
token, must not overwrite anything, and must not let a produção tenant mint a
login the produção panel would then refuse to open.
"""
from __future__ import annotations

import os

import json
import threading

import pytest

from washfiscal.admin import audit_view, auth, inscricao, termo

from .test_admin_auth import SECRET, get, post
from .test_core import make_cfg


SENHA = "uma senha bem comprida"


@pytest.fixture
def unenrolled(monkeypatch, tmp_path):
    """`audit-serve` on a deployment that has never been set up."""
    from washfiscal.core import db
    for var in ("WASHFISCAL_ADMIN_USER", "WASHFISCAL_ADMIN_PASSWORD_HASH",
                "WASHFISCAL_ADMIN_TOTP_SECRET"):
        monkeypatch.delenv(var, raising=False)
    db.connect(tmp_path / "washfiscal.db").close()
    httpd = audit_view.build(make_cfg(tmp_path), "127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield (f"http://127.0.0.1:{httpd.server_address[1]}", httpd, tmp_path)
    finally:
        httpd.shutdown()
        httpd.server_close()


def _marker(tmp_path):
    # Through `segredo`, as the program reads it: on Windows the login marker
    # is sealed with DPAPI and its raw bytes are not JSON.
    from washfiscal import segredo
    return json.loads(segredo.ler_texto(tmp_path / auth.ADMIN_MARKER))


def _enrol(base, httpd, tmp_path, codigo=None, pular=False, aceite="1"):
    """All three steps, returning the last response."""
    token = httpd.RequestHandlerClass.inscricao.token
    status, body, _ = post(base, "/inscrever", {"token": token})
    assert status == 200, body
    campos = {"token": token, "usuario": "dona",
              "senha": SENHA, "senha2": SENHA}
    if aceite:
        campos["aceite"] = aceite
    status, body, _ = post(base, "/inscrever/acesso", campos)
    assert status == 200, body
    cont = body.split('name="continuacao" value="')[1].split('"')[0]
    segredo = body.split("<code>")[1].split("</code>")[0]
    campos = {"continuacao": cont}
    if pular:
        campos["pular"] = "1"
    else:
        campos["codigo"] = codigo if codigo is not None else auth.totp_now(segredo)
    return post(base, "/inscrever/concluir", campos) + (segredo,)


# --- the token gate ---------------------------------------------------------

def test_the_bootstrap_token_is_never_rendered_on_the_page(unenrolled):
    """It is handed over out of band, from `docker logs`. A page that showed
    it would make the gate decorative."""
    base, httpd, _ = unenrolled
    token = httpd.RequestHandlerClass.inscricao.token
    status, body, _ = get(base, "/inscrever")
    assert status == 200
    assert token not in body


def test_a_wrong_token_enrols_nothing(unenrolled):
    base, _, tmp_path = unenrolled
    status, body, _ = post(base, "/inscrever", {
        "token": "0000-0000-0000", "usuario": "invasor",
        "senha": SENHA, "senha2": SENHA})
    assert status == 401
    assert "inválido ou expirado" in body
    assert not (tmp_path / auth.ADMIN_MARKER).exists()


def test_an_expired_token_is_refused_like_a_wrong_one(unenrolled, monkeypatch):
    base, httpd, tmp_path = unenrolled
    insc = httpd.RequestHandlerClass.inscricao
    token = insc.token
    monkeypatch.setattr(insc, "_expira", 0.0)
    status, _, _ = post(base, "/inscrever", {
        "token": token, "usuario": "dona", "senha": SENHA, "senha2": SENHA})
    assert status == 401
    assert not (tmp_path / auth.ADMIN_MARKER).exists()


def test_the_page_names_no_tenant(unenrolled):
    """A stranger who finds an unenrolled hostname learns that a WashFiscal
    install here is unconfigured — unavoidable. Whose it is, they do not."""
    import re
    base, _, _ = unenrolled
    _, body, _ = get(base, "/inscrever")
    # The shared stylesheet carries an `.amb.homologacao` rule on every admin
    # page; what matters is the content, so the check is on the document with
    # the style block removed.
    texto = re.sub(r"<style>.*?</style>", "", body, flags=re.S).lower()
    assert "12345678000195" not in texto
    assert "homologa" not in texto
    assert "não informada" not in texto


# --- the password -----------------------------------------------------------

@pytest.mark.parametrize("senha,senha2,esperado", [
    ("curta", "curta", "curta demais"),
    (SENHA, SENHA + "!", "não conferem"),
])
def test_a_bad_password_is_named_precisely_and_writes_nothing(
        unenrolled, senha, senha2, esperado):
    """Unlike the login, where naming the wrong factor is the thing being
    protected against: past the token this is a legitimate tenant's typo."""
    base, httpd, tmp_path = unenrolled
    token = httpd.RequestHandlerClass.inscricao.token
    status, body, _ = post(base, "/inscrever/acesso", {
        "token": token, "aceite": "1", "usuario": "dona",
        "senha": senha, "senha2": senha2})
    assert status == 400
    assert esperado in body
    assert not (tmp_path / auth.ADMIN_MARKER).exists()


# --- the happy paths --------------------------------------------------------

def test_enrolling_with_an_authenticator_writes_a_two_factor_login(unenrolled):
    base, httpd, tmp_path = unenrolled
    status, _, _, segredo = _enrol(base, httpd, tmp_path)
    assert status == 303
    d = _marker(tmp_path)
    assert d["user"] == "dona"
    assert d["totp_secret"] == segredo
    assert auth.verify_password(d["password_hash"], SENHA)
    creds = auth.Credentials.load(tmp_path)
    assert creds.configured and creds.dois_fatores


def test_homologacao_may_skip_the_second_factor(unenrolled):
    """The relaxation `5c62e2b` introduced, applied to enrolment: moving a
    base32 seed onto a phone is the hardest step, and this is the deployment
    somebody is trying to get working for the first time."""
    base, httpd, tmp_path = unenrolled
    status, _, _, _ = _enrol(base, httpd, tmp_path, pular=True)
    assert status == 303
    creds = auth.Credentials.load(tmp_path)
    assert creds.configured and not creds.dois_fatores


def test_a_wrong_code_keeps_the_proposal_alive(unenrolled):
    """Same reasoning as the certificate window staying open on a typo: losing
    it here would mean re-enrolling the authenticator over a late code."""
    base, httpd, tmp_path = unenrolled
    status, body, _, _ = _enrol(base, httpd, tmp_path, codigo="000000")
    assert status == 401
    assert "Código inválido" in body
    assert 'name="continuacao"' in body
    assert not (tmp_path / auth.ADMIN_MARKER).exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits; Windows ACLs are tested in test_segredo")
def test_the_marker_is_not_world_readable(unenrolled):
    base, httpd, tmp_path = unenrolled
    _enrol(base, httpd, tmp_path)
    assert (tmp_path / auth.ADMIN_MARKER).stat().st_mode & 0o077 == 0


def test_enrolment_writes_no_database(unenrolled):
    """§4.9: no admin path writes `washfiscal.db`, and this one is no
    exception — it writes exactly one file."""
    base, httpd, tmp_path = unenrolled
    antes = (tmp_path / "washfiscal.db").stat().st_mtime_ns
    _enrol(base, httpd, tmp_path)
    assert (tmp_path / "washfiscal.db").stat().st_mtime_ns == antes


# --- what happens the instant a login exists --------------------------------

def test_enrolment_closes_itself_and_the_panel_opens(unenrolled):
    """No restart, and no window in which the enrolment page is still
    reachable on a deployment that now has a login."""
    base, httpd, tmp_path = unenrolled
    _enrol(base, httpd, tmp_path, pular=True)
    assert httpd.RequestHandlerClass.inscricao is None
    # `/inscrever` stops being a page and becomes an unknown path like any
    # other: an anonymous visitor is sent to the login rather than to a second
    # enrolment form. That is the property — the form is gone, not merely
    # guarded.
    status, body, _ = get(base, "/inscrever")   # urllib follows the 303
    assert status == 200
    assert "Instalar o WashFiscal" not in body
    assert '<form class="login"' in body
    # …and the real login now answers, on the credentials just enrolled.
    status, body, _ = get(base, "/")
    assert status == 200 and "Auditoria fiscal" in body
    status, _, resp = post(base, "/entrar",
                           {"usuario": "dona", "senha": SENHA})
    assert status == 303
    assert "wf_admin=" in resp.headers.get("Set-Cookie", "")


def test_a_second_enrolment_cannot_replace_a_login(tmp_path):
    """The guard lives in `gravar`, not only in its caller, so a future second
    caller inherits it."""
    inscricao.gravar(tmp_path, "dona", auth.hash_password(SENHA), None)
    with pytest.raises(FileExistsError):
        inscricao.gravar(tmp_path, "invasor", auth.hash_password(SENHA), None)
    assert _marker(tmp_path)["user"] == "dona"


# --- produção ---------------------------------------------------------------

@pytest.fixture
def unenrolled_producao(monkeypatch, tmp_path):
    from washfiscal.core import db
    import dataclasses
    for var in ("WASHFISCAL_ADMIN_USER", "WASHFISCAL_ADMIN_PASSWORD_HASH",
                "WASHFISCAL_ADMIN_TOTP_SECRET"):
        monkeypatch.delenv(var, raising=False)
    db.connect(tmp_path / "washfiscal.db").close()
    cfg = dataclasses.replace(make_cfg(tmp_path), ambiente="producao")
    httpd = audit_view.build(cfg, "127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield (f"http://127.0.0.1:{httpd.server_address[1]}", httpd, tmp_path)
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_producao_offers_no_skip_and_refuses_a_hand_made_one(
        unenrolled_producao):
    """A password-only login in produção is one the produção panel then refuses
    to open (`exige_segundo_fator`) — i.e. enrolment would mint a login for a
    page it has just made unreachable."""
    base, httpd, tmp_path = unenrolled_producao
    token = httpd.RequestHandlerClass.inscricao.token
    status, body, _ = post(base, "/inscrever/acesso", {
        "token": token, "aceite": "1", "usuario": "dona",
        "senha": SENHA, "senha2": SENHA})
    assert status == 200
    assert "Deixar para depois" not in body
    cont = body.split('name="continuacao" value="')[1].split('"')[0]
    status, body, _ = post(base, "/inscrever/concluir",
                           {"continuacao": cont, "pular": "1"})
    assert status == 400
    assert "obrigatório" in body
    assert not (tmp_path / auth.ADMIN_MARKER).exists()


# --- Credentials.load precedence --------------------------------------------

def test_the_marker_wins_over_the_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("WASHFISCAL_ADMIN_USER", "doenv")
    monkeypatch.setenv("WASHFISCAL_ADMIN_PASSWORD_HASH",
                       auth.hash_password("outra senha comprida"))
    monkeypatch.setenv("WASHFISCAL_ADMIN_TOTP_SECRET", SECRET)
    inscricao.gravar(tmp_path, "domarcador", auth.hash_password(SENHA), None)
    creds = auth.Credentials.load(tmp_path)
    assert creds.user == "domarcador"
    # Not a merge: a marker holding a password while the environment holds a
    # TOTP secret would be a second factor whose first factor came from
    # somewhere else.
    assert creds.totp_secret is None


def test_without_a_marker_the_environment_still_works(monkeypatch, tmp_path):
    """A deployment provisioned the old way — two lines pasted into .env — is
    untouched by this existing."""
    monkeypatch.setenv("WASHFISCAL_ADMIN_USER", "operador")
    monkeypatch.setenv("WASHFISCAL_ADMIN_PASSWORD_HASH",
                       auth.hash_password(SENHA))
    monkeypatch.setenv("WASHFISCAL_ADMIN_TOTP_SECRET", SECRET)
    creds = auth.Credentials.load(tmp_path)
    assert creds.user == "operador" and creds.dois_fatores


@pytest.mark.parametrize("lixo", ["{isto nao e json", "{}", '{"user": "x"}',
                                  '{"password_hash": ""}', "[]"])
def test_a_corrupt_marker_falls_back_to_the_env_instead_of_unlocking(
        monkeypatch, tmp_path, lixo):
    """Failing closed is not available: 'no login' hands the deployment to
    `/inscrever`. Keeping the login the operator already had is the safe
    direction, and the log line is what says the file needs attention."""
    monkeypatch.setenv("WASHFISCAL_ADMIN_USER", "operador")
    monkeypatch.setenv("WASHFISCAL_ADMIN_PASSWORD_HASH",
                       auth.hash_password(SENHA))
    (tmp_path / auth.ADMIN_MARKER).write_text(lixo)
    creds = auth.Credentials.load(tmp_path)
    assert creds.configured and creds.user == "operador"


# --- the login page's own second-factor field -------------------------------

def test_the_code_field_appears_only_when_a_second_factor_exists():
    """A password-only tenant met a field asking for six digits from an
    authenticator nobody had given them, and leaving it blank logged them in —
    which taught them a control here is decorative."""
    com = audit_view.render_login(dois_fatores=True)
    sem = audit_view.render_login(dois_fatores=False)
    assert 'name="codigo"' in com
    assert 'name="codigo"' not in sem
    assert 'name="senha"' in sem and 'name="usuario"' in sem


def test_hiding_the_field_cannot_walk_past_an_enrolled_authenticator():
    """The rendering is cosmetic; `check` branches on whether a secret is
    enrolled and never on whether a code was sent (§4.9)."""
    creds = auth.Credentials("operador", auth.hash_password(SENHA), SECRET)
    assert creds.check("operador", SENHA, "") is None


# --- what the first page has to say -----------------------------------------

def test_the_first_page_says_what_the_system_is_and_what_to_have_ready(
        unenrolled):
    """The gap this closed: the first thing a laundromat owner met was a bare
    password form on a hostname handed over by message, asking them to invent a
    credential for a system nobody had described.

    Every prerequisite comes from somewhere else — a certificadora, another
    company's portal, a nota already issued — so finding out about the third
    one at step three is an install abandoned half-done, with a login minted
    and nothing behind it.
    """
    base, _, _ = unenrolled
    status, body, _ = get(base, "/inscrever")
    assert status == 200
    assert "notas fiscais" in body and "VendPago" in body   # what it does
    assert "A1" in body and ".pfx" in body
    assert "A3" in body                    # and that the other kind cannot work
    assert "chave de acesso" in body
    assert "autenticador" in body


OPERADOR_CPF = "529.982.247-25"


def test_the_first_page_still_names_no_tenant_and_carries_no_termo(
        unenrolled, monkeypatch):
    """The explanation is generic on purpose. The termo names both parties —
    the tenant's company and the fleet operator, by CPF — so it waits behind
    the code rather than being readable by whoever finds the hostname."""
    monkeypatch.setenv(termo.OPERADOR_NOME_ENV, "Fulano De Tal")
    monkeypatch.setenv(termo.OPERADOR_CPF_ENV, OPERADOR_CPF)
    base, _, _ = unenrolled
    _, body, _ = get(base, "/inscrever")
    assert "Termo de responsabilidade" not in body
    assert OPERADOR_CPF not in body


def test_the_termo_appears_once_the_code_is_accepted(unenrolled, monkeypatch):
    monkeypatch.setenv(termo.OPERADOR_NOME_ENV, "Fulano De Tal")
    monkeypatch.setenv(termo.OPERADOR_CPF_ENV, OPERADOR_CPF)
    base, httpd, _ = unenrolled
    token = httpd.RequestHandlerClass.inscricao.token
    status, body, _ = post(base, "/inscrever", {"token": token})
    assert status == 200
    assert "Termo de responsabilidade" in body
    assert OPERADOR_CPF in body
    assert 'name="aceite"' in body
    assert 'name="senha"' in body           # and the login, below it


# --- the acceptance ---------------------------------------------------------

def test_the_termo_cannot_be_walked_past(unenrolled):
    """Refused, not warned. The termo's only value is as a record that somebody
    read it and said yes, and a checkbox that can be skipped is not that."""
    base, httpd, tmp_path = unenrolled
    token = httpd.RequestHandlerClass.inscricao.token
    status, body, _ = post(base, "/inscrever/acesso", {
        "token": token, "usuario": "dona", "senha": SENHA, "senha2": SENHA})
    assert status == 400
    assert "aceita o termo" in body
    assert not (tmp_path / auth.ADMIN_MARKER).exists()
    assert not (tmp_path / termo.TERMO_MARKER).exists()


def test_the_login_step_re_checks_the_token(unenrolled):
    """A step that accepted a password because the *previous* request had shown
    a valid code would be an enrolment path with no code on it."""
    base, _, tmp_path = unenrolled
    status, _, _ = post(base, "/inscrever/acesso", {
        "token": "0000-0000-0000", "aceite": "1", "usuario": "invasor",
        "senha": SENHA, "senha2": SENHA})
    assert status == 401
    assert not (tmp_path / auth.ADMIN_MARKER).exists()


def test_completing_enrolment_records_the_acceptance_as_the_tenant(unenrolled):
    """Why the acceptance rides here at all: on a self-hosted install the
    fleet operator is the one who could otherwise click it. The person choosing
    the login is by construction the tenant."""
    base, httpd, tmp_path = unenrolled
    status, _, _, _ = _enrol(base, httpd, tmp_path)
    assert status == 303
    aceite = termo.ler(tmp_path)
    assert aceite is not None
    assert aceite.aceito_por == "dona"      # the login they just chose
    assert aceite.versao == termo.TERMO_VERSAO
    assert aceite.atual()
    if os.name != "nt":   # Windows ACLs are tested in test_segredo
        assert (tmp_path / termo.TERMO_MARKER).stat().st_mode & 0o077 == 0


def test_an_abandoned_enrolment_records_no_acceptance(unenrolled):
    """The marker is written in the same act as the login, so an enrolment that
    stops at the authenticator leaves nothing claiming somebody agreed."""
    base, httpd, tmp_path = unenrolled
    status, _, _, _ = _enrol(base, httpd, tmp_path, codigo="000000")
    assert status == 401
    assert termo.ler(tmp_path) is None


def test_a_rewritten_termo_stops_counting(unenrolled, monkeypatch):
    """Versioned, not dated. Carrying an old acceptance forward onto new words
    would make the marker a record of consent to a text nobody read."""
    base, httpd, tmp_path = unenrolled
    _enrol(base, httpd, tmp_path)
    monkeypatch.setattr(termo, "TERMO_VERSAO", "2")
    aceite = termo.ler(tmp_path)
    assert aceite.versao == "1" and not aceite.atual()

    from washfiscal.admin import pronto
    item = pronto.checklist(make_cfg(tmp_path), None)["itens"]["termo"]
    assert item["ok"] is False
    assert "versão 2" in item["detalhe"]


def test_an_unreadable_acceptance_reads_as_no_acceptance(tmp_path):
    """The opposite direction from `Credentials.load`: there, "no login" locks
    a tenant out of their own panel, so a corrupt marker falls back loudly.
    Here it costs one re-read, and treating unreadable consent as consent is
    the one outcome this file exists to prevent."""
    (tmp_path / termo.TERMO_MARKER).write_text("{nao e json")
    assert termo.ler(tmp_path) is None


def test_the_termo_never_gates_emission():
    """A tenant who has not accepted keeps declaring tax. Gating the daemon on
    an acceptance click would be a new way for a deployment to stop declaring
    money silently, which is the failure the checklist exists to prevent,
    inverted — so nothing outside the admin surface may read this marker."""
    import pathlib
    raiz = pathlib.Path(termo.__file__).resolve().parents[1]
    leitores = sorted(
        p.relative_to(raiz).as_posix()
        for p in raiz.rglob("*.py")
        if "termo" in p.read_text(encoding="utf-8") and p.name != "termo.py")
    assert all(c.startswith("admin/") for c in leitores), leitores


def test_the_termo_names_the_deployment_it_binds(unenrolled, monkeypatch):
    """Clause 1 says who owes the tax. Naming the wrong company there is worse
    than naming none, so an install whose razão social has not been set falls
    back to the CNPJ, which is installer-set on every deployment."""
    monkeypatch.delenv("WASHFISCAL_EMPRESA_RAZAO", raising=False)
    texto = termo.texto(make_cfg(unenrolled[2]))
    assert "12.345.678/0001-95" in texto     # make_cfg's CNPJ, formatted
    assert "em nome da empresa de CNPJ" in texto
    assert "não informada" not in texto     # Branding's packaged default

    monkeypatch.setenv("WASHFISCAL_EMPRESA_RAZAO", "Lavanderia do Zé Ltda")
    assert "em nome de <strong>Lavanderia do Zé Ltda</strong>" in termo.texto(
        make_cfg(unenrolled[2]))


def test_a_trade_name_alone_does_not_borrow_another_companys_razao(
        unenrolled, monkeypatch):
    """The trap `Branding.unconfigured` would have walked into: it goes false
    as soon as *any* branding variable is set, and `razao_social` then falls
    back to the packaged default. A tenant who set only their trade name would
    have had somebody else's razão social printed in the clause about who owes
    the tax."""
    monkeypatch.delenv("WASHFISCAL_EMPRESA_RAZAO", raising=False)
    monkeypatch.setenv("WASHFISCAL_EMPRESA_NOME", "Lava Rápido do Bairro")
    texto = termo.texto(make_cfg(unenrolled[2]))
    assert "não informada" not in texto
    assert "em nome da empresa de CNPJ" in texto
