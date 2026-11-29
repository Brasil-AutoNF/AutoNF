# WashFiscal — unified program architecture (merge blueprint)

> **Historical document.** This was the contract for the 2026-07 merge
> session; several decisions here were later superseded (recharges are now
> detected same-day via the VendTEF totem report, not only D+1 via Stone;
> the admin FastAPI became the read-only client portal; per_transaction is
> the live policy). The current authoritative rules live in
> [`../CONTRACT.md`](../CONTRACT.md) — where the two disagree, CONTRACT.md
> wins.

> The plan for merging `VendPagoFetch` (transaction ingestion,
> `~/Projects/VendPagoFetch`) and `GovAPI` (NFS-e fiscal emission,
> `~/Projects/GovAPI`) into **one program**. Companion docs:
> `VendPagoFetch-architecture.md` and `GovAPI-architecture.md` describe the
> two halves as they exist today. This document is the contract for the merge
> session.

## 1. Decisions already made

| Decision | Choice |
|---|---|
| Process model | **Single Python process + SQLite** — no HTTP between components, one systemd unit / container. |
| Invoice granularity | **Per-transaction, real-time** (decided 2026-07-08, supersedes the open accountant question). Daily/weekly aggregates remain only as a *sanity-check report* that no value stays undeclared. The policy layer keeps `off` for safe bring-up. |
| Wallet sales (`Private Label`) | **Never invoiced per-wash** (decided 2026-07-08, supersedes the earlier remainder/credit model). All wallet money enters either as an **app recharge** (a Stone transaction → invoiced there) or a **manual credit edit** on erpvending (no money → correctly nothing to declare). Wallet washes are recorded in the ledger for reconciliation only. |
| Recharges (R$50/100/200 top-ups) | Detected D+1 via the **Stone Conciliation API** (Stone transactions with no matching VendPago wash) and invoiced **in full**, identified by the payer CPF when known (Pix payer document or manual binding), otherwise "não identificado". Recharges by **excluded** (admin) identities emit nothing. |
| Admin/self-use | The administrator's identity (the operator's own CPF and e-mail) is bound with `excluded=1` — none of his washes or recharges ever generate an invoice (`washfiscal bind --cpf … --exclude`). |
| Tomador identification | **CPF-only, via ID-based bindings — never by name** (clients mistype their own names; decided 2026-07-08). A wallet account (PayBlu key = **email**; VendTEF private-label key = matricula/upid) is *bound* to a CPF either at recharge reconciliation (Stone Pix payer document) or manually (`washfiscal bind --cpf … --email …`). Only bound accounts produce identified invoices; everything else is "tomador não identificado". A recharge whose CPF is unbound is **not** invoiced (would double-declare) — it waits in the recon report until bound, then the next recon emits it. **No card last-4 on invoices** (decided against). |
| Reconciliation | Every morning (~4 AM+) fetch Stone's card XML + Pix CSV for yesterday; match to VendPago washes by NSU/authorization; verify money-in = invoices emitted + recharges credited; discrepancies flagged, nothing double-emitted. |
| Self-use exclusion | **Config list of excluded customers** — the owner's own washes are filtered out of invoicing. ⚠️ VendPago events carry only a customer *name* (`"customer"` field), not CPF, so the filter matches names (normalized); if the operator portal ever exposes documents, switch to CPF match. |
| Deployment | **Undecided (HAOS 24/7 box vs small VPS)** → design 12-factor: all config via env, all state under one data dir, ship a Dockerfile (HAOS runs containers; VPS gets systemd or docker). |
| Fiscal environment | Homologação until granularity + description are settled with the accountant; then flip `AMBIENTE=producao`. |

## 2. Target architecture

```
                        WashFiscal (one process)
 ┌────────────────────────────────────────────────────────────────────┐
 │  ingest (async task)          core                    fiscal       │
 │ ┌──────────────────┐   ┌─────────────────┐   ┌───────────────────┐ │
 │ │ VendPago poller  │──▶│ SQLite ledger   │──▶│ DPS builder/signer│ │
 │ │ auth/poll/normal.│   │ dedup, policy,  │   │ SEFIN client mTLS │ │
 │ │ (from VendPago-  │   │ scheduling      │   │ (from GovAPI)     │ │
 │ │  Fetch, as-is)   │   │ (new code)      │   └───────────────────┘ │
 │ └──────────────────┘   └─────────────────┘            │            │
 │        every ~30s        invoice_runs                 ▼            │
 │                                              gov.br SEFIN Nacional │
 │  admin HTTP (FastAPI, optional): /health /transactions /invoices   │
 │                                  /emit (manual trigger) /consult   │
 └────────────────────────────────────────────────────────────────────┘
```

The current **webhook seam disappears**: VendPagoFetch's `emitter.py` stops
POSTing JSON and instead calls `ledger.record(txn)` directly. Everything else
in both components survives nearly unchanged.

### Package layout (new repo `~/Projects/WashFiscal`)

```
washfiscal/
  ingest/        # VendPagoFetch modules: client, models, poller (state.py retired → ledger)
  core/          # NEW: db.py (schema/migrations), ledger.py, policy.py, runner.py
  fiscal/        # GovAPI modules: certificate, dps, signer, client (sefin), sequence*
  admin/         # FastAPI app: read-only views + manual actions
  config.py      # single .env, one WASHFISCAL_* namespace superseding both components'
  __main__.py    # entrypoint: starts poller task + policy scheduler + admin server
tests/
data/            # washfiscal.db + dps/ + nfse/ XML archive
```

\* `fiscal/sequence.py`'s JSON counter moves into SQLite (same semantics:
sequential per ambiente+série, transactional).

## 3. SQLite schema (the heart of the merge)

```sql
CREATE TABLE transactions (
  dedup_key     TEXT PRIMARY KEY,     -- "{system}:{id_transacao}" ← idempotency, at-least-once safe
  paid_at       TEXT NOT NULL,        -- ISO-8601
  amount_cents  INTEGER NOT NULL,
  payment_brand TEXT NOT NULL,        -- 'Pix' | 'MASTERCARD' | ... | 'Private Label'
  customer      TEXT,
  excluded      INTEGER NOT NULL DEFAULT 0,  -- matched the self-use filter at ingest
  raw           TEXT NOT NULL,        -- full event JSON
  ingested_at   TEXT NOT NULL,
  invoice_id    INTEGER REFERENCES invoices(id)  -- NULL = not yet invoiced
);

CREATE TABLE invoices (
  id            INTEGER PRIMARY KEY,
  ambiente      TEXT NOT NULL,        -- 'homologacao' | 'producao'
  serie         TEXT NOT NULL,
  n_dps         INTEGER NOT NULL,
  dps_id        TEXT NOT NULL UNIQUE, -- the 45-char id → idempotency probe GET /dps/{id}
  policy        TEXT NOT NULL,        -- 'per_transaction' | 'daily' | 'weekly'
  period_start  TEXT, period_end TEXT,-- for aggregates (feeds the description template)
  total_cents   INTEGER NOT NULL,
  status        TEXT NOT NULL,        -- 'pending'|'emitted'|'rejected'|'unknown'
  chave_acesso  TEXT UNIQUE,          -- set when emitted
  sefin_response TEXT,                -- last raw response (errors kept verbatim)
  created_at    TEXT NOT NULL, emitted_at TEXT
);
```

Invariants:
- Ingest **upserts** on `dedup_key` — VendPagoFetch's at-least-once retries
  become harmless.
- A transaction points at ≤1 invoice; an emission run selects
  `invoice_id IS NULL AND excluded = 0` rows **in one SQLite transaction**
  with the invoice row creation, so a crash can't double-invoice.
- `status='unknown'` = SEFIN timed out; the runner resolves it via
  `GET /dps/{dps_id}` before any retry (the DPS may have been authorized).
- `status='rejected'` rows are a **dead-letter queue**: kept with the SEFIN
  error verbatim, retried only manually after a fix (schema/rule errors don't
  heal on their own).

## 4. Emission policy layer (`core/policy.py`)

`WASHFISCAL_POLICY = off | per_transaction | daily | weekly`

- **off** (initial default): ingest and store only. Nothing is emitted; the
  ledger keeps accumulating so any later policy can backfill.
- **per_transaction**: each non-excluded transaction → one NFS-e for
  `amount_cents`, emitted as soon as ingested.
- **daily / weekly**: a scheduler (weekly = Monday, covering Mon–Sun prior,
  matching the manual "29/06 a 05/07" practice; daily = after midnight) sums
  non-excluded, un-invoiced transactions in the window into **one NFS-e**,
  description rendered from a template with the period:
  `WASHFISCAL_DESCRIPTION_TEMPLATE` ≈ "Serviços de lavagem e secagem …
  entre os dias {start} a {end}".
- Aggregates set `dCompet` to the period end; per-transaction uses the
  transaction date. Value comes from the ledger sum — the fixed-price env of
  standalone GovAPI is retired.
- Policy switches are safe at any time: the `invoice_id IS NULL` selector
  means a change simply governs *future* selection.

### 4b. Wallet model (recharge = the fiscal event)

Decided 2026-07-08 (supersedes the earlier remainder/pre-invoiced-credit
design): **the recharge is the only fiscal event for wallet money**.

```
Day 1: recharge R$100 (card/Pix through Stone; invisible to VendPago report)
       wash 1..3 (Private Label) → recorded in the ledger, NO NFS-e
Day 2, morning run:
       Stone file shows a R$100 transaction with no matching VendPago wash
       → classified as recharge → ONE NFS-e for the FULL R$100
         (CPF from the Pix payer document / binding; else não identificado;
          excluded admin identities → nothing)
Manual credit edit on erpvending: no Stone row → no invoice (no money entered).
```

Invariant: **total declared = total money received**, each cent declared
exactly once — card/Pix washes at wash time, wallet money at recharge time.

Known caveats (accepted / to monitor):
- Recharge-vs-wash matching depends on NSU/authorization presence in both
  sources for Stone-acquired washes; a Pix WASH missing from the match would
  be misclassified as a recharge (double declaration) — verify Pix CSV
  matching with live data (amount+day fallback covers typical cases).
- The `wallet_credits`/`wallet_movements` tables and helpers remain in the
  schema but are dormant (kept in case the accountant mandates the
  remainder model instead).

**Questions to bring to the accountant** (blocking production):
1. One NFS-e per wash vs daily vs weekly aggregate — which is correct/preferred?
2. Confirm wallet (`Private Label`) washes belong in the NFS-e at wash time
   (top-up cash-in is invisible to us and un-invoiced).
3. Exact service description wording (and whether the period must appear).
4. Whether the owner's own washes may simply be excluded (current plan) or
   need distinct treatment.

## 5. What changes in each component

| Component | Kept | Changed |
|---|---|---|
| VendPagoFetch | auth handshake, day-fetch, normalization, poll loop, backlog semantics | `emitter.py` → direct `ledger.record()`; `state.py` SeenStore → the `transactions` table **is** the seen-set; CLI flags move to `washfiscal ingest --once/--date/--emit-backlog` |
| GovAPI | `certificate.py`, `dps.py`, `signer.py`, `client.py` verbatim (incl. E0712 `pTotTribSN` and RSA-SHA1 handling) | `app.py` public `POST /invoice` retired (admin `/emit` replaces it for manual runs); JSON sequence file → SQLite; per-request price/description → policy layer |
| New | — | `core/` (db, ledger, policy, runner), `admin/`, unified `config.py`, Dockerfile, systemd unit example |

Secrets consolidate into one `.env`: VendPago operator credentials + `.pfx`
path/password + ambiente + policy knobs. The `.pfx` stays a file next to the
data dir (works identically on HAOS bind-mount or VPS).

## 6. Merge-session plan (ordered)

1. Scaffold `~/Projects/WashFiscal` repo, package layout above, port
   `fiscal/` + tests from GovAPI (they're already green) and `ingest/` from
   VendPagoFetch.
2. Implement `core/db.py` + `ledger.py`; route the poller into it; verify
   ingestion against the live portal (policy `off`).
3. Implement `policy.py` + `runner.py`; emit aggregate + per-transaction
   invoices in **homologação** from real ledger rows; verify idempotency by
   replaying events and killing the process mid-run.
4. Admin FastAPI (read views + manual `/emit` + SEFIN consult), Dockerfile,
   backfill/backlog story, docs.
5. *(gated on accountant)* set policy + real description, flip to produção,
   retire the standalone repos' runtime roles (they remain as reference).

## 7. Open items inherited from the halves

- Intraday latency + `idTransacao` monotonicity (VendPagoFetch §6) — measure
  once merged ingestion runs 24/7.
- Split payments (wallet + card "pay the difference") representation —
  verify with a live example before trusting per-row amounts in aggregates.
- A1 certificate renewal (yearly) — add an expiry warning to `/health`.
- Multi-operator support (more laundromats) — schema already keys nothing on
  the operator, but config/session handling is single-tenant for now.
