"""The nota preview: it must show the real document, and emit nothing.

Two families of test here, and the second is the important one. A preview that
renders the wrong thing is a cosmetic bug; a preview that reserves a DPS
número, writes a row or talks to SEFIN is a fiscal one — it would put holes in
a sequence the government expects contiguous (§4.2), from a page whose whole
promise is that looking is free.
"""
from __future__ import annotations

import re
from dataclasses import replace

import pytest

from washfiscal.admin import nota_preview
from washfiscal.core import db, emission
from washfiscal.fiscal.dps import NFSE_NS

from .test_core import make_cfg

CSS = "/* css */"


@pytest.fixture
def cfg(tmp_path):
    return make_cfg(tmp_path)


def page(cfg) -> str:
    return nota_preview.render(cfg, CSS)


# --- must NOT: looking is free ---------------------------------------------

def test_rendering_never_reserves_a_dps_number(cfg, monkeypatch):
    """The must-NOT that matters. A número handed out for a picture is a gap in
    the sequence SEFIN expects contiguous, caused by a page that only claims to
    draw one (§4.2)."""
    def explode(*a, **kw):
        raise AssertionError("the preview reserved a DPS number")

    monkeypatch.setattr(db, "next_dps_number", explode)
    monkeypatch.setattr(emission.db, "next_dps_number", explode)
    assert "Emissão de notas" in page(cfg)


def test_rendering_leaves_the_sequence_untouched(cfg, tmp_path):
    """Belt to the previous braces, against the real table: whatever number
    would be issued next is the same before and after."""
    conn = db.connect(tmp_path / "washfiscal.db")
    try:
        first = db.next_dps_number(conn, cfg.ambiente, cfg.serie_dps)
        conn.commit()
        page(cfg)
        assert db.next_dps_number(conn, cfg.ambiente, cfg.serie_dps) == first + 1
    finally:
        conn.close()


def test_rendering_opens_no_socket(cfg, monkeypatch):
    """§4.9: an admin page never probes an external system on a request. A page
    the operator refreshes while worrying must not hammer SEFIN or the ADN."""
    import socket

    def explode(*a, **kw):
        raise AssertionError("the preview opened a socket")

    monkeypatch.setattr(socket, "socket", explode)
    monkeypatch.setattr(socket, "create_connection", explode)
    assert "Emissão de notas" in page(cfg)


def test_the_preview_has_no_chave_and_says_it_is_not_fiscal(cfg):
    """A chave is assigned by SEFIN at authorization, so a preview cannot have
    one — that is the structural reason it can never be passed off as a nota.
    The label is for the person who prints it anyway."""
    body = page(cfg)
    assert not re.search(r"\d{50}", body)
    assert "não é documento fiscal" in body
    assert "chave de acesso" in body     # explains the absence rather than hiding it


# --- it must show the document that will actually be emitted ----------------

def test_the_preview_is_built_from_the_emitters_own_assembly(cfg):
    """The anti-drift property: same function, so a field added to the emitted
    DPS appears here without anyone remembering to add it twice."""
    _, _, root = nota_preview.samples(cfg)[0]
    mirror = emission.dps_data_for(
        cfg, nota_preview.SAMPLE_NUMERO, None,
        cfg.descricao_servico.format(product="Mastercard", selection="",
                                     paid_at="2026-08-03", payer=""),
        nota_preview.SAMPLE_CENTS)
    inf = root.find(f"{{{NFSE_NS}}}infDPS")
    assert inf.find(f"{{{NFSE_NS}}}prest/{{{NFSE_NS}}}CNPJ").text == mirror.cnpj_prestador
    assert inf.find(f"{{{NFSE_NS}}}serie").text == mirror.serie


def test_money_is_shown_the_way_a_brazilian_reads_it(cfg):
    """The schema wants a point in vServ; the operator wants a comma. Both are
    on the page — the rendering above, the raw XML below."""
    body = page(cfg)
    assert "R$ 10,00" in body
    assert "&lt;vServ&gt;10.00&lt;/vServ&gt;" in body   # escaped: it is shown, not parsed


def test_the_configured_aliquota_reaches_the_preview(cfg):
    """§4.4c: pTotTribSN is the whole tax disclosure and 0.00 declares the
    service untaxed. If an operator has it wrong, this page is where they see
    it — so it must show theirs, never a default."""
    body = page(replace(cfg, aliquota_sn="4.50"))
    assert "4,50%" in body                     # as a person reads it
    assert "&lt;pTotTribSN&gt;4.50&lt;/pTotTribSN&gt;" in body   # as SEFIN gets it
    assert "6.00" not in body


def test_the_configured_descriptions_reach_the_preview(cfg):
    """SEFIN copies xDescServ onto the NFS-e verbatim (§6) — this page is the
    last cheap chance to read it."""
    body = page(replace(cfg,
                        descricao_servico="LAVAGEM PERSONALIZADA {paid_at}",
                        descricao_recarga="RECARGA PERSONALIZADA {date}"))
    assert "LAVAGEM PERSONALIZADA" in body
    assert "RECARGA PERSONALIZADA" in body


def test_no_federal_tax_block_appears(cfg):
    """The must-NOT from §4.4c: a Simples Nacional ME/EPP sends no tribFed, and
    a preview showing one would re-open a question the accountant closed."""
    for _, _, root in nota_preview.samples(cfg):
        assert root.find(f".//{{{NFSE_NS}}}tribFed") is None
        assert root.find(f".//{{{NFSE_NS}}}pTotTribSN").text == cfg.aliquota_sn


def test_the_anonymous_nota_is_shown_first_and_named_plainly(cfg):
    """Most real notas carry no tomador (§4.4). An operator shown only the
    identified example concludes their system is broken."""
    titulo, _, root = nota_preview.samples(cfg)[0]
    assert root.find(f"{{{NFSE_NS}}}infDPS/{{{NFSE_NS}}}toma") is None
    assert "sem tomador informado" in titulo
    assert "sem tomador informado" in page(cfg)


def test_the_identified_example_carries_a_document_that_belongs_to_nobody(cfg):
    """A preview must not print a real person's CPF. All-zeros fails the mod-11
    checksum, so it can never collide with one."""
    _, _, root = nota_preview.samples(cfg)[1]
    toma = root.find(f"{{{NFSE_NS}}}infDPS/{{{NFSE_NS}}}toma")
    assert toma.find(f"{{{NFSE_NS}}}CPF").text == "00000000000"
    from washfiscal.ingest.clients import cpf_is_valid
    assert not cpf_is_valid("00000000000")


# --- ambiente scoping is absolute (§4.9) ------------------------------------

def test_homologacao_is_labelled_without_fiscal_value(cfg):
    body = page(replace(cfg, ambiente="homologacao"))
    assert "HOMOLOGAÇÃO" in body
    assert "sem valor fiscal" in body


def test_producao_says_so_in_a_banner_not_a_footnote(cfg):
    body = page(replace(cfg, ambiente="producao"))
    assert "PRODUÇÃO" in body
    assert "valor fiscal real" in body
    assert "sem valor fiscal" not in body


# --- over HTTP: the page is the operator's, not the internet's --------------

SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
SENHA = "senha muito comprida"


@pytest.fixture
def server(cfg, monkeypatch):
    import threading

    from washfiscal.admin import audit_view, auth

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


def fetch(base, path, token=None):
    import urllib.error
    import urllib.request

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw):
            return None

    headers = {"Cookie": f"wf_admin={token}"} if token else {}
    req = urllib.request.Request(base + path, headers=headers)
    try:
        r = urllib.request.build_opener(NoRedirect).open(req)
        return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def test_the_preview_is_behind_the_login(server):
    """It states the CNPJ, the alíquota and the descriptions — this deployment's
    fiscal setup. That is the operator's, and the page runs behind a tunnel on
    a public hostname (§4.9)."""
    status, _ = fetch(server, "/emissao")
    assert status == 303


def test_a_logged_in_operator_gets_the_preview(server):
    from washfiscal.admin import auth

    from .test_admin_auth import post
    _, _, resp = post(server, "/entrar",
                      {"usuario": "operador", "senha": SENHA,
                       "codigo": auth.totp_now(SECRET)})
    token = resp.headers["Set-Cookie"].split("=", 1)[1].split(";")[0]

    status, body = fetch(server, "/emissao", token)
    assert status == 200
    assert "Emissão de notas" in body
    assert "não é documento fiscal" in body
