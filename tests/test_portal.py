"""Client invoice portal: document validation, 7-day lookup, DANFSe cache."""
from __future__ import annotations

import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import replace
from http.server import ThreadingHTTPServer

import pytest

from washfiscal.admin import portal
from washfiscal.config import Branding
from washfiscal.core import db

from .test_core import make_cfg

CPF = "52998224725"          # checksum-valid
CNPJ = "11222333000181"      # checksum-valid
CHAVE = "3" * 50
PDF = b"%PDF-1.7 fake danfse"


# --- document validation -----------------------------------------------------

def test_cnpj_checksum():
    assert portal.cnpj_is_valid(CNPJ)
    assert portal.cnpj_is_valid("12345678000195")  # the emitter's own CNPJ
    assert not portal.cnpj_is_valid("11222333000180")  # wrong verifier
    assert not portal.cnpj_is_valid("1" * 14)          # repeated digits
    assert not portal.cnpj_is_valid("123")


def test_normalize_document_accepts_masked_input():
    assert portal.normalize_document("529.982.247-25") == CPF
    assert portal.normalize_document("11.222.333/0001-81") == CNPJ
    assert portal.normalize_document("529.982.247-26") is None  # bad checksum
    assert portal.normalize_document("") is None
    assert portal.normalize_document("abc") is None


# --- rate limiter ------------------------------------------------------------

def test_rate_limiter_window():
    rl = portal.RateLimiter(max_requests=2, window=60)
    assert rl.allow("1.2.3.4")
    assert rl.allow("1.2.3.4")
    assert not rl.allow("1.2.3.4")
    assert rl.allow("5.6.7.8")  # other IPs unaffected


def test_rate_limiter_sweeps_stale_ips(monkeypatch):
    rl = portal.RateLimiter(max_requests=2, window=60)
    clock = [0.0]
    monkeypatch.setattr(portal.time, "monotonic", lambda: clock[0])
    rl._last_sweep = 0.0
    for i in range(100):
        rl.allow(f"10.0.0.{i}")
    clock[0] = 120.0  # everything expired; next call triggers the sweep
    assert rl.allow("fresh")
    assert set(rl._hits) == {"fresh"}


# --- HTTP server -------------------------------------------------------------

def insert_invoice(conn, *, n_dps=1, cpf=CPF, chave=CHAVE, status="emitted",
                   ambiente="homologacao", age_days=0, cents=1790):
    conn.execute(
        "INSERT INTO invoices (ambiente, serie, n_dps, dps_id, kind, "
        "tomador_nome, tomador_cpf, descricao, total_cents, status, "
        "chave_acesso, emitted_at) VALUES (?,?,?,?,?,?,?,?,?,?,?, "
        "datetime('now', ?))",
        (ambiente, "1", n_dps, f"DPS{n_dps:045d}", "wash", "Cliente Teste",
         cpf, "Servico de lavagem", cents, status, chave,
         f"-{age_days} days"))
    conn.commit()


@pytest.fixture
def server(tmp_path):
    cfg = make_cfg(tmp_path)
    conn = db.connect(cfg.db_path)  # create schema

    calls: list[str] = []

    def fake_fetch(chave: str) -> tuple[int, bytes]:
        calls.append(chave)
        return 200, PDF

    portal._Handler.cfg = cfg
    portal._Handler.branding = Branding.from_env(cfg.cnpj)
    portal._Handler.limiter = portal.RateLimiter()
    portal._Handler.fetch_danfse = staticmethod(fake_fetch)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), portal._Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield cfg, conn, f"http://127.0.0.1:{httpd.server_address[1]}", calls
    httpd.shutdown()


def get(url: str):
    try:
        with urllib.request.urlopen(url) as resp:
            return resp.status, resp.read(), resp.headers
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), exc.headers


def consulta(base: str, doc: str):
    data = urllib.parse.urlencode({"doc": doc}).encode()
    req = urllib.request.Request(f"{base}/consulta", data=data)
    with urllib.request.urlopen(req) as resp:
        return resp.status, resp.read().decode()


def test_home_page(server):
    _, _, base, _ = server
    status, body, headers = get(base + "/")
    assert status == 200
    assert "CPF ou CNPJ" in body.decode()
    assert "fonts.googleapis.com" not in body.decode()  # font is self-hosted
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["X-Frame-Options"] == "DENY"
    assert "default-src 'none'" in headers["Content-Security-Policy"]


def test_head_answers_like_get(server):
    _, _, base, _ = server
    req = urllib.request.Request(base + "/", method="HEAD")
    with urllib.request.urlopen(req) as resp:
        assert resp.status == 200
        assert resp.read() == b""


def test_privacy_page_and_font(server):
    _, _, base, _ = server
    status, body, _ = get(base + "/privacidade")
    assert status == 200
    assert "LGPD" in body.decode() and "12.345.678/0001-95" in body.decode()
    status, body, headers = get(base + "/font")
    assert status == 200
    assert body.startswith(b"wOF2")
    assert headers["Content-Type"] == "font/woff2"


def test_pdf_response_has_no_csp(server):
    _, conn, base, _ = server
    insert_invoice(conn)
    _, _, headers = get(f"{base}/danfse/{CHAVE}")
    assert headers["Content-Security-Policy"] is None
    assert headers["X-Content-Type-Options"] == "nosniff"


def test_consulta_lists_recent_invoices_only(server):
    _, conn, base, _ = server
    insert_invoice(conn, n_dps=1, age_days=0)
    insert_invoice(conn, n_dps=2, chave="4" * 50, age_days=10)      # too old
    insert_invoice(conn, n_dps=3, chave="5" * 50, status="pending")  # not emitted
    insert_invoice(conn, n_dps=4, chave="6" * 50, ambiente="producao")

    status, body = consulta(base, "529.982.247-25")
    assert status == 200
    assert "1 nota fiscal" in body
    assert f"/danfse/{CHAVE}" in body
    assert "4444" not in body and "5555" not in body and "6666" not in body
    assert CPF not in body  # only the last 4 digits are echoed back


def test_consulta_generic_answer_for_bad_and_unknown_documents(server):
    _, conn, base, _ = server
    insert_invoice(conn)
    bad = consulta(base, "111.111.111-11")[1]       # invalid checksum
    unknown = consulta(base, "873.152.930-01")[1]   # valid, no invoices
    assert "Nenhuma nota encontrada" in bad
    assert "Nenhuma nota encontrada" in unknown
    assert "cadastro" in unknown  # registration nudge (tomador rule)


def test_danfse_fetches_once_then_serves_from_cache(server):
    cfg, conn, base, calls = server
    insert_invoice(conn)
    for _ in range(2):
        status, body, headers = get(f"{base}/danfse/{CHAVE}")
        assert status == 200
        assert body == PDF
        assert headers["Content-Type"] == "application/pdf"
    assert calls == [CHAVE]  # second hit came from data/danfse/
    assert (cfg.data_dir / "danfse" / f"{CHAVE}.pdf").read_bytes() == PDF


def test_danfse_cache_evicts_least_recently_used_over_the_ceiling(tmp_path):
    """The cache is bounded: /data rides into the weekly backup (§7)."""
    cache = tmp_path / "danfse"
    blob = b"%PDF" + b"x" * 1000          # ~1 KB each
    cap_mb = 3 * len(blob) / (1024 * 1024)  # room for exactly three
    for i in range(3):
        portal.cache_put(cache, f"{i:050d}", blob, cap_mb)
        # Pin distinct mtimes: three writes inside one clock tick would order
        # by filename instead, which is not what the eviction claims to do.
        os.utime(cache / f"{i:050d}.pdf", (1000 + i, 1000 + i))
    assert len(list(cache.glob("*.pdf"))) == 3

    # Serving the oldest must make it the NEWEST for eviction purposes.
    assert portal.cache_hit(cache, f"{0:050d}") == blob
    portal.cache_put(cache, f"{9:050d}", blob, cap_mb)

    kept = {p.stem for p in cache.glob("*.pdf")}
    assert len(kept) == 3
    assert f"{1:050d}" not in kept          # evicted: least recently used
    assert f"{0:050d}" in kept              # survived because it was served
    assert f"{9:050d}" in kept


def test_danfse_cache_can_be_disabled_and_never_raises(tmp_path):
    cache = tmp_path / "danfse"
    portal.cache_put(cache, CHAVE, PDF, 0)          # disabled
    assert not cache.exists()
    assert portal.cache_hit(cache, CHAVE) is None

    # An unwritable cache must not stop the portal serving the PDF it holds.
    cache.mkdir(parents=True)
    cache.chmod(0o500)
    try:
        portal.cache_put(cache, CHAVE, PDF, 64)     # must not raise
    finally:
        cache.chmod(0o700)


def test_danfse_still_served_when_the_cache_is_unusable(server):
    """Losing the cache is a slower download; losing the response is a client
    who cannot get their nota. Here data/danfse is a FILE, so every cache
    operation fails at the filesystem — the real path, not a stubbed one."""
    cfg, conn, base, calls = server
    insert_invoice(conn)
    (cfg.data_dir / "danfse").write_bytes(b"not a directory")

    for _ in range(2):
        status, body, headers = get(f"{base}/danfse/{CHAVE}")
        assert status == 200
        assert body == PDF
        assert headers["Content-Type"] == "application/pdf"
    assert calls == [CHAVE, CHAVE]  # nothing cached, so every hit re-fetches


def test_danfse_unknown_or_malformed_chave_is_404(server):
    _, conn, base, calls = server
    insert_invoice(conn, status="pending")  # exists but not emitted
    assert get(f"{base}/danfse/{CHAVE}")[0] == 404
    assert get(f"{base}/danfse/{'9' * 50}")[0] == 404
    assert get(f"{base}/danfse/../../etc/passwd")[0] == 404
    assert calls == []  # SEFIN never contacted


def test_danfse_unavailable_sends_the_client_to_the_consulta_publica(server):
    """The ADN not serving is an expected state since NT 008/2026 (§6), so the
    client gets a working way to their nota instead of a server error.

    Produção on purpose: the consulta pública is only where the client's nota
    is when the nota is real. The homologação half is the test below.
    """
    cfg, conn, base, calls = server
    portal._Handler.cfg = replace(cfg, ambiente="producao")
    insert_invoice(conn, ambiente="producao")
    portal._Handler.fetch_danfse = staticmethod(lambda chave: (502, b"bad gateway"))
    status, raw, _ = get(f"{base}/danfse/{CHAVE}")
    body = raw.decode()

    assert status == 200                       # not 502: nothing here is broken
    assert portal.CONSULTA_PUBLICA + CHAVE in body   # one tap, not 50 digits
    assert CHAVE in body                       # and typeable for whoever needs it
    # The old page promised a recovery that the suspension makes impossible.
    assert "temporariamente" not in body
    assert not (cfg.data_dir / "danfse" / f"{CHAVE}.pdf").exists()


# --- the ambiente banner (§4.7) ----------------------------------------------
#
# The portal is scoped to one ambiente and serves whatever it holds, so on a
# homologação deployment every document on it describes a nota that does not
# exist at SEFIN. The DANFSe always said so (tpAmb=2 → "SEM VALIDADE
# JURÍDICA"); until 2026-08-11 the HTML around it did not.

def test_a_test_deployment_says_so_on_every_page(server):
    """A client never reaches the DANFSe's own stamp without passing one of
    these first, so each has to carry the warning itself."""
    cfg, conn, base, calls = server
    insert_invoice(conn)                       # fixture cfg is homologação

    paginas = [get(f"{base}/")[1].decode(), get(f"{base}/privacidade")[1].decode(),
               get(f"{base}/nao-existe")[1].decode(), consulta(base, CPF)[1]]
    for corpo in paginas:
        assert "Ambiente de teste" in corpo


def test_producao_carries_no_banner_anywhere(server):
    """The banner is the whole feature, so its absence is too: a real client
    reading a real nota must not be told their document is a test."""
    cfg, conn, base, calls = server
    portal._Handler.cfg = replace(cfg, ambiente="producao")
    insert_invoice(conn, ambiente="producao")

    paginas = [get(f"{base}/")[1].decode(), get(f"{base}/privacidade")[1].decode(),
               get(f"{base}/nao-existe")[1].decode(), consulta(base, CPF)[1]]
    for texto in paginas:
        assert "Ambiente de teste" not in texto
        assert "sem valor fiscal" not in texto
        assert "Autenticidade: nfse.gov.br" in texto


def test_the_footer_stops_promising_a_lookup_that_would_fail(server):
    """"Autenticidade: nfse.gov.br > consulta pública" is the instruction that
    would expose the document as unreal — after the client went looking."""
    corpo = get(f"{server[2]}/")[1].decode()
    assert "Autenticidade: nfse.gov.br" not in corpo
    assert "não podem ser consultados no nfse.gov.br" in corpo


def test_a_test_document_is_never_sent_to_the_consulta_publica(server):
    """The one route by which a test deployment could still hand a client an
    nfse.gov.br link: the fallback page when the ADN will not serve the PDF."""
    cfg, conn, base, calls = server
    insert_invoice(conn)
    portal._Handler.fetch_danfse = staticmethod(lambda chave: (501, b""))
    status, raw, _ = get(f"{base}/danfse/{CHAVE}")
    body = raw.decode()

    assert status == 200
    assert portal.CONSULTA_PUBLICA not in body
    assert "Ambiente de teste" in body


def test_the_banner_is_not_keyed_on_the_word_homologacao(server):
    """`Config` validates the ambiente, but if a third one is ever added the
    safe default is to warn rather than fall through to "this nota is real"."""
    assert portal._aviso_ambiente("homologacao") != ""
    assert portal._aviso_ambiente("qualquer-coisa") != ""
    assert portal._aviso_ambiente("producao") == ""


def test_danfse_still_serves_the_pdf_whenever_the_adn_answers(server):
    """The fallback must not become the only path: the ADN still answers some
    of the time, and a real PDF beats a link to a portal every time."""
    cfg, conn, base, calls = server
    insert_invoice(conn)
    status, raw, headers = get(f"{base}/danfse/{CHAVE}")
    assert status == 200
    assert raw == PDF
    assert headers["Content-Type"] == "application/pdf"


def test_the_nota_card_does_not_promise_a_pdf(server):
    """At ~20% ADN availability a "Baixar PDF" button lies four times in five."""
    _, conn, base, _ = server
    insert_invoice(conn)
    _, body = consulta(base, CPF)
    assert f"/danfse/{CHAVE}" in body      # the link is still there
    assert "Baixar PDF" not in body        # it just stops over-promising


def test_rate_limit_returns_429(server):
    cfg, conn, base, _ = server
    portal._Handler.limiter = portal.RateLimiter(max_requests=3, window=60)
    insert_invoice(conn)
    for _ in range(3):
        assert consulta(base, CPF)[0] == 200
    data = urllib.parse.urlencode({"doc": CPF}).encode()
    req = urllib.request.Request(f"{base}/consulta", data=data)
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req)
    assert exc.value.code == 429


def test_history_window_respects_config(server):
    cfg, conn, base, _ = server
    portal._Handler.cfg = replace(cfg, portal_history_days=30)
    insert_invoice(conn, age_days=10)
    status, body = consulta(base, CPF)
    assert "1 nota fiscal" in body


# --- the DANFSe comes from the ADN, not SefinNacional -------------------------

def test_danfse_is_fetched_from_the_adn_not_sefin(server, monkeypatch):
    """SefinNacional answers 501 to /danfse in BOTH ambientes — that 501 was
    the portal's "bad gateway" on 2026-07-14. The PDF lives on the ADN, over
    the same mTLS. Pin the host: getting it wrong breaks every download."""
    cfg, _, _, _ = server
    built: list[str] = []

    class FakeClient:
        def __init__(self, base_url, cert):
            built.append(base_url)

        def get_danfse(self, chave):
            return 200, PDF

    monkeypatch.setattr("washfiscal.fiscal.certificate.load_pfx",
                        lambda *a, **k: object())
    monkeypatch.setattr("washfiscal.fiscal.client.SefinClient", FakeClient)

    fetch = portal._sefin_fetcher(cfg)
    assert fetch(CHAVE) == (200, PDF)
    assert built == ["https://adn.producaorestrita.nfse.gov.br"]  # cfg is homologacao
    assert cfg.sefin_base_url not in built


def test_danfse_base_url_follows_the_ambiente(tmp_path):
    """Ambiente separation holds here too: the ADN 404s a chave from the other
    environment, so the two hosts must never be crossed."""
    cfg = make_cfg(tmp_path)
    assert cfg.ambiente == "homologacao"
    assert cfg.danfse_base_url == "https://adn.producaorestrita.nfse.gov.br"
    assert replace(cfg, ambiente="producao").danfse_base_url == "https://adn.nfse.gov.br"
    # An operator override wins, for the day the ADN moves.
    assert replace(cfg, danfse_base_url_override="https://x").danfse_base_url == "https://x"


# --- our own DANFSe comes first (NT 008/2026) --------------------------------

def _arquivar(cfg, chave: str, **kw) -> None:
    from .test_danfse import nfse
    destino = cfg.data_dir / "nfse"
    destino.mkdir(parents=True, exist_ok=True)
    (destino / f"{chave}.xml").write_bytes(nfse(chave=chave, **kw))


def test_the_archived_xml_is_rendered_instead_of_asking_the_adn(server):
    """The ADN's generation API was suspended on 03/08/2026 and measured 20%
    available that day, so "try the network, then render locally" meant four
    clients in five waiting out a timeout for a page we could draw at once."""
    cfg, conn, base, calls = server
    chave = "9" * 50
    insert_invoice(conn, n_dps=1, chave=chave)
    _arquivar(cfg, chave)

    status, body, headers = get(f"{base}/danfse/{chave}")
    assert status == 200
    assert headers["Content-Type"].startswith("text/html")
    assert "Documento Auxiliar da NFS-e" in body.decode()
    assert calls == []          # the ADN was never asked


def test_the_adn_is_still_the_fallback_when_nothing_was_archived(server):
    """A nota emitted before we archived XML, or a box restored from a DR walk
    that has not refetched yet, still has a PDF somebody can serve."""
    cfg, conn, base, calls = server
    chave = "8" * 50
    insert_invoice(conn, n_dps=2, chave=chave)

    status, body, headers = get(f"{base}/danfse/{chave}")
    assert status == 200
    assert headers["Content-Type"] == "application/pdf"
    assert calls == [chave]


def test_a_cancelled_nota_is_served_with_the_watermark(server):
    """NT §2.5.1. It is still served: the client who paid needs to see that the
    document was voided, and the watermark is what says so."""
    from washfiscal.core import ledger
    cfg, conn, base, calls = server
    chave = "7" * 50
    insert_invoice(conn, n_dps=3, chave=chave)
    _arquivar(cfg, chave)
    ledger.record_nota_evento(conn, cfg.ambiente, chave, "cancelamento",
                              motivo="duplicada")
    conn.commit()

    body = get(f"{base}/danfse/{chave}")[1].decode()
    assert "CANCELADA" in body


def test_an_unreadable_archive_falls_back_rather_than_erroring(server):
    """A corrupt archive must degrade to the path that already existed, not to
    a 500 on the page a client opened to get their nota."""
    cfg, conn, base, calls = server
    chave = "6" * 50
    insert_invoice(conn, n_dps=4, chave=chave)
    destino = cfg.data_dir / "nfse"
    destino.mkdir(parents=True, exist_ok=True)
    (destino / f"{chave}.xml").write_bytes(b"nao e xml")

    status, _, headers = get(f"{base}/danfse/{chave}")
    assert status == 200
    assert headers["Content-Type"] == "application/pdf"
    assert calls == [chave]


def test_an_archived_xml_for_a_nota_we_did_not_emit_is_never_served(server):
    """The archive is a directory of files; the invoices table is what says a
    chave is ours. Serving on the file alone would make /danfse an open proxy
    for anything that ever landed in /data."""
    cfg, conn, base, calls = server
    chave = "5" * 50
    _arquivar(cfg, chave)          # archived, but no invoice row
    assert get(f"{base}/danfse/{chave}")[0] == 404
    assert calls == []


def test_the_portal_pins_every_directive_a_scan_asks_for(server):
    """Companion to the audit view's (test_admin_auth.py): the client portal is
    the hostname a scanner reaches first, and its policy is the stricter of the
    two. Kept as a separate assertion rather than a shared helper because the
    two surfaces are allowed to diverge — this one serves images and a font."""
    _, _, base, _ = server
    _, _, headers = get(base + "/")
    diretivas = {}
    for parte in headers["Content-Security-Policy"].split(";"):
        nome, _, valor = parte.strip().partition(" ")
        if nome:
            diretivas[nome] = valor.strip()
    assert diretivas["default-src"] == "'none'"
    assert diretivas["object-src"] == "'none'"
    assert diretivas["base-uri"] == "'none'"
    assert diretivas["frame-ancestors"] == "'none'"
    assert diretivas["form-action"] == "'self'"
    # Not tightened by this change and worth keeping visible: the DANFSe logo
    # is a data: URI (NT 008/2026 §2.4.3), so img-src cannot be 'none'.
    assert diretivas["img-src"] == "'self' data:"
