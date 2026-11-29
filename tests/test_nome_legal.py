"""A CPF may only be named on an invoice with its LEGAL name.

`xNome` is mandatory inside `toma` (SEFIN rejects its absence with E1235) and
SEFIN copies it verbatim onto the authorized NFS-e — it never consults the
registry. The names we hold come from VendPago self-registration ("Wilson"), so
building a tomador from them states a false Nome/Razão Social on a real fiscal
document. Only a Receita name (SERPRO, cached in `clients.nome_legal`) may be
sent; without one the invoice goes out sem tomador informado (CONTRACT §4.4).
"""
from __future__ import annotations

from dataclasses import replace

import pytest

from washfiscal.core import db, ledger, wallet
from washfiscal.core.emission import Emitter

from .test_core import FakeSefin, FakeSerpro, make_cfg, wash


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "test.db")


class DeadSerpro:
    """Contracted but unusable: outage, CPF not found, quota exhausted."""

    def nome(self, cpf: str) -> str | None:
        return None


def emit_bound_wash(conn, emitter) -> dict:
    """A wash by a registry client whose CPF is bound by a wallet id."""
    wallet.bind_wallet(conn, "52998224725", email="j@ex.com", name="Wilson")
    ledger.record(conn, wash(customer="Wilson", wallet_email="j@ex.com"), excluded=False)
    invoice_id = emitter.emit_wash(ledger.pending_emission(conn)[0])
    row = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    return dict(row)


def sent_xml(emitter) -> bytes:
    return emitter.sefin.sent[-1]


def test_bound_cpf_without_a_legal_name_is_not_named_on_the_invoice(
        tmp_path, conn, throwaway_cert):
    """The must-NOT case: no legal-name source (SERPRO not contracted) means no
    tomador at all — never the self-typed VendPago name."""
    emitter = Emitter(make_cfg(tmp_path, ambiente="producao"), conn, throwaway_cert, FakeSefin())
    assert emitter.serpro is None  # no credentials in the test config

    inv = emit_bound_wash(conn, emitter)

    assert inv["tomador_cpf"] is None
    assert inv["tomador_nome"] is None
    assert inv["status"] == "emitted"          # the sale is still declared
    assert b"<toma>" not in sent_xml(emitter)  # sem tomador informado
    assert b"Wilson" not in sent_xml(emitter)  # the nickname reaches nothing


def test_serpro_outage_does_not_fall_back_to_the_vendpago_name(
        tmp_path, conn, throwaway_cert):
    """A failed lookup degrades to sem tomador, never to a guessed name."""
    emitter = Emitter(make_cfg(tmp_path, ambiente="producao"), conn, throwaway_cert, FakeSefin(),
                      serpro=DeadSerpro())
    inv = emit_bound_wash(conn, emitter)

    assert (inv["tomador_cpf"], inv["tomador_nome"]) == (None, None)
    assert b"<toma>" not in sent_xml(emitter)


def test_legal_name_from_serpro_becomes_xnome_and_is_cached(
        tmp_path, conn, throwaway_cert):
    serpro = FakeSerpro({"52998224725": "WILSON PEREIRA DOS SANTOS"})
    emitter = Emitter(make_cfg(tmp_path, ambiente="producao"), conn, throwaway_cert, FakeSefin(),
                      serpro=serpro)

    inv = emit_bound_wash(conn, emitter)

    assert inv["tomador_cpf"] == "52998224725"
    assert inv["tomador_nome"] == "WILSON PEREIRA DOS SANTOS"
    xml = sent_xml(emitter)
    assert b"<xNome>WILSON PEREIRA DOS SANTOS</xNome>" in xml
    assert b"<xNome>Wilson</xNome>" not in xml
    # Cached on the client row: SERPRO bills per call.
    assert wallet.legal_name(conn, "52998224725") == "WILSON PEREIRA DOS SANTOS"

    ledger.record(conn, wash(id_=2, customer="Wilson", wallet_email="j@ex.com",
                             auth="B2"), excluded=False)
    emitter.emit_wash(ledger.pending_emission(conn)[0])
    assert serpro.calls == ["52998224725"]  # queried once, not twice


def test_manually_recorded_legal_name_is_used_without_serpro(
        tmp_path, conn, throwaway_cert):
    """The operator can copy the name the gov portal shows (washfiscal nome
    --set) and invoices become identified with no SERPRO contract at all."""
    emitter = Emitter(make_cfg(tmp_path, ambiente="producao"), conn, throwaway_cert, FakeSefin())
    wallet.bind_wallet(conn, "52998224725", email="j@ex.com", name="Wilson")
    wallet.set_legal_name(conn, "52998224725", "WILSON PEREIRA DOS SANTOS", "manual")
    conn.commit()

    ledger.record(conn, wash(customer="Wilson", wallet_email="j@ex.com"), excluded=False)
    invoice_id = emitter.emit_wash(ledger.pending_emission(conn)[0])
    inv = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()

    assert inv["tomador_nome"] == "WILSON PEREIRA DOS SANTOS"
    assert b"<xNome>WILSON PEREIRA DOS SANTOS</xNome>" in sent_xml(emitter)


def test_unbound_client_stays_anonymous_even_with_a_legal_name(
        tmp_path, conn, throwaway_cert):
    """A legal name is necessary, not sufficient: the CPF still has to reach us
    through a sanctioned ID binding (§4.4). A name match is not one."""
    emitter = Emitter(make_cfg(tmp_path, ambiente="producao"), conn, throwaway_cert, FakeSefin(),
                      serpro=FakeSerpro())
    wallet.upsert_client(conn, "Joao Pereira", cpf="33333333333", source="manual")
    wallet.set_legal_name(conn, "33333333333", "JOAO PEREIRA DA SILVA", "serpro")
    conn.commit()

    ledger.record(conn, wash(customer="Joao Pereira"), excluded=False)
    invoice_id = emitter.emit_wash(ledger.pending_emission(conn)[0])
    inv = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()

    assert inv["tomador_cpf"] is None
    assert b"<toma>" not in sent_xml(emitter)


# -- the description that gets printed on the invoice -------------------------

def test_description_carries_the_payer_and_no_dev_marker(tmp_path, conn, throwaway_cert):
    cfg = replace(make_cfg(tmp_path, ambiente="producao"),
                  descricao_servico="Lavagem em {paid_at} - {payer}")
    emitter = Emitter(cfg, conn, throwaway_cert, FakeSefin())

    ledger.record(conn, wash(customer="Joubert - Nº Cartão: 52998224725 - Matrícula: "),
                  excluded=False)
    invoice_id = emitter.emit_wash(ledger.pending_emission(conn)[0])
    inv = conn.execute("SELECT descricao FROM invoices WHERE id = ?",
                       (invoice_id,)).fetchone()

    assert inv["descricao"] == "Lavagem em 2026-07-07 - Joubert"
    assert "MOCKUP" not in inv["descricao"]
    assert "Cart" not in inv["descricao"]  # card metadata never reaches an NFS-e


def test_description_has_no_dangling_separator_when_the_payer_is_unknown(
        tmp_path, conn, throwaway_cert):
    cfg = replace(make_cfg(tmp_path, ambiente="producao"),
                  descricao_servico="Lavagem em {paid_at} - {payer}")
    emitter = Emitter(cfg, conn, throwaway_cert, FakeSefin())

    ledger.record(conn, wash(customer=""), excluded=False)
    invoice_id = emitter.emit_wash(ledger.pending_emission(conn)[0])
    inv = conn.execute("SELECT descricao FROM invoices WHERE id = ?",
                       (invoice_id,)).fetchone()

    assert inv["descricao"] == "Lavagem em 2026-07-07"


# -- the worklist: who is costing us a named invoice --------------------------

SINCE = "2026-07-01"  # the test washes are paid on 2026-07-07


def test_pending_lists_a_bound_transacting_cpf_with_no_legal_name(
        tmp_path, conn, throwaway_cert):
    emitter = Emitter(make_cfg(tmp_path, ambiente="producao"), conn, throwaway_cert, FakeSefin())
    inv = emit_bound_wash(conn, emitter)
    assert inv["tomador_cpf"] is None  # went out anonymous — that is the cost

    pending = wallet.pending_legal_names(conn, SINCE)

    assert [(r["documento"], r["tipo"], r["name"], r["washes"]) for r in pending] == [
        ("52998224725", "CPF", "Wilson", 1)]
    assert pending[0]["sem_tomador"] == 1  # invoices we could have identified
    assert pending[0]["last"] == "2026-07-07"


def test_pending_does_not_count_void_homologacao_invoices_as_a_cost(
        tmp_path, conn, throwaway_cert):
    """The client still needs a name (they are transacting), but an anonymous
    homologação invoice cost nothing — only produção documents are real.

    The homologação invoice is inserted rather than emitted: since §4.2c no
    deployment mints one, so the rows this guards against are exactly the ones
    real databases still carry from before the produção cutover (the box holds
    homologação nº 1–80).
    """
    wallet.bind_wallet(conn, "52998224725", email="j@ex.com", name="Wilson")
    ledger.record(conn, wash(customer="Wilson", wallet_email="j@ex.com"),
                  excluded=False)
    cur = conn.execute(
        "INSERT INTO invoices (ambiente, serie, n_dps, dps_id, kind, descricao, "
        "total_cents, status) VALUES ('homologacao', '1', 1, ?, 'wash', 'd', "
        "1790, 'emitted')",
        ("DPS" + "9" * 42,),
    )
    conn.execute("UPDATE transactions SET invoice_id = ?", (cur.lastrowid,))
    conn.commit()

    pending = wallet.pending_legal_names(conn, SINCE, ambiente="producao")

    assert pending[0]["washes"] == 1        # still on the worklist
    assert pending[0]["sem_tomador"] == 0   # but nothing real went out anonymous


def test_pending_drops_a_cpf_once_its_legal_name_is_recorded(
        tmp_path, conn, throwaway_cert):
    """The must-NOT case for the worklist: no busywork on solved clients."""
    emitter = Emitter(make_cfg(tmp_path, ambiente="producao"), conn, throwaway_cert, FakeSefin())
    emit_bound_wash(conn, emitter)
    wallet.set_legal_name(conn, "52998224725", "WILSON PEREIRA DOS SANTOS", "manual")
    conn.commit()

    assert wallet.pending_legal_names(conn, SINCE) == []


def test_pending_ignores_clients_who_could_never_be_named_anyway(
        tmp_path, conn, throwaway_cert):
    """A legal name buys nothing for an unbound or excluded CPF, or for a CPF
    only ever seen as a Stone Pix payer: those stay anonymous either way (§4.4),
    so looking them up would be wasted portal work (and wasted SERPRO calls)."""
    emitter = Emitter(make_cfg(tmp_path, ambiente="producao"), conn, throwaway_cert, FakeSefin())
    wallet.upsert_client(conn, "Joao Pereira", cpf="33333333333", source="manual")
    wallet.bind_wallet(conn, "11144477735", email="adm@ex.com", name="Admin",
                       excluded=True)
    wallet.client_by_documento(conn, "52998224725", "Pix Payer")  # source stone_pix
    conn.commit()

    ledger.record(conn, wash(customer="Joao Pereira"), excluded=False)   # no binding
    ledger.record(conn, wash(id_=2, auth="B2", customer="Admin",
                             wallet_email="adm@ex.com"), excluded=False)  # excluded
    for txn in ledger.pending_emission(conn):
        emitter.emit_wash(txn)

    assert wallet.pending_legal_names(conn, SINCE) == []


def test_pending_counts_recharges_and_ranks_the_busiest_client_first(
        tmp_path, conn, throwaway_cert):
    from .test_core import recharge_rec
    from washfiscal.ingest.models import normalize_recharge

    emitter = Emitter(make_cfg(tmp_path, ambiente="producao"), conn, throwaway_cert, FakeSefin())
    wallet.bind_wallet(conn, "52998224725", email="j@ex.com", name="Wilson")
    # Recharges bind by wallet ACCOUNT name, so Graça is who she is on the
    # registry sync: a portal row whose name_norm is the join key.
    wallet.upsert_client(conn, "Graça", cpf="11144477735", email="g@ex.com",
                         source="vendpago_registry")
    conn.commit()

    ledger.record(conn, wash(customer="Wilson", wallet_email="j@ex.com"), excluded=False)
    emitter.emit_wash(ledger.pending_emission(conn)[0])
    ledger.record_recharge_event(conn, normalize_recharge(
        recharge_rec(usuario="Graca"), "America/Sao_Paulo"))
    ledger.record_recharge_event(conn, normalize_recharge(
        recharge_rec(usuario="Graca", data="08/07/2026 09:00:00"), "America/Sao_Paulo"))
    for ev in ledger.pending_recharge_invoices(conn):
        emitter.emit_wallet_recharge(ev)

    pending = wallet.pending_legal_names(conn, SINCE)

    assert [r["name"] for r in pending] == ["Graça", "Wilson"]  # 2 events beat 1
    assert (pending[0]["recargas"], pending[0]["washes"]) == (2, 0)
    assert (pending[1]["recargas"], pending[1]["washes"]) == (0, 1)


# -- config guards: what must never reach a produção invoice ------------------

def env(monkeypatch, tmp_path, **over) -> None:
    base = {
        "WASHFISCAL_VENDPAGO_USERNAME": "u", "WASHFISCAL_VENDPAGO_PASSWORD": "p",
        "WASHFISCAL_PFX_PATH": "x.pfx", "WASHFISCAL_PFX_PASSWORD": "senha-de-teste",
        "WASHFISCAL_CNPJ": "12345678000195", "WASHFISCAL_COD_MUNICIPIO": "3205309",
        "WASHFISCAL_COD_TRIB_NACIONAL": "141001",
        "WASHFISCAL_DATA_DIR": str(tmp_path),
        "WASHFISCAL_AMBIENTE": "producao",
    }
    base.update(over)
    for key in list(base) + ["WASHFISCAL_ALIQUOTA_SN", "WASHFISCAL_DESCRICAO_SERVICO",
                             "WASHFISCAL_DESCRICAO_RECARGA"]:
        monkeypatch.delenv(key, raising=False)
    for key, value in base.items():
        monkeypatch.setenv(key, value)


def load(tmp_path):
    from washfiscal.config import Config
    return Config.from_env(dotenv=tmp_path / "absent.env")


def test_config_rejects_a_mockup_marker_in_producao(monkeypatch, tmp_path):
    env(monkeypatch, tmp_path,
        WASHFISCAL_DESCRICAO_SERVICO="Lavagem em {paid_at} (MOCKUP)")
    with pytest.raises(SystemExit, match="MOCKUP"):
        load(tmp_path)


def test_mockup_marker_is_still_allowed_in_homologacao(monkeypatch, tmp_path):
    env(monkeypatch, tmp_path, WASHFISCAL_AMBIENTE="homologacao",
        WASHFISCAL_DESCRICAO_SERVICO="Lavagem em {paid_at} (MOCKUP)")
    assert "(MOCKUP)" in load(tmp_path).descricao_servico  # void documents: fine


def test_config_rejects_a_zero_aliquota(monkeypatch, tmp_path):
    """0,00 is what shipped, and it declares every service as untaxed."""
    env(monkeypatch, tmp_path, WASHFISCAL_ALIQUOTA_SN="0")
    with pytest.raises(SystemExit, match="untaxed"):
        load(tmp_path)


def test_config_rejects_an_unknown_placeholder(monkeypatch, tmp_path):
    """A KeyError raised mid-emission would wedge the daemon, not just log."""
    env(monkeypatch, tmp_path,
        WASHFISCAL_DESCRICAO_SERVICO="Lavagem de {cliente} em {paid_at}")
    with pytest.raises(SystemExit, match="placeholders"):
        load(tmp_path)


def test_aliquota_accepts_a_comma_and_normalizes(monkeypatch, tmp_path):
    env(monkeypatch, tmp_path, WASHFISCAL_ALIQUOTA_SN="6,5")
    assert load(tmp_path).aliquota_sn == "6.50"


def test_config_rejects_an_empty_pfx_password(monkeypatch, tmp_path):
    """Empty is not "no password": `certificado.install` re-encrypts every
    upload with this value, and an empty one selects NoEncryption() — the A1's
    private key in the clear, inside a /data that rides into the backup.
    `.env.example` shipped it blank, so this is the template's own state."""
    env(monkeypatch, tmp_path, WASHFISCAL_PFX_PASSWORD="")
    with pytest.raises(SystemExit, match="unencrypted"):
        load(tmp_path)


def test_config_rejects_a_whitespace_only_pfx_password(monkeypatch, tmp_path):
    """A space is what someone types to get past a form that demands a value."""
    env(monkeypatch, tmp_path, WASHFISCAL_PFX_PASSWORD="   ")
    with pytest.raises(SystemExit, match="unencrypted"):
        load(tmp_path)


def test_config_keeps_a_pfx_password_verbatim(monkeypatch, tmp_path):
    """Never strip or normalise it — it must decrypt a file byte for byte, and
    a passphrase may legitimately carry leading or trailing spaces."""
    env(monkeypatch, tmp_path, WASHFISCAL_PFX_PASSWORD=" s3nha forte ")
    assert load(tmp_path).pfx_password == " s3nha forte "
