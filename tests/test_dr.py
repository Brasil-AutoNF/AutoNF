"""Disaster recovery (core/dr.py) and the machine-role guard (core/role.py).

The money rules under test: state rebuilt from SEFIN + VendPago must
link every already-declared cent to its recovered invoice (the must-NOT-emit
case), leave genuinely undeclared money selectable (the must-emit case), and
refuse the all-clear when an invoice matches nothing. The role guard is
CONTRACT §4.1's teeth: a standby machine cannot run emitting services without
an explicit, checked takeover.
"""
from __future__ import annotations

import base64
import gzip
import json
import socket
import threading
from dataclasses import replace

import pytest

from washfiscal.core import db, dr, ledger, role, wallet
from washfiscal.core.emission import Emitter
from washfiscal.fiscal.dps import make_dps_id

from .test_core import DAY, FakeSefin, FakeSerpro, make_cfg, wash

CHAVE_PREFIX = "3205309221234567800019500000000000"


def chave(numero: int) -> str:
    return f"{CHAVE_PREFIX}{numero:02d}26070000000000"


def nfse_xml(cfg, numero: int, descricao: str, valor: str = "17.90",
             d_compet: str = DAY, cpf: str | None = None,
             nome: str | None = None) -> bytes:
    dps_id = make_dps_id(cfg.cod_municipio, cfg.cnpj, cfg.serie_dps, numero)
    toma = (f"<toma><CPF>{cpf}</CPF><xNome>{nome}</xNome></toma>"
            if cpf else "")
    return (
        f'<NFSe versao="1.01" xmlns="http://www.sped.fazenda.gov.br/nfse">'
        f'<infNFSe Id="NFS{chave(numero)}"><nNFSe>{numero}</nNFSe>'
        f'<dhProc>{d_compet}T12:00:00-03:00</dhProc>'
        f'<DPS versao="1.01"><infDPS Id="{dps_id}">'
        f'<tpAmb>2</tpAmb><dhEmi>{d_compet}T10:30:00-03:00</dhEmi>'
        f'<serie>{cfg.serie_dps}</serie><nDPS>{numero}</nDPS>'
        f'<dCompet>{d_compet}</dCompet>{toma}'
        f'<serv><cServ><xDescServ>{descricao}</xDescServ></cServ></serv>'
        f'<valores><vServPrest><vServ>{valor}</vServ></vServPrest></valores>'
        f'</infDPS></DPS></infNFSe></NFSe>'
    ).encode()


class SefinArchive:
    """A SEFIN that remembers which DPS ids it authorized."""

    def __init__(self):
        self.docs: dict[str, tuple[str, bytes]] = {}

    def add(self, cfg, numero: int, descricao: str, **kw):
        dps_id = make_dps_id(cfg.cod_municipio, cfg.cnpj, cfg.serie_dps, numero)
        self.docs[dps_id] = (chave(numero), nfse_xml(cfg, numero, descricao, **kw))

    def get_dps(self, dps_id: str):
        if dps_id not in self.docs:
            return 404, {"erro": "nao encontrado"}
        ch, xml = self.docs[dps_id]
        return 200, {
            "chaveAcesso": ch,
            "nfseXmlGZipB64": base64.b64encode(gzip.compress(xml)).decode(),
        }

    def get_nfse(self, chave_acesso: str):  # pragma: no cover — b64 in get_dps
        for ch, xml in self.docs.values():
            if ch == chave_acesso:
                return 200, {"nfseXmlGZipB64":
                             base64.b64encode(gzip.compress(xml)).decode()}
        return 404, {}


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "test.db")


@pytest.fixture
def cfg(tmp_path):
    return make_cfg(tmp_path)


@pytest.fixture
def emitter(cfg, conn, throwaway_cert):
    return Emitter(cfg, conn, throwaway_cert, FakeSefin(), serpro=FakeSerpro())


def recover(cfg, conn, sefin, gap_limit=5):
    walk = dr.walk_sefin(cfg, sefin, conn, gap_limit=gap_limit)
    recovered = walk.pop("recovered")
    stats = dr.store_recovered(cfg, conn, recovered)
    return walk, recovered, stats


# --- the SEFIN walk ------------------------------------------------------

def test_walk_recovers_all_and_moves_the_sequence_past_them(cfg, conn):
    sefin = SefinArchive()
    for n in (1, 2, 3):
        sefin.add(cfg, n, f"Lavagem em {DAY}")
    walk, recovered, stats = recover(cfg, conn, sefin)

    assert [r.numero for r in recovered] == [1, 2, 3]
    assert stats == {"new": 3, "already": 0, "settled": 0, "next_dps_number": 4}
    rows = conn.execute(
        "SELECT n_dps, status, chave_acesso, kind FROM invoices ORDER BY n_dps"
    ).fetchall()
    assert [(r["n_dps"], r["status"], r["kind"]) for r in rows] == [
        (1, "emitted", "wash"), (2, "emitted", "wash"), (3, "emitted", "wash")]
    assert rows[0]["chave_acesso"] == chave(1)
    # The next emission cannot collide with anything SEFIN already holds.
    assert db.next_dps_number(conn, cfg.ambiente, cfg.serie_dps) == 4


def test_walk_survives_gaps_and_flags_phantom_emitted_rows(cfg, conn):
    sefin = SefinArchive()
    sefin.add(cfg, 1, f"Lavagem em {DAY}")
    sefin.add(cfg, 3, f"Lavagem em {DAY}")  # nº 2 was rejected and burned
    conn.execute(
        "INSERT INTO invoices (ambiente, serie, n_dps, dps_id, kind, descricao,"
        " total_cents, status) VALUES (?, '1', 2, ?, 'wash', 'x', 1790, "
        "'rejected')",
        (cfg.ambiente, make_dps_id(cfg.cod_municipio, cfg.cnpj, "1", 2)))
    conn.execute(
        "INSERT INTO invoices (ambiente, serie, n_dps, dps_id, kind, descricao,"
        " total_cents, status, chave_acesso) VALUES (?, '1', 9, ?, 'wash', 'x',"
        " 1790, 'emitted', 'CHAVEFANTASMA')",
        (cfg.ambiente, make_dps_id(cfg.cod_municipio, cfg.cnpj, "1", 9)))
    conn.commit()

    walk, recovered, _ = recover(cfg, conn, sefin)
    assert [r.numero for r in recovered] == [1, 3]
    # The DB claims nº 9 was emitted; SEFIN has never heard of it.
    assert walk["db_emitted_not_at_sefin"] == [9]


def test_stale_pending_row_is_settled_against_sefin(cfg, conn):
    sefin = SefinArchive()
    sefin.add(cfg, 1, f"Lavagem em {DAY}")
    conn.execute(
        "INSERT INTO invoices (ambiente, serie, n_dps, dps_id, kind, descricao,"
        " total_cents, status) VALUES (?, '1', 1, ?, 'wash', 'x', 1790, "
        "'pending')",
        (cfg.ambiente, make_dps_id(cfg.cod_municipio, cfg.cnpj, "1", 1)))
    conn.commit()
    _, _, stats = recover(cfg, conn, sefin)
    assert stats["settled"] == 1
    row = conn.execute("SELECT status, chave_acesso FROM invoices").fetchone()
    assert (row["status"], row["chave_acesso"]) == ("emitted", chave(1))


# --- matching: the must-NOT-emit and must-emit cases ---------------------

def test_recovered_wash_invoice_blocks_reemission(cfg, conn):
    """THE point of dr-rebuild: money SEFIN already saw must never re-emit."""
    sefin = SefinArchive()
    sefin.add(cfg, 1, f"Lavagem em {DAY}")
    ledger.record(conn, wash(id_=1), excluded=False)
    conn.commit()

    recover(cfg, conn, sefin)
    stats = dr.match_recovered(cfg, conn)

    assert stats["wash_linked"] == 1 and not stats["unmatched"]
    assert ledger.pending_emission(conn) == []  # the daemon finds nothing


def test_unmatched_money_stays_selectable(cfg, conn):
    """Two sales, one invoice at SEFIN: exactly one wash still owes a nota."""
    sefin = SefinArchive()
    sefin.add(cfg, 1, f"Lavagem em {DAY}")
    ledger.record(conn, wash(id_=1, auth="A1"), excluded=False)
    ledger.record(conn, wash(id_=2, auth="A2"), excluded=False)
    conn.commit()

    recover(cfg, conn, sefin)
    stats = dr.match_recovered(cfg, conn)

    assert stats["wash_linked"] == 1 and not stats["unmatched"]
    assert len(ledger.pending_emission(conn)) == 1


def test_identified_invoice_prefers_the_document_owner(cfg, conn):
    sefin = SefinArchive()
    sefin.add(cfg, 1, f"Lavagem em {DAY}", cpf="19990397007",
              nome="NOME LEGAL DA PESSOA")
    ledger.record(conn, wash(id_=1, customer="Outro Cliente"), excluded=False)
    ledger.record(conn, wash(
        id_=2, customer="Fulano - Nº Cartão: 19990397007 - Matrícula: "),
        excluded=False)
    conn.commit()

    recover(cfg, conn, sefin)
    dr.match_recovered(cfg, conn)
    linked = conn.execute(
        "SELECT dedup_key FROM transactions WHERE invoice_id IS NOT NULL"
    ).fetchone()
    assert linked["dedup_key"] == "vendtef:2"


def test_unmatched_invoice_is_reported_not_swallowed(cfg, conn):
    sefin = SefinArchive()
    sefin.add(cfg, 1, f"Lavagem em {DAY}")  # no money row anywhere
    recover(cfg, conn, sefin)
    stats = dr.match_recovered(cfg, conn)
    assert stats["wash_linked"] == 0
    assert [u["n_dps"] for u in stats["unmatched"]] == [1]






def test_todays_refetched_event_is_linked_rather_than_synthesised(cfg, conn):
    sefin = SefinArchive()
    sefin.add(cfg, 1, f"Credito pre-pago em {DAY}", valor="100.00")
    from washfiscal.ingest.models import normalize_recharge
    ev = normalize_recharge({
        "id": 7, "preco": 10000, "cashback": 0, "bandeira": "Pix",
        "tipo_cartao": "Pix", "rede": "Stone", "tef_nome": "TOTEM",
        "usuario": "Maria", "data": "07/07/2026", "hora": "09:00:00",
    }, "America/Sao_Paulo")
    assert ev is not None
    ledger.record_recharge_event(conn, ev)
    conn.commit()

    recover(cfg, conn, sefin)
    stats = dr.match_recovered(cfg, conn)
    assert stats["recharge_event_linked"] == 1
    # recharge_cycle's selector must not pick it up again.
    assert ledger.pending_recharge_invoices(conn) == []


def test_legal_names_are_cached_but_bindings_are_not_invented(cfg, conn):
    sefin = SefinArchive()
    sefin.add(cfg, 1, f"Lavagem em {DAY}", cpf="19990397007",
              nome="NOME LEGAL DA PESSOA")
    _, recovered, _ = recover(cfg, conn, sefin)
    report = dr.restore_legal_names(conn, recovered)

    assert report["legal_names_cached"] == 1
    assert wallet.legal_name(conn, "19990397007") == "NOME LEGAL DA PESSOA"
    # No binding is invented: the identity is NOT tomador-eligible until the
    # registry sync or the operator re-binds it (§4.4).
    assert wallet.tomador_client_by_documento(conn, "19990397007") is None
    assert report["tomador_docs_without_binding"] == ["199…07"]


def test_classify_kind_handles_retired_wordings(cfg):
    assert dr.classify_kind(cfg, f"Lavagem em {DAY}") == "wash"
    assert dr.classify_kind(cfg, f"Credito pre-pago em {DAY}") == "recharge"
    assert dr.classify_kind(
        cfg, "Servicos de lavagem e secagem realizados por maquinas em "
             "lavanderia de autosservico em 2026-07-07 - Fulano (MOCKUP)"
    ) == "wash"
    assert dr.classify_kind(
        cfg, "Servico de lavanderia - recarga de creditos 2026-07-01"
    ) == "recharge"


# --- the machine-role guard (§4.1) ---------------------------------------

def test_standby_refuses_guarded_commands(cfg):
    standby = replace(cfg, role="standby")
    with pytest.raises(SystemExit, match="standby"):
        role.require_allowed(standby, "daemon")
    role.require_allowed(standby, "status")   # read-only: always fine
    role.require_allowed(standby, "saldo")    # a worklist, never an emission
    role.require_allowed(cfg, "daemon")       # production: always fine


# --- the produção cutover guard (§3) -------------------------------------

def test_producao_without_a_cutover_date_refuses_to_emit(cfg):
    """Unset EMIT_SINCE does not relax the cutover, it deletes it: every path
    that enforces it is written `if emit_since and ...`."""
    live = replace(cfg, ambiente="producao", emit_since=None)
    with pytest.raises(SystemExit, match="WASHFISCAL_EMIT_SINCE"):
        role.require_cutover(live, "daemon")


def test_producao_with_a_cutover_date_is_allowed(cfg):
    live = replace(cfg, ambiente="producao", emit_since="2026-07-13")
    role.require_cutover(live, "daemon")


def test_homologacao_needs_no_cutover_date(cfg):
    # Homologação notas are legally void, and a fresh client bringing the
    # system up must not have to invent a date before they can test.
    role.require_cutover(replace(cfg, ambiente="homologacao", emit_since=None),
                         "daemon")


def test_the_cutover_guard_leaves_the_diagnostic_commands_alone(cfg):
    """A refusal must not also remove the tools for understanding it."""
    live = replace(cfg, ambiente="producao", emit_since=None)
    for command in ("status", "audit", "portal-serve", "ingest", "resolve",
                    "saldo", "nome", "bind"):
        role.require_cutover(live, command)










def test_takeover_lifecycle(cfg):
    standby = replace(cfg, role="standby", production_host="127.0.0.1:1")
    info = role.start_takeover(standby, "box flooded")
    assert info["reason"] == "box flooded"
    role.require_allowed(standby, "daemon")   # now allowed
    assert role.end_takeover(standby) is True
    with pytest.raises(SystemExit):
        role.require_allowed(standby, "daemon")


def test_takeover_refused_while_production_answers(cfg):
    server = socket.create_server(("127.0.0.1", 0))
    port = server.getsockname()[1]
    accepting = threading.Thread(target=server.accept, daemon=True)
    accepting.start()
    try:
        standby = replace(cfg, role="standby",
                          production_host=f"127.0.0.1:{port}")
        with pytest.raises(SystemExit, match="still.*reachable|REFUSED"):
            role.start_takeover(standby, "oops")
        # --force is the operator overriding the probe on purpose.
        assert role.start_takeover(standby, "disk gone", force=True)["forced"]
    finally:
        server.close()


def test_takeover_never_on_production(cfg):
    with pytest.raises(SystemExit, match="production"):
        role.start_takeover(cfg, "confused operator")


def test_takeover_marker_is_json(cfg, tmp_path):
    standby = replace(cfg, role="standby")
    role.start_takeover(standby, "test")
    on_disk = json.loads(role.takeover_path(standby).read_text(encoding="utf-8"))
    assert on_disk["reason"] == "test"
    assert role.takeover_info(standby) == on_disk


# --- the daily registry refresh survived the Stone removal ------------------

def test_the_registry_still_refreshes_daily_without_the_reconciliation():
    """It lived inside `maybe_recon` until 2026-08-18. Removing the Stone
    reconciliation (§4.6) would have left `sync_registry` running only at
    startup: a client registering in the morning stays unbound until the next
    restart and their nota goes out sem tomador informado, and the wallet
    detector goes quiet because it only recomputes when a new sweep lands and
    sweeps come from this sync."""
    from washfiscal.core import runner as runner_module
    import inspect

    fonte = inspect.getsource(runner_module.Runner.loop)
    assert '"registry"' in fonte, "the daily sync is not a cycle phase"
    assert hasattr(runner_module.Runner, "maybe_sync_registry")
    assert runner_module.SYNC_HOUR == 5


def test_the_daily_sync_runs_once_per_day_after_the_hour(monkeypatch, tmp_path):
    """Once per date, not once per cycle: `poll_interval` is 30 s and the sync
    is an authenticated ERP round trip."""
    import datetime as _dt
    from washfiscal.core import runner as runner_module

    chamadas = []

    class R:
        _registry_day = None
        sync_registry = lambda self: chamadas.append(1)
        maybe_sync_registry = runner_module.Runner.maybe_sync_registry

    def at(hour, day=8):
        moment = _dt.datetime(2026, 7, day, hour, 0, 0)

        class Frozen(_dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return moment
        monkeypatch.setattr(runner_module, "datetime", Frozen)

    r = R()
    at(runner_module.SYNC_HOUR - 1)
    r.maybe_sync_registry()
    assert chamadas == []                    # too early

    at(runner_module.SYNC_HOUR + 1)
    r.maybe_sync_registry()
    r.maybe_sync_registry()
    assert len(chamadas) == 1                # once, not per cycle

    at(runner_module.SYNC_HOUR + 1, day=9)
    r.maybe_sync_registry()
    assert len(chamadas) == 2                # and again the next day
