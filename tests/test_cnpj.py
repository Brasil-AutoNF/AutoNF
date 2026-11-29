"""Company (PJ) tomadores: the CNPJ path of the same rule.

Five companies are registered on the VendPago portal today (Metalurgica, Concreta,
Ferragens, Expresso, Horizonte Azul) — they type their CNPJ where a person
types a CPF. The
rule is unchanged (CONTRACT §4.4/§4.4b): the document binds only through an ID
(never a name), and only a Receita name may become `xNome`. What differs is the
name source — a company's razão social is public, so it is fetched free from
the Receita's open CNPJ base instead of the billed SERPRO API.
"""
from __future__ import annotations

import pytest

from washfiscal.core import db, ledger, wallet
from washfiscal.core.emission import Emitter
from washfiscal.ingest.clients import (RegistryUser, cnpj_is_valid,
                                       documento_from_customer)

from .test_core import FakeSefin, FakeSerpro, make_cfg, wash

CNPJ = "45333147000131"     # Metalurgica Exemplo, from the live registry
RAZAO = "METALURGICA EXEMPLO LTDA"


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "test.db")


class FakeReceita:
    """The public CNPJ base: no contract, no billing."""

    def __init__(self, names: dict[str, str] | None = None):
        self.names = names if names is not None else {CNPJ: RAZAO}
        self.calls: list[str] = []

    def nome(self, cnpj: str) -> str | None:
        self.calls.append(cnpj)
        return self.names.get(cnpj)


class DeadReceita:
    def nome(self, cnpj: str) -> str | None:
        return None


def emitter_for(tmp_path, conn, cert, receita=None) -> Emitter:
    # Produção, per §4.2c: a homologação emitter refuses before phase 1.
    return Emitter(make_cfg(tmp_path, ambiente="producao"), conn, cert,
                   FakeSefin(), serpro=FakeSerpro(),
                   receita=receita or FakeReceita())


def emit_company_wash(conn, emitter, customer="Metalurgica Exemplo") -> dict:
    """A company that logged in at the totem and paid by card."""
    wallet.upsert_client(conn, customer, cnpj=CNPJ, email="metalurgica@ex.com",
                         source="vendpago_registry")
    conn.commit()
    ledger.record(conn, wash(customer=customer, wallet_email="metalurgica@ex.com"),
                  excluded=False)
    invoice_id = emitter.emit_wash(ledger.pending_emission(conn)[0])
    return dict(conn.execute("SELECT * FROM invoices WHERE id = ?",
                             (invoice_id,)).fetchone())


def sent_xml(emitter) -> bytes:
    return emitter.sefin.sent[-1]


# -- the documents themselves -------------------------------------------------

def test_cnpj_checksum_accepts_the_real_ones_and_rejects_garbage():
    for cnpj in ("45333147000131", "08932880000146", "40723862000167",
                 "55118487000101"):  # the four registered companies
        assert cnpj_is_valid(cnpj)
    assert not cnpj_is_valid("45333147000132")  # one digit off
    assert not cnpj_is_valid("11111111111111")  # repeated
    assert not cnpj_is_valid("5994773800010")   # 13 digits
    assert not cnpj_is_valid("52998224725")     # a CPF is not a CNPJ


def test_a_totem_login_tells_cpf_and_cnpj_apart_by_length():
    cpf, cnpj = documento_from_customer("Wilson - Nº Cartão: 52998224725 - Matrícula: ")
    assert (cpf, cnpj) == ("52998224725", None)
    cpf, cnpj = documento_from_customer(f"Metalurgica - Nº Cartão: {CNPJ} - Matrícula: ")
    assert (cpf, cnpj) == (None, CNPJ)
    assert documento_from_customer("Metalurgica - Nº Cartão: 123") == (None, None)


def test_registry_row_reads_the_cnpj_from_the_card_column():
    """All four companies registered it there, not in matrícula."""
    user = RegistryUser(name="Metalurgica Exemplo", matricula=None,
                        card_number=CNPJ, upid="42")
    assert (user.cpf, user.cnpj) == (None, CNPJ)


# -- what reaches the invoice -------------------------------------------------

def test_company_invoice_carries_the_cnpj_and_the_razao_social(
        tmp_path, conn, throwaway_cert):
    emitter = emitter_for(tmp_path, conn, throwaway_cert)

    inv = emit_company_wash(conn, emitter)

    assert inv["tomador_cnpj"] == CNPJ
    assert inv["tomador_cpf"] is None
    assert inv["tomador_nome"] == RAZAO
    xml = sent_xml(emitter)
    assert f"<CNPJ>{CNPJ}</CNPJ>".encode() in xml
    assert f"<xNome>{RAZAO}</xNome>".encode() in xml
    assert b"<xNome>Metalurgica Exemplo</xNome>" not in xml  # never the nickname


def test_razao_social_is_cached_and_the_base_is_queried_once(
        tmp_path, conn, throwaway_cert):
    receita = FakeReceita()
    emitter = emitter_for(tmp_path, conn, throwaway_cert, receita=receita)

    emit_company_wash(conn, emitter)
    assert wallet.legal_name(conn, CNPJ) == RAZAO

    ledger.record(conn, wash(id_=2, auth="B2", customer="Metalurgica Exemplo",
                             wallet_email="metalurgica@ex.com"), excluded=False)
    emitter.emit_wash(ledger.pending_emission(conn)[0])

    assert receita.calls == [CNPJ]


def test_a_company_never_gets_a_cpf_and_a_person_never_gets_a_cnpj(
        tmp_path, conn, throwaway_cert):
    """The columns are exclusive: a CNPJ in tomador_cpf would be a broken NFS-e
    (and SEFIN would reject the document, E0207)."""
    emitter = emitter_for(tmp_path, conn, throwaway_cert)
    inv = emit_company_wash(conn, emitter)
    assert (inv["tomador_cpf"], inv["tomador_cnpj"]) == (None, CNPJ)
    assert b"<CPF>" not in sent_xml(emitter)

    wallet.bind_wallet(conn, "52998224725", email="j@ex.com", name="Wilson")
    ledger.record(conn, wash(id_=2, auth="B2", customer="Wilson",
                             wallet_email="j@ex.com"), excluded=False)
    invoice_id = emitter.emit_wash(ledger.pending_emission(conn)[0])
    pessoa = dict(conn.execute("SELECT * FROM invoices WHERE id = ?",
                               (invoice_id,)).fetchone())

    assert (pessoa["tomador_cpf"], pessoa["tomador_cnpj"]) == ("52998224725", None)
    assert b"<CNPJ>" not in sent_xml(emitter).split(b"<toma>")[1]


# -- the must-NOT cases -------------------------------------------------------

def test_company_without_a_razao_social_is_not_named(tmp_path, conn, throwaway_cert):
    """The base is down or the CNPJ is unknown: sem tomador informado, never the
    registry nickname ("Obras Construcoe" is what that field really holds)."""
    emitter = emitter_for(tmp_path, conn, throwaway_cert, receita=DeadReceita())

    inv = emit_company_wash(conn, emitter, customer="Obras Construcoe")

    assert (inv["tomador_cnpj"], inv["tomador_nome"]) == (None, None)
    assert inv["status"] == "emitted"  # the sale is still declared
    xml = sent_xml(emitter)
    assert b"<toma>" not in xml
    assert b"Obras Construcoe" not in xml


def test_unregistered_company_stays_anonymous_even_with_a_razao_social(
        tmp_path, conn, throwaway_cert):
    """§4.4 unchanged for PJ: a CNPJ only ever seen as a Stone Pix payer is not
    tomador-eligible, and a name does not promote it."""
    emitter = emitter_for(tmp_path, conn, throwaway_cert)
    wallet.client_by_documento(conn, CNPJ, "Metalurgica Exemplo")  # source stone_pix
    wallet.set_legal_name(conn, CNPJ, RAZAO, "receita")
    conn.commit()

    ledger.record(conn, wash(customer=f"Metalurgica - Nº Cartão: {CNPJ} - Matrícula: "),
                  excluded=False)
    invoice_id = emitter.emit_wash(ledger.pending_emission(conn)[0])
    inv = dict(conn.execute("SELECT * FROM invoices WHERE id = ?",
                            (invoice_id,)).fetchone())

    assert inv["tomador_cnpj"] is None
    assert b"<toma>" not in sent_xml(emitter)


def test_excluded_company_is_never_invoiced(tmp_path, conn, throwaway_cert):
    """The operator's own CNPJ washing towels is not a sale."""
    emitter = emitter_for(tmp_path, conn, throwaway_cert)
    wallet.bind_wallet(conn, CNPJ, email="casa@ex.com", name="Lavanderia",
                       excluded=True)
    conn.commit()

    ledger.record(conn, wash(customer=f"Aqua - Nº Cartão: {CNPJ} - Matrícula: "),
                  excluded=False)
    assert emitter.emit_wash(ledger.pending_emission(conn)[0]) is None
    assert emitter.sefin.sent == []


# -- the registry copy is a cache (§4.4) --------------------------------------
#
# Horizonte Azul washed twice on 2026-08-09 with their CNPJ sitting in
# `transactions.customer`, and both notas went out anonymous: our copy of the
# registry was ~14 h stale, so there was no row to bind to. VendPago knew them
# — they had logged in at that totem with that number.

HORIZONTE = "33311387000156"
HORIZONTE_RAZAO = "HORIZONTE AZUL CONSULTORIA LTDA"
TOTEM_ECHO = f"Horizonte Azul - Nº Cartão: {HORIZONTE} - Matrícula: "


def emit_totem_wash(conn, emitter, id_=1, auth="A1"):
    """A wash whose only identity is the document the client typed at the totem."""
    ledger.record(conn, wash(id_=id_, auth=auth, customer=TOTEM_ECHO), excluded=False)
    invoice_id = emitter.emit_wash(ledger.pending_emission(conn)[0])
    return dict(conn.execute("SELECT * FROM invoices WHERE id = ?",
                             (invoice_id,)).fetchone())


def registry_arrival(conn, source="vendpago_registry"):
    """What the daily sync would have done, had it run before the wash."""
    def sync():
        wallet.upsert_client(conn, "Horizonte Azul", cnpj=HORIZONTE,
                             wallet_user_id="796", source=source)
        conn.commit()
    return sync


def test_a_client_who_registered_since_the_last_sync_is_identified_now(
        tmp_path, conn, throwaway_cert):
    """The identifies-now case: refresh the cache, bind, name the company."""
    receita = FakeReceita({HORIZONTE: HORIZONTE_RAZAO})
    emitter = emitter_for(tmp_path, conn, throwaway_cert, receita=receita)
    calls = []
    sync = registry_arrival(conn)
    emitter.registry_refresh = lambda: (calls.append(1), sync())

    inv = emit_totem_wash(conn, emitter)

    assert inv["tomador_cnpj"] == HORIZONTE
    assert inv["tomador_nome"] == HORIZONTE_RAZAO
    assert calls == [1]
    xml = sent_xml(emitter)
    assert f"<CNPJ>{HORIZONTE}</CNPJ>".encode() in xml
    assert b"<xNome>Horizonte Azul</xNome>" not in xml  # never the nickname


def test_without_the_refresh_the_same_wash_goes_out_anonymous(
        tmp_path, conn, throwaway_cert):
    """What produção actually did on 2026-08-09 — the defect this closes."""
    emitter = emitter_for(tmp_path, conn, throwaway_cert,
                          receita=FakeReceita({HORIZONTE: HORIZONTE_RAZAO}))
    assert emitter.registry_refresh is None

    inv = emit_totem_wash(conn, emitter)

    assert (inv["tomador_cnpj"], inv["tomador_nome"]) == (None, None)
    assert inv["status"] == "emitted"


def test_a_document_the_registry_does_not_have_stays_anonymous(
        tmp_path, conn, throwaway_cert):
    """The must-NOT case: refreshing is a second look, not a new binding. A
    document nobody registered is still nobody, and the sale is still declared."""
    emitter = emitter_for(tmp_path, conn, throwaway_cert)
    emitter.registry_refresh = lambda: None  # sync ran; the client is not there

    inv = emit_totem_wash(conn, emitter)

    assert (inv["tomador_cnpj"], inv["tomador_nome"]) == (None, None)
    assert inv["status"] == "emitted"
    assert b"<toma>" not in sent_xml(emitter)


def test_the_refresh_cannot_promote_a_stone_pix_row(tmp_path, conn, throwaway_cert):
    """§4.4 is not relaxed by the second look: a bank payer document is still
    not tomador-eligible, however fresh the row is."""
    emitter = emitter_for(tmp_path, conn, throwaway_cert,
                          receita=FakeReceita({HORIZONTE: HORIZONTE_RAZAO}))
    emitter.registry_refresh = registry_arrival(conn, source="stone_pix")

    inv = emit_totem_wash(conn, emitter)

    assert inv["tomador_cnpj"] is None
    assert b"<toma>" not in sent_xml(emitter)


def test_an_unbindable_document_does_not_re_ask_the_erp_every_wash(
        tmp_path, conn, throwaway_cert):
    """Rate limit: newly registered clients bind on the first refresh, so only
    a document that is genuinely absent can repeat — and it must not."""
    emitter = emitter_for(tmp_path, conn, throwaway_cert)
    calls = []
    emitter.registry_refresh = lambda: calls.append(1)
    now = [1000.0]
    emitter._clock = lambda: now[0]

    emit_totem_wash(conn, emitter, id_=1, auth="A1")
    emit_totem_wash(conn, emitter, id_=2, auth="A2")
    assert calls == [1]

    now[0] += 301.0  # REGISTRY_REFRESH_INTERVAL has passed
    emit_totem_wash(conn, emitter, id_=3, auth="A3")
    assert calls == [1, 1]


def test_an_erp_outage_never_holds_up_the_nota(tmp_path, conn, throwaway_cert):
    """The money path does not depend on identifying anyone."""
    emitter = emitter_for(tmp_path, conn, throwaway_cert)

    def dead_erp():
        raise RuntimeError("VendPago login failed")

    emitter.registry_refresh = dead_erp

    inv = emit_totem_wash(conn, emitter)

    assert inv["status"] == "emitted"
    assert inv["total_cents"] == 1790
    assert inv["tomador_cnpj"] is None


def test_an_already_bound_client_never_triggers_a_refresh(
        tmp_path, conn, throwaway_cert):
    """The common path stays free: the ERP is only asked when we are holding a
    document we cannot place."""
    emitter = emitter_for(tmp_path, conn, throwaway_cert)
    calls = []
    emitter.registry_refresh = lambda: calls.append(1)

    emit_company_wash(conn, emitter)

    assert calls == []


def test_the_refresh_still_honours_an_excluded_identity(
        tmp_path, conn, throwaway_cert):
    """A refresh that turns up the operator's own CNPJ must not invoice it."""
    emitter = emitter_for(tmp_path, conn, throwaway_cert)

    def sync():
        wallet.bind_wallet(conn, HORIZONTE, email="casa@ex.com", name="Lavanderia",
                           excluded=True)
        conn.commit()

    emitter.registry_refresh = sync

    ledger.record(conn, wash(customer=TOTEM_ECHO), excluded=False)
    assert emitter.emit_wash(ledger.pending_emission(conn)[0]) is None
    assert emitter.sefin.sent == []


def test_company_appears_on_the_pending_worklist_as_cnpj(tmp_path, conn, throwaway_cert):
    emitter = emitter_for(tmp_path, conn, throwaway_cert, receita=DeadReceita())
    emit_company_wash(conn, emitter)

    pending = wallet.pending_legal_names(conn, "2026-07-01")

    assert [(r["documento"], r["tipo"], r["washes"]) for r in pending] == [
        (CNPJ, "CNPJ", 1)]
