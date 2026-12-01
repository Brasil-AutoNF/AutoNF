"""Core behaviour: ledger idempotency, wallet credit math, two-phase emission
and the recharge-remainder flow (architecture §4b)."""
from __future__ import annotations

import json
import logging
import time
from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest

from washfiscal.config import Config
from washfiscal.core import db, ledger, wallet
from washfiscal.core import runner as runner_module
from washfiscal.core.emission import Emitter
from washfiscal.ingest.clients import cpf_from_customer
from washfiscal.ingest.models import normalize, normalize_recharge

TZ = "America/Sao_Paulo"
DAY = "2026-07-07"


class FakeSefin:
    """Accepts every DPS; remembers what was transmitted."""

    def __init__(self):
        self.sent = []
        self.n = 0

    def emit_dps(self, xml: bytes):
        self.sent.append(xml)
        self.n += 1
        from washfiscal.fiscal.client import EmissionResult
        return EmissionResult(
            ok=True, status_code=201,
            chave_acesso=f"CHAVE{self.n:044d}", nfse_xml=None, raw={"ok": True},
        )

    def get_dps(self, dps_id: str):
        return 404, {"erro": "nao encontrado"}


class FakeSerpro:
    """SERPRO under contract: every CPF resolves to its Receita name.

    The binding tests below are about *which* CPF may be named on an invoice;
    with no legal-name source, none of them could be (see test_nome_legal).
    """

    def __init__(self, names: dict[str, str] | None = None):
        self.names = names or {}
        self.calls: list[str] = []

    def nome(self, cpf: str) -> str | None:
        self.calls.append(cpf)
        return self.names.get(cpf, f"NOME LEGAL DE {cpf}")


def make_cfg(tmp_path, ambiente: str = "homologacao") -> Config:
    """Default homologação, because most callers only need *a* config and the
    portal/recibo suites assert ambiente-specific behaviour on this one.
    Anything that actually emits must pass `ambiente="producao"`: since §4.2c
    homologação transmits nothing, so on the default an emission assertion
    would quietly become an assertion about the refusal."""
    return Config(
        vendpago_username="u", vendpago_password="p", banco="b", oid="1234", unidade_nome="Lavanderia Teste",
        portals=("vendtef", "payblu"), poll_interval=30, poll_days=2,
        emit_backlog=False, http_timeout=30, timezone=TZ,
        ambiente=ambiente, pfx_path=tmp_path / "x.pfx", pfx_password="",
        cnpj="12345678000195", cod_municipio="3205309", serie_dps="1",
        cod_trib_nacional="141001", cod_nbs="126019000", aliquota_sn="6.00",
        descricao_servico="Lavagem em {paid_at}",
        descricao_recarga="Credito pre-pago em {date}",
        policy="per_transaction", excluded_customers=("dono da loja",),
        data_dir=tmp_path,
    )


def wash(system="vendtef", id_=1, cents=1790, brand="Pix", network="Stone",
         customer="Joao Pereira", wallet_name=None, wallet_email=None,
         nsu="", auth="AUTH1"):
    rec = {
        "idTransacao": id_, "preco": cents, "produto": "Lavagem",
        "cod_produto": "1 - LAVAR - 1", "data": "07/07/2026", "hora": "10:30:06",
        "rede": network, "bandeira": brand, "tipo_cartao": brand,
        "nsu": nsu, "autorizacao": auth, "usuario": customer,
        "usuario_pl_nome": wallet_name, "usuario_pl_email": wallet_email,
        "cliente": "Estoque",
    }
    return normalize(system, rec, TZ)


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "test.db")


@pytest.fixture
def emitter(tmp_path, conn, throwaway_cert):
    # Produção: an emitter is built to emit, and §4.2c makes a homologação one
    # refuse everything.
    return Emitter(make_cfg(tmp_path, ambiente="producao"), conn, throwaway_cert,
                   FakeSefin(), serpro=FakeSerpro())


# --- ledger -------------------------------------------------------------

def test_record_is_idempotent(conn):
    t = wash()
    assert ledger.record(conn, t, excluded=False) is True
    assert ledger.record(conn, t, excluded=False) is False
    assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 1


def test_adopted_and_excluded_not_selectable(conn):
    ledger.record(conn, wash(id_=1), excluded=True)
    ledger.record(conn, wash(id_=2), excluded=False, adopted=True)
    ledger.record(conn, wash(id_=3), excluded=False)
    keys = [r["dedup_key"] for r in ledger.pending_emission(conn)]
    assert keys == ["vendtef:3"]


def test_a_wallet_sale_is_never_selected_for_emission(conn):
    """The must-NOT case for the rows recovered on 2026-08-16.

    A wallet sale arrives with `bandeira: null`, and SQLite passes NULL through
    `payment_brand IS NOT 'Private Label'` — so if `normalize` ever stops
    stamping the brand, these land in the emission queue and declare money that
    the recharge already declared (§2, §4.6b). This asserts the whole path, not
    just the stamp: raw record in, nothing out.
    """
    carteira = {
        "idTransacao": None, "vid": 15059, "user_pl": 762,
        "preco": 1790, "produto": "Lavagem", "cod_produto": "1 - LAVAR - 1",
        "data": "15/08/2026", "hora": "16:28:49",
        "rede": None, "bandeira": None, "nsu": None, "autorizacao": None,
        "usuario": "Marcos Teixeira - Nº Cartão: 19990397007 - Matrícula: ",
        "cliente": "Estoque",
    }
    txn = normalize("vendtef", carteira, TZ)
    assert ledger.record(conn, txn, excluded=False) is True   # it IS stored…
    assert ledger.pending_emission(conn) == []                # …and never emitted

    # And it is stored as consumption the wallet detector can actually see.
    linha = conn.execute("SELECT * FROM transactions").fetchone()
    assert linha["payment_brand"] == "Private Label"
    assert linha["wallet_user_id"] == "762"
    assert linha["dedup_key"] == "vendtef:pl:15059"


# --- wallet -------------------------------------------------------------

def test_wallet_credit_consume_partial(conn):
    cid = wallet.upsert_client(conn, "José Silva", cpf="11111111111", source="manual")
    wallet.add_credit(conn, cid, 3000, "card:abc")
    assert wallet.consume(conn, cid, 1790, "payblu:1") == 1790
    assert wallet.consume(conn, cid, 1790, "payblu:2") == 1210  # partial
    assert wallet.consume(conn, cid, 1790, "payblu:3") == 0
    assert wallet.balance(conn, cid) == 0


def test_upsert_enriches_on_the_document_not_the_name(conn):
    """Same document, different spelling of the name → one row, enriched."""
    cid = wallet.upsert_client(conn, "Graça", cpf="22222222222",
                               source="vendpago_registry")
    assert wallet.upsert_client(conn, "GRACA ", cpf="22222222222",
                                email="g@ex.com", source="manual") == cid
    row = conn.execute("SELECT * FROM clients WHERE id = ?", (cid,)).fetchone()
    assert row["email"] == "g@ex.com"
    assert row["name"] == "Graça"  # never clobbered
    assert conn.execute("SELECT COUNT(*) FROM clients").fetchone()[0] == 1


def test_upsert_enriches_a_unique_name_and_an_account_id(conn):
    """No document to key on: an unambiguous name, or a stable account id,
    still enriches — that is how ingest attaches a wallet email to the row the
    registry sync created."""
    cid = wallet.upsert_client(conn, "Ana Beatriz", cpf="22222222222",
                               source="vendpago_registry")
    assert wallet.upsert_client(conn, "ana beatriz", email="ana@ex.com",
                                source="vendpago_registry") == cid
    # And by email alone, even under a different name string.
    assert wallet.upsert_client(conn, "Aninha", email="ana@ex.com",
                                wallet_user_id="700",
                                source="vendpago_registry") == cid
    assert conn.execute("SELECT COUNT(*) FROM clients").fetchone()[0] == 1


def test_upsert_never_merges_two_people_who_share_a_name(conn):
    """The registry really does hold two 'Adriano's with different CPFs. Each
    keeps their own row and their own document — merging them discarded one
    CPF, and the survivor's would then land on the other's nota (§4.4)."""
    a = wallet.upsert_client(conn, "Adriano", cpf="00064206483",
                             source="vendpago_registry")
    b = wallet.upsert_client(conn, "adriano", cpf="09230172081",
                             source="vendpago_registry")
    assert a != b
    stored = {r["cpf"] for r in conn.execute("SELECT cpf FROM clients")}
    assert stored == {"00064206483", "09230172081"}  # neither is discarded


def test_upsert_refuses_an_ambiguous_name_with_nothing_to_key_on(conn):
    wallet.upsert_client(conn, "Ana", cpf="00064206483", source="vendpago_registry")
    wallet.upsert_client(conn, "ana", cpf="09230172081", source="vendpago_registry")
    assert wallet.upsert_client(conn, "ANA", source="vendpago_registry") is None
    assert conn.execute("SELECT COUNT(*) FROM clients").fetchone()[0] == 2


def test_find_client_refuses_an_ambiguous_name(conn):
    wallet.upsert_client(conn, "Adriano", cpf="00064206483",
                         source="vendpago_registry")
    assert wallet.find_client(conn, "adriano")["cpf"] == "00064206483"
    wallet.upsert_client(conn, "adriano", cpf="09230172081",
                         source="vendpago_registry")
    assert wallet.find_client(conn, "Adriano") is None  # names two people now


# --- emission -----------------------------------------------------------

def test_emit_wash_unidentified(conn, emitter):
    ledger.record(conn, wash(), excluded=False)
    row = ledger.pending_emission(conn)[0]
    invoice_id = emitter.emit_wash(row)
    inv = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    assert inv["status"] == "emitted"
    assert inv["tomador_cpf"] is None
    assert inv["total_cents"] == 1790
    assert ledger.pending_emission(conn) == []


def test_emit_wash_identified_only_via_binding(conn, emitter):
    # A registry row matching the customer NAME must NOT identify the invoice.
    wallet.upsert_client(conn, "Joao Pereira", cpf="33333333333", source="manual")
    ledger.record(conn, wash(), excluded=False)
    invoice_id = emitter.emit_wash(ledger.pending_emission(conn)[0])
    inv = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    assert inv["tomador_cpf"] is None  # names never attach CPFs

    # A wash carrying an account email BOUND to a CPF is identified.
    wallet.bind_wallet(conn, "11111111111", email="jose@ex.com", name="José Silva")
    ledger.record(conn, wash(id_=2, customer="Antonio C. Brito",
                             wallet_email="jose@ex.com", auth="B2"), excluded=False)
    invoice_id = emitter.emit_wash(ledger.pending_emission(conn)[0])
    inv = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    assert inv["tomador_cpf"] == "11111111111"


def test_cpf_from_customer_parses_registry_ids():
    assert cpf_from_customer(
        "Joubert - Nº Cartão: 52998224725 - Matrícula: ") == "52998224725"
    assert cpf_from_customer(
        "Ana - Nº Cartão:  - Matrícula: 529.982.247-25") == "52998224725"
    assert cpf_from_customer("MICHAEL FERREIRA DOS PASSOS") is None  # plain name
    assert cpf_from_customer("X - Nº Cartão: 1234 - Matrícula: ") is None
    assert cpf_from_customer("Y - Nº Cartão: 12345678901 - Matrícula: ") is None
    assert cpf_from_customer(None) is None


def test_emit_wash_identified_via_totem_card_number(conn, emitter):
    """A registered user paying with Pix at the totem (user_pl null) is still
    identified: the registry card number echoed into the customer field is an
    ID-based binding (the 2026-07-12 'Joubert' case)."""
    wallet.upsert_client(conn, "Joubert", cpf="52998224725",
                         wallet_user_id="768", source="vendpago_registry")
    ledger.record(conn, wash(
        customer="Joubert - Nº Cartão: 52998224725 - Matrícula: "), excluded=False)
    invoice_id = emitter.emit_wash(ledger.pending_emission(conn)[0])
    inv = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    assert inv["tomador_cpf"] == "52998224725"
    assert "Cart" not in inv["descricao"]  # card metadata never reaches the NFS-e


def test_totem_card_number_binds_only_tomador_eligible_cpfs(conn, emitter):
    # A CPF merely observed as a Stone Pix payer is not tomador-eligible.
    wallet.client_by_documento(conn, "52998224725", "Somebody")
    ledger.record(conn, wash(
        customer="Somebody - Nº Cartão: 52998224725 - Matrícula: "), excluded=False)
    invoice_id = emitter.emit_wash(ledger.pending_emission(conn)[0])
    inv = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    assert inv["tomador_cpf"] is None


def test_totem_card_number_of_excluded_client_not_emitted(conn, emitter):
    wallet.bind_wallet(conn, "52998224725", name="Dono", excluded=True)
    ledger.record(conn, wash(
        customer="Dono - Nº Cartão: 52998224725 - Matrícula: "), excluded=False)
    assert emitter.emit_wash(ledger.pending_emission(conn)[0]) is None
    assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 0
    assert ledger.pending_emission(conn) == []  # marked excluded


def test_wallet_washes_are_never_emitted(conn, emitter):
    """Private Label washes produce no NFS-e: wallet money is invoiced in
    full at recharge time."""
    ledger.record(conn, wash(system="payblu", brand="Private Label",
                             network="Private Label", customer="José Silva",
                             wallet_email="jose@ex.com"), excluded=False)
    assert ledger.pending_emission(conn) == []  # never selectable
    assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 0


def test_excluded_client_wash_is_not_emitted(conn, emitter):
    """An admin-bound (excluded) identity never generates an invoice."""
    wallet.bind_wallet(conn, "11111111111", email="admin@ex.com", excluded=True)
    ledger.record(conn, wash(id_=5, wallet_email="admin@ex.com", auth="A5"),
                  excluded=False)
    assert emitter.emit_wash(ledger.pending_emission(conn)[0]) is None
    assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 0
    assert ledger.pending_emission(conn) == []  # marked excluded


# --- totem recharges (same-day emission) ---------------------------------

def recharge_rec(usuario="Graca", preco=10000, cashback=1000,
                 data="07/07/2026 08:42:06", bandeira="MASTERCARD",
                 tipo="Crédito"):
    return {"terminal": "4", "rede": "Stone", "bandeira": bandeira,
            "usuario": usuario, "tipo_cartao": tipo, "preco": preco,
            "cashback": cashback, "data": data, "tef_nome": "totem smart"}


def test_normalize_recharge():
    ev = normalize_recharge(recharge_rec(), TZ)
    assert ev.day == DAY
    assert ev.paid_at.startswith("2026-07-07T08:42:06")
    assert ev.amount_cents == 10000
    assert ev.cashback_cents == 1000
    assert ev.customer == "Graca"
    assert normalize_recharge(recharge_rec(usuario=""), TZ) is None
    assert normalize_recharge(recharge_rec(preco=0), TZ) is None


def test_recharge_event_recorded_once(conn):
    ev = normalize_recharge(recharge_rec(), TZ)
    assert ledger.record_recharge_event(conn, ev) is True
    assert ledger.record_recharge_event(conn, ev) is False
    assert conn.execute("SELECT COUNT(*) FROM recharge_events").fetchone()[0] == 1


def test_totem_recharge_emitted_same_day_with_registry_cpf(conn, emitter):
    """The account name on the recharge report is the registry's Nome, so the
    CPF binds regardless of Stone timing (the 2026-07-12 'Graca' case)."""
    wallet.upsert_client(conn, "Graca", cpf="52998224725",
                         wallet_user_id="700", source="vendpago_registry")
    ledger.record_recharge_event(conn, normalize_recharge(recharge_rec(), TZ))
    ev = ledger.pending_recharge_invoices(conn)[0]
    invoice_id = emitter.emit_wallet_recharge(ev)
    inv = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    assert inv["kind"] == "recharge"
    assert inv["tomador_cpf"] == "52998224725"
    assert inv["total_cents"] == 10000  # cashback is bonus, never invoiced
    assert ledger.pending_recharge_invoices(conn) == []


def test_emitted_dps_declares_no_tributacao_federal(tmp_path, conn, throwaway_cert):
    """End to end, not just in DpsData: the signed document carries no federal
    tax block. A build that added one was reverted on the accountant's word
    (§4.4c), and 393 archived documents confirm none ever went out with it."""
    cfg = make_cfg(tmp_path, ambiente="producao")
    em = Emitter(cfg, conn, throwaway_cert, FakeSefin(), serpro=FakeSerpro())
    ledger.record(conn, wash(), excluded=False)
    invoice_id = em.emit_wash(ledger.pending_emission(conn)[0])
    dps_id = conn.execute("SELECT dps_id FROM invoices WHERE id = ?",
                          (invoice_id,)).fetchone()[0]
    xml = (cfg.data_dir / "dps" / cfg.ambiente / f"{dps_id}.xml").read_bytes()
    assert b"tribFed" not in xml and b"PisCofins" not in xml


def test_totem_recharge_unknown_account_sem_tomador(conn, emitter):
    ledger.record_recharge_event(conn, normalize_recharge(
        recharge_rec(usuario="Conta Inexistente"), TZ))
    invoice_id = emitter.emit_wallet_recharge(ledger.pending_recharge_invoices(conn)[0])
    inv = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    assert inv["tomador_cpf"] is None


def test_totem_recharge_shared_account_name_never_binds(conn, emitter):
    """Two registered people named 'Graca': the recharge report gives only the
    name, so it identifies neither. Sem tomador informado is correct — putting
    the first one's CPF on the second one's nota is the §4.4 failure."""
    wallet.upsert_client(conn, "Graca", cpf="52998224725",
                         source="vendpago_registry")
    wallet.set_legal_name(conn, "52998224725", "GRACA UM", "manual")
    wallet.upsert_client(conn, "graca", cpf="11144477735",
                         source="vendpago_registry")
    ledger.record_recharge_event(conn, normalize_recharge(recharge_rec(), TZ))
    invoice_id = emitter.emit_wallet_recharge(ledger.pending_recharge_invoices(conn)[0])
    inv = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    assert inv["tomador_cpf"] is None
    assert inv["tomador_nome"] is None
    assert inv["client_id"] is None  # not even the non-fiscal buyer link
    assert inv["total_cents"] == 10000  # the money is still declared, in full


def test_totem_recharge_stone_pix_name_never_binds(conn, emitter):
    # A CPF-keyed identity row observed via Stone Pix is not a wallet account.
    wallet.client_by_documento(conn, "52998224725", "Graca")
    ledger.record_recharge_event(conn, normalize_recharge(recharge_rec(), TZ))
    invoice_id = emitter.emit_wallet_recharge(ledger.pending_recharge_invoices(conn)[0])
    inv = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    assert inv["tomador_cpf"] is None


def test_totem_recharge_excluded_account_not_emitted(conn, emitter):
    wallet.upsert_client(conn, "Dono", cpf="52998224725", source="vendpago_registry")
    conn.execute("UPDATE clients SET excluded = 1")
    ledger.record_recharge_event(conn, normalize_recharge(
        recharge_rec(usuario="Dono"), TZ))
    assert emitter.emit_wallet_recharge(ledger.pending_recharge_invoices(conn)[0]) is None
    assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 0
    assert ledger.pending_recharge_invoices(conn) == []  # marked excluded








# --- produção cutover (emit_since) ----------------------------------------





def test_resolve_pending_scoped_to_active_ambiente(conn, emitter):
    """A leftover homologação invoice must never be probed against the
    produção SEFIN after the switch (and vice versa)."""
    conn.execute(
        "INSERT INTO invoices (ambiente, serie, n_dps, dps_id, kind, descricao, "
        "total_cents, status) VALUES ('producao', '1', 1, 'DPSX', 'wash', 'x', "
        "100, 'pending')")
    conn.commit()
    emitter.resolve_pending()  # emitter cfg is homologacao
    row = conn.execute("SELECT status FROM invoices").fetchone()
    assert row["status"] == "pending"  # untouched
    assert emitter.sefin.sent == []


# --- in-loop recovery of `unknown` invoices (§4.2 step 3) -----------------

class TimeoutSefin(FakeSefin):
    """SEFIN swallows the DPS: the POST never comes back, so we cannot know
    whether it authorized. Exactly what stranded produção nº 161."""

    def emit_dps(self, xml: bytes):
        self.sent.append(xml)  # it left our side; the outcome is what is lost
        raise TimeoutError("read timed out")


class AuthorizedSefin(FakeSefin):
    """The consult says the timed-out DPS *was* authorized after all."""

    def get_dps(self, dps_id: str):
        return 200, {"chaveAcesso": "CHAVE" + "9" * 45}


def _looping_runner(emitter):
    """A Runner with only what maybe_resolve_pending touches — its real
    __init__ opens portals and loads a .pfx."""
    from washfiscal.core.runner import Runner
    r = Runner.__new__(Runner)
    r.emitter = emitter
    r._resolved_at = None
    return r


def _stranded_unknown(conn, emitter):
    """Emit a wash into a timing-out SEFIN and return the unknown invoice."""
    emitter.sefin = TimeoutSefin()
    ledger.record(conn, wash(), excluded=False)
    emitter.emit_wash(ledger.pending_emission(conn)[0])
    row = conn.execute("SELECT * FROM invoices").fetchone()
    assert row["status"] == "unknown"
    return row


def test_loop_retransmits_an_unknown_invoice(conn, emitter):
    """The must-emit case: SEFIN never generated the NFS-e, so the archived
    DPS goes back out — same número, same signed XML — without a restart."""
    stranded = _stranded_unknown(conn, emitter)
    emitter.sefin = FakeSefin()  # back up; get_dps still 404s (not authorized)

    _looping_runner(emitter).maybe_resolve_pending()

    row = conn.execute("SELECT * FROM invoices").fetchone()
    assert row["status"] == "emitted"
    assert row["chave_acesso"]
    assert len(emitter.sefin.sent) == 1          # retransmitted once
    assert row["n_dps"] == stranded["n_dps"]     # never renumbered
    assert row["dps_id"] == stranded["dps_id"]
    # One document for one sale: the número was not spent twice.
    assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 1


def test_loop_never_reemits_an_already_authorized_invoice(conn, emitter):
    """The must-NOT-emit case: SEFIN did authorize the DPS that timed out, so
    resolving must adopt its chave — retransmitting would declare the money a
    second time."""
    _stranded_unknown(conn, emitter)
    emitter.sefin = AuthorizedSefin()

    _looping_runner(emitter).maybe_resolve_pending()

    row = conn.execute("SELECT * FROM invoices").fetchone()
    assert row["status"] == "emitted"
    assert row["chave_acesso"] == "CHAVE" + "9" * 45
    assert emitter.sefin.sent == []  # nothing transmitted
    assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 1


def test_loop_resolve_is_throttled(conn, emitter):
    """Every ~30 s cycle calls it; SEFIN must not be re-POSTed that often
    while it is the thing that is down."""
    _stranded_unknown(conn, emitter)
    emitter.sefin = TimeoutSefin()
    runner = _looping_runner(emitter)

    runner.maybe_resolve_pending()
    first = len(emitter.sefin.sent)
    runner.maybe_resolve_pending()          # immediately after: throttled
    assert len(emitter.sefin.sent) == first

    runner._resolved_at -= runner_module.RESOLVE_INTERVAL + 1  # interval elapsed
    runner.maybe_resolve_pending()
    assert len(emitter.sefin.sent) > first


def test_loop_resolve_survives_a_failing_sefin(conn, emitter):
    """Recovery is best-effort: it must never take down the cycle that
    declares today's sales."""
    _stranded_unknown(conn, emitter)

    class ExplodingSefin(FakeSefin):
        def get_dps(self, dps_id: str):
            raise RuntimeError("SEFIN down")

    emitter.sefin = ExplodingSefin()
    _looping_runner(emitter).maybe_resolve_pending()  # does not raise
    row = conn.execute("SELECT status FROM invoices").fetchone()
    assert row["status"] == "unknown"  # still on the worklist


def test_audit_day(conn, emitter):
    wallet.upsert_client(conn, "Graca", cpf="52998224725", source="vendpago_registry")
    ledger.record(conn, wash(), excluded=False)
    emitter.emit_wash(ledger.pending_emission(conn)[0])
    ledger.record(conn, wash(id_=2, auth="B2"), excluded=False)  # sem nota
    ledger.record_recharge_event(conn, normalize_recharge(recharge_rec(), TZ))
    emitter.emit_wallet_recharge(ledger.pending_recharge_invoices(conn)[0])
    a = ledger.audit_day(conn, DAY)
    assert a["washes"] == {"n": 2, "cents": 3580, "ok": 1, "problema": 0,
                           "sem_nota": 1}
    assert a["recharges"] == {"n": 1, "cents": 10000, "ok": 1, "problema": 0,
                              "sem_nota": 0}


# --- SEFIN failure handling ----------------------------------------------

def test_payer_card_metadata_stripped():
    from washfiscal.core.emission import _clean_payer
    assert _clean_payer("Kaique - Nº Cartão: 13688169085 - Matrícula: ") == "Kaique"
    assert _clean_payer("Ana - Matrícula: 42") == "Ana"
    assert _clean_payer("DANIEL LUCAS DA SILVA SOUSA") == "DANIEL LUCAS DA SILVA SOUSA"
    assert _clean_payer(None) == ""


class FailingSefin(FakeSefin):
    """Rejects every DPS with a fixed HTTP status and body."""

    def __init__(self, status_code, raw):
        super().__init__()
        self.status_code = status_code
        self.raw = raw

    def emit_dps(self, xml: bytes):
        from washfiscal.fiscal.client import EmissionResult
        return EmissionResult(ok=False, status_code=self.status_code,
                              chave_acesso=None, nfse_xml=None, raw=self.raw)


E0008 = {"erros": [{"Codigo": "E0008", "Descricao": "A data de emissão da DPS "
                    "não pode ser posterior à data do seu processamento."}]}

# Produção DPS 2270–2275 (2026-11-26): SEFIN's Simples registry flickered for
# an hour while the identical fields were authorized either side of it.
E0160 = {"erros": [{"Codigo": "E0160", "Descricao": "No mês de competência da "
                    "NFS-e, a opção de situação perante o Simples Nacional, do "
                    "prestador, informada na DPS não está de acordo com o "
                    "cadastro Simples Nacional."}]}


@pytest.mark.parametrize("status_code,raw,expected", [
    (400, {"erros": [{"Codigo": "E999", "Descricao": "Erro não catalogado"}]}, "unknown"),
    (500, "internal server error", "unknown"),
    (400, E0008, "unknown"),
    (400, E0160, "unknown"),
    (400, {"erros": [{"Codigo": "E0300", "Descricao": "CNPJ inválido"}]}, "rejected"),
])
def test_sefin_failure_status(conn, tmp_path, throwaway_cert, status_code, raw, expected):
    """E999 / 5xx / E0008 / E0160 are SEFIN-side failures and stay retryable
    ('unknown'); catalogued validation errors dead-letter as 'rejected'."""
    emitter = Emitter(make_cfg(tmp_path, ambiente="producao"), conn, throwaway_cert,
                      FailingSefin(status_code, raw))
    ledger.record(conn, wash(), excluded=False)
    invoice_id = emitter.emit_wash(ledger.pending_emission(conn)[0])
    inv = conn.execute("SELECT status FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    assert inv["status"] == expected


def test_a_clock_race_does_not_dead_letter_the_sale(conn, tmp_path, throwaway_cert):
    """Produção nº 405: dhEmi 21:28:23 against a processing stamp of
    21:28:22.983 — refused by 17 ms, and R$17,90 went undeclared because
    'rejected' is terminal and leaves the transaction linked.

    What must hold is not the status string but that the money is still owed by
    something: `undeclared` has to see it while `pending_emission` cannot."""
    cfg = make_cfg(tmp_path, ambiente="producao")
    emitter = Emitter(cfg, conn, throwaway_cert, FailingSefin(400, E0008))
    ledger.record(conn, wash(), excluded=False)
    emitter.emit_wash(ledger.pending_emission(conn)[0])

    assert ledger.pending_emission(conn) == []      # the sale is linked, so invisible here
    still_owed = ledger.undeclared(conn, cfg.ambiente)
    assert len(still_owed) == 1
    assert still_owed[0]["status"] == "unknown"     # retryable, not dead-lettered


E0715 = {"erros": [{"Codigo": "E0715", "Descricao": "Certificado Digital da "
                    "assinatura inválido"}]}


@pytest.mark.parametrize("codigo", ["E0715", "E1632", "E1206"])
def test_an_unreachable_crl_does_not_dead_letter_the_sale(
        conn, tmp_path, throwaway_cert, codigo):
    """Anexo I gives each of these codes two readings under one number: our
    certificate is bad, OR SEFIN could not reach the LCR to check it. The
    second is SEFIN's condition and clears on its own, so treating the code as
    a verdict repeats nº 405 — a rejection is terminal and unlinks nothing, and
    the money stops existing as an obligation.

    Our certificate is in date here, which is what makes the CRL the only
    reading left."""
    cfg = make_cfg(tmp_path, ambiente="producao")
    raw = {"erros": [{"Codigo": codigo, "Descricao": "LCR indisponível"}]}
    emitter = Emitter(cfg, conn, throwaway_cert, FailingSefin(400, raw))
    ledger.record(conn, wash(), excluded=False)
    emitter.emit_wash(ledger.pending_emission(conn)[0])

    still_owed = ledger.undeclared(conn, cfg.ambiente)
    assert len(still_owed) == 1
    assert still_owed[0]["status"] == "unknown"     # retryable, not dead-lettered


def test_an_expired_certificate_still_dead_letters(conn, tmp_path):
    """The must-NOT case: with our own A1 out of date, the same code really is
    about us. Retrying it forever would bury the one thing the operator has to
    act on — renewing the certificate — under a queue that never drains."""
    cfg = make_cfg(tmp_path, ambiente="producao")
    emitter = Emitter(cfg, conn, _cert_valid_for(-30), FailingSefin(400, E0715))
    ledger.record(conn, wash(), excluded=False)
    invoice_id = emitter.emit_wash(ledger.pending_emission(conn)[0])

    inv = conn.execute("SELECT status FROM invoices WHERE id = ?",
                       (invoice_id,)).fetchone()
    assert inv["status"] == "rejected"


def test_an_unreadable_certificate_falls_on_the_retryable_side(throwaway_cert):
    """`vigente` returns None when it cannot parse the certificate, and None is
    not False. Between losing a tax obligation and retrying something that
    keeps failing visibly in `undeclared`, §4.2 picks the retry.

    Asserted against `_is_transient` directly rather than through `emit_wash`:
    a certificate this broken cannot sign a DPS at all, so the emit path raises
    long before any SEFIN response exists to classify. The classifier still has
    to get it right for the case that does reach it."""
    from washfiscal.core.emission import _is_transient

    resultado = FailingSefin(400, E0715).emit_dps(b"")
    ilegivel = replace(throwaway_cert, cert_pem=b"not a certificate")

    assert _is_transient(resultado, ilegivel) is True
    assert _is_transient(resultado, throwaway_cert) is True         # in date
    assert _is_transient(resultado, _cert_valid_for(-30)) is False  # ours, expired


def test_a_real_validation_error_still_dead_letters(conn, tmp_path, throwaway_cert):
    """The must-NOT case for the same change. §4.2 keeps `rejected` a terminal
    dead-letter: a document SEFIN will refuse forever must stop and wait for an
    operator, not re-POST every RESOLVE_INTERVAL. Widening `_TRANSIENT_CODES`
    until everything is transient would turn the queue into a spin loop."""
    cfg = make_cfg(tmp_path, ambiente="producao")
    raw = {"erros": [{"Codigo": "E1235", "Descricao": "toma sem xNome"}]}
    emitter = Emitter(cfg, conn, throwaway_cert, FailingSefin(400, raw))
    ledger.record(conn, wash(), excluded=False)
    invoice_id = emitter.emit_wash(ledger.pending_emission(conn)[0])

    inv = conn.execute("SELECT status FROM invoices WHERE id = ?",
                       (invoice_id,)).fetchone()
    assert inv["status"] == "rejected"
    # …but it is still money nobody declared, and must be reported as such.
    assert len(ledger.undeclared(conn, cfg.ambiente)) == 1


def test_undeclared_ignores_the_other_ambiente(conn, tmp_path, throwaway_cert):
    """A homologação rejection declares nothing and owes nothing. Summing
    across ambientes is the §4 error that this report must not reintroduce."""
    cfg = make_cfg(tmp_path, ambiente="producao")
    emitter = Emitter(cfg, conn, throwaway_cert, FailingSefin(400, E0008))
    ledger.record(conn, wash(), excluded=False)
    emitter.emit_wash(ledger.pending_emission(conn)[0])

    other = "producao" if cfg.ambiente != "producao" else "homologacao"
    assert ledger.undeclared(conn, other) == []


def test_an_emitted_sale_is_not_reported_as_undeclared(conn, tmp_path, throwaway_cert):
    """The report is worthless if it cries on the happy path."""
    cfg = make_cfg(tmp_path, ambiente="producao")
    emitter = Emitter(cfg, conn, throwaway_cert, FakeSefin())
    ledger.record(conn, wash(), excluded=False)
    emitter.emit_wash(ledger.pending_emission(conn)[0])
    assert ledger.undeclared(conn, cfg.ambiente) == []


# --- cycle phases are independent (portal outage must not stop emission) -----

def _phase_runner(conn=None, emitter=None, cert=None, cfg=None):
    """A Runner carrying only what _phase / ingest_health / cert_health touch."""
    from washfiscal.core.runner import Runner
    r = Runner.__new__(Runner)
    r.conn = conn
    r.emitter = emitter
    r.cert = cert
    r.cfg = cfg
    r._resolved_at = None
    r._cert_checked_on = None
    # The SEFIN anchor gates emission (core/ancora.py). Unprobed here, so
    # `emit_pending` probes on its first call — `FakeSefin` 404s, which is the
    # free answer, and that keeps this fixture about the phases it is named for.
    r._ancora = None
    r._ancora_probe_at = None
    r._ancora_logged_at = None
    r._ancora_sefin = emitter.sefin if emitter is not None else None
    r._clock = time.monotonic
    return r


def test_phase_failure_does_not_propagate(conn):
    """A phase that raises is reported as failed, never re-raised — the loop
    must survive to run the phases that come after it."""
    runner = _phase_runner(conn)

    def boom():
        raise TimeoutError("read operation timed out")

    assert runner._phase("ingest", boom) is False
    assert runner._phase("emit", lambda: None) is True


def test_portal_outage_still_emits_already_ingested_sales(conn, emitter):
    """The 2026-07-27 incident: VendPago timed out and, because ingest ran
    first inside one shared try, emission and recovery were skipped with it.
    A sale already in the ledger must still be declared."""
    ledger.record(conn, wash(), excluded=False)
    runner = _phase_runner(conn, emitter)
    runner.cfg = emitter.cfg

    ingested = runner._phase("ingest", lambda: (_ for _ in ()).throw(
        TimeoutError("read operation timed out")))
    emitted = runner._phase("emit", runner.emit_pending)

    assert ingested is False          # the portal really did fail
    assert emitted is True            # but emission ran anyway
    row = conn.execute("SELECT status FROM invoices").fetchone()
    assert row is not None and row["status"] == "emitted"


# --- ingest staleness: "we cannot see" must not read as "nothing happened" ---

def test_ingest_health_unknown_before_any_poll(conn):
    assert _phase_runner(conn).ingest_health()["stale"] is None


def test_ingest_health_fresh_after_a_poll(conn):
    db.mark_state(conn, runner_module.INGEST_OK_KEY)
    health = _phase_runner(conn).ingest_health()
    assert health["stale"] is False
    assert health["age_seconds"] < 5


def test_ingest_health_goes_stale(conn):
    """A poll that stopped succeeding long ago is the alarm — regardless of
    how clean the rest of the ledger looks."""
    conn.execute(
        "INSERT INTO runtime_state (key, value, updated_at) VALUES (?, NULL, "
        "datetime('now', ?))",
        (runner_module.INGEST_OK_KEY,
         f"-{runner_module.STALE_INGEST_SECONDS + 60} seconds"),
    )
    conn.commit()
    health = _phase_runner(conn).ingest_health()
    assert health["stale"] is True
    assert health["age_seconds"] >= runner_module.STALE_INGEST_SECONDS


def test_every_reader_of_the_ingest_row_judges_it_by_the_same_number():
    """`status` prints the daemon's verdict and the /comecar checklist's off
    one `runtime_state` row. Three copies of 900 with two different
    comparisons put them in contradiction at exactly the boundary."""
    from washfiscal.admin import audit_view, pronto
    from washfiscal.core import db as db_module

    assert (runner_module.STALE_INGEST_SECONDS
            is pronto.STALE_INGEST_SECONDS
            is audit_view.STALE_INGEST_SECONDS
            is db_module.STALE_INGEST_SECONDS)


def test_the_boundary_second_is_not_stale_for_anyone(conn, monkeypatch):
    """Exactly at the threshold, "beyond this" has not happened yet — and the
    daemon used to say `stale: true` here while the checklist said fine.

    The age is stubbed rather than inserted as a timestamp: `datetime('now')`
    has one-second granularity, so a real row lands on 900 or 901 depending on
    where in the second the test runs, and the assertion being made here is
    about the comparison, not about the clock.
    """
    from washfiscal.admin import pronto
    from washfiscal.core import db as db_module

    # One patch reaches both: `runner` and `pronto` each hold a reference to
    # this same module object, which is the point of the previous test.
    exato = ("2026-08-11 12:00:00", float(db_module.STALE_INGEST_SECONDS))
    monkeypatch.setattr(db_module, "state_age_seconds", lambda *a: exato)

    assert _phase_runner(conn).ingest_health()["stale"] is False
    assert pronto._ingest(conn)["ok"] is True


def test_empty_poll_still_counts_as_seeing(conn):
    """A quiet hour and a blind hour must never look the same: the signal is
    stamped by a successful look, not by finding new sales."""
    before = db.state_age_seconds(conn, runner_module.INGEST_OK_KEY)
    assert before == (None, None)
    db.mark_state(conn, runner_module.INGEST_OK_KEY)   # poll returned zero rows
    assert _phase_runner(conn).ingest_health()["stale"] is False


# --- the A1 certificate expiry is a first-class health signal ---------------

def _cert_valid_for(days: float):
    """A throwaway certificate expiring `days` from now (may be negative)."""
    import datetime as dt

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    from washfiscal.fiscal.certificate import Certificate

    key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "TESTE:0")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=365))
            .not_valid_after(now + dt.timedelta(days=days))
            .sign(key, hashes.SHA256()))
    return Certificate(
        key_pem=key.private_bytes(serialization.Encoding.PEM,
                                  serialization.PrivateFormat.TraditionalOpenSSL,
                                  serialization.NoEncryption()),
        cert_pem=cert.public_bytes(serialization.Encoding.PEM),
        ca_pems=[], cert_file="", key_file="")


def _swap_runner(tmp_path):
    """A Runner with only what the certificate-swap check touches."""
    from dataclasses import replace as _replace

    from washfiscal.core.runner import Runner
    pfx = tmp_path / "certificado.pfx"
    pfx.write_bytes(b"o certificado que carregamos")
    r = Runner.__new__(Runner)
    r.cfg = _replace(make_cfg(tmp_path), pfx_path=pfx)
    r._cert_stamp = r._pfx_stamp()
    return r, pfx


def test_a_replaced_certificate_is_noticed(tmp_path):
    """The admin page can install a renewed A1, but the daemon read the old one
    once at startup — it would go on signing with it through the very expiry
    the renewal existed to avoid."""
    r, pfx = _swap_runner(tmp_path)
    assert r.certificate_replaced() is False
    pfx.write_bytes(b"um certificado novo, de tamanho diferente")
    assert r.certificate_replaced() is True


def test_an_untouched_certificate_never_triggers_a_restart(tmp_path):
    """The must-NOT: this runs every cycle, and a daemon that restarts on a
    stat() wobble emits nothing while it does."""
    r, _ = _swap_runner(tmp_path)
    for _ in range(50):
        assert r.certificate_replaced() is False


def test_an_unreadable_certificate_is_not_a_swap(tmp_path):
    """`cert_health` is what diagnoses a missing .pfx. This signal going off
    would turn that into a restart loop."""
    r, pfx = _swap_runner(tmp_path)
    pfx.unlink()
    assert r.certificate_replaced() is False


def test_cert_health_counts_the_days_left():
    health = _phase_runner(cert=_cert_valid_for(45.5)).cert_health()
    assert health["days_left"] == 45
    assert health["expired"] is False


def test_cert_health_knows_an_expired_certificate():
    health = _phase_runner(cert=_cert_valid_for(-2.5)).cert_health()
    assert health["expired"] is True
    assert health["days_left"] < 0


def test_cert_health_never_raises_on_an_unreadable_certificate():
    """A certificate we cannot introspect must not stop a daemon that is still
    signing with it — the check is a warning, not a gate."""
    from washfiscal.fiscal.certificate import Certificate
    broken = Certificate(key_pem=b"", cert_pem=b"not a certificate",
                         ca_pems=[], cert_file="", key_file="")
    health = _phase_runner(cert=broken).cert_health()
    assert health["days_left"] is None
    assert health["expires"] is None


def test_expiring_certificate_escalates_to_error(caplog):
    """Below the critical threshold this has to be an ERROR: emission stops
    completely on the day it lapses, and nothing else announces that."""
    runner = _phase_runner(cert=_cert_valid_for(runner_module.CERT_CRITICAL_DAYS - 1))
    with caplog.at_level(logging.WARNING, logger="washfiscal.runner"):
        runner.maybe_check_cert()
    assert [r.levelname for r in caplog.records] == ["ERROR"]

    caplog.clear()
    runner.maybe_check_cert()  # same day: the daily guard holds
    assert caplog.records == []


def test_healthy_certificate_is_not_alarming(caplog):
    runner = _phase_runner(cert=_cert_valid_for(runner_module.CERT_WARN_DAYS + 10))
    with caplog.at_level(logging.WARNING, logger="washfiscal.runner"):
        runner.maybe_check_cert()
    assert caplog.records == []


# --- reabrir: manual retry of a rejection that is transient today (§4.2) ----

def _rejeitada_com(conn, tmp_path, throwaway_cert, raw):
    """A nota dead-lettered under the classification of its day: rejected by a
    real error, then stamped with the response we want to test against."""
    cfg = make_cfg(tmp_path, ambiente="producao")
    real = {"erros": [{"Codigo": "E0300", "Descricao": "CNPJ inválido"}]}
    emitter = Emitter(cfg, conn, throwaway_cert, FailingSefin(400, real))
    ledger.record(conn, wash(), excluded=False)
    invoice_id = emitter.emit_wash(ledger.pending_emission(conn)[0])
    with conn:
        conn.execute("UPDATE invoices SET sefin_response = ? WHERE id = ?",
                     (str(raw), invoice_id))
    return cfg, emitter, invoice_id


def test_reabrir_retransmits_the_same_document_once(conn, tmp_path, throwaway_cert):
    """Produção DPS 2270–2275: E0160 dead-lettered before it was transient.
    Reopening must not mint anything — the same signed XML goes out under the
    same número, and once authorized the sale cannot be reopened again."""
    from washfiscal.core import emission

    cfg, emitter, invoice_id = _rejeitada_com(conn, tmp_path, throwaway_cert, E0160)
    antes = conn.execute("SELECT n_dps, dps_id FROM invoices WHERE id = ?",
                         (invoice_id,)).fetchone()
    arquivado = (cfg.data_dir / "dps" / cfg.ambiente
                 / f"{antes['dps_id']}.xml").read_bytes()

    emission.reabrir_rejeitada(conn, cfg, antes["n_dps"])
    assert conn.execute("SELECT status FROM invoices WHERE id = ?",
                        (invoice_id,)).fetchone()["status"] == "unknown"

    emitter.sefin = FakeSefin()
    emitter.resolve_pending()

    assert emitter.sefin.sent == [arquivado]
    rows = conn.execute("SELECT id, n_dps, status FROM invoices").fetchall()
    assert [(r["id"], r["n_dps"], r["status"]) for r in rows] == [
        (invoice_id, antes["n_dps"], "emitted")]
    assert ledger.undeclared(conn, cfg.ambiente) == []
    with pytest.raises(emission.ReaberturaRecusada):
        emission.reabrir_rejeitada(conn, cfg, antes["n_dps"])


@pytest.mark.parametrize("raw", [
    {"erros": [{"Codigo": "E0300", "Descricao": "CNPJ inválido"}]},
    # A transient code alongside a real verdict is still a real verdict.
    {"erros": [E0160["erros"][0], {"Codigo": "E0300", "Descricao": "x"}]},
    # Depends on the certificate at the time — no longer knowable.
    E0715,
    "connection reset",
])
def test_reabrir_refuses_what_is_not_transient(conn, tmp_path, throwaway_cert, raw):
    from washfiscal.core import emission

    cfg, _, invoice_id = _rejeitada_com(conn, tmp_path, throwaway_cert, raw)
    n = conn.execute("SELECT n_dps FROM invoices WHERE id = ?",
                     (invoice_id,)).fetchone()["n_dps"]
    with pytest.raises(emission.ReaberturaRecusada):
        emission.reabrir_rejeitada(conn, cfg, n)
    assert conn.execute("SELECT status FROM invoices WHERE id = ?",
                        (invoice_id,)).fetchone()["status"] == "rejected"


def test_reabrir_refuses_without_the_archived_xml(conn, tmp_path, throwaway_cert):
    from washfiscal.core import emission

    cfg, _, invoice_id = _rejeitada_com(conn, tmp_path, throwaway_cert, E0160)
    row = conn.execute("SELECT n_dps, dps_id FROM invoices WHERE id = ?",
                       (invoice_id,)).fetchone()
    (cfg.data_dir / "dps" / cfg.ambiente / f"{row['dps_id']}.xml").unlink()
    with pytest.raises(emission.ReaberturaRecusada):
        emission.reabrir_rejeitada(conn, cfg, row["n_dps"])
    assert conn.execute("SELECT status FROM invoices WHERE id = ?",
                        (invoice_id,)).fetchone()["status"] == "rejected"


def test_reabrir_refuses_the_other_ambiente(conn, tmp_path, throwaway_cert):
    from washfiscal.core import emission

    cfg, _, invoice_id = _rejeitada_com(conn, tmp_path, throwaway_cert, E0160)
    n = conn.execute("SELECT n_dps FROM invoices WHERE id = ?",
                     (invoice_id,)).fetchone()["n_dps"]
    with pytest.raises(emission.ReaberturaRecusada):
        emission.reabrir_rejeitada(conn, replace(cfg, ambiente="homologacao"), n)


def test_reabrir_is_refused_on_a_standby_machine(tmp_path):
    from washfiscal.core import role
    cfg = replace(make_cfg(tmp_path, ambiente="producao"), role="standby")
    with pytest.raises(SystemExit):
        role.require_allowed(cfg, "reabrir")


# --- the first poll after a start reaches further back (Windows PC off at night)

class _DiasVistos:
    def __init__(self, falhar_em: str | None = None):
        self.dias: list[str] = []
        self.falhar_em = falhar_em

    def ensure_authenticated(self):
        pass

    def fetch_day(self, portal, day):
        self.dias.append(day)
        if day == self.falhar_em:
            self.falhar_em = None
            raise TimeoutError("read operation timed out")
        return []


def _runner_de_leitura(conn, cfg, vendpago):
    r = _phase_runner(conn, cfg=cfg)
    r.vendpago = vendpago
    r._adopt_backlog = False
    r._primeira_leitura_feita = False
    return r


def test_the_first_poll_after_a_start_reaches_poll_days_inicio(conn, tmp_path):
    from dataclasses import replace
    cfg = replace(make_cfg(tmp_path), portals=("vendtef",), poll_days_inicio=7)
    vp = _DiasVistos()
    r = _runner_de_leitura(conn, cfg, vp)
    r.ingest_cycle()
    assert len(vp.dias) == 7
    vp.dias.clear()
    r.ingest_cycle()
    assert len(vp.dias) == 2          # then back to poll_days


def test_a_failed_first_poll_keeps_the_long_look_for_the_next_cycle(conn, tmp_path):
    from dataclasses import replace
    cfg = replace(make_cfg(tmp_path), portals=("vendtef",), poll_days_inicio=7)
    hoje = datetime.now().date()
    vp = _DiasVistos(falhar_em=(hoje - timedelta(days=3)).isoformat())
    r = _runner_de_leitura(conn, cfg, vp)
    with pytest.raises(TimeoutError):
        r.ingest_cycle()
    vp.dias.clear()
    r.ingest_cycle()
    assert len(vp.dias) == 7


def test_unset_poll_days_inicio_changes_nothing(conn, tmp_path):
    from dataclasses import replace
    cfg = replace(make_cfg(tmp_path), portals=("vendtef",))
    assert cfg.poll_days_inicio == 0
    vp = _DiasVistos()
    _runner_de_leitura(conn, cfg, vp).ingest_cycle()
    assert len(vp.dias) == 2


def test_an_explicit_day_never_counts_as_the_first_look(conn, tmp_path):
    """`washfiscal ingest --date` polls one day; the daemon's long look must
    still happen on its own first cycle."""
    from dataclasses import replace
    cfg = replace(make_cfg(tmp_path), portals=("vendtef",), poll_days_inicio=7)
    vp = _DiasVistos()
    r = _runner_de_leitura(conn, cfg, vp)
    r.ingest_cycle(["2026-11-01"])
    vp.dias.clear()
    r.ingest_cycle()
    assert len(vp.dias) == 7
