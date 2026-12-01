"""SQLite schema and connection handling.

One database file holds the transaction ledger, invoices, the client
registry (name/matricula → CPF), the wallet pre-invoiced-credit accounts,
the DPS number sequence. All emission-critical
mutations happen inside explicit transactions so a crash can never
double-invoice (see docs/WashFiscal-architecture.md §3/§4b).
"""
from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

log = logging.getLogger(__name__)

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
-- The daemon writes constantly (ingest every poll, emission on every sale) and
-- the operator's CLI writes to the same file over `docker exec` (e.g. `nome
-- --set`). WAL lets them read concurrently, but a write landing mid-write would
-- fail instantly without this: wait for the other writer instead.
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS transactions (
  dedup_key      TEXT PRIMARY KEY,          -- "{system}:{id_transacao}"
  system         TEXT NOT NULL,             -- 'vendtef' | 'payblu'
  id_transacao   INTEGER NOT NULL,
  day            TEXT NOT NULL,             -- YYYY-MM-DD (sale date, local)
  paid_at        TEXT,                      -- ISO-8601 or NULL
  amount_cents   INTEGER NOT NULL,
  discount_cents INTEGER NOT NULL DEFAULT 0,
  payment_brand  TEXT,                      -- Pix / MASTERCARD / ... / Private Label
  payment_network TEXT,                     -- Stone | Private Label
  nsu            TEXT,
  authorization  TEXT,
  customer       TEXT,
  wallet_user_id    TEXT,
  wallet_user_name  TEXT,
  wallet_user_email TEXT,
  excluded       INTEGER NOT NULL DEFAULT 0,  -- self-use filter hit at ingest
  adopted        INTEGER NOT NULL DEFAULT 0,  -- first-run backlog: recorded, never emitted
  raw            TEXT NOT NULL,
  ingested_at    TEXT NOT NULL DEFAULT (datetime('now')),
  invoice_id     INTEGER REFERENCES invoices(id),
  -- Wallet washes covered by pre-invoiced credit emit no invoice:
  covered_cents  INTEGER NOT NULL DEFAULT 0,  -- part of amount covered by credit
  -- Declared last because ALTER TABLE appends (see the invoices comment).
  -- Which ambiente this deployment was in when the row was READ, which is not
  -- the same question as which ambiente it might be in later. A sale recorded
  -- in homologação is a functional cross-check and never a fiscal obligation
  -- (operator, 2026-08-24, §4.2c) — so this is stamped once, at ingest, and
  -- `pending_emission` refuses the row forever after. Inferring it at the
  -- cutover instead would mean asking, weeks later, which era a row belonged
  -- to, from a `day` that cannot answer it.
  ambiente       TEXT
);
CREATE INDEX IF NOT EXISTS idx_txn_day ON transactions(day);
CREATE INDEX IF NOT EXISTS idx_txn_uninvoiced
  ON transactions(day) WHERE invoice_id IS NULL AND excluded = 0 AND adopted = 0;

CREATE TABLE IF NOT EXISTS invoices (
  id             INTEGER PRIMARY KEY,
  ambiente       TEXT NOT NULL,             -- 'homologacao' | 'producao'
  serie          TEXT NOT NULL,
  n_dps          INTEGER NOT NULL,
  dps_id         TEXT NOT NULL,             -- 45-char id → idempotency probe GET /dps/{id}
  kind           TEXT NOT NULL,             -- 'wash' | 'recharge_remainder'
  tomador_nome   TEXT,
  tomador_cpf    TEXT,                      -- NULL = não identificado
  descricao      TEXT NOT NULL,
  total_cents    INTEGER NOT NULL,
  status         TEXT NOT NULL,             -- 'pending'|'emitted'|'rejected'|'unknown'
  chave_acesso   TEXT UNIQUE,
  sefin_response TEXT,
  created_at     TEXT NOT NULL DEFAULT (datetime('now')),
  emitted_at     TEXT,
  -- Declared last because ALTER TABLE appends: a migrated DB and a fresh one
  -- must have identical column order (test_migration_is_idempotent…).
  tomador_cnpj   TEXT,                      -- PJ tomador: cpf/cnpj are exclusive
  -- Whose sale produced this invoice. NOT a fiscal field: it never reaches the
  -- DPS. tomador_cpf/cnpj say who is ON the document; client_id says who bought
  -- it, which stays known even when the invoice goes out sem tomador informado
  -- for want of a legal name (§4.4b). The client portal needs exactly that to
  -- hand a registered client the recibo for their own anonymous nota (§4.7).
  client_id      INTEGER REFERENCES clients(id),
  -- The DPS id carries no ambiente (DPS+município+CNPJ+série+número), so the
  -- two ambientes mint identical ids for the same número. They are distinct
  -- documents in distinct SEFIN registries: uniqueness is per ambiente, and a
  -- global UNIQUE(dps_id) would wedge produção on every número homologação
  -- already spent. Within one ambiente it still blocks double-emission.
  UNIQUE (ambiente, dps_id)
);

CREATE TABLE IF NOT EXISTS clients (
  id           INTEGER PRIMARY KEY,
  name         TEXT NOT NULL,
  name_norm    TEXT NOT NULL,               -- casefolded, for matching report rows
  cpf          TEXT,                        -- from Matricula / Nº Cartão / Pix payer
  cnpj         TEXT,                        -- PJ clients register the CNPJ the same way
  email        TEXT,
  wallet_user_id TEXT,                      -- PayBlu user_pl when known
  source       TEXT NOT NULL,               -- 'vendpago_registry'|'stone_pix'|'manual'
  excluded     INTEGER NOT NULL DEFAULT 0,  -- admin/self-use: never invoice
  -- `name` is self-typed at VendPago registration and is NOT a legal name
  -- (a self-typed nickname like "Obras Construcoe" is typical). Only nome_legal may become
  -- the tomador's xNome; without it we emit sem tomador informado. For a CPF it
  -- comes from SERPRO (billed) or the operator; for a CNPJ the razão social is
  -- public data, so it is fetched free from the Receita's open CNPJ base.
  nome_legal      TEXT,
  nome_legal_fonte TEXT,                    -- 'serpro' | 'receita' | 'manual'
  nome_legal_at   TEXT,
  updated_at   TEXT NOT NULL DEFAULT (datetime('now'))
);
-- NOT unique: two different people really do register the same first name.
-- The registry has 785 users under 757 distinct normalized names, and while
-- this index was UNIQUE `upsert_client` merged each colliding pair into one
-- row and discarded the second person's CPF (27 of them). The identity key is
-- the DOCUMENT (idx_clients_cpf/cnpj below); the name is a fallback used only
-- when it names exactly one person. See wallet.upsert_client / find_client.
CREATE INDEX IF NOT EXISTS idx_clients_name ON clients(name_norm);
CREATE INDEX IF NOT EXISTS idx_clients_cpf ON clients(cpf);
CREATE INDEX IF NOT EXISTS idx_clients_cnpj ON clients(cnpj);

-- Pre-invoiced credit: money already declared via a recharge-remainder NFS-e.
CREATE TABLE IF NOT EXISTS wallet_credits (
  client_id     INTEGER PRIMARY KEY REFERENCES clients(id),
  balance_cents INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS wallet_movements (
  id          INTEGER PRIMARY KEY,
  client_id   INTEGER NOT NULL REFERENCES clients(id),
  delta_cents INTEGER NOT NULL,             -- +recharge remainder / -wash consumption
  kind        TEXT NOT NULL,                -- 'recharge_remainder' | 'wash_consume'
  ref         TEXT NOT NULL,                -- stone_key or dedup_key
  created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Wallet recharges observed live on the VendTEF totem report
-- (relatorioRecargasTotensGeral — today-only, its date filter is broken
-- server-side). Emission happens same-day from here. `stone_key` linked the
-- settlement row that arrived later; it is dormant since 2026-08-18 (§4.6) and
-- kept because schema changes are additive-only.
CREATE TABLE IF NOT EXISTS recharge_events (
  dedup_key      TEXT PRIMARY KEY,           -- "{paid_at}|{terminal}|{customer}|{cents}"
  day            TEXT NOT NULL,              -- YYYY-MM-DD (local)
  paid_at        TEXT,                       -- ISO-8601 or NULL
  amount_cents   INTEGER NOT NULL,           -- preco: what the client PAID
  cashback_cents INTEGER NOT NULL DEFAULT 0, -- bonus credit, never invoiced
  payment_brand  TEXT,                       -- bandeira
  card_type      TEXT,                       -- tipo_cartao: Crédito/Débito/...
  payment_network TEXT,                      -- rede: Stone
  terminal       TEXT,                       -- tef_nome
  customer       TEXT NOT NULL,              -- wallet ACCOUNT name (registry Nome)
  excluded       INTEGER NOT NULL DEFAULT 0, -- admin/self-use: never invoice
  invoice_id     INTEGER REFERENCES invoices(id),
  stone_key      TEXT REFERENCES stone_transactions(stone_key),
  raw            TEXT NOT NULL,
  ingested_at    TEXT NOT NULL DEFAULT (datetime('now')),
  -- Declared last because ALTER TABLE appends. Same rule and same reason as
  -- `transactions.ambiente`: recharges mint through the same `_emit`, so a
  -- guard on one table only is the §4.2c bug again in a new place.
  ambiente       TEXT
);
CREATE INDEX IF NOT EXISTS idx_recharge_events_day ON recharge_events(day);

-- HISTORICAL as of 2026-08-18: Stone conciliation imports, one row per Stone
-- transaction. Nothing writes this table any more, because the whole Stone
-- integration is gone (§4.6): VendPago sources its transactions from Stone's
-- own ERP API, so the two were never independent views of the money, and in 43
-- runs across 42 days the direct read never found a discrepancy the feed had
-- not already reported.
--
-- It is still READ, deliberately, by `ledger.nao_declarado`: 574 historical
-- rows remain, and an invoice from that era whose only money link is one of
-- them must not drop out of the query that answers "is it all declared?".
-- Kept also because schema changes are additive-only. Do not repurpose.
CREATE TABLE IF NOT EXISTS stone_transactions (
  stone_key       TEXT PRIMARY KEY,         -- 'card:{nsu}' | 'pix:{e2e/id}'
  source          TEXT NOT NULL,            -- 'card' | 'pix'
  reference_date  TEXT NOT NULL,            -- YYYY-MM-DD
  amount_cents    INTEGER NOT NULL,
  captured_at     TEXT,
  nsu             TEXT,
  authorization_code TEXT,
  card_number_trunc  TEXT,
  payer_name      TEXT,
  payer_document  TEXT,
  matched_dedup_key  TEXT REFERENCES transactions(dedup_key),
  classification  TEXT NOT NULL DEFAULT 'unknown',  -- 'wash'|'recharge'|'unknown'
  recharge_invoice_id INTEGER REFERENCES invoices(id),
  raw             TEXT NOT NULL,
  imported_at     TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_stone_date ON stone_transactions(reference_date);

-- HISTORICAL as of 2026-08-14: Pix conciliation file URLs the Stone webhook
-- once delivered. Nothing writes or reads this table any more — the receiver,
-- the download and the CSV importer were all removed with the Pix half (§4.6).
-- Kept because schema changes are additive-only and because it records what
-- Stone actually sent. Do not repurpose; do not read the columns as live
-- signals.
CREATE TABLE IF NOT EXISTS pix_files (
  reference_date TEXT PRIMARY KEY,           -- YYYY-MM-DD
  url            TEXT NOT NULL,              -- pre-signed CSV download URL
  payload        TEXT NOT NULL,              -- full webhook payload, for audit
  attempts       INTEGER NOT NULL DEFAULT 0, -- failed DOWNLOAD attempts only
  -- Failures AFTER the download (import/match/emit). Kept apart because the
  -- two are bounded for opposite reasons: a pre-signed URL really does expire,
  -- while our own emission failing is something to retry until it works. On
  -- 2026-07-13 they shared `attempts` and an emission bug spent the download
  -- budget, abandoning a whole day's settlement file in silence.
  process_attempts INTEGER NOT NULL DEFAULT 0,
  received_at    TEXT NOT NULL DEFAULT (datetime('now')),
  processed_at   TEXT
);

-- HISTORICAL as of 2026-08-18, with the table above: 43 runs from 2026-07-07
-- to 2026-08-17, of which 41 'ok' and 2 'attention' (both the Pix request
-- failing, which was already gone). Nothing writes or reads it now; it is the
-- evidence for the removal, which is why it is kept rather than dropped.
CREATE TABLE IF NOT EXISTS recon_runs (
  id                    INTEGER PRIMARY KEY,
  reference_date        TEXT NOT NULL,
  started_at            TEXT NOT NULL DEFAULT (datetime('now')),
  finished_at           TEXT,
  stone_total_cents     INTEGER,
  vendpago_total_cents  INTEGER,
  invoiced_total_cents  INTEGER,
  credited_total_cents  INTEGER,
  discrepancies         TEXT,               -- JSON list, human-reviewable
  status                TEXT NOT NULL DEFAULT 'running'  -- 'running'|'ok'|'attention'|'failed'
);

-- What the operator did to a nota AFTER we issued it, at the Emissor Nacional.
--
-- Cancelling and substituting are hand work by design (this system never does
-- either), and SEFIN does not report them back: measured 2026-07-29 against
-- produção, `GET /nfse/{chave}` returns a cancelled nota's original XML
-- unchanged, `/eventos` answers 405 to GET, and the DANFSe PDF carries no
-- marker. So the only record of a cancellation is the one kept here.
--
-- `invoices` is never touched by this — it stays exactly what SEFIN
-- authorized (§4.2). This table is what the operator asserts happened next.
-- The two tipos are NOT interchangeable in the money: a `cancelamento` undoes
-- the declaration, a `substituicao` moves it onto a nota we did not issue and
-- therefore leaves the declared total alone.
CREATE TABLE IF NOT EXISTS nota_eventos (
  id             INTEGER PRIMARY KEY,
  ambiente       TEXT NOT NULL,
  chave_acesso   TEXT NOT NULL,
  tipo           TEXT NOT NULL,      -- 'cancelamento' | 'substituicao'
  ocorrido_em    TEXT,               -- date the operator did it (may be unknown)
  motivo         TEXT,
  substituta     TEXT,               -- chave of the replacement, if substituída
  registrado_em  TEXT NOT NULL DEFAULT (datetime('now')),
  registrado_por TEXT
);
-- ONE event per nota, not one per tipo. Re-recording the same event is a no-op
-- rather than a second subtraction, and the two tipos are mutually exclusive
-- outcomes of one nota — a document is either void or replaced, never both.
--
-- Keying this by tipo as well let a single nota carry a `cancelamento` AND a
-- `substituicao`. That is not merely contradictory bookkeeping: the money query
-- joins invoices to this table, so the second row fanned the invoice out into
-- two, double-counting it in `autorizadas` by exactly the amount the
-- `cancelamento` subtracts — and the cancellation silently stopped moving the
-- net total, the one thing §4.9 exists to make checkable. Uniqueness on the
-- nota alone makes the state unreachable; `ledger.declared_totals` also
-- aggregates before joining, so the number survives a duplicate arriving by
-- any other route.
CREATE UNIQUE INDEX IF NOT EXISTS idx_nota_eventos_nota
  ON nota_eventos(ambiente, chave_acesso);

-- Daemon liveness signals, so a CLI in another process (`status` over
-- `docker exec`) can tell "nothing happened" from "we stopped being able to
-- look". Purely operational: nothing fiscal may ever be stored or decided
-- here, and losing this table must never change what gets emitted.
CREATE TABLE IF NOT EXISTS runtime_state (
  key        TEXT PRIMARY KEY,
  value      TEXT,
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS dps_sequence (
  ambiente    TEXT NOT NULL,
  serie       TEXT NOT NULL,
  last_number INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (ambiente, serie)
);

-- Wallet balances read off the registry listing we already fetch, so that a
-- recharge no feed reported stops being invisible (core/saldo.py, §4.6c).
-- DETECTION ONLY: nothing here may ever cause an emission, and no emission path
-- may read it. One row per sweep of the registry.
CREATE TABLE IF NOT EXISTS wallet_sweeps (
  id          INTEGER PRIMARY KEY,
  observed_at TEXT NOT NULL,             -- ISO local, when we read the listing
  wallets     INTEGER NOT NULL,          -- rows read
  alterados   INTEGER NOT NULL DEFAULT 0 -- rows whose numbers moved since last
);
CREATE INDEX IF NOT EXISTS idx_wallet_sweeps_at ON wallet_sweeps(observed_at);

-- Change-only: a wallet gets a row when its numbers MOVE, and is valued at
-- every later sweep by the last row at or before it. A full sweep is ~796
-- wallets of which ~49 are live, so storing every reading would grow this by
-- two orders of magnitude and say nothing extra.
CREATE TABLE IF NOT EXISTS wallet_snapshots (
  sweep_id       INTEGER NOT NULL REFERENCES wallet_sweeps(id),
  client_id      INTEGER NOT NULL REFERENCES clients(id),
  saldo_cents    INTEGER NOT NULL,
  cashback_cents INTEGER NOT NULL,
  PRIMARY KEY (client_id, sweep_id)
);

-- PayBlu is a SECOND wallet system, not another view of the one above, and the
-- balances live in their own table because they cannot share that one: its key
-- is (client_id, sweep_id), and one person legitimately holds a wallet in each
-- system with different balances. Keyed on PayBlu's own id — `uplid`, which is
-- NOT the VendTEF `upid` (a VendTEF upid asked of PayBlu answers HTTP 500) —
-- so the two series can never be confused for one another. `clients.payblu_uplid`
-- links a wallet to a person, by email, which is what PayBlu keys users on.
-- Same change-only discipline as wallet_snapshots, and the same rule from §4.6c:
-- detection only, no emission path may read this.
CREATE TABLE IF NOT EXISTS payblu_snapshots (
  sweep_id    INTEGER NOT NULL REFERENCES wallet_sweeps(id),
  uplid       TEXT NOT NULL,
  saldo_cents INTEGER NOT NULL,
  PRIMARY KEY (uplid, sweep_id)
);

-- The worklist: credit that entered a wallet we cannot account for. A question
-- for a human, never an instruction to the emitter. `resolucao` records what
-- the operator did about it (hand-issued the nota, or established it was a
-- manual credit) — the same shape as nota_eventos, and for the same reason.
CREATE TABLE IF NOT EXISTS alertas_saldo (
  id             INTEGER PRIMARY KEY,
  client_id      INTEGER NOT NULL REFERENCES clients(id),
  janela_inicio  TEXT NOT NULL,
  janela_fim     TEXT NOT NULL,
  saldo_antes_cents  INTEGER NOT NULL,
  saldo_depois_cents INTEGER NOT NULL,
  consumo_cents          INTEGER NOT NULL,
  recargas_vistas_cents  INTEGER NOT NULL,
  nao_explicado_cents    INTEGER NOT NULL,
  cashback_nao_explicado_cents INTEGER NOT NULL,
  classificacao  TEXT NOT NULL,
  criado_em      TEXT NOT NULL DEFAULT (datetime('now')),
  resolvido_em   TEXT,
  resolucao      TEXT,
  -- Kept strictly apart from resolvido_em/resolucao above. Those record what a
  -- HUMAN did about a finding; these record that the portal's own extrato
  -- accounted for it without one (a credit the owner added by hand — not a
  -- sale). Merging the two would make "nobody has looked at this" and "a
  -- machine decided nobody needs to" read identically, which is the confusion
  -- this whole module exists to end.
  explicado_em   TEXT,
  explicacao     TEXT,
  explicado_por  TEXT
);
-- §4.2d: holding sales after a stop / across a month (core/retomada.py).
CREATE TABLE IF NOT EXISTS batimento (
  id      INTEGER PRIMARY KEY CHECK (id = 1),
  ultimo  TEXT NOT NULL                     -- UTC, 'YYYY-MM-DD HH:MM:SS'
);
CREATE TABLE IF NOT EXISTS retomadas (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  parada_desde  TEXT,                       -- UTC; NULL = no heartbeat existed
  retomada_em   TEXT NOT NULL,              -- UTC
  liberada_em   TEXT,
  liberada_por  TEXT
);
CREATE TABLE IF NOT EXISTS retencao_decisoes (
  tabela        TEXT NOT NULL,
  dedup_key     TEXT NOT NULL,
  decisao       TEXT NOT NULL,              -- 'emitida_a_mao'
  decidido_por  TEXT NOT NULL,
  decidido_em   TEXT NOT NULL,
  PRIMARY KEY (tabela, dedup_key)
);
-- NOTE: the uniqueness index for alertas_saldo is created in `_migrate`, not
-- here. It covers `carteira`, a column added later — and SCHEMA runs BEFORE
-- `_migrate` on every connect, so an index naming it would fail on exactly the
-- databases the migration exists for. See _alertas_unique_por_carteira.
"""


def connect(db_path: Path | str, ambiente: str | None = None) -> sqlite3.Connection:
    """Open the ledger. `ambiente` is this deployment's, and is used only to
    backfill rows that predate the `ambiente` column (§4.2c) — pass it from
    every path that owns a Config. Left None it backfills nothing, which is
    what tooling and tests want."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    _migrate(conn, ambiente)
    return conn


def _migrate(conn: sqlite3.Connection, ambiente: str | None = None) -> None:
    """Additive migrations for columns created after the first release."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(clients)")}
    if "excluded" not in cols:
        # Admin/self-use accounts: never generate an invoice for them.
        conn.execute("ALTER TABLE clients ADD COLUMN excluded INTEGER NOT NULL DEFAULT 0")
        conn.commit()
    if "nome_legal" not in cols:
        # The Receita name, the only one allowed to become a tomador's xNome.
        conn.execute("ALTER TABLE clients ADD COLUMN nome_legal TEXT")
        conn.execute("ALTER TABLE clients ADD COLUMN nome_legal_fonte TEXT")
        conn.execute("ALTER TABLE clients ADD COLUMN nome_legal_at TEXT")
        conn.commit()
    if "cnpj" not in cols:
        # PJ clients: the registry holds a CNPJ where a person holds a CPF.
        conn.execute("ALTER TABLE clients ADD COLUMN cnpj TEXT")
        conn.commit()
    if "tomador_cnpj" not in {r["name"] for r in conn.execute("PRAGMA table_info(invoices)")}:
        conn.execute("ALTER TABLE invoices ADD COLUMN tomador_cnpj TEXT")
        conn.commit()
    if _dps_unique_is_global(conn):
        _rebuild_invoices_unique_per_ambiente(conn)
    # After the rebuild, which copies a fixed column list: a column added before
    # it would be silently dropped on a database that has not rebuilt yet.
    if "client_id" not in {r["name"] for r in conn.execute("PRAGMA table_info(invoices)")}:
        # Who bought it — not who is on the document (see the SCHEMA comment).
        conn.execute("ALTER TABLE invoices ADD COLUMN client_id INTEGER REFERENCES clients(id)")
        conn.commit()
    if _name_index_is_unique(conn):
        _rekey_clients_on_document(conn)
    if "process_attempts" not in {r["name"] for r in conn.execute(
            "PRAGMA table_info(pix_files)")}:
        # Split from `attempts`: see the SCHEMA comment on pix_files.
        conn.execute("ALTER TABLE pix_files ADD COLUMN process_attempts "
                     "INTEGER NOT NULL DEFAULT 0")
        conn.commit()
    if "explicado_em" not in {r["name"] for r in conn.execute(
            "PRAGMA table_info(alertas_saldo)")}:
        # Tier 2 of the wallet detector: what the portal's extrato accounted
        # for on its own. See the SCHEMA comment on why this is not `resolucao`.
        conn.execute("ALTER TABLE alertas_saldo ADD COLUMN explicado_em TEXT")
        conn.execute("ALTER TABLE alertas_saldo ADD COLUMN explicacao TEXT")
        conn.execute("ALTER TABLE alertas_saldo ADD COLUMN explicado_por TEXT")
        conn.commit()
    if "payblu_uplid" not in cols:
        # PayBlu's own wallet id for this person, linked by email (see the
        # payblu_snapshots comment). Nullable and expected to stay NULL for
        # almost everyone: the PayBlu registry held 6 users against VendTEF's
        # 799 when this was added.
        conn.execute("ALTER TABLE clients ADD COLUMN payblu_uplid TEXT")
        conn.commit()
    if "carteira" not in {r["name"] for r in conn.execute(
            "PRAGMA table_info(alertas_saldo)")}:
        # Which wallet system a finding is about. Defaulted to 'vendtef' rather
        # than left NULL because every row that predates this column IS a
        # VendTEF finding — the PayBlu series did not exist to be scored. A
        # NULL here would make "the old wallet" and "we do not know" the same
        # value, on the one table whose whole job is telling those apart.
        conn.execute("ALTER TABLE alertas_saldo ADD COLUMN carteira TEXT "
                     "NOT NULL DEFAULT 'vendtef'")
        conn.commit()
    _stamp_ambiente_on_the_money_tables(conn, ambiente)
    _alertas_unique_por_carteira(conn)
    _rekey_nota_eventos_on_the_nota(conn)


def _stamp_ambiente_on_the_money_tables(conn: sqlite3.Connection,
                                        ambiente: str | None) -> None:
    """Add `ambiente` to `transactions` and `recharge_events`, and backfill the
    rows that predate it with THIS deployment's ambiente (§4.2c).

    The backfill is right for both shapes a real database comes in, and it is
    worth saying why, because the two look like they need opposite answers:

    - A deployment that has never switched (every tenant in homologação, and
      the pilot) holds only rows of its current ambiente. Stamping them all
      with it is simply true, and it is what stops weeks of cross-check sales
      being declared the moment somebody flips `WASHFISCAL_AMBIENTE`.
    - A deployment that HAS switched (the box) holds rows from both eras. Its
      pre-cutover rows are already settled — linked, adopted, or excluded by
      `EMIT_SINCE`, which §3 makes the boundary — so stamping them `producao`
      changes the selection of exactly nothing. The alternative, stamping them
      `homologacao`, would be a guess about history, and `day` cannot tell us:
      the box's cutover date lives in `.env`, not in these rows.

    So the backfill preserves behaviour where behaviour is already correct, and
    fixes it where it is not. `ambiente IS NULL` also keeps the migration
    idempotent: a second connect finds nothing left to stamp.
    """
    for tabela in ("transactions", "recharge_events"):
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({tabela})")}
        if "ambiente" not in cols:
            # Deliberately not guarded: every query below references this
            # column, so a process that could not add it cannot go on safely.
            conn.execute(f"ALTER TABLE {tabela} ADD COLUMN ambiente TEXT")
            conn.commit()
        if not ambiente:
            continue
        # Look before writing. `connect` runs on every process, including the
        # short-lived `status` / `saldo` / `cancelada` ones, while the daemon
        # holds the write lock — and an UPDATE that matches nothing still takes
        # one. On 2026-08-24 that crashed `status` with "database is locked" on
        # a box whose backfill had finished hours before. The SELECT is a read,
        # which WAL runs happily beside the writer, so in the steady state
        # (every row stamped) this costs one indexless peek and no lock at all.
        if conn.execute(f"SELECT 1 FROM {tabela} WHERE ambiente IS NULL "
                        "LIMIT 1").fetchone() is None:
            continue
        try:
            with conn:
                cur = conn.execute(
                    f"UPDATE {tabela} SET ambiente = ? WHERE ambiente IS NULL",
                    (ambiente,))
        except sqlite3.OperationalError as exc:
            # Losing a race for the lock must not stop a process from starting.
            # The backfill is idempotent, so the next connect retries it; until
            # it wins, those rows read NULL, which every selector treats exactly
            # as it did before this column existed (see `pending_emission`).
            log.warning("Could not stamp %s as %s (%s) — the next connect "
                        "retries it", tabela, ambiente, exc)
            continue
        if cur.rowcount:
            log.info("Stamped %d %s row(s) as %s (§4.2c backfill)",
                     cur.rowcount, tabela, ambiente)


def _alertas_unique_por_carteira(conn: sqlite3.Connection) -> None:
    """Widen the alert key from (client, window) to (client, wallet, window).

    A plain index swap, not a table rebuild — `alertas_saldo` never carried an
    inline UNIQUE, so the constraint can be replaced by dropping one index and
    creating another, with no data movement and none of §8.5's rebuild ritual.

    It has to happen: one person holds a wallet in each system and both can show
    a residual for the same window, so on the old key the PayBlu finding
    overwrites the VendTEF one (or, more precisely, raises and aborts the
    recompute). Two real questions silently become one, and whichever was scored
    second is the only one anybody is ever asked.
    """
    conn.execute("DROP INDEX IF EXISTS idx_alertas_saldo_janela")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_alertas_saldo_carteira_janela "
        "ON alertas_saldo(client_id, carteira, janela_inicio, janela_fim)")
    conn.commit()


def _rekey_nota_eventos_on_the_nota(conn: sqlite3.Connection) -> None:
    """Replace UNIQUE(ambiente, chave, tipo) with UNIQUE(ambiente, chave).

    Never ran in produção: `nota_eventos` was written and deployed in the same
    release as this correction, so the only databases carrying the old index are
    development ones. It is still done properly rather than assumed, because
    `CREATE UNIQUE INDEX IF NOT EXISTS` under the *old* name would have silently
    kept the old definition — the new index is therefore a new name, and the old
    one is dropped here.

    An index swap, not a table rebuild: uniqueness was a separate CREATE UNIQUE
    INDEX, so no column can be lost the way `tomador_cnpj` once was (§8.5). If a
    development database really does hold both tipos for one nota, the new index
    cannot be created and this raises — which is the correct outcome for a state
    the money query cannot represent.
    """
    names = {i["name"] for i in conn.execute("PRAGMA index_list(nota_eventos)")}
    if "idx_nota_eventos_key" not in names:
        return
    log.warning("Re-keying nota_eventos on the nota: dropping UNIQUE(…, tipo)")
    conn.execute("DROP INDEX idx_nota_eventos_key")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_nota_eventos_nota "
                 "ON nota_eventos(ambiente, chave_acesso)")
    conn.commit()


def _name_index_is_unique(conn: sqlite3.Connection) -> bool:
    """True on the original schema, where clients.name_norm was UNIQUE."""
    for idx in conn.execute("PRAGMA index_list(clients)"):
        if idx["name"] == "idx_clients_name":
            return bool(idx["unique"])
    return False


def _rekey_clients_on_document(conn: sqlite3.Connection) -> None:
    """Drop UNIQUE(name_norm) so two people may share a name (§4.4).

    A plain index swap, not a table rebuild: the uniqueness was a separate
    CREATE UNIQUE INDEX, never an inline constraint, so SQLite can drop it
    directly and no column can be lost the way `tomador_cnpj` once was (§8.5).

    Nothing is merged or split here. Existing rows are untouched; the next
    registry sync simply stops being blocked from inserting the people it has
    been silently folding into someone else's row.
    """
    log.warning("Re-keying clients on the document: dropping UNIQUE(name_norm)")
    conn.execute("DROP INDEX idx_clients_name")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_clients_name ON clients(name_norm)")
    conn.commit()


def _dps_unique_is_global(conn: sqlite3.Connection) -> bool:
    """True on the original schema, where dps_id was UNIQUE on its own."""
    for idx in conn.execute("PRAGMA index_list(invoices)"):
        if not idx["unique"]:
            continue
        cols = [r["name"] for r in conn.execute(f'PRAGMA index_info("{idx["name"]}")')]
        if cols == ["dps_id"]:
            return True
    return False


# Mirrors the `invoices` block of SCHEMA, columns and order (test_db_migration
# pins them together) — INCLUDING the ones added by `_migrate` after the first
# release. It must: the rebuild below recreates the table from this DDL, so a
# column missing here is a column dropped from a database that rebuilds. That
# is not hypothetical — `tomador_cnpj` was absent from this list and the rebuild
# silently discarded it (and any CNPJ tomador stored in it); the next connect
# re-added the empty column, which is why the shape test never noticed.
_INVOICES_NEW_DDL = """
CREATE TABLE invoices_new (
  id             INTEGER PRIMARY KEY,
  ambiente       TEXT NOT NULL,
  serie          TEXT NOT NULL,
  n_dps          INTEGER NOT NULL,
  dps_id         TEXT NOT NULL,
  kind           TEXT NOT NULL,
  tomador_nome   TEXT,
  tomador_cpf    TEXT,
  descricao      TEXT NOT NULL,
  total_cents    INTEGER NOT NULL,
  status         TEXT NOT NULL,
  chave_acesso   TEXT UNIQUE,
  sefin_response TEXT,
  created_at     TEXT NOT NULL DEFAULT (datetime('now')),
  emitted_at     TEXT,
  tomador_cnpj   TEXT,
  client_id      INTEGER REFERENCES clients(id),
  UNIQUE (ambiente, dps_id)
)
"""

# Every column of the new table, in DDL order. The rebuild copies the ones the
# old table actually has (a database that never ran a later migration simply
# has fewer) — never a hardcoded list, which is how a column got dropped once.
_INVOICES_COLUMNS = (
    "id", "ambiente", "serie", "n_dps", "dps_id", "kind", "tomador_nome",
    "tomador_cpf", "descricao", "total_cents", "status", "chave_acesso",
    "sefin_response", "created_at", "emitted_at", "tomador_cnpj", "client_id",
)


def _rebuild_invoices_unique_per_ambiente(conn: sqlite3.Connection) -> None:
    """Re-scope the dps_id uniqueness from global to (ambiente, dps_id).

    The original schema declared `dps_id TEXT NOT NULL UNIQUE`. But the DPS id
    embeds no ambiente, and produção restarts its número sequence at 1 (§3), so
    the first produção número that homologação had already spent collided and
    emission stopped dead. Both rows are legitimate: distinct documents in
    distinct SEFIN registries.

    Rows are copied verbatim — this only loosens a constraint. SQLite cannot
    drop an inline UNIQUE, so the table is rebuilt (the documented procedure:
    foreign_keys off, rebuild inside one transaction, foreign_key_check).

    Only the columns the old table actually has are copied: an older database
    may predate `tomador_cnpj`/`client_id`, and the new table simply carries
    them empty. Never hardcode the list — doing so is what once dropped
    `tomador_cnpj` here.
    """
    log.warning("Migrating invoices: dps_id UNIQUE → UNIQUE (ambiente, dps_id)")
    have = {r["name"] for r in conn.execute("PRAGMA table_info(invoices)")}
    copied = ", ".join(c for c in _INVOICES_COLUMNS if c in have)
    old_isolation = conn.isolation_level
    conn.commit()  # the pragmas below are no-ops inside a transaction
    conn.isolation_level = None  # so the DDL below lands inside our BEGIN
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("PRAGMA legacy_alter_table = ON")  # rename, don't reparse
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(_INVOICES_NEW_DDL)
        conn.execute(
            f"INSERT INTO invoices_new ({copied}) SELECT {copied} FROM invoices"
        )
        conn.execute("DROP TABLE invoices")
        conn.execute("ALTER TABLE invoices_new RENAME TO invoices")
        broken = conn.execute("PRAGMA foreign_key_check").fetchall()
        if broken:
            raise RuntimeError(f"invoices rebuild broke references: {broken!r}")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA legacy_alter_table = OFF")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.isolation_level = old_isolation


# The runtime_state keys, named here rather than in the daemon because they have
# more than one reader: the daemon stamps them, `status` and the audit view read
# them back, and a reader in another module must not have to guess the spelling —
# or, worse, the column. `last_ingest_ok` carries no value at all: the signal IS
# `updated_at`, so it is read with `state_age_seconds` below and never by
# selecting `value` (which is NULL and reads as "never ingested").
INGEST_OK_KEY = "last_ingest_ok"
DANFSE_FAILING_KEY = "danfse_failing_since"
# Why emission is currently blocked by the SEFIN anchor (core/ancora.py), or
# absent when it is not. Here for the same reason as the key above: the daemon
# holds the live verdict in memory and `status` runs in its own process, so
# without a stamp that process would have to re-probe SEFIN to answer — and a
# second opinion from a second connection is exactly how a healthy ADN got
# reported in the middle of an outage. Operational only: the emission path
# reads `Runner._ancora`, never this row, so losing runtime_state still cannot
# change what is emitted (§5).
ANCORA_BLOQUEADA_KEY = "ancora_bloqueada"

# And the threshold the readers of INGEST_OK_KEY judge it by, for the same
# reason and one more: `status` prints the daemon's verdict and the checklist's
# in a single document, off this one row. Three copies of 900 with two
# different comparisons put "stale: true" and "última coleta há 15 min, ok"
# side by side in that JSON at exactly the boundary. Beyond, not at — the
# comparison is `>` everywhere, and there is only one of it to keep that true.
STALE_INGEST_SECONDS = 900


def mark_state(conn: sqlite3.Connection, key: str, value: str | None = None) -> None:
    """Stamp an operational signal with the current UTC time (see runtime_state).

    Its own commit: a heartbeat must never ride along with — or roll back
    with — a fiscal transaction.
    """
    conn.execute(
        "INSERT INTO runtime_state (key, value, updated_at) "
        "VALUES (?, ?, datetime('now')) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
        "updated_at = excluded.updated_at",
        (key, value),
    )
    conn.commit()


def clear_state(conn: sqlite3.Connection, key: str) -> None:
    """Drop an operational signal (see runtime_state). Its own commit, like
    `mark_state`: clearing a heartbeat must not ride on a fiscal transaction."""
    conn.execute("DELETE FROM runtime_state WHERE key = ?", (key,))
    conn.commit()


def state_age_seconds(conn: sqlite3.Connection, key: str) -> tuple[str | None, int | None]:
    """(timestamp, age in seconds) of a runtime_state key; (None, None) if unset."""
    row = conn.execute(
        "SELECT updated_at, CAST(strftime('%s','now') AS INTEGER) "
        "- CAST(strftime('%s', updated_at) AS INTEGER) AS age "
        "FROM runtime_state WHERE key = ?", (key,),
    ).fetchone()
    if row is None:
        return None, None
    return row[0], int(row[1])


def last_dps_number(conn: sqlite3.Connection, ambiente: str, serie: str) -> int:
    """The highest número this installation has reserved, 0 if it never has.

    Read-only on purpose, and it lives here rather than in its one caller
    because the reserving version is right beside it: anything that wants to
    *look* at the sequence must have a way to do so that cannot advance it
    (§4.2 — only `Emitter._emit` may reserve). `core/ancora.py` asks SEFIN
    about `last + 1`; `core/dr.py` compares against its walk.
    """
    row = conn.execute(
        "SELECT last_number FROM dps_sequence WHERE ambiente = ? AND serie = ?",
        (ambiente, serie),
    ).fetchone()
    return int(row[0]) if row else 0


def next_dps_number(conn: sqlite3.Connection, ambiente: str, serie: str) -> int:
    """Reserve the next sequential DPS number. Caller must be inside a
    transaction that also inserts the invoice row, so numbers and invoices
    stay consistent (gaps from rejected emissions are legal)."""
    conn.execute(
        "INSERT INTO dps_sequence (ambiente, serie, last_number) VALUES (?, ?, 0) "
        "ON CONFLICT(ambiente, serie) DO NOTHING",
        (ambiente, serie),
    )
    row = conn.execute(
        "UPDATE dps_sequence SET last_number = last_number + 1 "
        "WHERE ambiente = ? AND serie = ? RETURNING last_number",
        (ambiente, serie),
    ).fetchone()
    return int(row[0])
