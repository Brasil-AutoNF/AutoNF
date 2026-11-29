"""DPS ids are unique per ambiente, not globally.

The 45-char DPS id is DPS + município + CNPJ + série + número — it carries no
ambiente. Produção restarts its número sequence at 1 (CONTRACT §3), so it
necessarily re-mints ids homologação already used. Those are distinct documents
in distinct SEFIN registries and must both be storable; within one ambiente the
id must still block double-emission (CONTRACT §4.2/§4.3).
"""
from __future__ import annotations

import sqlite3

import pytest

from washfiscal.core import db, ledger
from washfiscal.core.emission import Emitter

from .test_core import FakeSefin, make_cfg, wash

from dataclasses import replace


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "test.db")


def emit_one(cfg, conn, cert, id_, sefin) -> sqlite3.Row:
    """Record a wash and emit it under cfg's ambiente; return the invoice row."""
    emitter = Emitter(cfg, conn, cert, sefin)
    ledger.record(conn, wash(id_=id_), excluded=False)
    row = ledger.pending_emission(conn)[0]
    invoice_id = emitter.emit_wash(row)
    return conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()


def legacy_homologacao_doc(conn, tmp_path, dps_id: str, n_dps: int) -> sqlite3.Row:
    """A homologação document as real databases still hold it — the box carries
    homologação nº 1–80 from before the produção cutover.

    Inserted rather than emitted on purpose: since §4.2c no deployment mints a
    homologação document, so emitting is no longer a way to build the fixture
    these two invariants are about. The rows themselves did not stop existing.
    """
    conn.execute(
        "INSERT INTO invoices (ambiente, serie, n_dps, dps_id, kind, descricao, "
        "total_cents, status) VALUES ('homologacao', '1', ?, ?, 'wash', 'd', "
        "1790, 'emitted')",
        (n_dps, dps_id),
    )
    conn.commit()
    arquivo = tmp_path / "dps" / "homologacao" / f"{dps_id}.xml"
    arquivo.parent.mkdir(parents=True, exist_ok=True)
    arquivo.write_bytes(b"<DPS><tpAmb>2</tpAmb></DPS>")
    return conn.execute(
        "SELECT * FROM invoices WHERE ambiente = 'homologacao' AND dps_id = ?",
        (dps_id,)).fetchone()


def test_producao_may_mint_a_dps_id_homologacao_already_used(tmp_path, conn, throwaway_cert):
    """The regression: produção's número 1 collides with homologação's número 1."""
    producao = make_cfg(tmp_path, ambiente="producao")
    p = emit_one(producao, conn, throwaway_cert, 2, FakeSefin())
    h = legacy_homologacao_doc(conn, tmp_path, p["dps_id"], p["n_dps"])

    # Same id (sequences restart per ambiente), different documents — storing
    # both is precisely what UNIQUE (ambiente, dps_id) has to keep allowing.
    assert h["n_dps"] == p["n_dps"] == 1
    assert h["dps_id"] == p["dps_id"]
    assert (h["ambiente"], p["ambiente"]) == ("homologacao", "producao")
    assert h["status"] == p["status"] == "emitted"


def test_same_dps_id_twice_in_one_ambiente_is_still_rejected(conn):
    """The must-NOT case: the id remains the anti-double-emission key."""
    args = ("producao", "1", 7, "DPS" + "7" * 42, "wash", "d", 1790, "emitted")
    cols = ("ambiente, serie, n_dps, dps_id, kind, descricao, total_cents, status")
    conn.execute(f"INSERT INTO invoices ({cols}) VALUES (?,?,?,?,?,?,?,?)", args)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(f"INSERT INTO invoices ({cols}) VALUES (?,?,?,?,?,?,?,?)", args)


def test_signed_xml_archive_is_partitioned_by_ambiente(tmp_path, conn, throwaway_cert):
    """Each ambiente keeps its own signed XML: same id must not overwrite.

    The two documents share a dps_id, so a flat archive would have let one
    overwrite the other and `resolve_pending` would retransmit the survivor to
    the wrong SEFIN. Partitioning is what keeps both readable, and it still has
    to hold for the homologação files already on disk (§4.2c stops new ones,
    it does not delete the old).
    """
    producao = make_cfg(tmp_path, ambiente="producao")
    p = emit_one(producao, conn, throwaway_cert, 2, FakeSefin())
    h = legacy_homologacao_doc(conn, tmp_path, p["dps_id"], p["n_dps"])
    assert h["dps_id"] == p["dps_id"]

    h_xml = (tmp_path / "dps" / "homologacao" / f"{h['dps_id']}.xml").read_bytes()
    p_xml = (tmp_path / "dps" / "producao" / f"{p['dps_id']}.xml").read_bytes()
    assert b"<tpAmb>2</tpAmb>" in h_xml
    assert b"<tpAmb>1</tpAmb>" in p_xml


def test_legacy_flat_archive_of_other_ambiente_is_never_retransmitted(
    tmp_path, conn, throwaway_cert
):
    """A flat pre-migration archive file is only reusable if it really is this
    ambiente's document — retransmitting the other one would push a homologação
    XML to the produção SEFIN (CONTRACT §3)."""
    cfg = replace(make_cfg(tmp_path), ambiente="producao")
    sefin = FakeSefin()
    emitter = Emitter(cfg, conn, throwaway_cert, sefin)
    dps_id = "DPS" + "1" * 42

    # A leftover flat file holding a HOMOLOGAÇÃO document (tpAmb=2).
    (tmp_path / "dps" / f"{dps_id}.xml").write_bytes(b"<DPS><tpAmb>2</tpAmb></DPS>")
    assert emitter._archived_dps_xml(dps_id) is None

    # The same flat file holding this ambiente's document is usable.
    (tmp_path / "dps" / f"{dps_id}.xml").write_bytes(b"<DPS><tpAmb>1</tpAmb></DPS>")
    assert emitter._archived_dps_xml(dps_id) == b"<DPS><tpAmb>1</tpAmb></DPS>"

    # The ambiente's own archive always wins over the flat file.
    (tmp_path / "dps" / "producao" / f"{dps_id}.xml").write_bytes(b"<DPS><tpAmb>1</tpAmb>!</DPS>")
    assert emitter._archived_dps_xml(dps_id) == b"<DPS><tpAmb>1</tpAmb>!</DPS>"


# -- migration off the original global-UNIQUE schema --------------------------

_LEGACY_INVOICES = """
CREATE TABLE invoices (
  id             INTEGER PRIMARY KEY,
  ambiente       TEXT NOT NULL,
  serie          TEXT NOT NULL,
  n_dps          INTEGER NOT NULL,
  dps_id         TEXT NOT NULL UNIQUE,
  kind           TEXT NOT NULL,
  tomador_nome   TEXT,
  tomador_cpf    TEXT,
  descricao      TEXT NOT NULL,
  total_cents    INTEGER NOT NULL,
  status         TEXT NOT NULL,
  chave_acesso   TEXT UNIQUE,
  sefin_response TEXT,
  created_at     TEXT NOT NULL DEFAULT (datetime('now')),
  emitted_at     TEXT
);
"""


def legacy_db(path) -> None:
    """A database as the production box had it: invoices.dps_id UNIQUE globally,
    homologação holding número 18 and a transaction linked to that invoice."""
    conn = db.connect(path)
    conn.executescript("DROP TABLE invoices;" + _LEGACY_INVOICES)
    conn.execute(
        "INSERT INTO invoices (id, ambiente, serie, n_dps, dps_id, kind, descricao, "
        "total_cents, status, chave_acesso) VALUES "
        "(1, 'homologacao', '1', 18, 'DPS-18', 'wash', 'Lavagem', 1790, 'emitted', 'CH18')"
    )
    conn.execute(
        "INSERT INTO transactions (dedup_key, system, id_transacao, day, amount_cents, "
        "raw, invoice_id) VALUES ('vendtef:1', 'vendtef', 1, '2026-07-12', 1790, '{}', 1)"
    )
    conn.commit()
    conn.close()


def test_migration_rescopes_unique_and_preserves_rows(tmp_path):
    path = tmp_path / "legacy.db"
    legacy_db(path)

    conn = db.connect(path)  # runs _migrate

    kept = conn.execute("SELECT * FROM invoices WHERE id = 1").fetchone()
    assert (kept["ambiente"], kept["n_dps"], kept["dps_id"]) == ("homologacao", 18, "DPS-18")
    assert (kept["status"], kept["chave_acesso"]) == ("emitted", "CH18")
    assert conn.execute("SELECT invoice_id FROM transactions").fetchone()[0] == 1
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1

    # What was wedging produção now works...
    conn.execute(
        "INSERT INTO invoices (ambiente, serie, n_dps, dps_id, kind, descricao, "
        "total_cents, status) VALUES "
        "('producao', '1', 18, 'DPS-18', 'wash', 'Lavagem', 1790, 'pending')"
    )
    # ...while a repeat within one ambiente is still refused.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO invoices (ambiente, serie, n_dps, dps_id, kind, descricao, "
            "total_cents, status) VALUES "
            "('producao', '1', 18, 'DPS-18', 'wash', 'Lavagem', 1790, 'pending')"
        )


def test_migration_drops_unique_name_norm_keeping_every_client_row(tmp_path):
    """Re-keying clients on the document (§4.4): the UNIQUE(name_norm) that
    merged two people goes away, and nothing else about the rows changes."""
    path = tmp_path / "legacy.db"
    conn = db.connect(path)
    conn.execute("DROP INDEX idx_clients_name")
    conn.execute("CREATE UNIQUE INDEX idx_clients_name ON clients(name_norm)")
    conn.execute("INSERT INTO clients (name, name_norm, cpf, source) VALUES "
                 "('Adriano', 'adriano', '00064206483', 'vendpago_registry')")
    conn.commit()
    assert db._name_index_is_unique(conn)
    conn.close()

    migrated = db.connect(path)  # runs _migrate
    assert not db._name_index_is_unique(migrated)
    kept = migrated.execute("SELECT * FROM clients").fetchall()
    assert len(kept) == 1
    assert (kept[0]["name"], kept[0]["cpf"]) == ("Adriano", "00064206483")

    # The second Adriano can now exist, which is the whole point.
    migrated.execute("INSERT INTO clients (name, name_norm, cpf, source) VALUES "
                     "('adriano', 'adriano', '09230172081', 'vendpago_registry')")
    migrated.commit()

    db.connect(path).close()  # idempotent: a later connect must not re-drop
    again = db.connect(path)
    assert not db._name_index_is_unique(again)
    assert again.execute("SELECT COUNT(*) FROM clients").fetchone()[0] == 2
    assert (shape_indexes(again) == shape_indexes(db.connect(tmp_path / "fresh.db")))


def shape_indexes(conn):
    return sorted(
        (i["name"], bool(i["unique"]),
         tuple(r["name"] for r in conn.execute(f'PRAGMA index_info("{i["name"]}")')))
        for i in conn.execute("PRAGMA index_list(clients)"))


def test_migration_is_idempotent_and_matches_a_fresh_schema(tmp_path):
    path = tmp_path / "legacy.db"
    legacy_db(path)
    db.connect(path).close()
    migrated = db.connect(path)  # second connect must not rebuild again
    fresh = db.connect(tmp_path / "fresh.db")

    def shape(conn):
        cols = [tuple(r)[1:] for r in conn.execute("PRAGMA table_info(invoices)")]
        uniq = sorted(
            tuple(r["name"] for r in conn.execute(f'PRAGMA index_info("{i["name"]}")'))
            for i in conn.execute("PRAGMA index_list(invoices)") if i["unique"]
        )
        return cols, uniq

    assert shape(migrated) == shape(fresh)
    assert ("ambiente", "dps_id") in shape(migrated)[1]
    assert not db._dps_unique_is_global(migrated)
