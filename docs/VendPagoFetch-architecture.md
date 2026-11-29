# VendPagoFetch — architecture & integration contract

> Part of the **WashFiscal** program. This document describes `VendPagoFetch`,
> the **transaction-ingestion component**, and the contract by which the rest of
> WashFiscal consumes it. The component itself lives in its own repo:
> `~/Projects/VendPagoFetch` (see its `README.md` and `FINDINGS.md` for the
> reverse-engineering detail behind every claim here).

## 1. Role in WashFiscal

WashFiscal's job is to react to laundromat wash/dry sales (operator **LAVANDERIA X
– CENTRO**, and later others) — the presumed end goal being fiscal document
issuance / bookkeeping per sale. To do anything, it first needs a **reliable,
near-real-time feed of "a transaction happened."**

The VendPago platform (the operator's payment/vending backend) offers **no
webhook or push**, so VendPagoFetch is the adapter that turns VendPago's
poll-only portal into a clean event stream for the rest of WashFiscal.

```
   VendPago portals                VendPagoFetch                 WashFiscal core
 (VendTEF + PayBlu)          (this ingestion component)           (other repos)
 ┌──────────────────┐        ┌───────────────────────┐         ┌──────────────────┐
 │ relatorioVendas  │  poll  │ auth ─ poll ─ normalize│  emit   │ downstream API   │
 │ Geral (per day)  │◀──────▶│ dedup ─ emit           │────────▶│ (fiscal issuance,│
 │ JSON: consumos[] │  HTTP  │                        │ event   │  ledger, etc.)   │
 └──────────────────┘        └───────────────────────┘  JSON    └──────────────────┘
```

VendPagoFetch is deliberately **thin and single-purpose**: it does not know
anything about fiscal rules. It only guarantees *"every wash transaction is
delivered downstream, exactly one logical event per transaction, at least once."*

## 2. Why polling (the hard constraints)

These are properties of VendPago we cannot change; WashFiscal must design around
them (full detail in `VendPagoFetch/FINDINGS.md`):

- **No push/webhook exists.** Detection latency floor = poll interval + terminal
  reporting lag (seconds to ~1 min). VendPagoFetch polls every ~30s by default.
- **The report is per-day, not incremental.** Endpoint is
  `POST /relatoriogeral/relatorioVendasGeral/format/json/dia/{YYYY-MM-DD}`; there
  is no "since" cursor. VendPagoFetch fetches the last N days (default 2, to cover
  the midnight rollover) and diffs client-side.
- **It is live, not batched.** Responses are `no-store`; a new sale appears in
  *today's* response seconds after it happens. (Intraday latency strongly implied
  but not yet measured against a live sale — see open items.)
- **Two source systems.** Card/Pix washes come via **VendTEF** (rede `Stone`),
  wallet/card washes via **PayBlu**. Both expose the identical endpoint. Their
  `idTransacao` spaces are independent → dedup key is `"{system}:{idTransacao}"`.
- **Auth is a session handshake, pure HTTP (no browser needed):** ERP login →
  scrape a **rotating** SSO token → mint a `PHPSESSID` per portal. Sessions
  expire; VendPagoFetch re-authenticates transparently.
- **Scope = washes only.** Wallet **top-ups** (client loads R$50/100/200) are
  *not exposed anywhere in the operator portal* (only current balances are).
  WashFiscal cannot get top-up events from this source. If it ever needs them,
  that requires a different source (VendPago official API or Stripe) — tracked as
  a separate decision, intentionally out of scope here.

## 3. Internal design of the component

Small, dependency-free Python (3.9+ stdlib only). Modules:

| Module | Responsibility |
|---|---|
| `config.py`  | Env/`.env`-driven settings (credentials, portals, interval, webhook URL). |
| `client.py`  | The auth handshake + authenticated day-fetch; raises `SessionExpired` so the loop can re-auth. |
| `models.py`  | `Transaction` dataclass + `normalize()` mapping raw `consumos[]` rows → unified events. |
| `state.py`   | `SeenStore`: persistent dedup (`dedup_key → txn date`), atomic writes, pruning. |
| `emitter.py` | **The integration seam.** Logs each event now; POSTs JSON to `VENDPAGO_WEBHOOK_URL` when set. |
| `poller.py`  | Orchestration: fetch → normalize → dedup → emit → persist. |
| `__main__.py`| CLI (`--once`, `--date`, `--emit-backlog`) + the daemon loop. |

### Delivery guarantees

- **Dedup:** a transaction is emitted at most once per logical event, keyed on
  `{system}:{idTransacao}`, persisted across restarts.
- **At-least-once:** a transaction is marked "seen" **only after a successful
  emit**. A failing webhook is retried on the next cycle. → **Downstream
  (WashFiscal) must be idempotent on `dedup_key`.**
- **First-run backlog:** on an empty state file, the day's existing rows are
  *adopted silently* (not emitted) to avoid a history flood. Override with
  `--emit-backlog` for a backfill.

## 4. The event contract (what WashFiscal consumes)

Each new transaction is delivered as a JSON object — either a structured log line
today, or an HTTP `POST` body once `VENDPAGO_WEBHOOK_URL` points at a WashFiscal
endpoint. This is the **stable interface** between the two halves.

```json
{
  "system": "vendtef",
  "id_transacao": 13607,
  "product": "Lavagem",
  "selection": "1 - LAVAR - 1",
  "amount_cents": 1790,
  "amount_brl": 17.9,
  "discount_cents": 0,
  "paid_at": "2026-07-07T10:30:06-03:00",
  "date_raw": "07/07/2026",
  "time_raw": "10:30:06",
  "payment_brand": "Pix",
  "payment_network": "Stone",
  "card_type": "Pix",
  "nsu": null,
  "authorization": "A28868uj4uhTGHp3UEzX9Y9Lg4T",
  "logical_number": "000",
  "terminal_serial": "PB0921A675037",
  "terminal_mac": "b9:11:6e:42:b8:1d",
  "customer": "Joao Pereira",
  "account": "Estoque - LAVANDERIA X - CENTRO",
  "dedup_key": "vendtef:13607"
}
```

| Field | Meaning / notes |
|---|---|
| `system` | `vendtef` \| `payblu` — the source portal. |
| `id_transacao` | Unique **within a system**. |
| `dedup_key` | `"{system}:{id_transacao}"` — **the idempotency key WashFiscal keys on.** |
| `amount_cents` / `amount_brl` | Money. Source is `valor_pago ?? preco` (differs per portal). Prefer `amount_cents` for math. |
| `discount_cents` | Discount applied, if any. |
| `paid_at` | ISO-8601 in America/Sao_Paulo; `null` if the source timestamp was unparseable (`date_raw`/`time_raw` retain the originals). |
| `payment_brand` | `Pix` / `MASTERCARD` / `VISA` / `ELO` / `Private Label`. **`Private Label` = paid from wallet** (money already collected earlier, not new cash now) — likely relevant to fiscal treatment. |
| `payment_network` | `Stone` (real acquirer) or `Private Label`. |
| `authorization`, `nsu`, `logical_number` | Acquirer references (useful for reconciliation / fiscal linkage). |
| `terminal_serial`, `terminal_mac` | Which machine. |
| `customer`, `account` | End customer name (often "Nao informado") and operator account. |

> The `Transaction.raw` original record is kept in-process but **omitted** from
> the emitted event. If WashFiscal later needs a field we didn't surface, add it
> to `to_event()` in `models.py` — the raw row already carries it (e.g. `comprovante`
> receipt text, `vid`, `inicio`/`fim`).

### Recommended consumption pattern in WashFiscal

1. Expose an HTTP endpoint; point `VENDPAGO_WEBHOOK_URL` at it.
2. On receipt, **upsert by `dedup_key`** (unique constraint) — retries are expected.
3. Persist the raw event, then run fiscal logic asynchronously off the stored row,
   so a slow fiscal step never blocks/loses ingestion.
4. Treat `payment_brand == "Private Label"` deliberately (wallet-funded sale).

## 5. Operational notes

- **Runtime:** single process, `python -m vendpago_fetch`. No DB, no broker — state
  is one small JSON file. Trivially containerizable / systemd-able.
- **Secrets:** operator credentials in a git-ignored `.env` in the VendPagoFetch repo.
- **Scaling to more operators:** the `banco` slug + credentials are per-operator;
  today it's `op_lavanderia_x__centro`. Multi-tenant support = one config/session
  set per operator (a future extension when WashFiscal onboards more sites).
- **Backpressure/failure:** if WashFiscal is down, VendPagoFetch keeps retrying
  undelivered transactions every cycle (they stay unseen) — no data loss within
  the poll-days window, but WashFiscal should be reachable within that window.

## 6. Open items that affect WashFiscal

- **Intraday latency** not yet measured with a live sale (expected < 1 min).
- **`idTransacao` monotonicity** unconfirmed; if strictly increasing per system,
  the dedup seen-set could be simplified to a high-water-mark.
- **Top-ups / cashback** are unavailable from this source by design — revisit only
  if WashFiscal's fiscal scope actually requires wallet-load events (would need
  VendPago's official API or Stripe).
- **"Pay-the-difference" split payments** (part wallet + part card): representation
  not yet confirmed from data; verify against a live example before relying on
  per-row amounts for those cases.
