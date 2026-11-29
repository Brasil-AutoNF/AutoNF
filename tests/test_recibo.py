"""Recibo de atendimento — the portal's answer for invoices issued sem tomador.

The rule being tested (CONTRACT §4.7): a client we know by a sanctioned
ID-based binding gets a recibo for their own anonymous nota; an unregistered
payer still finds nothing, which is what keeps the portal from being a "is this
CPF a customer?" oracle and keeps the nudge to register meaningful.
"""
from __future__ import annotations

import sqlite3
import threading
import urllib.parse
import urllib.request
from dataclasses import replace
from http.server import ThreadingHTTPServer

import pytest

from washfiscal.admin import portal
from washfiscal.config import Branding
from washfiscal.core import db, ledger, wallet
from washfiscal.core.emission import Emitter, backfill_client_links

from .test_core import FakeSefin, make_cfg, wash
from .test_portal import CHAVE, CPF, get

CNPJ = "11222333000181"
OUTRO_CPF = "12345678909"   # checksum-valid, belongs to nobody here


class SemNomeLegal:
    """No SERPRO contract — today's reality: no CPF resolves to a legal name,
    so every invoice for a person goes out sem tomador informado (§4.4b)."""

    def nome(self, documento: str) -> str | None:
        return None


def add_client(conn, *, name="Caio Vinicius Ramos Lemke", cpf=CPF, cnpj=None,
               source="vendpago_registry", excluded=0) -> int:
    cur = conn.execute(
        "INSERT INTO clients (name, name_norm, cpf, cnpj, source, excluded) "
        "VALUES (?,?,?,?,?,?)",
        (name, name.casefold(), cpf, cnpj, source, excluded))
    conn.commit()
    return int(cur.lastrowid)


def add_invoice(conn, *, n_dps=1, chave=CHAVE, client_id=None, tomador_cpf=None,
                tomador_cnpj=None, age_hours=1, ambiente="homologacao",
                status="emitted", cents=1790, descricao="Servico de lavagem"):
    conn.execute(
        "INSERT INTO invoices (ambiente, serie, n_dps, dps_id, kind, "
        "tomador_nome, tomador_cpf, tomador_cnpj, descricao, total_cents, "
        "status, chave_acesso, client_id, emitted_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?, datetime('now', ?))",
        (ambiente, "1", n_dps, f"DPS{n_dps:045d}", "wash",
         "Cliente" if tomador_cpf or tomador_cnpj else None,
         tomador_cpf, tomador_cnpj, descricao, cents, status, chave, client_id,
         f"-{age_hours} hours"))
    conn.commit()


@pytest.fixture
def server(tmp_path):
    cfg = make_cfg(tmp_path)
    conn = db.connect(cfg.db_path)
    portal._Handler.cfg = cfg
    portal._Handler.branding = Branding.from_env(cfg.cnpj)
    portal._Handler.limiter = portal.RateLimiter()
    portal._Handler.fetch_danfse = staticmethod(lambda chave: (200, b"%PDF-"))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), portal._Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield cfg, conn, f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def consulta(base: str, doc: str) -> str:
    data = urllib.parse.urlencode({"doc": doc}).encode()
    req = urllib.request.Request(f"{base}/consulta", data=data)
    with urllib.request.urlopen(req) as resp:
        return resp.read().decode()


# --- presentation helpers ----------------------------------------------------

def test_only_the_first_name_is_published():
    assert portal.primeiro_nome("Caio Vinicius Ramos Lemke") == "Caio"
    assert portal.primeiro_nome("arnaldo vieira") == "Arnaldo"
    assert portal.primeiro_nome("CASSIO RODRIGUES DE OLIVEIRA") == "Cassio"
    assert portal.primeiro_nome("") == "Cliente"
    assert portal.primeiro_nome(None) == "Cliente"


def test_document_mask_shows_three_digits_and_hides_the_rest():
    masked = portal.mask_documento(CPF)  # 52998224725
    assert masked == "•••.•••.••7-25"
    assert CPF not in masked            # never the whole document
    assert portal.mask_documento(CNPJ) == "••.•••.•••/•••1-81"


# --- the client can reach their recibo ---------------------------------------

def test_registered_client_gets_a_recibo_for_their_anonymous_nota(server):
    _, conn, base = server
    client_id = add_client(conn)
    add_invoice(conn, client_id=client_id)  # sem tomador: no cpf/cnpj on it

    body = consulta(base, CPF)
    assert "sem tomador identificado" in body
    assert "balcão" in body   # no contact configured: routed to the counter
    assert f"/recibo/{CHAVE}" in body
    assert "Nenhuma nota encontrada" not in body


def test_the_recibo_carries_the_business_the_first_name_and_the_masked_document(server):
    cfg, conn, base = server
    portal._Handler.cfg = replace(cfg, endereco="Rua Teste, 100 — Centro")
    client_id = add_client(conn)
    add_invoice(conn, client_id=client_id, cents=2350)

    status, body, _ = get(f"{base}/recibo/{CHAVE}")
    body = body.decode()
    assert status == 200
    assert "RECIBO" in body.upper()
    assert "12.345.678/0001-95" in body           # the emitter's CNPJ
    assert "Rua Teste, 100 — Centro" in body      # configured address
    assert "Caio" in body                        # first name…
    assert "Honorato" not in body                 # …and only the first name
    assert "•••.•••.••7-25" in body               # last three digits only
    assert CPF not in body                        # never the whole CPF
    assert "R$ 23,50" in body
    assert CHAVE in body                          # verifiable at nfse.gov.br
    assert "não substitui a nota fiscal" in body
    assert "sem tomador identificado" in body


def test_a_test_recibo_says_so_on_the_sheet_that_gets_printed(server):
    """The recibo is the one document on this surface built from the `invoices`
    row rather than the XML, so it carries no `tpAmb` and could not notice the
    ambiente on its own — the DANFSe beside it has always been stamped.

    The banner has to be *inside* `.folha`: everything outside it is hidden by
    the print stylesheet, and the printed sheet is the copy that leaves.
    """
    cfg, conn, base = server                      # fixture cfg is homologação
    add_invoice(conn, client_id=add_client(conn))
    body = get(f"{base}/recibo/{CHAVE}")[1].decode()

    assert "Ambiente de teste" in body
    assert body.index("class='folha'") < body.index("Ambiente de teste") \
        < body.index("class='emp'")
    # …and the sheet stops telling the client to look the nota up.
    assert "conferida em nfse.gov.br" not in body


def test_a_producao_recibo_carries_no_banner_and_still_points_at_nfse(server):
    cfg, conn, base = server
    portal._Handler.cfg = replace(cfg, ambiente="producao")
    add_invoice(conn, client_id=add_client(conn), ambiente="producao")
    body = get(f"{base}/recibo/{CHAVE}")[1].decode()

    assert "Ambiente de teste" not in body
    assert "conferida em nfse.gov.br" in body
    assert "não substitui a nota fiscal" in body   # the non-fiscal warning stays


def test_recibo_page_runs_no_script(server):
    """The portal's CSP is default-src 'none' — a print button would be blocked
    anyway, and §4.7 forbids scripts on this surface."""
    _, conn, base = server
    add_invoice(conn, client_id=add_client(conn))
    status, body, headers = get(f"{base}/recibo/{CHAVE}")
    assert "default-src 'none'" in headers["Content-Security-Policy"]
    assert "<script" not in body.decode()
    assert "javascript:" not in body.decode()


# --- must NOT show ------------------------------------------------------------

def test_an_unregistered_payer_finds_nothing(server):
    """The invoice is anonymous AND unlinked (a stone_pix payer never
    registered): §4.7's nudge to register must survive this feature."""
    _, conn, base = server
    add_client(conn, name="Fulano Pix", cpf=OUTRO_CPF, source="stone_pix")
    add_invoice(conn, client_id=None)  # emitter refuses to link a stone_pix row

    body = consulta(base, OUTRO_CPF)
    assert "Nenhuma nota encontrada" in body
    assert "/recibo/" not in body


def test_a_stranger_cannot_pull_someone_elses_recibo(server):
    _, conn, base = server
    add_invoice(conn, client_id=add_client(conn))
    body = consulta(base, OUTRO_CPF)          # valid CPF, not this client's
    assert "Nenhuma nota encontrada" in body
    assert "Caio" not in body


def test_the_recibo_expires_after_the_configured_window(server):
    cfg, conn, base = server
    client_id = add_client(conn)
    add_invoice(conn, client_id=client_id, age_hours=25)  # window is 24 h

    body = consulta(base, CPF)
    assert "Nenhuma nota encontrada" in body
    assert f"/recibo/{CHAVE}" not in body

    status, page, _ = get(f"{base}/recibo/{CHAVE}")  # a saved link stops working
    assert status == 404
    assert "Caio" not in page.decode()


def test_no_recibo_for_an_identified_invoice(server):
    """It has a tomador: the client gets the real DANFSe, not a recibo."""
    _, conn, base = server
    client_id = add_client(conn)
    add_invoice(conn, client_id=client_id, tomador_cpf=CPF)

    body = consulta(base, CPF)
    assert "/danfse/" in body
    assert "/recibo/" not in body
    assert "sem tomador identificado" not in body

    status, _, _ = get(f"{base}/recibo/{CHAVE}")
    assert status == 404


def test_recibo_of_another_ambiente_is_not_served(server):
    _, conn, base = server
    add_invoice(conn, client_id=add_client(conn), ambiente="producao")
    assert get(f"{base}/recibo/{CHAVE}")[0] == 404          # cfg is homologacao
    assert "Nenhuma nota encontrada" in consulta(base, CPF)


def test_unknown_and_malformed_chaves_are_rejected(server):
    _, conn, base = server
    add_invoice(conn, client_id=add_client(conn))
    assert get(f"{base}/recibo/{'9' * 50}")[0] == 404   # well-formed, unknown
    assert get(f"{base}/recibo/abc")[0] == 404          # malformed
    assert get(f"{base}/recibo/")[0] == 404


# --- the emitter writes the link ---------------------------------------------

def test_emitting_sem_tomador_still_records_who_bought_it(tmp_path, throwaway_cert):
    """The state we are in today: a client is bound, but no SERPRO contract, so
    no legal name → sem tomador informado (§4.4b). The buyer must still be
    recorded, or that client can never be handed their recibo."""
    conn = db.connect(tmp_path / "t.db")
    emitter = Emitter(make_cfg(tmp_path, ambiente="producao"), conn, throwaway_cert, FakeSefin(),
                      serpro=SemNomeLegal(), receita=SemNomeLegal())
    wallet.upsert_client(conn, "Caio", cpf=CPF, email="caio@ex.com",
                         source="vendpago_registry")
    conn.commit()
    ledger.record(conn, wash(customer="Caio", wallet_email="caio@ex.com"),
                  excluded=False)

    invoice_id = emitter.emit_wash(ledger.pending_emission(conn)[0])
    inv = conn.execute("SELECT * FROM invoices WHERE id = ?",
                       (invoice_id,)).fetchone()

    assert inv["tomador_cpf"] is None      # sem tomador informado…
    assert inv["tomador_nome"] is None
    assert inv["client_id"] is not None    # …but we know whose wash it was
    assert b"<toma>" not in emitter.sefin.sent[-1]   # never reaches the DPS
    assert CPF.encode() not in emitter.sefin.sent[-1]


def test_an_unbound_wash_records_no_buyer(tmp_path, throwaway_cert):
    """Nobody typed an ID: there is no client, so no link and no recibo."""
    conn = db.connect(tmp_path / "t.db")
    emitter = Emitter(make_cfg(tmp_path, ambiente="producao"), conn, throwaway_cert, FakeSefin(),
                      serpro=SemNomeLegal(), receita=SemNomeLegal())
    ledger.record(conn, wash(customer="Alguem Anonimo"), excluded=False)

    invoice_id = emitter.emit_wash(ledger.pending_emission(conn)[0])
    inv = conn.execute("SELECT * FROM invoices WHERE id = ?",
                       (invoice_id,)).fetchone()
    assert inv["tomador_cpf"] is None
    assert inv["client_id"] is None


# --- the link itself ----------------------------------------------------------

def test_backfill_links_anonymous_invoices_to_their_buyer(conn_factory=None):
    conn = db.connect(":memory:")
    conn.row_factory = sqlite3.Row
    client_id = add_client(conn)
    add_invoice(conn, n_dps=1, chave="1" * 50, client_id=None)
    conn.execute(
        "INSERT INTO transactions (dedup_key, system, id_transacao, day, "
        "amount_cents, customer, raw, invoice_id) VALUES "
        "(?,?,?,?,?,?,?, (SELECT id FROM invoices WHERE n_dps = 1))",
        ("vendtef:1", "vendtef", 1, "2026-07-14", 1790,
         f"Caio - Nº Cartão: {CPF}", "{}"))
    conn.commit()

    assert backfill_client_links(conn) == 1
    row = conn.execute("SELECT client_id FROM invoices WHERE n_dps = 1").fetchone()
    assert row["client_id"] == client_id


def test_backfill_never_links_an_unregistered_payer():
    conn = db.connect(":memory:")
    conn.row_factory = sqlite3.Row
    add_client(conn, name="Fulano Pix", cpf=OUTRO_CPF, source="stone_pix")
    add_invoice(conn, n_dps=1, chave="1" * 50, client_id=None)
    conn.execute(
        "INSERT INTO transactions (dedup_key, system, id_transacao, day, "
        "amount_cents, customer, raw, invoice_id) VALUES "
        "(?,?,?,?,?,?,?, (SELECT id FROM invoices WHERE n_dps = 1))",
        ("vendtef:1", "vendtef", 1, "2026-07-14", 1790,
         f"Fulano - Nº Cartão: {OUTRO_CPF}", "{}"))
    conn.commit()

    assert backfill_client_links(conn) == 0
    row = conn.execute("SELECT client_id FROM invoices WHERE n_dps = 1").fetchone()
    assert row["client_id"] is None


def test_backfill_leaves_identified_invoices_alone():
    conn = db.connect(":memory:")
    conn.row_factory = sqlite3.Row
    add_client(conn)
    add_invoice(conn, n_dps=1, chave="1" * 50, tomador_cpf=CPF, client_id=None)
    assert backfill_client_links(conn) == 0


# --- DANFSe health check ------------------------------------------------------

# The health check stopped probing the ADN when NT 008/2026 suspended it: the
# DANFSe is rendered here now, from the archived XML, so what it can fail on is
# that file being missing or not rendering. `_respostas` scripts that the way
# `_replies` used to script HTTP answers — every behavioural test below (blip
# absorption, escalation, hourly restatement, the daemon's view) is unchanged
# except for what "a failure" is made of.

def _render_ok(path, situacao=""):
    return "<html>DANFSe</html>"


def _render_falha(path, situacao=""):
    from washfiscal.fiscal import danfse as danfse_mod
    raise danfse_mod.DanfseIndisponivel("NFS-e não arquivada")


class FakeClock:
    """The DANFSe retry now spans cycles instead of sleeping inside one, so
    tests move time forward rather than waiting for it."""

    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


def _runner_with_invoice(tmp_path, monkeypatch, throwaway_cert, ok):
    """`ok` is True (the DANFSe renders), False (it does not), or None to let
    the caller script a sequence with `_respostas`."""
    from washfiscal.core import runner as runner_mod
    conn = db.connect(tmp_path / "t.db")
    add_invoice(conn, client_id=add_client(conn))

    r = object.__new__(runner_mod.Runner)          # skip network-y __init__
    r.cfg = make_cfg(tmp_path)
    r.conn = conn
    r.cert = throwaway_cert
    r._danfse_checked_on = None
    r._danfse_failing_since = None
    r._danfse_failures = 0
    r._danfse_probe_at = None
    r._danfse_broken_logged_at = None
    r._clock = FakeClock()
    if ok is not None:
        monkeypatch.setattr(runner_mod.danfse, "render_arquivo",
                            _render_ok if ok else _render_falha)
    return r


def test_a_failing_danfse_says_whose_problem_it_is_now(
        tmp_path, monkeypatch, throwaway_cert):
    """The note used to explain that a suspended government API was not our
    fault. Since we render the document ourselves it is exactly our fault, and
    the field has to say the opposite of what it said — while still making
    clear that the nota itself is emitted and public."""
    r = _runner_with_invoice(tmp_path, monkeypatch, throwaway_cert, False)
    h = r.danfse_health()
    assert h["ok"] is False
    assert "este sistema" in h["nota"]
    assert "nfse.gov.br" in h["nota"]      # and where the nota actually is


def test_a_healthy_danfse_carries_no_failure_note(
        tmp_path, monkeypatch, throwaway_cert):
    """The must-NOT case: a note explaining a failure has no business on a
    successful check."""
    r = _runner_with_invoice(tmp_path, monkeypatch, throwaway_cert, True)
    h = r.danfse_health()
    assert h["ok"] is True
    assert "nota" not in h


def _respostas(monkeypatch, sequence):
    """Point the health check at a scripted sequence of render outcomes."""
    from washfiscal.core import runner as runner_mod
    it = iter(sequence)
    last = [True]

    def render(path, situacao=""):
        try:
            last[0] = next(it)
        except StopIteration:
            pass
        return _render_ok(path) if last[0] else _render_falha(path)

    monkeypatch.setattr(runner_mod.danfse, "render_arquivo", render)


def test_danfse_health_reports_ok_when_the_document_renders(
        tmp_path, monkeypatch, throwaway_cert):
    r = _runner_with_invoice(tmp_path, monkeypatch, throwaway_cert, True)
    h = r.danfse_health()
    assert h["ok"] is True
    assert h["fonte"] == "local"      # no network in this check at all
    assert h["n_dps"] == 1


def test_danfse_health_still_catches_a_download_nobody_would_notice(
        tmp_path, monkeypatch, throwaway_cert, caplog):
    """The regression this check was written for: for months the portal
    answered every download with a bad gateway and nothing anywhere said so.
    What can break changed — an archived XML that is missing or will not render
    — and the check has to keep catching it just as loudly."""
    from washfiscal.core import runner as runner_mod
    r = _runner_with_invoice(tmp_path, monkeypatch, throwaway_cert, False)
    h = r.danfse_health()
    assert h["ok"] is False
    assert "arquivada" in h["error"]

    with caplog.at_level("ERROR"):
        for _ in range(8):                         # ~14 min of failing cycles
            r.maybe_check_danfse()
            r._clock.advance(runner_mod.DANFSE_RETRY_INTERVAL)
    assert "DANFSe BROKEN" in caplog.text          # loud, and greppable


def test_an_archive_that_will_not_render_is_not_healthy(
        tmp_path, monkeypatch, throwaway_cert):
    """The successor to "an HTML error page with HTTP 200 must not pass as a
    valid invoice": having a file is not the same as having a document."""
    from washfiscal.core import runner as runner_mod
    r = _runner_with_invoice(tmp_path, monkeypatch, throwaway_cert, None)
    arquivo = tmp_path / "nfse" / f"{'1' * 50}.xml"
    arquivo.parent.mkdir(parents=True, exist_ok=True)
    arquivo.write_bytes(b"<NFSe/>")           # a file, and not a nota
    assert r.danfse_health()["ok"] is False


def test_a_broken_danfse_never_blocks_the_daemon(
        tmp_path, monkeypatch, throwaway_cert):
    """A reporting problem must never become a fiscal one: the check swallows
    its own failure so the loop keeps ingesting and emitting."""
    from washfiscal.core import runner as runner_mod
    r = _runner_with_invoice(tmp_path, monkeypatch, throwaway_cert, True)

    def explode(path, situacao=""):
        raise RuntimeError("disco cheio")          # not DanfseIndisponivel

    monkeypatch.setattr(runner_mod.danfse, "render_arquivo", explode)
    assert r.danfse_health()["ok"] is False        # reported, not raised
    r.maybe_check_danfse()                         # must not raise


def test_danfse_is_checked_once_a_day_not_every_cycle(
        tmp_path, monkeypatch, throwaway_cert):
    from washfiscal.core import runner as runner_mod
    r = _runner_with_invoice(tmp_path, monkeypatch, throwaway_cert, None)
    checks: list[int] = []
    monkeypatch.setattr(runner_mod.danfse, "render_arquivo",
                        lambda path, situacao="": (checks.append(1),
                                                   "<html>ok</html>")[1])

    for _ in range(5):                             # five poll cycles
        r.maybe_check_danfse()
        r._clock.advance(30)
    assert checks == [1]              # a healthy DANFSe is rendered once a day


def test_the_check_never_sleeps_inside_the_cycle(
        tmp_path, monkeypatch, throwaway_cert):
    """A reporting problem must not cost the cycle its time. The retry used to
    be time.sleep(20) here, which stalled ingest, emission and resolve_pending
    along with it — the coupling CONTRACT §7 forbids everywhere else."""
    from washfiscal.core import runner as runner_mod
    r = _runner_with_invoice(tmp_path, monkeypatch, throwaway_cert, False)
    monkeypatch.setattr(runner_mod.time, "sleep",
                        lambda s: pytest.fail(f"slept {s}s inside the cycle"))
    for _ in range(4):
        r.maybe_check_danfse()
        r._clock.advance(runner_mod.DANFSE_RETRY_INTERVAL)


def test_a_failing_check_re_probes_on_a_schedule_not_every_cycle(
        tmp_path, monkeypatch, throwaway_cert):
    from washfiscal.core import runner as runner_mod
    r = _runner_with_invoice(tmp_path, monkeypatch, throwaway_cert, False)
    probes: list[int] = []
    real = r._check_danfse
    monkeypatch.setattr(r, "_check_danfse",
                        lambda now, today: (probes.append(1), real(now, today)))

    for _ in range(30):                            # 30 cycles at 30 s each
        r.maybe_check_danfse()
        r._clock.advance(30)
    # 15 minutes of cycles -> one probe every DANFSE_RETRY_INTERVAL, not 30.
    assert len(probes) == 1 + (30 * 30) // runner_mod.DANFSE_RETRY_INTERVAL


def test_danfse_health_skips_when_nothing_was_emitted(tmp_path, throwaway_cert):
    from washfiscal.core import runner as runner_mod
    r = object.__new__(runner_mod.Runner)
    r.cfg = make_cfg(tmp_path)
    r.conn = db.connect(tmp_path / "empty.db")
    r.cert = throwaway_cert
    assert r.danfse_health()["ok"] is None


def test_a_transient_blip_is_not_reported_as_broken(
        tmp_path, monkeypatch, throwaway_cert, caplog):
    """The real ADN failure shape, measured 2026-07-28: 502 bursts that clear
    within a minute — four in one afternoon, two of them at daemon startup,
    each answering 200 on the very next probe. The old check retried once
    after 20 s and called every one of them BROKEN. A monitor that is wrong
    four times a day is one nobody reads by the time it is right."""
    from washfiscal.core import runner as runner_mod
    r = _runner_with_invoice(tmp_path, monkeypatch, throwaway_cert, None)
    _respostas(monkeypatch, [False, True])

    with caplog.at_level("INFO"):
        r.maybe_check_danfse()                      # fails
        r._clock.advance(runner_mod.DANFSE_RETRY_INTERVAL)
        r.maybe_check_danfse()                      # recovers

    assert "DANFSe blip" in caplog.text
    assert "DANFSe BROKEN" not in caplog.text       # not an emergency
    # And the streak is cleared, so `status` stops reporting an outage too.
    assert "daemon_failing_since" not in r.danfse_health()


def test_a_blip_that_outlasts_the_old_20_second_retry_is_still_a_blip(
        tmp_path, monkeypatch, throwaway_cert, caplog):
    """The specific regression: two 502s twenty seconds apart, then fine.
    That is exactly what fired DANFSe BROKEN at 14:26 on 2026-07-28."""
    from washfiscal.core import runner as runner_mod
    r = _runner_with_invoice(tmp_path, monkeypatch, throwaway_cert, None)
    _respostas(monkeypatch, [False, False, True])

    with caplog.at_level("INFO"):
        for _ in range(3):
            r.maybe_check_danfse()
            r._clock.advance(runner_mod.DANFSE_RETRY_INTERVAL)

    assert "DANFSe BROKEN" not in caplog.text
    assert "DANFSe blip" in caplog.text


def test_a_persistent_failure_is_still_reported_as_broken(
        tmp_path, monkeypatch, throwaway_cert, caplog):
    """The 501 class of bug must still escalate — just on evidence, not on a
    hair trigger. Every client download is broken and nobody else will say so."""
    from washfiscal.core import runner as runner_mod
    r = _runner_with_invoice(tmp_path, monkeypatch, throwaway_cert, False)

    with caplog.at_level("INFO"):
        elapsed = 0
        while elapsed <= runner_mod.DANFSE_BROKEN_AFTER:
            r.maybe_check_danfse()
            r._clock.advance(runner_mod.DANFSE_RETRY_INTERVAL)
            elapsed += runner_mod.DANFSE_RETRY_INTERVAL

    assert "DANFSe BROKEN" in caplog.text
    assert "DANFSe blip" not in caplog.text


def test_a_continuing_outage_is_not_shouted_every_probe(
        tmp_path, monkeypatch, throwaway_cert, caplog):
    """An ERROR every two minutes for a day is 720 lines saying one thing."""
    from washfiscal.core import runner as runner_mod
    r = _runner_with_invoice(tmp_path, monkeypatch, throwaway_cert, False)

    with caplog.at_level("ERROR"):
        for _ in range(60):                         # two hours of failing probes
            r.maybe_check_danfse()
            r._clock.advance(runner_mod.DANFSE_RETRY_INTERVAL)

    # Two hours, restated hourly: two lines, not sixty.
    assert caplog.text.count("DANFSe BROKEN") == 2


def test_status_sees_an_outage_the_daemon_is_living_through(
        tmp_path, monkeypatch, throwaway_cert):
    """`status` runs in its own process; one lucky probe mid-outage would
    otherwise report a healthy ADN while the daemon logs BROKEN — the mirror
    image of the over-reporting this change fixes."""
    from washfiscal.core import runner as runner_mod
    r = _runner_with_invoice(tmp_path, monkeypatch, throwaway_cert, False)
    r.maybe_check_danfse()

    _respostas(monkeypatch, [True])
    h = r.danfse_health()                           # what `status` would print
    assert h["ok"] is True                          # this probe really did work
    assert h["daemon_failing_since"] is not None    # but the daemon knows better


def test_recovery_clears_what_status_reports(
        tmp_path, monkeypatch, throwaway_cert):
    from washfiscal.core import runner as runner_mod
    r = _runner_with_invoice(tmp_path, monkeypatch, throwaway_cert, None)
    _respostas(monkeypatch, [False, True])

    r.maybe_check_danfse()
    assert "daemon_failing_since" in r.danfse_health()
    r._clock.advance(runner_mod.DANFSE_RETRY_INTERVAL)
    r.maybe_check_danfse()
    assert "daemon_failing_since" not in r.danfse_health()


def test_a_restart_does_not_strand_the_streak_the_old_process_stamped(
        tmp_path, monkeypatch, throwaway_cert):
    """The stamp lives in the DB and the streak lives in memory, so a restart
    separates them. Observed on the box 2026-08-10: the NT 008/2026
    sobrestamento stamped `danfse_failing_since` on 08-05, the deploy that
    replaced the ADN fetch with our own renderer restarted the daemon, and
    `status` then reported `ok: true` *and* a four-day-old outage — for good,
    since the recovery path only fires for a streak this process opened."""
    from washfiscal.core import runner as runner_mod
    r = _runner_with_invoice(tmp_path, monkeypatch, throwaway_cert, False)

    r.maybe_check_danfse()                          # fails; stamps the DB
    assert "daemon_failing_since" in r.danfse_health()

    # Restart: same DB and same invoice, a process whose streak fields start
    # empty — which is all `__init__` gives a fresh Runner.
    novo = object.__new__(runner_mod.Runner)
    novo.cfg, novo.conn, novo.cert = r.cfg, r.conn, r.cert
    novo._danfse_checked_on = None
    novo._danfse_failing_since = None
    novo._danfse_failures = 0
    novo._danfse_probe_at = None
    novo._danfse_broken_logged_at = None
    novo._clock = r._clock

    monkeypatch.setattr(runner_mod.danfse, "render_arquivo", _render_ok)
    novo.maybe_check_danfse()                       # and the ADN is fine now

    assert "daemon_failing_since" not in novo.danfse_health()
