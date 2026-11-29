"""Installing a renewed A1 from the admin page.

The must-NOT cases dominate: a certificate for the wrong CNPJ, an expired one,
and an upload arriving with no window open. All three fail the same way — the
file on disk is untouched — because the alternative is a laundromat that signs
real invoices as somebody else, or that cannot sign at all.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import replace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID

from washfiscal.admin import certificado

from .test_core import make_cfg

OURS = "12345678000195"


def make_pfx(cnpj: str = OURS, *, days: float = 365, password: str = "abc123",
             nome: str = "LAVANDERIA EXEMPLO LTDA",
             starts_in: float = -400) -> bytes:
    """A throwaway .pfx shaped like an ICP-Brasil A1: the CNPJ lives in the CN
    as `RAZAO SOCIAL:00000000000000`, which is where we read it from."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"{nome}:{cnpj}")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now + dt.timedelta(days=starts_in))
            .not_valid_after(now + dt.timedelta(days=days))
            .sign(key, hashes.SHA256()))
    return pkcs12.serialize_key_and_certificates(
        name=b"teste", key=key, cert=cert, cas=None,
        encryption_algorithm=(serialization.BestAvailableEncryption(password.encode())
                              if password else serialization.NoEncryption()))


@pytest.fixture
def cfg(tmp_path):
    """A config whose .pfx already exists, so every test can check it survived.

    Installed with a month to run, which is when a renewal actually happens —
    and what makes "this file expires before the one you have" testable.
    """
    base = make_cfg(tmp_path)
    c = replace(base, cnpj=OURS, pfx_path=tmp_path / "certificado.pfx",
                pfx_password="senha-do-env")
    raw = make_pfx(password="original", days=30)
    # Installed the way the program will hold it: encrypted with the .env password.
    key, cert, cas = pkcs12.load_key_and_certificates(raw, b"original")
    c.pfx_path.write_bytes(pkcs12.serialize_key_and_certificates(
        name=b"washfiscal", key=key, cert=cert, cas=None,
        encryption_algorithm=serialization.BestAvailableEncryption(b"senha-do-env")))
    return c


# --- reading a .pfx ---------------------------------------------------------

def test_it_reads_the_cnpj_and_the_expiry(cfg):
    info = certificado.inspect(make_pfx(days=200), "abc123")
    assert info.cnpj == OURS
    assert 199 <= info.days_left <= 200
    assert "LAVANDERIA EXEMPLO" in info.titular


def test_a_wrong_password_and_a_corrupt_file_fail_the_same_way():
    """We cannot reliably tell them apart, and guessing wrong sends the
    operator hunting for the wrong problem."""
    with pytest.raises(certificado.CertificadoInvalido) as a:
        certificado.inspect(make_pfx(), "senha errada")
    with pytest.raises(certificado.CertificadoInvalido) as b:
        certificado.inspect(b"isto nao e um pfx", "abc123")
    assert str(a.value) == str(b.value)


def test_an_empty_or_oversized_upload_is_refused():
    with pytest.raises(certificado.CertificadoInvalido, match="Nenhum arquivo"):
        certificado.inspect(b"", "x")
    with pytest.raises(certificado.CertificadoInvalido, match="grande demais"):
        certificado.inspect(b"x" * (certificado.MAX_PFX_BYTES + 1), "x")


# --- the must-NOTs ----------------------------------------------------------

def test_a_certificate_for_another_cnpj_is_refused_and_changes_nothing(cfg):
    """The plausible mistake: two businesses, two .pfx files, one downloads
    folder. It would not fail loudly — SEFIN would authorize documents signed
    by the wrong legal entity under our DPS numbering."""
    before = cfg.pfx_path.read_bytes()
    with pytest.raises(certificado.CertificadoInvalido, match="12345678000199"):
        certificado.install(cfg, make_pfx(cnpj="12345678000199"), "abc123")
    assert cfg.pfx_path.read_bytes() == before


def test_an_expired_certificate_is_refused_and_changes_nothing(cfg):
    before = cfg.pfx_path.read_bytes()
    with pytest.raises(certificado.CertificadoInvalido, match="venceu"):
        certificado.install(cfg, make_pfx(days=-1), "abc123")
    assert cfg.pfx_path.read_bytes() == before


def test_a_bad_password_changes_nothing(cfg):
    before = cfg.pfx_path.read_bytes()
    with pytest.raises(certificado.CertificadoInvalido):
        certificado.install(cfg, make_pfx(), "senha errada")
    assert cfg.pfx_path.read_bytes() == before


def test_last_years_file_is_refused_and_changes_nothing(cfg):
    """The mistake the CNPJ check cannot see: two .pfx files in one downloads
    folder, and the old one gets picked. It is valid, it is ours, it installs
    cleanly, it works today — and it stops emission on the date the renewal
    existed to move. The installed certificate has 30 days left here."""
    before = cfg.pfx_path.read_bytes()
    with pytest.raises(certificado.CertificadoInvalido, match="antes do que já"):
        certificado.install(cfg, make_pfx(days=5), "abc123")
    assert cfg.pfx_path.read_bytes() == before


def test_a_certificate_that_is_not_valid_yet_is_refused(cfg):
    """SEFIN would reject every nota signed before its start date — the same
    stopped emission as an expired file, and much harder to recognise."""
    before = cfg.pfx_path.read_bytes()
    with pytest.raises(certificado.CertificadoInvalido, match="só passa a valer"):
        certificado.install(cfg, make_pfx(days=400, starts_in=20), "abc123")
    assert cfg.pfx_path.read_bytes() == before


def test_reinstalling_the_same_certificate_is_allowed(cfg):
    """Only *earlier* is refused. Re-installing what is already there is how an
    operator recovers from a bad copy, and must not be mistaken for the error
    above."""
    same = make_pfx(days=30, password="p")
    info = certificado.inspect(same, "p")
    assert certificado.install(cfg, same, "p").expires == info.expires


def test_an_unreadable_installed_certificate_never_blocks_the_upload(cfg):
    """The comparison is a courtesy, not a gate: a missing or corrupt .pfx on
    disk is exactly the situation an upload exists to fix, so a check that
    cannot be made must never be what stands between the operator and a
    working A1."""
    cfg.pfx_path.write_bytes(b"isto nao abre de jeito nenhum")
    assert certificado.installed(cfg) is None
    assert certificado.install(cfg, make_pfx(days=300), "abc123").days_left >= 299

    cfg.pfx_path.unlink()
    assert certificado.install(cfg, make_pfx(days=300), "abc123").days_left >= 299


# --- installing -------------------------------------------------------------

def test_installing_keeps_the_env_password_so_the_pair_can_never_disagree(cfg):
    """The uploaded file's own password is discarded. Nothing writes .env, and
    there is no instant in which the .pfx and the password it needs differ."""
    from washfiscal.fiscal.certificate import load_pfx

    info = certificado.install(cfg, make_pfx(days=300, password="outra-senha"),
                               "outra-senha")
    assert info.days_left >= 299
    # The daemon's own loader, with the password that was already in the .env.
    reloaded = load_pfx(cfg.pfx_path, "senha-do-env")
    assert reloaded.cert_pem


def test_installing_keeps_the_previous_certificate(cfg):
    before = cfg.pfx_path.read_bytes()
    certificado.install(cfg, make_pfx(days=300), "abc123")
    backups = list(cfg.pfx_path.parent.glob(cfg.pfx_path.name + ".bak-*"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == before
    assert cfg.pfx_path.read_bytes() != before


def test_backups_are_capped(cfg):
    for day in range(certificado.BACKUPS_KEPT + 3):
        certificado.install(cfg, make_pfx(days=300 + day), "abc123")
    backups = list(cfg.pfx_path.parent.glob(cfg.pfx_path.name + ".bak-*"))
    assert len(backups) <= certificado.BACKUPS_KEPT


def test_a_certificate_with_no_readable_cnpj_is_allowed_through(cfg):
    """Refusing what we cannot read would make an unusual-but-valid A1
    impossible to install on the day the old one expires. The CNPJ check
    catches a wrong certificate; it is not a format police."""
    raw = make_pfx(nome="SEM DOCUMENTO NO CN", cnpj="")
    info = certificado.install(cfg, raw, "abc123")
    assert info.cnpj is None


# --- the window -------------------------------------------------------------

def test_the_window_is_shut_until_opened_and_closes_by_itself():
    j = certificado.Janela(seconds=900)
    assert not j.is_open(now=0)
    j.open(now=0)
    assert j.is_open(now=800)
    assert j.seconds_left(now=800) == 100
    assert not j.is_open(now=901)


def test_closing_the_window_is_immediate():
    j = certificado.Janela()
    j.open()
    j.close()
    assert not j.is_open()
    assert j.seconds_left() == 0


# --- the window, over HTTP --------------------------------------------------

SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
SENHA = "senha muito comprida"


@pytest.fixture
def server(cfg, monkeypatch, tmp_path):
    import threading

    from washfiscal.admin import audit_view, auth
    from washfiscal.core import db

    db.connect(cfg.db_path).close()
    monkeypatch.setenv("WASHFISCAL_ADMIN_USER", "operador")
    monkeypatch.setenv("WASHFISCAL_ADMIN_PASSWORD_HASH", auth.hash_password(SENHA))
    monkeypatch.setenv("WASHFISCAL_ADMIN_TOTP_SECRET", SECRET)
    httpd = audit_view.build(cfg, "127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()


def login(base):
    from washfiscal.admin import auth

    from .test_admin_auth import post
    _, _, resp = post(base, "/entrar",
                      {"usuario": "operador", "senha": SENHA,
                       "codigo": auth.totp_now(SECRET)})
    return resp.headers["Set-Cookie"].split("=", 1)[1].split(";")[0]


def upload(base, token, raw: bytes, senha: str):
    import urllib.error
    import urllib.request
    boundary = "ZZZ"
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"arquivo\"; "
            "filename=\"novo.pfx\"\r\n\r\n").encode() + raw + (
        f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"senha\"\r\n\r\n"
        f"{senha}\r\n--{boundary}--\r\n").encode()
    req = urllib.request.Request(
        base + "/certificado", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                 "Cookie": f"wf_admin={token}"})

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw):
            return None

    try:
        r = urllib.request.build_opener(NoRedirect).open(req)
        return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def open_window(base, token, codigo=None):
    from washfiscal.admin import auth

    from .test_admin_auth import post
    return post(base, "/certificado/janela",
                {"senha": SENHA, "codigo": codigo or auth.totp_now(SECRET)},
                headers={"Cookie": f"wf_admin={token}"})


def test_an_anonymous_upload_installs_nothing(server, cfg):
    """The must-NOT at the HTTP edge: no session, no write."""
    before = cfg.pfx_path.read_bytes()
    status, _ = upload(server, "inventado", make_pfx(days=300), "abc123")
    assert status == 303          # bounced to the login
    assert cfg.pfx_path.read_bytes() == before


def test_a_logged_in_upload_with_no_window_open_installs_nothing(server, cfg):
    """A session is not enough. The window is what makes the write path exist,
    and it only exists for the minutes after the operator asked for it."""
    token = login(server)
    before = cfg.pfx_path.read_bytes()
    status, body = upload(server, token, make_pfx(days=300), "abc123")
    assert status == 403
    assert "janela" in body.lower()
    assert cfg.pfx_path.read_bytes() == before


def test_opening_the_window_needs_both_factors_again(server, cfg):
    """A stolen cookie must not reach the one action whose blast radius is
    every future invoice."""
    token = login(server)
    from .test_admin_auth import post
    status, _, _ = post(server, "/certificado/janela",
                        {"senha": "errada", "codigo": "000000"},
                        headers={"Cookie": f"wf_admin={token}"})
    assert status == 401
    before = cfg.pfx_path.read_bytes()
    assert upload(server, token, make_pfx(days=300), "abc123")[0] == 403
    assert cfg.pfx_path.read_bytes() == before


def test_the_full_path_installs_and_then_shuts_the_window(server, cfg):
    import time as _t

    from washfiscal.admin import auth
    from washfiscal.fiscal.certificate import load_pfx

    token = login(server)
    # A different step from the login's, which is spent (the replay guard).
    assert open_window(server, token, auth.totp_now(SECRET, _t.time() + 30))[0] == 303

    status, body = upload(server, token, make_pfx(days=300, password="p"), "p")
    assert status == 200 and "instalado" in body.lower()
    assert load_pfx(cfg.pfx_path, cfg.pfx_password).cert_pem

    # One use, one window: the write path does not linger for the rest of the
    # fifteen minutes after the job it existed for is done.
    assert upload(server, token, make_pfx(days=300, password="p"), "p")[0] == 403


def test_the_code_used_to_log_in_is_named_rather_than_called_invalid(server, cfg):
    """The trap on the one flow that matters. Logging in spends a code, and the
    operator clicking through to the certificate page seconds later reads the
    same still-displayed code off their phone. Answering "senha ou código
    inválido" sends them to check a password that was never wrong."""
    from washfiscal.admin import auth

    from .test_admin_auth import post
    codigo = auth.totp_now(SECRET)
    _, _, resp = post(server, "/entrar",
                      {"usuario": "operador", "senha": SENHA, "codigo": codigo})
    token = resp.headers["Set-Cookie"].split("=", 1)[1].split(";")[0]

    status, body, _ = post(server, "/certificado/janela",
                           {"senha": SENHA, "codigo": codigo},
                           headers={"Cookie": f"wf_admin={token}"})
    assert status == 401
    assert "já foi usado" in body
    assert "30 segundos" in body
    # …and the window really did stay shut.
    assert upload(server, token, make_pfx(days=300), "abc123")[0] == 403

    import time as _t
    assert open_window(server, token, auth.totp_now(SECRET, _t.time() + 30))[0] == 303


def test_a_flood_cannot_bar_the_operator_from_the_certificate_window(server, cfg):
    """No ceiling on this path: reaching it takes a live session, so a 429 here
    could only ever lock out the operator — on the one page that renews a
    certificate whose lapse stops emission outright."""
    import time as _t

    from washfiscal.admin import audit_view, auth

    token = login(server)
    for _ in range(auth.THROTTLE_GLOBAL_CEILING + 10):
        audit_view._Handler.throttle.fail("203.0.113.9")

    status, _, _ = open_window(server, token, auth.totp_now(SECRET, _t.time() + 30))
    assert status == 303
    assert upload(server, token, make_pfx(days=300, password="p"), "p")[0] == 200


def test_a_rejected_upload_leaves_the_window_open_for_the_retry(server, cfg):
    """The usual reason to be here twice is a typo in the export password."""
    import time as _t

    from washfiscal.admin import auth

    token = login(server)
    open_window(server, token, auth.totp_now(SECRET, _t.time() + 30))
    before = cfg.pfx_path.read_bytes()
    assert upload(server, token, make_pfx(days=300), "senha errada")[0] == 400
    assert cfg.pfx_path.read_bytes() == before
    assert upload(server, token, make_pfx(days=300, password="p"), "p")[0] == 200


# --- multipart --------------------------------------------------------------

def test_multipart_reads_the_file_and_the_password():
    body = (b"--X\r\n"
            b'Content-Disposition: form-data; name="arquivo"; filename="a.pfx"\r\n'
            b"Content-Type: application/x-pkcs12\r\n\r\n"
            b"\x00\x01BYTES\r\n"
            b"--X\r\n"
            b'Content-Disposition: form-data; name="senha"\r\n\r\n'
            b"segredo\r\n"
            b"--X--\r\n")
    fields = certificado.parse_multipart(body, "multipart/form-data; boundary=X")
    assert fields["arquivo"] == b"\x00\x01BYTES"
    assert fields["senha"] == b"segredo"


@pytest.mark.parametrize("ctype", ["", "application/x-www-form-urlencoded",
                                   "multipart/form-data", "multipart/form-data; boundary="])
def test_multipart_returns_nothing_rather_than_raising(ctype):
    assert certificado.parse_multipart(b"qualquer coisa", ctype) == {}


@pytest.mark.parametrize("tail", [b"\x00", b"\x0a", b"\x0d", b"\x0d\x0a", b"\x0a\x0a"])
def test_multipart_strips_one_crlf_and_not_the_file(tail):
    """A .pfx is binary and may end in any byte. Stripping *every* trailing
    CR/LF truncates it, and a truncated .pfx reads as a wrong password — the
    one diagnosis that sends the operator after the wrong problem, inside a
    window that closes."""
    payload = b"\x30\x82PFX" + tail
    body = (b"--X\r\n"
            b'Content-Disposition: form-data; name="arquivo"; filename="a.pfx"\r\n'
            b"\r\n" + payload + b"\r\n--X--\r\n")
    fields = certificado.parse_multipart(body, "multipart/form-data; boundary=X")
    assert fields["arquivo"] == payload


def test_an_unreadable_reencryption_leaves_the_old_certificate_in_place(cfg, monkeypatch):
    """`Runner` loads the .pfx in __init__, so installing bytes that cannot be
    reopened is not a bad page — it is a 15-second crash loop with emission
    stopped. The check runs before anything on disk moves."""
    from cryptography.hazmat.primitives.serialization import pkcs12 as real

    before = cfg.pfx_path.read_bytes()
    novo = make_pfx(days=300)          # built before the patch, or it is one too
    monkeypatch.setattr(real, "serialize_key_and_certificates",
                        lambda **kw: b"nao e um pkcs12")
    with pytest.raises(certificado.CertificadoInvalido, match="gravá-lo"):
        certificado.install(cfg, novo, "abc123")
    assert cfg.pfx_path.read_bytes() == before
    assert not list(cfg.pfx_path.parent.glob(cfg.pfx_path.name + ".bak-*"))
