# WashFiscal — The Contract

> **Read this before changing anything.** This document is the authoritative
> description of what WashFiscal is, the invariants that keep it fiscally and
> legally correct, and the rules any change must respect. Where it conflicts
> with other docs (`docs/*-architecture.md` are pre-merge blueprints,
> partially superseded), **this document wins**. Keep it updated in the same
> commit as any change that affects it.
>
> Written 2026-07-12, on the eve of the produção switch.

## 1. What this system is

WashFiscal automatically issues Brazilian service invoices (**NFS-e**, via
the national SEFIN gateway) for every sale of a self-service laundromat (first deployed at one shop
in July 2026, in produção since). It is **one Python process** (stdlib plus a small
fiscal-layer dependency set, no web framework) with **one SQLite database**,
running 24/7 as
a Home Assistant OS add-on (`local_washfiscal`) on a box inside the
laundromat.

It has three jobs, in one loop (`core/runner.py`):

1. **Ingest** — poll the VendPago operator portals every ~30 s for washes
   and wallet recharges; record everything in the ledger.
2. **Emit** — build, sign (ICP-Brasil A1, RSA-SHA1) and transmit one DPS XML
   per fiscal event to SEFIN Nacional over mTLS; per-transaction, real time.
3. **Detect** — every morning after 05:00, sweep the wallet balances and
   report any movement no feed explains, flagging and never emitting
   (§4.6c). A daily Stone reconciliation did this for card money until
   2026-08-18; it is gone (§4.6).

A read-only **client portal** (nfse.example.com.br) lets customers
look up their invoices by CPF/CNPJ, published through the add-on's own
cloudflared tunnel. (A **webhook receiver** on api.example.com.br
accepted Stone's Pix-file notifications until 2026-08-14; its tunnel route has
since been deleted and the hostname no longer resolves, NXDOMAIN as verified on
2026-09-14. See §4.6.)

If you remember only one thing: **this program declares taxes. A bug does
not just crash — it either declares money twice (operator pays tax twice and
must formally cancel invoices) or fails to declare it (tax evasion). Every
invariant below exists to prevent one of those two outcomes.**

## 2. The money model — each cent declared exactly once

Money enters the laundromat by exactly three paths. Each path has exactly
one place where it becomes an invoice:

| Money path | Detected by | Invoiced by | When |
|---|---|---|---|
| Direct wash/dry (card or Pix at the machine) | VendPago `relatorioVendasGeral` poll → `transactions` | `Emitter.emit_wash` | Real time (~30 s) |
| Wallet recharge (top-up at the totem, card or Pix) | VendTEF `relatorioRecargasTotensGeral` poll → `recharge_events` | `Emitter.emit_wallet_recharge` | Same day, real time |
| Wallet wash (paid with pre-charged balance, brand `Private Label`) | VendPago poll → `transactions` | **NEVER invoiced** | — (its money was already invoiced at recharge time) |
| Wallet wash paid from **hand-added** balance | VendPago poll → `transactions` | **NEVER invoiced** | — (operator's decision, 2026-08-16: gifted credit is a courtesy, no sale occurred, so nothing is owed when it is spent) |

There is no acquirer-side reconciliation any more (§4.6, removed
2026-08-18): VendPago sources its transactions from Stone's own ERP API, so the
two were never independent views of the money, and in 43 runs across 42 days
the direct read never found a discrepancy the feed had not already reported. It
had a fallback that invoiced the leftovers; that fallback declared R$1.432,00
twice and, once the matcher was fixed, nothing at all. What survives is the
wallet-side detector (§4.6c), which reports and never emits. Manual balance
edits on the operator portal move no money and correctly produce no invoice.

**A hand-added credit is never invoiced, and neither is the wash that spends
it** (operator, 2026-08-16). The row above exists because the usual
justification does not reach that far: a wallet wash emits nothing *because the
recharge was invoiced*, and gifted balance was never a recharge — so without an
explicit rule its wash would be the one wash in the model with no nota behind
it by accident rather than by decision. The decision is that gifted credit is a
courtesy, not a sale, so nothing is owed at either end. `saldo.explicar`
already dismisses the credit half automatically (§4.6c); this settles the
spending half.

Two amounts that are **never** invoiced:
- **Cashback** on recharges (`recharge_events.cashback_cents`) — bonus
  credit, not money received.
- Anything belonging to an **excluded** identity (admin/self-use; see §4.5).

## 3. Produção cutover — the fiscal epoch

- `WASHFISCAL_AMBIENTE` selects the SEFIN environment: `homologacao`
  (test — invoices are legally void) or `producao` (real).
- **Produção begins 2026-07-13 00:00** (systemd timer on the box flips the
  .env and restarts the add-on; see §8).
- `WASHFISCAL_EMIT_SINCE=2026-07-13`: sales dated **strictly before** this
  date are **never auto-invoiced by any path**, neither the wash emitter nor
  the recharge emitter. That homologação-period backlog is invoiced **manually
  by the operator**.
- **The cutover fails closed** (`role.require_cutover`): `daemon` refuses to
  start in produção when `WASHFISCAL_EMIT_SINCE` is unset. The enforcement site
  is conditional on the value existing —
  `pending_emission(since=None)` filters nothing — so an absent variable does not relax this rule,
  it **deletes** it, silently, and every sale still in the ledger becomes
  fair game. Refusing emits nothing, which is recoverable by typing one date;
  the alternative emits too much, and those are authorized documents at SEFIN
  that no database edit retracts (§8.4, and §4.6b for what that costs).

  The guard is deliberately narrow. `status`, `audit` and the portal keep
  running, because a refusal must not also remove the tools for
  understanding it; `ingest` only records, `resolve` retransmits documents
  that already exist, and `dr-rebuild` guards itself (`dr.run` demands a
  window start). Homologação is exempt: those notas are void, and a new
  deployment must be able to test before anyone can name a cutover date.

  **On a new deployment the date is that client's, not this one's** — the day
  their automatic emission begins, never earlier than their last hand-issued
  nota. `.env.example` ships the variable set for exactly this reason: it was
  absent from the template until 2026-07-28, so any deployment built from it
  started with the guard inert.
- **The `webhook-serve` secret guard is gone with the endpoint it guarded**
  (2026-08-14, §4.6). It was found by the 2026-08-05 pentest and was correct:
  the check read `if secret and header != secret`, so an empty value did not
  weaken the authentication but removed it, on an endpoint internet-reachable
  by design whose only job was to write the `pix_files` money table. It was
  latent rather than exploited — the first deployment's box always carried a secret, and
  the fleet templates shipped the line empty with no Stone keys to arm it.
  Removing the receiver closes it permanently, which is strictly better than
  guarding it. **The lesson generalises and outlives the endpoint:** a gate
  written `if configured and mismatched` fails open when unconfigured, and an
  unconfigured deployment is the normal state during bring-up.
- Everything is ambiente-keyed: SEFIN base URL, `tpAmb`, the DPS number
  sequence (`dps_sequence` is keyed by `(ambiente, serie)` — produção
  numbering starts at 1, so it necessarily **re-mints DPS ids homologação
  already used**; both the `invoices` uniqueness and the signed-XML archive are
  therefore scoped by ambiente, see §4.3), the signed-XML archive, and
  startup recovery (`resolve_pending` only touches invoices of the *active*
  ambiente — a homologação invoice must never be probed against or
  retransmitted to the produção SEFIN).

## 4. Hard invariants (violating any of these is a production incident)

### 4.1 Exactly one daemon writes

The add-on on the HA box is the **only** writer. The dev-machine daemon
service is stopped and disabled — **never start it** while the box runs: two daemons share nothing and would each emit an invoice for every
sale. The client portal opens the database **read-only**
(`file:...?mode=ro`) and must stay that way.

This rule has teeth in code (`core/role.py`): the box runs with the default
`WASHFISCAL_ROLE=production`; the dev machine's `.env` declares
`WASHFISCAL_ROLE=standby`, and on a standby machine every command that can
emit or ingest (`daemon`, `ingest`, `resolve`, `reabrir`, `portal-serve`)
refuses to start. The sanctioned exception is a declared disaster-recovery
takeover (`washfiscal dr-takeover`, a marker file in the data dir), which is
itself refused while the production box still answers a TCP probe of
`WASHFISCAL_PRODUCTION_HOST` — see the DR section of §7 and
`docs/box-operations.md`.

### 4.2 Two-phase emission (crash safety)

`Emitter._emit` is the only function that creates invoices. Its contract:

1. **Phase 1 (one SQLite transaction):** reserve the next DPS number, build
   and sign the XML, write it to `data/dps/{ambiente}/{dps_id}.xml`, insert the
   `invoices` row as `status='pending'`, and link it to its source row
   (transaction / recharge event / stone row) — all atomically, **committed
   before any network call**.
2. **Phase 2:** POST to SEFIN; update status to `emitted` / `rejected` /
   `unknown` (timeout or 5xx / E999).
3. **Recovery** (`resolve_pending`): every `pending`/`unknown` invoice of the
   active ambiente is resolved via `GET /dps/{id}` (the id's 42 digits
   **without** the "DPS" prefix: since the NT 009 releases homologação
   answers the prefixed form with 400 E2400, which the âncora reads as
   `indeterminado` and blocks on; produção accepted both on 2026-11-30, the
   digits-only form answers correctly in both; `SefinClient.get_dps` strips
   it) — authorized → mark
   emitted; not found → retransmit **the exact same signed XML, same number**
   from disk. It runs at startup **and in the loop**
   (`Runner.maybe_resolve_pending`, throttled to `RESOLVE_INTERVAL`, never
   raising), before `emit_pending` mints new numbers.

   In-loop recovery is not a nicety. `unknown` is the only state that means
   *money may be undeclared*, and it is invisible to every other safety net:
   the transaction is already linked to the invoice, so it is gone from
   `pending_emission` and no path will pick it up again. While recovery ran
   only at startup, an `unknown` lived until someone restarted the daemon —
   produção nº 161 sat stranded for six days on a box with thirteen days of
   uptime (SEFIN had never generated it: E2404), and R$17,90 went undeclared
   until a log review found it. Only `audit`'s pendências list showed it.
   **Never move this back to startup-only.**

Consequences you must preserve:
- Never delete `data/dps/**/*.xml` — they are the retransmission source. The
  archive is **partitioned by ambiente** because the DPS id embeds none (see
  §4.3): a flat archive let produção's XML overwrite homologação's for the same
  número. Files written before that partitioning still live at the flat
  `data/dps/{dps_id}.xml`; `_archived_dps_xml` falls back to them, but only
  after checking their `tpAmb` matches the active ambiente — retransmitting the
  other ambiente's document would push a void homologação XML to produção.
- Never reuse or reset DPS numbers; gaps from rejected emissions are legal.
- `rejected` is a **dead-letter queue**: schema/rule errors don't heal;
  retried only manually after a fix. Do not auto-retry rejected invoices.
  There is no re-emission path in code: a rejected sale is declared by hand at
  the Emissor Nacional, which is the operator's chosen remedy for the E1235s
  around the NT 009 switch too (§6, two layouts).
  **The one manual retry is `washfiscal reabrir --dps N…`**
  (`emission.reabrir_rejeitada`, 2026-11-27): it moves a `rejected` row back
  to `unknown` so `resolve_pending` settles it — authorized → emitted, absent →
  the **same archived signed XML under the same número**. It mints nothing. It
  refuses unless *every* code the rejection carried is in `_TRANSIENT_CODES`
  today (a nota dead-lettered under a classification since corrected — first
  used for E0160, DPS 2270–2275), refuses CRL-ambiguous codes (their reading
  depended on the certificate at the time), a missing XML, another ambiente,
  and a standby machine. **Pick one remedy per sale:** a nota already issued by
  hand at the Emissor Nacional must never also be reopened — that declares the
  sale twice.
- E999, **E0008**, **E0160** and HTTP 5xx are SEFIN-internal, clock-race or
  registry-flicker failures → must stay retryable (`unknown`), never dead-lettered. The list lives in
  `emission._TRANSIENT_CODES`. The test asks *whose* problem the response
  describes: a verdict on our document ("CNPJ inválido") fails identically
  forever and must stop for an operator; a statement about SEFIN's own
  condition will not. **Classifying in the safe-looking direction is the
  expensive mistake** — see the next bullet for what `rejected` costs.
- **E0715, E1632 and E1206 are ambiguous by construction** and are handled
  separately, in `emission._CRL_AMBIGUOUS_CODES`. Anexo I gives each of them two
  readings under one number: our signing/transmission certificate is invalid,
  *or* SEFIN could not reach the LCR (CRL) to check it. The second is SEFIN's
  condition and clears on its own, so a flat dead-letter here repeats nº 405.
  They are transient **only while our own A1 is demonstrably in date**
  (`certificate.vigente`); with an expired certificate the code really is about
  us, and retrying forever would bury the one thing the operator must act on.
  `vigente` returning `None` (unreadable) counts as in date — not knowing falls
  on the retryable side, like everywhere else in this section. Note the gate is
  belt-and-braces: the signing cert is the same A1 as the mTLS cert, so an
  expired one fails the TLS handshake and never reaches a response body.
- **Any terminal non-`emitted` invoice silently cancels the obligation.** Phase 1
  already linked the source row, so the sale leaves `pending_emission` and no
  path revisits it; recon still reconciles clean, because the Stone money *is*
  explained by a wash that exists. The only trace is a counter. Produção nº 405
  (2026-08-01, R$17,90) lost the E0008 race by **17 ms** — `dhEmi` 21:28:23
  against a processing stamp of 21:28:22.983 — dead-lettered, and `status` read
  `invoices: {emitted: 434, rejected: 1}` for two days while the money went
  undeclared. `ledger.undeclared` / `Runner.undeclared_health` now report it in
  **money**, as `status.nao_declarado`, across all three source tables
  (`transactions`, `recharge_events`, `stone_transactions`) and scoped to the
  active ambiente. A counter is a fact about a table; R$17,90 is a fact about
  the business. Never let this report cover only `transactions`.
- `Emitter._emit` being the only invoice **creator** has one sanctioned
  exception: `dr.store_recovered` (disaster recovery, §7) may insert/settle
  `invoices` rows and advance `dps_sequence` — but only to **mirror documents
  SEFIN has already authorized** (recovered via the deterministic DPS-id
  walk), never to create a new fiscal document, and the sequence only ever
  moves forward. `dr-rebuild` itself never emits.
- **Assembling a `DpsData` and reserving a número are separate acts, and the
  split is load-bearing.** `emission.dps_data_for` builds the document from a
  `Config` and takes the número as a *parameter*; only `_emit` calls
  `db.next_dps_number`, inside the phase-1 transaction. That is what lets the
  admin's nota preview (§4.9) render the real document without consuming a
  number — a número spent on a picture is a gap in a sequence SEFIN expects
  contiguous, caused by a page whose whole promise is that looking is free.
  Anything else that wants to *see* a DPS goes through `dps_data_for`; nothing
  outside `_emit` may reserve.

### 4.2b The DPS sequence is anchored to SEFIN before it is used (`core/ancora.py`)

`dps_sequence` is a counter in a SQLite file with **no external witness**, and
§4.2 forbids anything but `_emit` from touching it. That is enough to keep one
installation honest with itself and nothing at all against two situations where
the counter is simply *wrong*:

- **A restored volume.** The dedup keys for the missing window are gone, so the
  daemon re-emits money already declared, and the number rewinds onto números
  SEFIN has authorized. The collisions are rejected noisily, the code takes the
  legal gap and increments, and **once it walks past the collision zone it
  declares the whole window again under fresh numbers**. The noisy phase is
  harmless; the quiet phase after it is the incident, and it is undone by hand
  at the prefeitura.
- **Two installations sharing one `(CNPJ, série)`.** Two laundromats of one
  taxpayer — filiais, which is one of the two CNPJ shapes a franchise actually
  has — deployed one container each and both defaulting to
  `WASHFISCAL_SERIE_DPS=1`. The `dps_id` is `município + CNPJ + série + número`
  (§4.3), so from their **first nota** each mints ids the other owns. Note what
  is *not* wrong there: one CNPJ is one taxpayer, so the notas land on the right
  taxpayer either way. Only the numbering collides, and série is exactly the
  field that exists to let separate points of emission number independently.

Neither is detectable from inside one database — that is the whole difficulty.
But the `dps_id` is deterministic, so SEFIN can be **asked**, and `core/dr.py`
already asks in this shape when it rebuilds from nothing. `ancora.verificar`
is that question reduced to its cheapest form: *is the next número we would
mint already taken?* It answers `livre`, `tomado` or `indeterminado`, and
**`Runner.emit_pending` and `Runner.recharge_cycle` both refuse to mint unless
it is `livre`** — one guard, both doors, because they draw on the same sequence.

Six properties, each load-bearing:

- **It reads and refuses; it never writes.** `db.last_dps_number` exists so that
  *looking* at the sequence cannot advance it. `test_the_module_holds_no_emission
  _path` asserts the module reaches no emitter, no `dps_sequence` and no
  `invoices`, structurally — the same fence `saldo.py` and `recon.py` carry, and
  for a sharper reason: a guard that decides whether emission may proceed is
  precisely the module somebody will later reach for to *make* it proceed.
- **`indeterminado` blocks too, and that costs nothing real.** The probe rides
  the same mTLS session as emission, so a SEFIN we cannot ask is a SEFIN we
  cannot emit to. What blocking buys is that **phase 1 stops running**: a
  daemon that kept minting would commit numbers and archive signed XML into a
  sequence nobody has vouched for, and `resolve_pending` would then find those
  ids authorized and mark our sales `emitted` against **whatever document
  actually holds them**. That is the silent half of the incident, and it is
  reached without a single network call succeeding.
- **A 200 that is not a document is `indeterminado`, not free.** Only `404`
  means free and only a `200` carrying a `chaveAcesso` means taken. This is the
  one place where §4.2's "not knowing falls on the retryable side" **inverts**,
  and the inversion is the point: there the question is what happened to a
  document that already exists, here it is whether to create one.
- **The look-ahead steps over legal gaps.** A rejected número leaves a hole at
  SEFIN (§4.2), so a stale sequence can land *in* a hole and read free while the
  números just past it are taken. `CONFIRMACOES` consecutive 404s are required.
- **It never latches.** Blocked, it re-probes every `ANCORA_RETRY_INTERVAL`, so
  a SEFIN outage clears itself and a collision clears the moment the operator
  gives the installation its own `WASHFISCAL_SERIE_DPS` or runs `dr-rebuild
  --apply` to move the sequence past it. A guard whose only exit is a restart
  would be a new way to stop declaring tax. Once `livre` it stops probing: the
  sequence is ours, and a *later* installation colliding with us is caught by
  its own check, from its side.
- **The probe has its own client and its own timeout** (`ANCORA_TIMEOUT`, 10 s,
  against emission's 60). It runs inside `_phase("emit")`, and §7 forbids
  waiting on an external system in there: the cycle is one thread, so a stalled
  phase stalls ingest and recovery behind it. A healthy SEFIN answers this call
  in ~70 ms (measured against produção 2026-08-16), so the whole look-ahead
  costs ~0,2 s normally and is capped at 30 s against a hung endpoint. Emission
  keeps the long timeout deliberately — there the wait *is* the work, and
  abandoning a document mid-flight is how an `unknown` is manufactured (§4.2).
- **A block is loud, never inferred.** This is the only state in which the
  system deliberately stops declaring money, so §4.2's warning about silent
  non-emission applies with full force. It is an ERROR in the log, restated
  hourly rather than per probe, and it is `status.ancora` with `ok: false`. The
  daemon stamps `runtime_state.ancora_bloqueada` for that report, because
  `status` runs in its own process and must not form a second opinion by
  re-probing (§7, the DANFSe stamp precedent).

**What this does not check.** It cannot tell you the CNPJ is right. Nothing in
the feed carries a CNPJ — VendPago does not hold one (§6) — so the binding
between a laundromat and the taxpayer that declares it is asserted in `.env`
and verified nowhere. The anchor catches a *numbering* collision, which is what
a copied `.env` produces first and loudest; it would pass silently on an
installation pointed at the wrong CNPJ entirely.

### 4.2c Only produção transmits, and only under `per_transaction`

**Nothing is ever sent to SEFIN outside produção.** Not a test document, not a
rehearsal, not "just to prove the certificate works". `Emitter._emit` refuses
when `cfg.ambiente != "producao"`, and `resolve_pending` will probe but never
retransmit there. Operator's decision, 2026-08-24, in the words that settled
it: *not a single invoice must be made while in homologação*.

Two gates, asked in this order, and **both apply to both minting paths**:

| Gate | Where | Refuses when |
|---|---|---|
| ambiente | `Emitter._emit`, `Runner.pode_emitir` | `ambiente != "producao"` |
| policy | `Runner.pode_emitir` | `policy != "per_transaction"` |
| âncora | `Runner.maybe_check_ancora` (§4.2b) | SEFIN will not vouch for the número |

`Runner.pode_emitir` is deliberately the **only** place either the ambiente or
the policy is read for this decision, and `emit_pending` and `recharge_cycle`
both call it. The refusal in `_emit` is the invariant backstop, and it sits
**before phase 1**: no número is spent, no row inserted, no XML archived, so
recovery finds nothing to settle later. A refusal defers the obligation and
never consumes it — the source row stays selectable, exactly as under a policy
of `off` or an âncora that will not vouch.

**Why this rule exists.** Both gates lived on the wash path alone.
`recharge_cycle` asked neither, and recharges mint from the same `_emit` and the
same `dps_sequence`. On **2026-08-24** the pilot VPS — homologação,
`WASHFISCAL_POLICY=off`, reporting `policy: off` in `status` — built, signed and
transmitted a real R$50,00 totem recharge, and SEFIN authorized it as série 2
nº 1 (`tipoAmbiente: 2`, chave `…0099260828783 31351`, still retrievable there).
It had been invisible for the four days that pilot had a feed, because the wash
gate worked and no recharge had happened yet: the open door had never been
walked through.

Nothing was double-declared. The box declared the same recharge once, in
produção, as nº 785 — a homologação document carries no tax effect, so the money
was still declared exactly once and nothing needed cancelling. **That was luck
of configuration, not a guard.** The pilot carries the box's own CNPJ and reads
the same laundromat (§7, the second deployment shape), so the single line
`WASHFISCAL_AMBIENTE=homologacao` was the whole distance between that nota and a
genuine double declaration. `POLICY=off` is also the documented opening envelope
for every new tenant, which means every tenant parked there was quietly emitting
recharge notas.

**What this costs, accepted knowingly.** A tenant can no longer prove their
signed DPS is acceptable to SEFIN before their first produção nota. What still
works without transmitting: the âncora probe (§4.2b) exercises the A1, the mTLS
handshake and SEFIN reachability with a GET, and the nota preview (§4.9) renders
the real document through `dps_data_for`. What is genuinely untested until the
cutover is SEFIN's verdict on our leiaute and signature. That was the operator's
call, made against exactly this trade.

Be precise about how much the âncora probe is worth here, because it is less
than it first appears: both minting paths return at `pode_emitir` *before*
`maybe_check_ancora`, so outside produção the anchor is probed **once per
process start**, not on the 300 s cycle. It is a startup smoke test of the
certificate and the connection, not a live signal. Deliberate — probing from
every homologação tenant every five minutes would aim the whole fleet at
SEFIN's per-IP rate limit from one address for no benefit, since none of them
may emit. The consequence is that a single unlucky probe against a slow SEFIN
used to stamp `ANCORA_BLOQUEADA` with nothing able to clear it, so
`ancora_health` now answers "não emite, não há número a ancorar" outside
produção rather than reporting a block that cannot be true or cleared.

**Sales read in homologação are never invoiced, ever** (operator, 2026-08-24:
they "are only there to cross check the system is functional"). This is a
separate rule from the one above and it outlives the ambiente, so it is stamped
on the row and not inferred from the config: `transactions.ambiente` and
`recharge_events.ambiente` are written at ingest, and both pending selectors
exclude `'homologacao'`. Without it, §4.2c would have *created* a hazard — a
refusal links no source row, so weeks of cross-check sales stay selectable, and
the first produção cycle after a cutover would declare all of them at once,
money the tenant was invoicing by hand throughout. `require_cutover` cannot
catch that: it only checks `EMIT_SINCE` is set, not that it is the cutover date.
Both stamps use `IS NOT`, so a NULL passes and a row written before the column
existed behaves exactly as it did; `db._stamp_ambiente_on_the_money_tables`
backfills with the deployment's own ambiente on connect, which is right for a
tenant that never switched and a no-op for the box, whose pre-cutover rows
`EMIT_SINCE` already settled.

**Consequences to preserve:**
- Anything that decides whether to emit belongs in `pode_emitir`, so both doors
  keep asking one question. A gate added to `emit_pending` alone is this bug.
- `/comecar` must not show a green `policy` line reading "cada venda vira uma
  nota" in homologação — it would promise, on the tenant's own readiness page,
  the one thing that ambiente cannot do (`admin/pronto.py:_policy`).
- Homologação **rows and archives are not deleted** by this rule and still
  exist: the box holds homologação série 1 nº 1–80, the pilot série 2 nº 1. The
  invariants about them stand (`UNIQUE (ambiente, dps_id)`, the ambiente-
  partitioned XML archive — §4.3), and tests that need such a document now
  insert it rather than emitting it.
- The recording half is untouched. `policy=off` still means *ingest and record,
  emit nothing*, and `recharge_cycle` still polls and stores every event before
  it asks whether it may declare one.

### 4.2d Held for the operator: after a stop, and across a month (`core/retomada.py`)

Operator's decision, 2026-11-30, from the Windows edition (a PC that is
switched off at night). Two gates, **both off unless configured**; the box sets
neither and behaves exactly as before. Both only ever *delay* an emission or
*hand it to the operator*; neither can cause one.

- **After a stop** (`WASHFISCAL_RETER_APOS_PARADA_MIN`, minutes; 0 = off). The
  daemon stamps a heartbeat every cycle in its own table (`batimento`, not
  `runtime_state`: that table must be safe to lose, §7, and a lost heartbeat
  here would skip a hold). On start, a heartbeat older than the threshold opens
  a *retomada*; every sale paid **before** that moment and still without a nota
  is held. No heartbeat at all with money already recorded (an upgrade) opens
  one too: fail closed. A sale with no parseable time is held. Sales paid after
  the restart emit as usual. The reason: while it was off, the operator may
  have issued notas by hand, and emitting those sales again declares them twice.
- **Across a month** (`WASHFISCAL_RETER_VIRADA_MES`). `dCompet` follows the
  emission date (§4.2), so a sale from another month is **never emitted by the
  system** under this gate: it is issued by hand at the Emissor Nacional with
  the sale's competência and then marked. Releasing a retomada does not release
  it.

The operator decides on the panel (`/retidas`, password and code, like
`/identificar`): per sale, "I already issued it by hand", then "emit the rest".
The panel writes a marker (`retencao/pendentes/`) and the daemon applies it
(§4.9), before `emit` in the same cycle, hand-issued rows first and in one
transaction with the release, so a release can never mint a sale the same
marker said was issued by hand. A marker naming a sale that is not held, or
already has a nota, is refused whole. Outside produção the page is always
empty, because the pending selectors refuse rows read there (§4.2c), and it
says that nothing is emitted rather than that everything is. "Issued by hand" stamps the row the way
every hand-declared sale is stamped (`transactions.adopted = 1`,
`recharge_events.excluded = 1`), so it leaves `pending_emission` and
`nao_declarado` the same way, and `retencao_decisoes` records who said so.

Held rows are still **undeclared money**: `ledger` and the extrato are
unchanged. Only the monitor splits them out of the backlog, with the emitter's
own predicate, into `retidas`, a yellow condition ("aguardando sua decisão
no painel"): they wait on a person, not on the emitter.

### 4.3 Dedup keys are sacred

Idempotency lives entirely in primary keys. At-least-once delivery,
re-polls, re-imports and crash-replays are all harmless **because** these
keys never change format:

| Table | Key | Format |
|---|---|---|
| `transactions` | `dedup_key` | `"{system}:{id_transacao}"` (e.g. `vendtef:13648`) |
| `recharge_events` | `dedup_key` | `"{paid_at}|{terminal}|{customer}|{cents}"` (the report has no id) |
| `stone_transactions` | `stone_key` | `"card:{nsu}"` / `"pix:{e2e-id}"` |
| `invoices` | `(ambiente, dps_id)` | 45-char national DPS id, unique **per ambiente** |

**Changing any key format makes every previously seen record look new on the
next poll → mass double-emission.** If a format must ever change, a data
migration must rewrite existing keys in the same release.

The `dps_id` is scoped **per ambiente**, and that scoping is load-bearing. The
id is `DPS + município + CNPJ + série + número` — it embeds **no ambiente**, so
the two ambientes mint identical ids for the same número, and produção restarts
its numbering at 1 (§3) straight into ids homologação already spent. They are
distinct documents in distinct SEFIN registries. The original schema declared
`dps_id TEXT NOT NULL UNIQUE` (globally): on 2026-07-14, the first produção
número that homologação had already used (nº 18) hit that constraint, the
emission transaction rolled back, and **produção emission stopped dead** — a
30-second retry loop that could never succeed, with sales going undeclared until
it was fixed. Uniqueness is now `UNIQUE (ambiente, dps_id)`, which still blocks
double-emission where it matters (within one ambiente). Do not re-globalize it.

### 4.4 The tomador rule (whose document goes on an invoice)

Naming a tomador takes **two** things, and missing either one means the
invoice goes out sem tomador informado: an ID-based document binding (below)
**and** a legal name for that document (§4.4b).

"Document" means **CPF or CNPJ** — five company clients are registered today
(five local companies) and they type their
CNPJ where a person types a CPF. The two are told apart by length alone (11 vs 14 digits,
each with its own checksum: `cpf_is_valid` / `cnpj_is_valid`), stored in
`clients.cpf` / `clients.cnpj`, and land in `invoices.tomador_cpf` /
`tomador_cnpj` — **exclusive**: a CNPJ in a CPF field is a broken NFS-e. Every
rule below applies identically to both.

A document appears on an invoice **only** through an *identifier* the client
established themselves — never through name guessing (clients misspell
their own names; a **wrong document on an invoice is worse than none** — SEFIN
E0207 validates documents against the live Receita registry). The sanctioned
bindings, all requiring a checksum-valid document on a registry/manual row:

1. **Wallet id** — PayBlu email or portal `upid` on the transaction
   (`wallet.find_bound_client`).
2. **Totem login echo** — a registered client paying Pix/card at the totem
   gets `user_pl: null`, but VendTEF embeds their registry card number /
   matrícula in the free-text `usuario` field
   (`"Name - Nº Cartão: NNN - Matrícula: NNN"`); `documento_from_customer`
   parses it (CPF or CNPJ) and it binds through `tomador_client_by_documento`.
   This is an ID the client typed, not a name.
3. **Account-name join for recharge events** — the recharge report's
   `usuario` **is** the wallet account's display name, the same string the
   registry lists as Nome; joining on `clients.name_norm` is an account-id
   binding (nicknames/misspellings cancel out because both sides come from
   the same account record). A `source='stone_pix'` row must never satisfy
   this join — a bank payer name is not a wallet account.

   **That argument holds only while a name names one account, and it does
   not.** Measured against the live registry on 2026-07-29: 785 users under
   757 distinct normalized names — twenty names (`ana`, `lucas`, `thiago`,
   `guilherme`, …) belong to two or three different people with different
   CPFs. So `find_client` returns a row **only when exactly one matches**;
   an ambiguous name resolves to nobody and the recharge is issued sem
   tomador informado. Never restore "first match wins" here: the first match
   is a coin flip between real people, and the loser gets someone else's CPF
   and legal name on their nota.
4. **Manual binding** — `washfiscal bind --cpf …` / `--cnpj …` (operator
   assertion; promotes `stone_pix` rows to `manual`).

**The registry copy is a cache, and a sale may pay for refreshing it.** Every
binding above resolves against `clients`, which `ingest/clients.py` fills from
the VendPago registry at daemon startup and once a day in `maybe_sync_registry`
(05:00, §7). Nothing else syncs it, so a client who registers in the morning and
washes that afternoon cannot be bound until the next morning — even though the
totem handed us their document on the sale itself, and even though VendPago
knew them at that moment (they had to log in with that number to get the echo
in binding 2 at all). That gap cost Horizonte Azul two anonymous notas on
2026-08-09: nº 531 and nº 534, CNPJ 33.311.387/0001-56 sitting in
`transactions.customer` the whole time, registry copy ~14 h stale.

So when a wash carries a **checksum-valid document that resolves to no
tomador-eligible row**, `Emitter._bind_after_registry_refresh` re-syncs the
registry once and looks again. Three properties make this safe to do on the
money path, and all three must survive any change here:

- It can only **add** an identity the rules already accept. The row still has
  to come from the registry (`tomador_client_by_documento` still excludes
  `stone_pix`), exclusion is still checked, and §4.4b still decides the name.
  It cannot invent a tomador that the ordinary path would have refused.
- It **never blocks emission**. A refresh that raises is logged and swallowed;
  the invoice goes out sem tomador informado exactly as before. Identifying
  the tomador is not what makes a sale declarable.
- It is **rate-limited** (`REGISTRY_REFRESH_INTERVAL`, 300 s). A newly
  registered client binds on the first refresh and never reaches this path
  again; a document that is genuinely absent from the registry would otherwise
  re-ask the ERP on every wash forever.

`registry_refresh` is optional — tests, DR and any caller without an ERP
session pass none, which costs identifications and never money.

A document merely *observed* as a Stone Pix payer (`clients.source='stone_pix'`)
is recorded for later binding but is **not tomador-eligible**
(`tomador_client_by_documento` excludes it). Everything unbindable goes out
**"sem tomador informado"** — that is correct behavior, not a bug. The
registry (`ingest/clients.py`) is the document source of truth: clients register
with their CPF/CNPJ as matrícula and/or card number (all four companies use the
card-number column); only checksum-valid values are accepted. Card metadata
(`Nº Cartão: …`) must never appear in an invoice *description* (`_clean_payer`
strips it).

### 4.4b The legal name (`xNome`) — SEFIN prints what we send

Two facts about the API, both established against the live SEFIN (2026-07-14):

- `xNome` is **mandatory** inside `toma` in the 09/02/2026 layout (NT 009
  makes it optional; we keep sending it, and every rule below still holds).
  Sending only the CPF is rejected:
  `E1235 — the element 'toma' has incomplete content. List of possible
  elements expected: 'CAEPF, IM, xNome'`. There is no "let the government fill
  it in" mode, and the SEFIN API exposes **no** CPF → nome consult.
- SEFIN **copies `xNome` verbatim** onto the authorized NFS-e — it never checks
  it against the Receita registry (a probe sent the literal string
  "NOME QUE NAO DEVE APARECER" with a valid CPF and it came back authorized,
  carrying that text). **Whatever we send *is* the invoice's Nome/Razão
  Social.** It validates the *document* (E0207), never the name.

`clients.name` is self-typed at VendPago registration ("Wilson", "Aline lobo",
"Obras Construcoe") and is **not a legal name**. Building a tomador from it
states a false Nome/Razão Social on a real fiscal document — which is what
invoices 64–81 did before this rule existed. So:

**Only `clients.nome_legal` may become `xNome`**, never a portal/ledger name.
It is cached per document and filled from exactly three sources:

| tomador | source | `nome_legal_fonte` | cost |
|---|---|---|---|
| CPF | SERPRO Consulta CPF (`fiscal/serpro.py`) | `serpro` | contracted, billed per query |
| CNPJ | Receita's public CNPJ base (`fiscal/receita.py`) | `receita` | **free** — razão social is public data |
| either | the operator, reading the Emissor Nacional portal (`washfiscal nome --set`) | `manual` | manual work |

The asymmetry is the whole reason companies were easy and people were not: a
CPF's name is protected and needs a paid contract, while a CNPJ's razão social
is published, so company names resolve automatically with no contract at all.
The public mirrors are free and therefore flaky (measured 2026-07-14: BrasilAPI
429, minhareceita 503, cnpj.ws OK), so `ReceitaCnpj` tries a list in order
(`WASHFISCAL_CNPJ_SOURCES`) — a name is fetched once per company and cached, so
this runs rarely.

With no legal name — no SERPRO contract, an outage, a document not found —
`Emitter._tomador` returns None and the invoice is issued **sem tomador
informado**. Degrading to anonymity is always correct; degrading to a guessed
name is never.

`washfiscal nome --pending` lists the bound CPFs/CNPJs that are transacting
without a legal name — exactly the clients whose invoices are going out
anonymous. A document that could not be named anyway (unbound, excluded,
Stone-Pix-only) never appears, because a name would buy it nothing.

**A name is filled in only for a client who asked to be identified.** This is
the rule `--pending` is most likely to be read as contradicting, so it is
stated here rather than left to judgement: registering on the VendPago portal
is **not** a request to appear on a nota, and neither is having a resolvable
Receita name. On 2026-07-15 the operator reversed a hand-fill of 25 CPFs for
exactly this reason — those people were identified because they *could* be,
not because they had asked — leaving four CPFs and four CNPJs identified.
Anonymous plus a recibo de atendimento is the correct default (§4.7), not a
degraded one.

So `--pending` is a **worklist of who is affected, never a queue to drain**.
Reading it to answer "why is this client's nota anonymous" is its purpose;
walking it top to bottom filling names is the act that had to be undone. The
same rule is why `/identificar` (§4.9) has no list on it at all: a page
enumerating everyone who could be named *is* the bulk-fill button, whatever
the labels say. It requires a free-text record of how the client asked, and
refuses an empty one — a checkbox records only that somebody clicked.

**Never fix this by editing the names in VendPago.** It defeats the rule: a
self-typed field cannot be told apart from a verified one, so the next client
who registers as "Naldinho" is named "Naldinho" on a real NFS-e. The portal is
a place to *read* legal names, never a place to write them.

(Until 2026-07-29 renaming also corrupted the money — the sync keyed clients on
`name_norm`, so a rename inserted a **second** client row while wallet balances
hung off the old `client_id`. `upsert_client` now keys on the document and never
writes `name`, so a renamed client with a CPF stays one row. The prohibition
stands on the first reason alone.)

### 4.4c The disclosed tax rate is never zero

Every NFS-e must state the approximate total tax burden (Lei 12.741/2012). For
a Simples Nacional ME/EPP that is `<totTrib><pTotTribSN>` — `indTotTrib` is
forbidden for ME/EPP (rule E0712), so this field is the *only* disclosure, and
`0.00` in it declares the service **untaxed**. It shipped hardcoded to `0.00`
and every produção invoice up to nº 18 says the tributes are zero; the
operator's hand-made invoice says 6,00%.

It now comes from `WASHFISCAL_ALIQUOTA_SN` (the prestador's own Simples
alíquota, which moves with the 12-month revenue bracket — this is an
**operator-maintained number**, not a constant to hardcode). `Config` refuses
to start on a value outside `(0, 100]`.

**The operator sets it on their own panel** (`admin/aliquota.py`, `/aliquota`),
decided 2026-08-04. The rate belongs to the tenant's accountant, moves on their
schedule, and on a self-hosted install the person who knows it is not the
person with a shell — an SSH-only rate is one that goes stale by default. Five
properties make handing it over safe, and none is negotiable:

- **One marker file in the data dir, never `.env` and never the database.**
  §4.9 forbids the admin surface touching either; `.env` is also where
  `EMIT_SINCE` lives. Precedent: `DR_TAKEOVER` (§4.1) and the certificate
  upload, which likewise writes exactly one file.
- **The marker wins over the environment when present**, because it is the
  operator's most recent statement and the env var is the install-time default
  nobody may have revisited. Both go through `config.parse_aliquota`, so no
  value exists that the page accepts and the next boot rejects. The env value
  is parsed **even when the marker overrides it** — it is the documented
  fallback, and a fallback nobody validates would only be found broken on the
  day the marker went bad.

  **`parse_aliquota` checks the bound on the string it returns, not on the
  float.** `pTotTribSN` carries two decimals, so `0,004` passes `0 < pct` and
  then formats to exactly `0.00` — the one value this section forbids.
  Rounding before the check rather than after is the difference between a
  guard and the appearance of one: the first version accepted it, wrote a
  marker every later read then rejected, and left the deployment silently
  falling back to the environment's rate with a confirmed setting discarded.
  `0,005` → `0.01` is still accepted; it discloses something.
- **Password *and* a fresh authenticator code**, on the certificate window's
  reasoning: a session cookie can be stolen, a live code cannot, and this
  number appears on every future invoice. No throttle ceiling, only the delay
  — reaching the path takes a live session, so a 429 could only lock out the
  operator (§4.9).
- **The daemon restarts itself when it changes** (`Runner.aliquota_changed`,
  compared **by value** so re-confirming an unchanged rate costs no emission
  cycle). The rate is read once by `Config` and copied into every `DpsData`;
  a daemon left running would go on disclosing the old bracket, silently,
  because the document still authorizes. Same shape and same reason as
  `certificate_replaced`.
- **A confirmation has a date, and it expires** (`ALIQUOTA_STALE_DAYS`, 90).
  This is the §7 question asked of a value that *drifts* rather than breaks:
  a stale rate has no symptom at all. Never-confirmed reads as stale too —
  "nobody has ever said this is right" and "somebody said so four months ago"
  are the same risk. Re-submitting the current value is a first-class act: it
  moves the date and nothing else, which is how the signal is cleared without
  inventing a change. `washfiscal status` reports it under `aliquota`, and the
  audit view puts it beside the certificate countdown.

An unreadable marker **falls back to the environment and says so loudly** — a
corrupt file must not stop a daemon that holds a good rate, but the env value
is then not the number the operator last chose, so the fallback reports as
stale rather than passing silently. It never restarts on that state either;
`Config` has already logged it, and restarting into the same fallback would
make a crash loop out of a reporting problem.

What none of this establishes is that the number is *right*. No precheck can
read a business's Simples bracket. The page records a decision and timestamps
it, so "nobody has revisited this" becomes something the system says out loud
instead of something everyone assumes someone else did.

**No `<tribFed>` block is ever sent, and that is the correct document.** The
element is optional in the schema, so the Emissor Nacional renders its absence
as *"Situação Tributária do PIS/COFINS: -"* with *"BC PIS/COFINS: R$ 0,00"* —
which looks like a gap and is not one. On 2026-07-29 that appearance prompted a
build that declared CST 01 / BC = valor / não retidos, matching what the
operator was filling in by hand while substituting the early notas; **the
accountant then confirmed the original document was right and the addition was
not**, and it was reverted the same day (added in `62fe074`, removed in the
commit that carries this paragraph — recover it from there if the advice ever
changes, rather than rediscovering the layout).

For a Simples Nacional ME/EPP the federal contributions are inside the DAS and
`pTotTribSN` above is the whole disclosure. Do not add a federal block because
a portal screen looks empty; 393 archived DPS documents (produção and
homologação) went out without one.

### 4.4d What the tenant sets themselves (`perfil.py`, `/configuracao`)

§4.4c handed the operator one number on the argument that a value belonging to
their accountant, moving on their accountant's schedule, goes stale by default
when only a shell can change it. **That argument was never specific to the
alíquota.** A franchisee's código de tributação, NBS code, município da
prestação, regime de apuração and the wording printed on every nota are all the
same kind of value — their accountant's call, made at onboarding and revisited
after — and all of them were compiled into `.env` or, worse, into
`build_dps_xml` as literals. `washfiscal/perfil.py` holds the definitions,
validation and marker for the ones a tenant may set; the storage rules are
§4.4c's, unchanged and non-negotiable:

- **One file in the data dir** (`config-fiscal.json`), never `.env` and never
  the database. It sits **beside** `ALIQUOTA_SN` rather than absorbing it: that
  marker is live in produção, carries its own staleness semantics and its own
  page, and folding it in would buy tidiness at the price of migrating a file
  the emission path reads on every boot.
- **The marker wins over the environment**, every value through the same
  `validar` the environment goes through, so no value exists that the page
  accepts and the next boot refuses.
- **Validation runs again at read time**, and one bad stored field degrades to
  the environment's value *individually*, with a log line naming it. A file we
  cannot parse at all is reported loudly and treated as absent. Neither may
  stop a daemon that holds a good profile — and neither may pass silently,
  because the environment's values are then not what the operator chose.
- **The daemon restarts when it changes** (`Runner.perfil_changed`), compared
  **by value** so re-confirming costs no emission cycle. Same shape and same
  reason as `certificate_replaced` and `aliquota_changed`: `Config` is read
  once and `dps_data_for` copies it into every `DpsData`, so a daemon left
  running keeps emitting the código de tributação it started with — and nothing
  fails, because the document authorizes either way. That is what makes the
  silence expensive.

**Six literals moved out of `build_dps_xml` into `DpsData`, and their defaults
are exactly the literals they replaced** (`opSimpNac` 3, `regApTribSN` 1,
`regEspTrib` 0, `tribISSQN` 1, `tpRetISSQN` 1, `cLocPrestacao` = `cLocEmi`).
A test pins each one, because a drifting default changes the established shape
of every *future* nota and never the one anybody is looking at.

**What can never join this list**, and why it is not a matter of degree:
`CNPJ`, `cod_municipio` (as `cLocEmi`) and `serie` are concatenated into the
DPS id (§4.3), so editing one re-mints identifiers that dedup and the DR walk
both depend on; `AMBIENTE`, `EMIT_SINCE` and `ROLE` are §4.9's SSH-only list.
`cLocPrestacao` is editable **precisely because** it is the one município that
is not in the id — that separation is the whole reason it could be offered.

**Three enumerated codes are pinned rather than offered**, and this is a
deliberate stop rather than unfinished work. `tribISSQN`, `tpRetISSQN` and
`regEspTrib` are documented inconsistently outside the official leiaute — one
source orders `tribISSQN` 2/3/4 as imunidade/exportação/não-incidência, another
as exportação/não-incidência/imunidade. A validator cannot absorb that,
because **a wrong-but-valid code is authorized, not rejected**: the tenant
picks "exportação de serviço" from a list and every nota carries a
classification nobody chose, with nothing failing anywhere — the §4.4c failure
mode with a dropdown in front of it. §8.4 puts fiscal semantics with the
operator and their accountant, so until the official table is in hand these
stay at the values 500+ authorized notas have established. Adding them later is
a row in `CAMPOS_FISCAL`, not a redesign.

**Two groups, two marker files.** `CAMPOS_FISCAL` (`config-fiscal.json`)
changes what a *document declares*; `CAMPOS_PORTAL` (`config-portal.json`)
changes what a *web page says about the company* — the `Branding` values plus
`endereco`, none of which reach any nota. They are separate because everything
downstream of them differs: the daemon restarts for one and never reads the
other, and the log line explaining a fallback has to name the right
consequence. One shared file would have printed "the notas may not carry the
values you set" when somebody mistyped a WhatsApp number.

**`WASHFISCAL_LOGO_PATH` is not editable and must never become editable.** It
is a filesystem path the portal opens and serves, so a form that sets it is a
file-read primitive aimed at whatever the container can reach. Every other
branding value is text on a page.

**The portal reloads; it does not restart.** The daemon's answer to a changed
profile is to exit and let the supervisor bring it back — that is unavailable
to the portal, where it would mean taking the client-facing page down to change
a phone number, with nothing supervising it on a dev box. So
`portal._reler_identidade` rebuilds `Branding` when the marker's (mtime, size)
moves, checked per request. Only `serve()` arms it: `_Handler` state is
class-level and shared, so a handler wired up by hand has no baseline for "the
marker changed" to be true relative to.

**An empty stored value is a decision, not a fallback.** Reading the marker is
by *presence*, not by truth. Clearing the WhatsApp is how a tenant removes
every contact link from the portal, and treating the empty string as "unset"
would answer "I have no contact number" by publishing the packaged one — which
belongs to another company.

#### The page (`/configuracao`)

- **It shows the nota before it writes anything.** These fields are not
  independently checkable: a valid six-digit `cTribNac` is valid whether or not
  it is *this* business's, and nothing downstream will ever complain. So the
  preview runs the pending values through `emission.dps_data_for` and
  `build_dps_xml` — the same two calls the emitter uses — and shows the document
  that comes out, not a description of it. A preview that agreed with the
  emitter by coincidence would one day reassure an operator about a nota that no
  longer looks like that.
- **Preview and save are different acts.** Preview is behind the session alone:
  it reserves no número (`SAMPLE_NUMERO` is 0, which this system never emits),
  opens nothing for writing and reaches nobody, so a second factor there would
  only teach operators to skip it. Saving asks for the password *and* a fresh
  code, on the certificate window's reasoning — a stolen cookie must not reach
  what every future nota says.
- **Validation happens before the code is claimed** (§4.4c's rule, same
  reason), and reports *every* bad field at once: fifteen inputs answered one
  error per round trip is how a setup page becomes the thing a tenant gives up
  on.
- **All-or-nothing across both groups.** Everything is validated before either
  file is touched, so the ordinary failure — a typo — leaves nothing changed.
  The portal group is written first: what survives a crash between the two
  atomic replaces is a deployment whose *documents* still say exactly what the
  operator last confirmed.
- **A refusal re-renders what the operator typed**, never the stored values.
  Sending back what is on disk after a rejection silently discards the edit and
  shows a page that looks like it worked. `senha` and `codigo` are never echoed.
- `washfiscal status` reports the stored groups under `configuracao`, including
  **`ignorados`** — stored fields being dropped because they no longer validate.
  That degradation is invisible from every other angle: the daemon runs, the
  notas authorize, and the panel still displays the value it saved.

#### Credentials (`/credenciais`, `perfil.CAMPOS_CREDENCIAIS`)

#### Bootstrap from an existing nota (`admin/importar.py`)

Built 2026-08-19 from `docs/onboarding.md` §5. A new tenant must supply a
código de tributação nacional, a regime de apuração and a município da
prestação before one nota can go out, and none of it is knowledge a laundromat
owner has — all of it is already stated on a nota their accountant issued for
them. This reads that nota and fills the form in.

**It lives at the top of `/configuracao`, not on a route of its own** (operator,
2026-08-19). §5 specced three routes and a proposal held in memory keyed to the
session; putting it on the form it fills makes all of that unnecessary. A
proposal *is* a pre-filled form, reviewed in place against the nota preview
below, and the existing save (password + code) is already the confirmation. So
`POST /configuracao/importar` sits behind the session alone and writes nothing,
on `/configuracao/previa`'s standing: a second factor there would be asking the
tenant to confirm a proposal. It has its own rate limiter, not shared with the
connection test, because it is an authenticated call to the Receita with the
tenant's A1.

**It consults produção regardless of this deployment's ambiente**, decided
2026-08-20. The nota being read is a real fiscal document the tenant issued by
hand at the Emissor Nacional, and real documents exist only in produção; a new
install spends its first weeks in homologação, so consulting
`cfg.sefin_base_url` 404s on every genuine nota and the feature is unusable at
exactly the moment it exists for. This is the one place in the program that
crosses the ambiente line, and it is safe because of what the call is: one
authenticated `GET /nfse/{chave}` on the tenant's own A1, emitting nothing,
reserving no número, writing nothing. **Reading produção is not emitting into
it**, and §4.3's separation is about documents this program creates.

Five rules, and none is optional:

1. **It proposes; a human confirms.** Values land pre-filled and labelled *"é
   isto que a sua nota nº N de DD/MM diz"*, never *"isto está correto"*.
2. **It reads an allowlist, never "whatever the nota has".** The real document
   carries `valores/trib/tribFed/piscofins`, because the Emissor Nacional's web
   form emits one and **we deliberately send none** (§4.4, accountant
   2026-07-29, `9ba000c` reverted a build that added it). Copying the fetched
   document's tax blocks would reintroduce it sourced from a nota rather than
   from a decision, in a tenant nobody is watching.
3. **A CNPJ or município mismatch stops everything** — not a warning, not a
   proceed-anyway box. Either the chave is not theirs or the certificate is
   not theirs. The fetch is authenticated with the tenant's own A1, so success
   is itself evidence the two belong together.
4. **It never seeds a DPS número.** `nDPS` and `série` are shown so the tenant
   can see it is the right document, then discarded — our sequence is local and
   starts at 1 per ambiente (§4.3), and importing someone else's número is the
   restore-double-declare failure.
5. **It applies no alíquota** (operator, 2026-08-19). The rate is displayed,
   called out **in red at 0,00** naming produção nº 1–18, and carried to
   `/aliquota` where the tenant confirms it separately. What goes stale is the
   *confirmation*, not the digits, and a rate that arrived by import has never
   been confirmed by anyone asked whether it is still their Simples bracket.

It also refuses to copy the **descrições**: those are templates with
placeholders and a nota carries one rendered instance, so importing one would
freeze a date onto every future nota. `EMIT_SINCE` stays SSH-only — the page
*displays* the nota's date as the floor the cutover must not precede, and says
who sets it.

**No panel page may answer from the `Config` it started with.** The admin
server is long-lived and `Config.from_env` runs once, at startup, so anything a
tenant sets afterwards is invisible to any code that reads `cfg.<field>`
directly. `aliquota.anterior` documents this trap and `pronto._feed` walked
into it anyway: a tenant who chose their shop at 16:10 on a panel that had
started at 16:05 was told by `/credenciais` that the shop was set and by the
checklist, on the same deployment in the same minute, that it was still
missing. **A surface that contradicts itself is worse than either answer
alone** — the tenant cannot tell which half to act on.

Every configuration item now reads the marker with `Config` as a *per-field*
fallback, which is also the honest merge: a marker mentions only what the panel
has set, and what it omits is the environment still supplying it. A test walks
the whole checklist against a deliberately stale `Config` and fails if any item
still reports the startup value. (The daemon is the other half and already
handled: `Runner.perfil_changed` compares the stored profile by value and exits
so the supervisor restarts it, because a daemon left running keeps emitting
with the values its process started with.)

**The shared form stylesheet has one home** (`admin/formulario.py`). It lived
inside `configuracao.py`, and `/credenciais` was written against its classes
without including it: nothing failed, because an unknown class is not an error
in CSS, so that page shipped with **every input, block and button unstyled**.
On a desktop that reads as plain; on a phone it is the difference between a
form and a mess, and it is also why the "already stored" marker sat flush
against its label. `tests/test_estilos.py` now checks every page for classes it
emits and never styles, because this failure is silent and looks like a design
choice.

**The panel is laid out for a phone.** The breakpoint is in the base
stylesheet, so every page has it rather than the three that needed it first,
and **nothing is hidden at narrow widths** — only spacing and type scale
change. A checklist item a tenant cannot see is a step they will not take.

**Two round trips must not destroy what the tenant typed**, and both failures
were found on the pilot 2026-08-19:

- *Testing clears the password.* Secrets are never echoed back, so a successful
  test emptied the box, and the save that followed merged blank-means-keep with
  nothing-to-keep. `credenciais.rascunho_do_form` puts back **only what the
  same request carried** — the rule being kept is that a *stored* secret is
  never shown back, and re-displaying what the browser just sent discloses it
  to nobody new. It is never used on the save path.
- *Saving erases the chosen shop.* `banco`, `oid` and `unidade_nome` are never
  inputs — they exist only inside the chooser, which is only rendered after a
  test — so the ordinary non-secret rule ("absent means empty") wiped them on
  any save without a fresh test, while reporting success. `CAMPOS_UNIDADE` now
  falls back to the stored value, and a malformed chooser value is ignored
  rather than honoured.

**The first save on `/credenciais` needs only the session** (operator, 
2026-08-19). Every later save still needs password and code. The confirmation
exists so a stolen session cannot *rewrite* what this deployment is to
VendPago; on the first save there is nothing to rewrite, the tenant typed the
same password minutes ago to open the panel, and the friction was landing on
the step that decides whether the install works at all. What is given up is one
act on a deployment that has not yet read a sale, and both halves are pinned by
tests so the exception stays visible and stays one.

**The surface runs one script, pinned by hash** (`admin/interativo.py`, added
2026-08-19). The panel was script-free — `default-src 'none'` with no
`script-src` at all — and that is what made an XSS here unable to execute.
"Testar conexão" bought the single exception: it logs into VendPago and scrapes
a token, which takes seconds, and the page showed nothing until the response
arrived. On a phone the natural answer to a dead-looking button is a second
press, which lands inside `conexao.INTERVALO` and is met with a 429 telling the
tenant to wait — the missing feedback was manufacturing the error.

`script-src` names a **sha256 of exactly those bytes and never
`'unsafe-inline'`**, so an injected script still does not match and still does
not run. The hash is computed from the constant at import, so the two cannot
drift; a stale hash disables the script rather than widening the policy, and it
would do so silently, which is why a test asserts the digest against the bytes
the page actually ships. The script marks a button busy and nothing else — it
cannot fetch, store, or navigate — and the button remains an ordinary submit,
so a browser that refuses the script still tests the connection. **If a second
script is ever needed, add a second hash.** The moment this becomes
`'unsafe-inline'` the guarantee is gone for every page on the surface, not only
the one that wanted it.

**Two halves of one credential are refused, never half-saved.** `banco`+`oid`
is the pair the unit chooser posts as one indivisible field, and
`vendpago_username`+`vendpago_password` is refused by `conferir` when only one
of them survives the merge. A half is not a weaker version of the whole: it is
a deployment that can never read a sale while every page reports it configured.
Found on the pilot 2026-08-19, and the mechanism is worth knowing because it
looks like a working save — secrets are never echoed back into the form and
"Testar conexão" re-renders the page, so after a successful test the password
box is empty again. Saving then merged *blank means keep* with *nothing to
keep*: the username and the shop stored, the password stored empty, and the
page answered "Credenciais salvas".

A third group and a third marker (`config-credenciais.json`, mode **0600**),
holding the keys this deployment reaches VendPago, Stone and SERPRO with.
**Every private file goes through `washfiscal/segredo.py`** (2026-11-27): this
marker, `config-admin.json`, the termo marker, the A1 and its backups, and the
decrypted key `load_pfx` writes for mTLS. On POSIX that is the same 0600
before the rename it always was, byte for byte. On Windows (AutoNF) it is a
protected DACL, replaced whole, granting only this account, SYSTEM and Administrators — by SID, because a
pt-BR Windows names the group "Administradores" — plus DPAPI (machine scope)
on the secret-bearing markers, so a copy of the data dir is useless off that
PC. A sealed marker that cannot be opened is an `OSError` and falls back
loudly like any unreadable one. **"This account" can be named instead of
inferred, and only as a service** (`segredo.CONTA_ENV`,
`WASHFISCAL_SEGREDO_SID`, 2026-11-29): AutoNF's setup wizard runs as the
elevated console user, but the files it writes are read afterwards by the
service account (`NT SERVICE\AutoNF`); granted to the wizard's user
they would be unreadable to the one process that needs them. The value must be
a service SID (`S-1-5-80-…`), anything else is refused, because a variable that
could name any account would let a typo grant the A1 to an ordinary user. `os.fchmod` does not exist on Windows, which is
why no other module may set permissions by hand (a test enforces it). Its
own page rather than a section of `/configuracao`: a form that carries a
password should not be the form somebody opens to fix a typo in their street
address. Onboarding a franchisee otherwise means somebody with a shell typing
their VendPago password into a `.env`, which is both a support call and the
worst available way to move a credential between two people.

- **A secret is never rendered back**, so an empty box cannot mean both "leave
  it alone" and "clear it". It means **leave it alone**; clearing is a separate
  checkbox. The other rule — forgetting to retype your VendPago password
  silently stops ingestion tomorrow — is one a browser will eventually trigger
  by autofilling nothing.
- **Never on the panel, and not a matter of degree:** `PFX_PASSWORD` (changing
  it without re-encrypting the A1 does not fail — the daemon keeps signing and
  cannot load the key on its next restart; the certificate page owns it),
  `SERPRO_BASE_URL` (a form that sets where a secret is *sent* is an
  exfiltration primitive, the same reason `LOGO_PATH` is excluded), and the
  admin login itself.
- **VendPago credentials are required only when `PORTALS` is non-empty.** They
  were unconditional, which is right for the box and wrong for a tenant with no
  VendPago at all: they had to invent a username to make the program start, and
  an invented credential is indistinguishable from a wrong one on the day
  somebody reads the logs. The guard moved to where it means something; it did
  not disappear.
- **Secrets never reach the log or an error message.** `Grupo.gravar` logs
  `nome=definido|vazio` for a `sensivel` group, the `_opaco` validator's
  messages never quote the value, and the failed-write branch uses `log.error`
  rather than `log.exception` because that traceback carries what was being
  written. That log is capped, rotated and shipped (§7).
- `portals` is stored comma-joined in a **fixed order**, and
  `Runner.perfil_changed` compares `Config` values through `_como_texto` (tuple
  → joined, `None` → `""`). Without both, the tuple-vs-string comparison
  reports a difference every cycle — a restart loop that stops emission for as
  long as it lasts.
- **A credential can be only half-applied by being saved, and the page must say
  so.** `webhook_secret` was the example and went with the Pix half (§4.6):
  saving it changed what the deployment *checked* while what Stone *sent* was
  fixed at registration, so Pix money quietly stopped reconciling with the
  field correctly set and nothing erroring. No field qualifies today, but
  `credenciais.salvar` still returns which fields actually moved and
  `aviso_pos_save` is still the hook — keep both, and use them the next time a
  credential has a counterpart outside this deployment.

`opSimpNac` is declared rather than assumed but accepts only `3`: everything
else in the document — `pTotTribSN` instead of indTotTrib/vTotTrib, the absent
`<tribFed>` (§4.4c) — is the ME/EPP shape, so another regime is a different
document, not a different constant.

### 4.5 Excluded identities emit nothing

`clients.excluded=1` (set via `washfiscal bind --exclude`, e.g. the
administrator's own CPF) means: none of that identity's washes or recharges
ever generate an invoice, on any path (wash emitter and recharge emitter, both
check it). `WASHFISCAL_EXCLUDED_CUSTOMERS` name-filters at
ingest as defense in depth.

**It is lifted with `washfiscal bind --no-exclude`** (added 2026-08-16, when
the operator lifted their own to demonstrate a totem payment). The flag was
previously one-way — `bind_wallet` treats `excluded=None` as "leave it alone",
so `--exclude` could set it and nothing could clear it short of editing the
database by hand. Note what the exclusion is and is not carrying: a wallet wash
emits nothing anyway (§2, brand `Private Label`) and neither does a hand-added
credit or the wash that spends it, so exclusion only ever governs **card and
Pix** — real money through the processor, which is a real sale. Removing an
exclusion therefore starts declaring that identity's card washes, and that is
the whole of what it does.

### 4.6 There is no reconciliation (removed 2026-08-18)

**The Stone integration is gone in full.** The Pix half went on 2026-08-14
(webhook receiver, shared secret, pre-signed download, CSV parser, and the
`emit_recharge` fallback that had double-declared R$1.432,00 — §4.6b). The
read-only card reconciliation that survived it went on 2026-08-18, and with it
`core/recon.py`, the `washfiscal/stone/` client, the `recon` CLI command, the
`recon` block in `status`, the `unreconciled_stone` card, the three Stone
credentials, and the Stone leg of `dr-rebuild`.

**Why, and the evidence.** The reconciliation compared Stone's card settlement
against this ledger to answer "did every card payment become a nota?". Two
things decided its removal, and the second is the measurement:

1. **It was never an independent view of the money.** VendPago sources its
   transactions from Stone's own ERP API, so both sides of the comparison trace
   to the same upstream. It could only ever catch VendPago mangling or dropping
   a row, which is a narrower claim than "the acquirer says this money exists".
2. **43 runs across 42 days, 574 Stone transactions, zero card discrepancies.**
   Measured on the box 2026-08-18 from `recon_runs`: 41 `ok`, 2 `attention`,
   and both of those were `pix_request_failed: HTTP 400` from the Pix half that
   had already been removed. In its entire life it never once reported
   something the VendPago feed had not.

**What is lost, stated plainly.** The daily cross-check on card money, and one
of the three legs `dr-rebuild` reconstructed from. DR now rebuilds from SEFIN
(the authorized notas, which is the authority) and VendPago (the sales); a
recharge invoice that finds no re-fetched totem event gets a synthetic one, so
nothing re-emits. None of this can change what gets declared, because nothing on
that path ever declared anything.

**What must not follow from this.** The rule §4.6 originally existed to state
survives its own subject: **no inference over settlement rows may ever declare
money.** If Stone or any acquirer feed is ever reintroduced, it reports and
stops there. `Emitter.emit_recharge` does not exist and must not return.

**Two reads of `stone_transactions` are deliberately kept**, and deleting them
is a silent hole rather than a cleanup: `ledger.nao_declarado` and the extrato's
undeclared listing still union the table. It holds 574 historical rows, and an
invoice from that era whose only money link is one of them must not drop out of
the query that answers "is it all declared?" (§4.2). The table and `recon_runs`
stay in the schema, marked HISTORICAL, because schema changes are additive-only
and because `recon_runs` is the evidence for this removal.

The gap the removed fallback nominally covered — a recharge landing while the
daemon is down across midnight, which the today-only totem report then loses
forever — is covered by `core/saldo.py` (§4.6c), which is now the **only**
detector of it. That detector may never grow an emitter. If a real missed
recharge is found, the operator issues it by hand at the Emissor Nacional and
records that: deciding a balance movement is a sale is a fiscal judgement.

### 4.6b The incident that made the reconciliation read-only (historical, and load-bearing)

**Neither the fallback nor the reconciliation described here still exists**
(the fallback removed 2026-08-14, the rest on 2026-08-18, §4.6). This section
stays because it is the *evidence*, and deleting it would leave §4.6 as an
unexplained rule, which is how a removed guard gets argued back in. Read it as
the reason, not as current behaviour.

Everything the wash matcher failed to identify was invoiced **in full** as a
recharge. That fallback was the system's most dangerous line of code: for a row
that was actually an already-invoiced wash, it declared the same money twice.

The fix was that a Pix row must carry a key VendPago also reports. Stone's Pix
CSV `id` column **is** VendPago's `autorizacao` (`A3086…`); the e2e id
(`E1823…`) appears nowhere in VendPago and matched nothing. `parse_pix_csv` is
gone with the Pix half, but `_wash_by_key` still reads `raw.id` for the stored
rows, so the mapping still matters to everything already in the table.

**Incident 2026-07-28.** `authorization_code` was `None` for every Pix row, so
no Pix wash ever matched; the amount+day fallback never fired either (every
wash is R$17,90, so candidates are never unique). All 107 Pix washes from
13/07–27/07 were re-invoiced as recharges at 05:00 daily: **80 duplicate notas
in produção, R$1.432,00 declared twice** (7 more in homologação). It went
unnoticed for 14 days because nothing flagged it.

Three defences were then built on that fallback: exact-key rematching before
emission, an amount/time tripwire that reported a "recharge" landing within
±15 min of an already-invoiced wash, and idempotency on the `stone_key`. They
worked. They were also three guards protecting one inference, and the honest
reading of needing three is that the inference should not have been there:
**removing the emission removed all three problems at once.**

What survives is the one that still earns its place. **`_wash_by_key`** now
decides whether a row counts as *reconciled* rather than whether it gets
*invoiced* — a wash misfiled as unexplained money is a false alarm on the one
list that has to stay credible. It still reads `raw.id` for Pix rows whose
`authorization_code` is empty: everything imported before 2026-07-28 has NULL
there, and re-importing never repairs it (`import_stone_txns` is ON CONFLICT DO
NOTHING). Never narrow it to rows the matcher already saw.

The tripwire (`looks_like_an_invoiced_wash`, `_parse_ts`) and the emission
idempotency went with the emitter. Both existed solely to make a dangerous
declaration safe; with nothing declared, a misclassified row costs a line on a
worklist. Do not reintroduce either as a way of making a new emitter safe —
that is the argument §4.6 wants had in the open.

The rows the incident left behind (seven on 12/07, eight on 13/07 — all washes
that were declared in real time, all recorded as unreconciled Stone money) are
repaired by `scripts/repair_stale_stone_rows.py`. It exists because
`dr.residual_gap` reads the stored columns, not the derived match, and would
present R$268,50 of phantom debt to an operator mid-disaster. It reclassifies
on an exact key only, refuses to touch a row that already carries an invoice,
and aborts rather than commit if the invoice count, the summed total or
`dps_sequence` moved. **It is a one-shot: never generalise it into something
that runs on a schedule.** The 80 duplicate notas are outside its reach and
always will be — those are authorized documents at SEFIN, and no database edit
may pretend otherwise.

### 4.6c The wallet-balance residual detects, and only detects (`core/saldo.py`)

A recharge reaches us two ways and neither is reliable alone: the VendPago
recargas report serves **today only** (§6), so one landing while the daemon is
down across midnight is invisible to it forever. Stone's conciliation file was
the backstop that had been carrying most of the load, and it is gone twice
over: 403 on an explicit deny in Stone's own IAM policy since 2026-08-13, and
then the whole integration removed on 2026-08-18 (§4.6). **This detector is now
the only observer of such a recharge.** One missed today is otherwise undeclared
**silently**, and `nao_declarado` cannot see it, because it reports money whose
nota failed, not money no feed ever reported.

The third observer costs nothing to collect: `fetch_registry` already pulls the
registry listing on every sync and discarded the `Saldo` and `Cashback` columns.
We snapshot them (`wallet_sweeps` / `wallet_snapshots`) and score each window:

```
residual = Δsaldo + consumo_conhecido − recargas_vistas
```

**A positive residual is a question, never an instruction.** `Δsaldo` has three
terms — recargas, créditos manuais, consumo — and one observable, and the
laundromat owner **can hand-add credit**, which is not a sale. Nothing in
`Saldo` distinguishes a hand-added credit from a recharge. So this path may
never emit, not even behind a flag: that is §4.4's rule (anonymous is always
correct, a guess never is) applied to recharges, and §4.6b's incident is what
guessing money into existence costs.

Rules, all of them load-bearing:

- **`saldo.py` may not reach the emitter, `dps_sequence`, or `invoices`.**
  `test_the_module_holds_no_emission_path` asserts this structurally, so the
  change that would break it has to delete a test first — deliberately.
- **Cashback is the discriminator, and the tiers are not encoded.** Client
  recharges generate cashback; hand-added credit does not (operator,
  2026-08-14; 8 of 8 in `recharge_events`, tiered 5/10/15% at R$50/100/200).
  The tiers are inferred from three samples and are promotional: treat cashback
  moving *upward* as the signal, never require a tier to match.
- **The classification is asymmetric on purpose.** Balance up with cashback flat
  is still flagged, loudly. A wrongly-ignored recharge is undeclared tax; a
  wrongly-flagged credit costs a human a glance at a list.
- **Excluded wallets are skipped** (§4.5) — and that *inverts* the ambiguous
  branch rather than merely trimming it. Hand-crediting is confined in practice
  to the owner's own account, which is the single `excluded = 1` row out of 795
  with a wallet id, so on any other wallet "balance up, cashback flat" is
  probably a recharge whose cashback was spent, i.e. probably undeclared tax.
- **Consumption binds by email, then the portal id, then an unambiguous account
  name** — never by `wallet_user_id` alone, which is NULL on every transaction
  (§6). And **the sweep clock is `saldo.agora(cfg.timezone)`**, never a bare
  `datetime.now()`: window membership is a string comparison against `paid_at`,
  which is built in `cfg.timezone`, and a container whose `TZ` differs would
  put the boundaries three hours off the sales they divide.
- **An empty read is not a sweep.** `registrar_varredura` refuses one: recording
  a failed fetch as "every wallet is at zero" would make the next sweep report
  every real balance as an unexplained credit. Same reason an unreadable cell
  parses to `None`, never `0`.
- **Windows are recomputed, not scored once** (`RECOMPUTA_DIAS`). Wallet washes
  backfill for `poll_days` while recharges never do, so a window scored the
  moment it closed understates consumption — which understates the residual,
  the *under*-flagging direction. Recomputation retracts unresolved findings a
  late wash explains, and never touches a resolved one.
- **The remedy is `--resolver`, and it records rather than acts.** The operator
  issues the nota by hand at the Emissor Nacional and says so; the flag then
  stops appearing. Same shape as `nota_eventos` and the panel's `/cancelar`,
  for the same reason. Do not grow a "declare it for me" button here.
- **Read `ultima_varredura` alongside the counts.** Zero findings from a
  detector that stopped sweeping reads exactly like zero from a healthy one,
  which is the confusion this whole section exists to end.
- **Tier 1 needs no portal: cashback that paid part of a wash we saw**
  (`saldo.explicar_cashback`, added 2026-09-26 at the operator's request).
  VendTEF pays a wallet wash from `Saldo` first and takes the shortfall from
  `Cashback`. The residual is computed on `Saldo` alone, so a R$17,90 wash on
  a R$17,30 balance reads as R$0,60 of credit while `Cashback` drops by the
  same R$0,60. Every `credito_nao_explicado` with a cashback drop to that
  date was this (#2, #4, #7 on the box), each closed by hand as "nada a
  declarar", and replaying the rule over every finding on the box matches
  exactly those three. Three refusals bound it: the cashback drop must equal
  the credit **to the cent**; the credit may not exceed the consumption seen
  in the window, since cashback can only have paid for a wash we saw; and
  only a VendTEF `credito_nao_explicado` qualifies (PayBlu has no cashback
  column, and cashback moving *up* is a recharge). **The bound, stated
  plainly:** a missed recharge only ever adds (to `Saldo`, and through its
  cashback to `Cashback`), so it breaks the cancellation by its own amount.
  The one way to hide it is a wash we never saw, worth exactly that recharge
  plus its cashback, in the same window. Recomputation reopens the finding
  if that wash ever arrives, because `_gravar_alerta` clears an automatic
  explanation when either residual or the class moves. It writes
  `explicado_*` like tier 2, never `resolvido_em`, runs before tier 2 in
  `conferir_saldos` so it never costs an extrato request, and is counted in
  `status.saldo.explicados`.
- **Tier 2 asks the portal, and may only ever dismiss** (`saldo.explicar`,
  `VendPagoClient.fetch_extrato`, added 2026-08-15). For a flagged wallet it
  reads `GET /private-label/extratoUsuario/upid/{upid}/quinze-dias/1/format/json`
  — verified against a credit the operator had just added by hand, which is the
  only reason its shape is trusted. **`/quinze-dias/1` is load-bearing:** without
  it the endpoint answers for *today only*, like the recargas feed, and the
  omission fails silently — every alert older than the current day would simply
  find no credit and stay open. A probe run on the day of the movement cannot
  tell the two URLs apart, which is exactly how it was got wrong first
  (corrected 2026-08-16). A hand-added credit is labelled literally
  (`descricao: "Adição manual de saldo"`), carries `venda: null` where a real
  recharge names its sale, and records `usuario`, the person who made it. Four
  refusals bound it, and none may be relaxed without a very good reason:
  **only** `credito_nao_explicado` is a candidate (cashback moving means a real
  recharge, and that branch is not up for automatic dismissal — the fetcher is
  not even called for it); the credits must sum to the residual **to the cent**,
  because a partial match means something else moved the balance and the
  something else is the part that might be tax; a dismissal is written to
  `explicado_em`/`explicacao`/`explicado_por` and **never** to `resolvido_em`,
  so "a machine explained this" stays distinguishable from "a human dealt with
  it"; and a recomputed residual that *moved* clears the dismissal, because the
  arithmetic that justified it no longer holds. A portal that cannot be reached
  leaves the finding open. `status.saldo.explicados` keeps the count visible so
  that a machine dismissing a lot of money is something the operator can watch
  rather than infer from silence.

- **There are two wallet systems, and a residual is only meaningful against the
  balance series it came from** (added 2026-08-16). PayBlu is not another view
  of the VendTEF registry: separate listing (6 wallets against 799), keyed on
  **email** rather than on a CPF-bearing matrícula, identified by **`uplid`**
  where VendTEF uses `upid` — a VendTEF `upid` asked of PayBlu answers **HTTP
  500** — and holding its own balance for the same person. Until this was built,
  `_consumo` summed every `Private Label` row into one figure per client and
  scored it against the VendTEF balance alone, so the operator's two PayBlu
  washes on 15/08 read as R$35,80 of consumption on a wallet permanently at
  R$0,00 and the residual reported a credit that never existed. Nothing could
  have been emitted from it — the alarm was simply false, and this section is
  explicit that a worklist which cries wolf stops being read.

  `payblu_snapshots` therefore keys on `uplid` (it cannot share
  `wallet_snapshots`, whose key is `(client_id, sweep_id)` — one person
  legitimately holds a balance in each), rides the **same sweep id** so both
  series are valued at one instant, and `alertas_saldo` gained `carteira` with
  its uniqueness widened to `(client, carteira, janela)`. On the old key the
  second finding overwrote the first: two real questions became one, and only
  the later-scored one was ever asked.

  **The PayBlu pass is a second loop, not a generalisation of the first**, and
  that is deliberate. PayBlu publishes **no cashback column**, so
  `RECARGA_NAO_DECLARADA` — whose whole discriminator is cashback moving upward
  — is unreachable on that series. Folded into one loop, the cashback term would
  be silently zero for half the wallets, which reads as "cashback flat, so a
  hand-added credit": the wrong branch, chosen by an absence of data rather than
  by evidence. A PayBlu wallet leans on the extrato instead.

  **A PayBlu wallet matching no client by email is left unlinked and unscored,
  never upserted.** PayBlu holds no document at all, so creating a client from
  it would mint an identity with no CPF whose display name is really an email
  address, against §4.4's rule that `clients` is keyed on the document. The cost
  is an under-report, logged where it happens.

- **Tier 2 asks each portal in its own language, and every difference fails
  silently.** `fetch_extrato_payblu` is a **POST** (every GET form answers 200
  with an empty `historico`), takes `uplid`, and offers only
  `/ontem/{0|1}` — today or yesterday, with no `quinze-dias` on that portal.
  That window is **narrower than `RECOMPUTA_DIAS`**, so an alert older than
  yesterday cannot be dismissed from there at all and stays open, which is the
  safe direction. Longer ranges exist only behind
  `POST /private-label/extratoUsuarioDownload/uplid/{uplid}` with `inicio`/`fim`
  — a file download, not wired up. The `explicar` fetcher therefore takes
  `(id, carteira)`: the id spaces do not overlap, and crossing them is a 500
  from one portal and a statement about the wrong person from the other.
  **The payload, by contrast, is identical** — measured 2026-08-16 by adding
  R$1 by hand: PayBlu writes the same `"Adição manual de saldo"` literal with
  the same null `venda`, so `creditos_manuais` parses it with no change. Only
  the retrieval had to be rewritten, and assuming the reverse would have been
  the same mistake as `/quinze-dias/1`.

This detector is what made retiring the Stone recharge fallback safe rather
than reckless, and that retirement happened the same day (§4.6). The two now
watch the same event from opposite sides — Stone's settlement rows and the
wallet's balance — and **neither declares anything**. A recharge that slipped
past the today-only feed shows up on both lists; a human decides. Design notes
and the live measurements: `docs/saldo-carteira.md`.

### 4.6d The acquirer comparison is the only observer of money we never saw (`conferencia`)

Every check above starts from a row in this database. That is their shared blind
spot: **a charge the acquirer approved but the totem never turned into a sale
leaves no row at all**, and so is invisible to all of them at once.
`pending_emission` has nothing to select, `nao_declarado` sees no failed nota,
`extrato` reports no debt, and §4.6c sees no wallet move. The books are
internally perfect and a customer's money is missing from them.

This is not hypothetical. It happened twice in August 2026, both R$17,90, both
Pix, and both found only because the operator compared one day against the Stone
portal by hand on 2026-09-01:

- **05/08, 12:35** — approved at the acquirer, no sale, and the customer paid
  again by card five minutes later. Later returned before settling, so nothing
  was owed; **confirmed by the operator on 2026-09-02**, and that confirmation
  is what closes it. The account statement exported on 01/09 could not: it was
  credits-only (215 créditos, 0 débitos) and a Pix *devolvido* appears only as a
  debit, so that file was structurally incapable of answering the question in
  either direction. **An export that cannot represent the outcome you are
  testing for is not evidence of the outcome it happens to show.** Note also
  what our stored Stone row said: *approved*. **A comparison must read final
  settlement, not capture, or it invents discrepancies.**
- **24/08, 17:30** — approved, kept, and the operator released a machine by hand
  for the customer. A service was sold and paid for, and **it went undeclared**.
  It stayed invisible for eight days. **Declared by hand on 2026-09-02**, on a
  série this installation never mints, per the rule at the end of this section.
  The âncora was read afterwards and still reports `pode_emitir` with no block,
  which is the check that proves a manual nota did not take a número the daemon
  was going to mint. Nothing was written to `invoices` or `transactions`: the
  sale never reached this database, and inventing a row for it here would put a
  second copy of that money in the ledger the emitter reads.

`ledger.conferencia_diaria` puts the two numbers side by side, per day, and a
human diffs them against the portal. What it counts is the whole design:

- **Wallet washes are excluded, and shown in their own column.** Their money
  reached the acquirer earlier as the recharge (§2), so adding them inflates our
  side against a portal that never saw them. Naming that column is cheaper than
  letting someone rediscover the asymmetry mid-reconciliation.
- **Recharges are included.** They are card/Pix at the totem, so the acquirer
  does see them, and a day carrying one is exactly where a wash-only comparison
  invents a difference (24/08 carried R$50,00).
- **`excluded`, `adopted` and homologação-read rows are out**, predicate for
  predicate with `pending_emission`. A comparison built on a different set
  disagrees with our own emitter rather than with the acquirer, which is a
  second bug wearing the first one's clothes.

**It never emits, and there is deliberately no remedy path.** A difference is a
question only a person can answer — sale, estorno, or a machine that took the
money and did not run — and each of those has a different remedy: a nota, a
refund, or nothing. Every answer the two August charges got came from the
operator. This is held by a structural test, the same way §4.6c holds `saldo.py`.

**A nota issued by hand must not use série 1.** The daemon owns that sequence
(`dps_sequence`), so a manual nota takes the número the daemon would mint next;
the âncora then finds it `tomado` and **blocks emission entirely** until
`dr-rebuild --apply` walks the sequence past it. It fails safe and it stops the
business. Hand-issued notas belong on a série this installation never mints.

### 4.7 Client portal: public, read-only, LGPD-bound

The portal serves the public internet. Its promises are load-bearing:

- Read-only DB connection; no session state; **no cookies or client-side
  storage of any kind** — `/privacidade` legally asserts this, so any change
  introducing cookies/analytics/external requests must update that page and
  be a conscious LGPD decision.
- Documents are checksum-validated; malformed input and empty results return
  the **same generic answer** (the portal must not be usable to probe which
  CPFs are customers). Queried documents are not logged.
- Per-IP rate limiting stays. `/privacidade` says a visitor's IP may appear in
  *"registros técnicos temporários"* — since 2026-07-28 those registros are a
  file on disk that rides into the weekly backup, so **rotation is what keeps
  the word "temporários" true** (§7). The queried document is still never
  logged, and that now matters more, not less.
- Invoices for **unregistered** clients carry no tomador, are linked to nobody
  (`invoices.client_id` is NULL) and are intentionally unfindable — the empty
  answer nudges registration.
- **Outside produção every page says so.** The portal is scoped to one
  ambiente and serves whatever that ambiente holds, so on a homologação
  deployment every card, recibo and fallback page describes a nota that does
  not exist at SEFIN. `_aviso_ambiente` puts a banner on all of them, the
  footer stops promising a `nfse.gov.br` lookup that would fail, and the
  DANFSe-unavailable page stops handing out a consulta-pública link for a
  chave the consulta pública does not have. Three details are load-bearing:
  the banner is keyed on **not produção** rather than on `== "homologacao"`,
  so a third ambiente would warn rather than fall through to "this nota is
  real"; `_page` takes `ambiente` as a **required** argument, because a
  default would have to be produção and would make every future call site
  silently unlabelled; and on the recibo it sits **inside `.folha`**, since
  the print stylesheet hides everything outside it and the printed sheet is
  the copy that leaves the building.

  `/cartaz` is the one client-facing page that does *not* go through `_page`,
  and it gets the banner on its own terms. The poster itself is correct in
  homologação — the QR, the hostname and the portal are unchanged by the
  cutover, so a sheet printed during the test keeps working after it — so the
  banner is **screen-only**, and says as much. That is the opposite of the
  hostname-mismatch banner two paragraphs down, which prints precisely because
  the poster it sits on is wrong. The distinction is which artefact is
  defective: there, the paper; here, only the notas behind it.

  The DANFSe's QR is the one place a client is still pointed at the consulta
  pública outside produção, and that is deliberate: NT §2.4.5 mandates the
  code, and the same document carries the §2.4.3 "SEM VALIDADE JURÍDICA"
  stamp, so a client who scans it has already been told what they will find.
  The rule is about *prose that promises a lookup will succeed*, not about the
  mandated symbol.

  The recibo is why this could not be left to the document itself:
  `fiscal/danfse.py` has always stamped *"NFS-e SEM VALIDADE JURÍDICA"* for
  `tpAmb=2` (NT §2.4.3), but the recibo renders from the `invoices` row, which
  carries no `tpAmb` at all. Nobody was exposed — the box is produção and the
  pilot has no ingest credentials — but onboarding puts tenants in homologação
  with real transactions and the QR poster already on the wall, and a client
  who files a test document with their accountant is the failure this closes.
- Fonts/assets self-hosted (no visitor-IP disclosure to third parties).
- **Who the portal says it is comes from `Branding` (config.py), never from
  constants in `portal.py`.** This is the only module that speaks in the
  operating company's name, so it was the only thing standing between this
  codebase and one image serving several laundromats: the trade name, razão
  social, city, CNPJ, WhatsApp, review link and logo were all compiled in.
  They are environment values (or `/configuracao` markers, §4.4d). **Since
  2026-11-29 their packaged defaults are placeholders that name nobody**
  ("Lavanderia", "Razão social não informada", "Cidade não informada", a
  generic `admin/logo.svg`): the code is published as AutoNF, and a default
  that is somebody's real identity is a default every new install introduces
  itself under. The first deployment kept its pages byte for byte by setting
  all seven values plus `WASHFISCAL_LOGO_PATH` in its `.env` *before* the code
  that dropped its defaults was deployed (§7).
  None of it is fiscal — it changes what a page says, never what a document
  declares; the portal's CNPJ is `WASHFISCAL_CNPJ` itself, so the invoice and
  the page can never disagree.

  **The identity varies; the promises do not.** Every assertion on
  `/privacidade` above — no cookies, no third-party assets, the queried
  document never logged, the same answer for invalid and empty — is a promise
  this code keeps for *every* deployment and must stay hardcoded. Only the
  controller's name and the art. 18 channel are per-client, and that channel
  must always resolve to something: with no WhatsApp configured the pages
  route the client to the balcão rather than dropping the instruction or
  rendering a half-built link.

  **The WhatsApp and the review link default to empty, everywhere.** Unlike a
  trade name they *act* — the WhatsApp is the art. 18 channel a customer
  exercises LGPD rights through, the review button rates one specific shop —
  so a packaged value would route one laundromat's customers to another.
  Empty is handled by the pages (the balcão, no button). Until 2026-11-27
  they defaulted to the first shop's on every CNPJ; until 2026-11-29, on its
  own CNPJ only.

  **The colours are a theme, and a theme is data, never code** (`tema.py`,
  since 2026-11-30). A company sets three `#rrggbb` values: primária (text
  and button), destaque (links, focus ring, card stripe) and fundo (the page),
  as `WASHFISCAL_COR_PRIMARIA` / `_DESTAQUE` / `_FUNDO` or on the panel, with
  the usual marker-beats-env precedence. Every other shade is derived from
  them. The first deployment's palette was compiled into the stylesheets
  until then, so every install wore its brand; the packaged palette is now a
  neutral slate and blue, the placeholder logo is drawn in it and served
  recoloured to the deployment's theme, and the box sets its own three values
  in `.env` (`deploy/box/preparar-marca.sh`). Four rules:
  - **No plugin, stylesheet, template or font file, ever.** The process
    rendering the portal holds the A1 and transmits notas; anything a company
    supplies to change a page's look must be inert. Values are parsed to
    integers and re-printed as hex, so nothing typed reaches a stylesheet as
    text.
  - **Readability is checked per field, against fixed references** (primária
    7:1 on white, destaque 2:1 on white, fundo luminance at least 0.7), so it
    holds for any mix of sources: a panel primária over an env fundo still
    reads at 4.5:1 everywhere. The link and secondary-text shades are derived
    to meet 4.5:1, so a pale brand colour never becomes a pale link.
  - **The warning colours are not the theme's.** The not-produção banner, the
    "sem tomador" note and the contact box keep literal colours: a brand red
    must not make "this nota has no fiscal value" look like decoration. The
    DANFSe (NT 008's layout) is not themed.
  - **The admin panel wears the same three colours** (operator, 2026-12-03;
    since 2026-12-07, `admin/casca.py`). It used to be a fixed dark palette;
    it is now light like the portal and takes the `--cor-*` properties
    `Tema.cores()` builds, so the panel follows whatever the company chose in
    setup or on `/configuracao`. The same rules hold there: the ambiente
    strip on every logged-in page and every warning, error and success box
    keep literal colours, and nothing but the three parsed values reaches the
    stylesheet. The frame (menu, strip, colours) is applied to each finished
    page in one place, `_Handler._respond`; the login page and `/inscrever`
    get the colours alone, never the strip or the menu, because neither ever
    told an anonymous visitor which ambiente or whose install this is. The
    panel serves its typeface (the portal's Sora, OFL) from `/fonte`, so its
    policy gains `font-src 'self'` and nothing else.
  - **A bad colour costs the colour, not the portal.** The panel refuses it
    before storing; one that still arrives (a hand-edited `.env`) is logged
    and replaced by its default, alone. Colours do not count toward
    `unconfigured`, for the reason `portal_url` does not.

  With no branding set at all, on any CNPJ, `portal-serve` logs a warning
  and starts anyway. Starting with the wrong name on a page is
  embarrassing; refusing to start takes the portal down over its wording, and
  emission is unaffected either way.
- **The DANFSe is generated here** (§6b), from the archived NFS-e XML, and that
  is what `/danfse/{chave}` serves first. Order: our own render → a PDF already
  cached from the ADN → the ADN → the chave plus the national consultation.
  Rendering first is not a preference: the ADN measured 20% available on the day
  it was suspended, so asking it first meant four clients in five waiting out a
  timeout for a page we could draw immediately. **The archive is not the
  authorization.** A chave is served only when the `invoices` table says it is
  ours — on every one of those routes, including the local render — or
  `/danfse` becomes an open proxy for anything that ever landed in `/data`. An
  archive that will not render falls through to the paths below rather than
  answering 500 on the page a client opened to get their nota.
- DANFSe PDFs: fetched from the **ADN** once (§6 — not SefinNacional, which
  answers 501), cached under `data/danfse/`, and served **only** for chaves
  present in our own `invoices` table (no open proxy). **That cache is
  bounded** (`WASHFISCAL_DANFSE_CACHE_MB`, default 64; `<= 0` disables caching):
  it was write-only and unbounded, and it grows with client downloads — ~236 KB
  per PDF, ~4,7 MB/day at the current emission rate under full uptake — inside
  the `/data` that rides into the weekly HA backup. Same reasoning as the log
  ceiling (§7), and `washfiscal status` reports it under `danfse_cache` for the
  same reason: bounded must be checkable, not assumed. Eviction is LRU by
  mtime, refreshed on every serve — a PDF's own age says when it was *fetched*,
  not when a client last wanted it. Caching must never fail a response: losing
  the cache is a slower download, losing the response is a client who cannot
  get their nota.
- **When the ADN will not serve, the portal hands over the chave — with a 200.**
  Since 2026-08-03 that is an *expected* state, not a fault (§6: NT 008/2026
  suspends the ADN's DANFSe generation API), so `/danfse/{chave}` answers **200**
  with the chave de acesso and a link to
  `https://www.nfse.gov.br/ConsultaPublica/?tpc=1&chave=` + chave — the same URL
  NT 008/2026 §4 makes every printed DANFSe's QR code encode, which is why it
  must stay byte-for-byte official. Three rules here, each one paid for:
  - **Never promise a recovery.** The page said "temporariamente indisponível"
    until the API acquired an end date. A client re-reading that weekly is
    worse served than one sent somewhere that works.
  - **Never answer 5xx for an expected state.** A 502 per client click reported
    a government decision as our server failing, permanently — the monitor
    turns to wallpaper exactly as in §7.
  - **Never let the fallback replace the PDF.** The ADN still answers part of
    the time and a real PDF beats a link; the cache is consulted first, so
    every PDF already fetched keeps being served whatever the ADN does.
  The client-facing label follows the same honesty rule: the card says **"Ver
  nota fiscal"**, not "Baixar PDF", because at the availability measured on
  2026-08-03 a download button would lie four times in five. What none of this
  changes is the money — the nota is emitted, authorized and publicly
  consultable; only our shortcut to a rendering of it is gone.

- **The QR poster (`/cartaz`, `admin/cartaz.py`) is the physical entry point,
  so its URL is the most expensive string in the system.** It is laminated,
  mounted on a wall, and found to be wrong by customers who conclude the
  invoicing does not work. Four rules:
  - **The QR encodes `WASHFISCAL_PORTAL_URL`, never the request's `Host`.** A
    Host header is caller-controlled; building the code from it would let a
    stranger mint a poster pointing elsewhere and hand it to an operator to
    print.
  - **That variable has no default, and must never acquire one.** Every other
    `Branding` value falls back to a generic placeholder, which is merely
    embarrassing on a web page and catastrophic on a poster — it would send a franchisee's
    customers to another laundromat's portal. Unset, `/cartaz` refuses and
    says why. It is also kept out of `_BRANDING_VARS`: a tenant who sets their
    URL but not their name is exactly who most needs the "still
    unconfigured" warning at startup (§4.7 above).
  - **The page verifies itself, and the warning prints.** Serving it from the
    portal's own hostname means loading it proves that hostname resolves,
    routes and reaches this container; when it disagrees with the configured
    one the page says so. Hiding that banner in `@media print` was the first
    instinct and the wrong one — it converts "operator ignores a red box" into
    "operator holds a clean poster with the wrong QR", the silent failure the
    check exists to prevent. A ruined print costs a sheet of paper.
  - **Self-hosted assets and vector output.** Logo and font come from the
    portal's own `/logo` and `/font` (§4.7 — no visitor IP reaches a third
    party), and the QR is an inline SVG so enlarging a poster does not soften
    the code. The hand-made posters in `docs/` pull Sora from Google Fonts and
    carry a fixed-size base64 PNG; they are the design's origin, not a model
    for the served page. Rendering a **PDF** server-side is deliberately not
    done: it would put a headless browser in an image we intend to run ten to
    fifteen of on one VPS, to produce something the browser's own print dialog
    already makes from the `@page` rules.

**The recibo (invoices issued sem tomador informado).** A *registered* client
whose invoice went out anonymous for want of a legal name (§4.4b) is not the
same as an unregistered stranger: they did bind a document, and answering them
"nenhuma nota encontrada" punishes them for a gap on our side. They get a
**recibo de atendimento** instead — printable HTML, generated on demand, stored
nowhere:

- It is **not a fiscal document** and says so twice (it repeats the operator's
  wording: *nota fiscal emitida sem tomador identificado → peça seu CPF na nota
  pelo WhatsApp*). It prints the NFS-e número and chave de acesso so the client
  can verify the real (anonymous) nota at nfse.gov.br. Never present it as a
  nota, and never let a client believe their CPF is on one when it is not.
- It exists **only** for an invoice that is anonymous **and** carries a
  `client_id` — the buyer, recorded by `_emit` from the same ID-based binding
  the tomador rule demands (§4.4). `_client_link_id` refuses `stone_pix` rows,
  so an observed Pix payer who never registered stays unfindable and the bullet
  above still holds.
- **`invoices.client_id` is not a fiscal field and must never reach the DPS.**
  `tomador_cpf`/`tomador_cnpj` say who is *on the document*; `client_id` says
  who *bought it*. Only the first two may become `toma`.
- It **expires 24 h after emission** (`WASHFISCAL_PORTAL_RECIBO_HORAS`),
  enforced on the `/recibo/{chave}` route itself and not merely on the link, so
  a saved URL stops working. It is a nudge to get registered, not an archive.
- Keyed by the 50-character **chave de acesso, never by `invoices.id`** — ids are
  sequential, so an id-keyed URL would let anyone enumerate `/recibo/1,2,3…`
  and harvest names and document endings without knowing a single CPF.
- It publishes the **first name only** and the document masked to its **last
  three digits** (operator's decision, 2026-07-14). Never a full name, never a
  full document, no scripts (the CSP forbids them — that is why the page has no
  print button and tells the client to use the browser's own print/share).

### 4.8 Amounts

All money is integer **cents**, end to end. Never introduce floats into
storage or arithmetic (only `_brl()` formats for display/XML at the edge).

### 4.9 The operator audit view (and what may grow on it)

`admin/audit_view.py` shows the operator the fiscal state of one ambiente:
health, the day-by-day sales-vs-notas table, the pendências, and what has been
cancelled. Since 2026-12-07 (0.1.5) the first page, **Início**
(`admin/inicio.py`), answers one question: is it all right, and is there
anything to do. It reads the same `collect` as the technical page, which moved
to `/saude`, so the two never disagree. Início follows §4.9's money rule
(authorized, cancelled and net on their own lines), never says "every sale
has a nota" outside produção (§4.2c), and every button on it leads to a page
that already existed. It acts on nothing. It is a **separate service from the
client portal**, and the separation is structural, not stylistic:

- §4.7's promises — no cookies, no session state, read-only, the same answer
  for invalid and empty — are what this codebase guarantees *anonymous
  customers*. The audit view serves the **operator** and will grow a login,
  with the session cookie that implies. Different hostname, different process,
  different privacy posture. **The client portal stays cookie-free forever**;
  nothing learned here ever relaxes that.
- Separate processes also mean a slow audit query cannot block a client
  fetching their nota, and the portal cannot acquire session-handling code by
  accident.

**No admin path ever writes `washfiscal.db`.** §4.1's "exactly one daemon
writes" survives the whole admin area: the view opens the database `mode=ro`,
and the certificate upload writes exactly one file — the `.pfx`, never the
database and (see below) never `.env`. Keep it that way — it is easy to hold
and impossible to recover once broken.

**When a page must change the database, it writes a request and the daemon
applies it** (`core/solicitacoes.py`). Two acts need this, both of them
decisions only the tenant can make and both formerly CLI-only, which on the
first deployment was invisible because the person with the shell and the person
a client asks at the counter are the same person:

- **`/identificar`** records a client's legal name (§4.4b) — only ever for a
  client who asked, and with a free-text record of how they asked.
- **`/cancelar`** records a nota cancelled or substituted **by hand at the
  Emissor Nacional**. It reaches SEFIN not at all; it only stops the extrato
  counting a nota the tenant already undeclared. A page that *performed* a
  cancellation would be a way to subtract money from the statement while the
  nota stays live at SEFIN — the duplicate-nota incident inverted.

Three properties make handing this to a web form safe, and none is optional:

1. **A marker cannot do anything the CLI could not.** Applying goes through
   `wallet.set_legal_name` and `ledger.record_nota_evento`, the same calls
   `washfiscal nome` and `washfiscal cancelada` make, with the same refusals:
   a checksum-invalid document, a chave this installation never emitted, or a
   document with no client row is refused rather than applied. `corrigir=True`
   stays CLI-only — the two evento tipos move different money, and only a
   human knows which one happened.
2. **A marker carries its ambiente and is refused in the wrong one**, so a
   homologação decision can never reach produção data.
3. **Refused is a visible terminal state, not a retry.** Markers move
   `pendentes/` → `aplicadas/` or `recusadas/`, the reason is written into the
   file, and the page renders it. Retrying forever would log the same failure
   into a file nobody reads while the tenant, having been told "registrado",
   believes their statement is now right.

The drain is its own cycle phase, ordered before emission so a name confirmed
while the client is still at the counter reaches the notas minted that cycle.

**The page reads state; it never probes.** No SEFIN, no ADN, no VendPago, no
Stone, on any request. Two consequences, both measured on the box: the DANFSe
health comes from the daemon's `runtime_state.danfse_failing_since` stamp, not
a fetch (§7 — one lucky probe reports a healthy ADN in the middle of an outage,
and a page anyone can refresh would hammer the ADN besides); and the
certificate expiry is cached on the `.pfx` mtime, because `load_pfx` is a
94 ms PKCS#12 decrypt against 1.4 ms for the entire rest of a 30-day page.

**One scoped exception: the "testar conexão" button** (`admin/conexao.py`).
The rule above is about *rendering* — a page that reaches out while being read
hammers a service exactly when its operator is worried, and can be made to
reach out by anyone who gets the operator to open it. A button is neither. The
exception holds only while all five of these do, and none is negotiable:

1. **POST only, one explicit click, never on GET or a redirect.**
2. **Base URLs are constants of this program** — `PORTAL_BASE_URLS`,
   `ERP_BASE_URL`, `STONE_BASE_URL`, `serpro_base_url` (SSH-only for exactly
   this reason). Nothing the form posts can select a host. Without this,
   "test connection" is request forgery with a friendly label; the service name
   is validated against a fixed tuple before anything is dispatched.
3. **Rate-limited per service** (`conexao.INTERVALO`), which protects the
   *operator's account*: a VendPago login is a real authentication attempt
   against a portal whose lockout policy we do not know.
4. **Read-only at the far end, and never billed.** SERPRO is tested with a
   token request and never a CPF consultation — those are billed per query, and
   a test button that costs money per click is one nobody presses twice,
   including when they should.
5. **"Unreachable" is never reported as "wrong credentials."** `Resultado`
   carries `indeterminado` for exactly this: an operator who retypes a correct
   password because a page told them it was wrong is the failure the flag
   exists to prevent.

**A `runtime_state` signal is the age of its row, so it is read with
`db.state_age_seconds` — never by selecting `value`.** `last_ingest_ok` is
stamped with no value at all, so the `value` column is NULL on a healthy box:
reading it made the page's "última coleta" card say *nunca*, in red, on a daemon
that had polled one second earlier — permanently, since the column never fills.
A card that is wrong every day is one nobody reads on the day it is right, the
same way a recon reporting `ok` stopped meaning anything (§4.6b). The second
trap is next to the first: `updated_at` is UTC (`datetime('now')`) while the
logs beside it are local, so a naive `datetime.now()` comparison is silently
three hours out — `state_age_seconds` subtracts inside SQLite and cannot drift.
The key names live in `core/db.py` beside the table, because they have more than
one reader and a reader must not have to guess the spelling or the column.

**Ambiente scoping is absolute.** Every page is scoped to one ambiente and says
so in a banner, not a footnote; it defaults to the active one; homologação is
labelled *sem valor fiscal*; and **money is never summed across ambientes**.
This is not an edge case — a franchise tenant lives in homologação for weeks
before their cutover, so void notas are their entire first experience of the
page. The page also draws the `EMIT_SINCE` line (§3), because a history that
changes meaning halfway needs to say so.

**Declared money is never a single number.** The view shows *authorized −
cancelled = net*, plus substituted separately. One total cannot be checked: the
operator has no way to tell a smaller figure that means "we sold less" from one
that means "we cancelled some" — or from one that means the cancellations were
never recorded. Same reasoning as the split on unreconciled Stone money (§7).

**Cancellations are hand-made and invisible to us, so they are recorded by
hand.** Measured against produção on 2026-07-29: `GET /nfse/{chave}` returns a
cancelled nota's **original XML, unchanged and byte-identical in structure to a
live one**; `/eventos` answers `405` to GET (it exists for POST only); the
DANFSe PDF carries no marker; every other candidate read path 404s. So
`nota_eventos` (§5) is the only record, written by `washfiscal cancelada`.

The two tipos are **not interchangeable in the money**:

| tipo | what happened | effect on the declared total |
|---|---|---|
| `cancelamento` | the nota is void, the money is not declared | **subtracted** |
| `substituicao` | our nota is void, a hand-made replacement declares the same money | **unchanged** — subtracting it would under-report |

Because they move different amounts, **a nota carries exactly one event**
(`UNIQUE (ambiente, chave_acesso)` — not `(…, tipo)`): a document is either void
or replaced, never both. Keyed by tipo as well, one nota could hold both, and
`declared_totals` joins `invoices` to this table — so the second row fanned the
invoice into two, counting it twice in `autorizadas` by exactly what
`canceladas` subtracts. `liquidas` therefore did not move, and **recording a
cancellation stopped changing the declared total at all** — the one thing this
section exists to make checkable. Two defences, deliberately different in kind:
the index makes the state unreachable, and `declared_totals` collapses the
events to one row per nota *before* joining, so the arithmetic survives a
duplicate arriving from a restored database or a later schema change.

Re-recording the *same* tipo stays the no-op an idempotent import needs. Asking
for the *other* tipo raises `EventoConflitante` and changes nothing: only the
operator knows which happened, silently keeping the first answer would leave the
total contradicting the record printed beside it, and silently taking the second
would move money on a typo. `washfiscal cancelada --corrigir` is the deliberate
override — the contador reclassifying a cancelamento as a substituição — and it
replaces the record rather than adding to it.

Because that record is hand-kept, it will drift — so the view turns it into a
worklist rather than a hope. `ledger.suspected_duplicates` lists `recharge`
notas carrying the exact amount of a `wash` nota issued the same day and having
no recorded cancellation: the shape of the §4.6b incident, computed over
invoices instead of Stone rows. Against the live database it finds **exactly
the 80 duplicates, exactly R$1.432,00, with no false positives** — the page
would have asked the question before anyone knew to look. It reports and never
acts; a genuine same-amount recharge appearing there is a dismissible false
positive, and that is the right trade for a list nobody is obliged to action.

**That section is a worklist, so it is absent when there is no work.** It used
to close, on every clean page, with an instruction to run `washfiscal
cancelada` — correct advice for whoever holds the shell, and unreachable for
everyone else. On a self-hosted install (§7) the operator is a laundromat owner
whose entire access to this deployment is a browser, so the one paragraph under
that heading was a standing suggestion they could not take, on a page whose
value is that everything on it is actionable. `_eventos` now renders the
heading only when an event or a suspeita exists. Nothing is lost by the
silence: `_money` still carries the `canceladas (0)` line, which is where the
number is checkable, and hiding a zero there instead would break the rule two
paragraphs up that declared money is never a single number. **The suspeitas
worklist is never hidden by this** — it is the §4.6b tripwire, it found all 80
duplicates, and it found them in exactly the state where no event had been
recorded.

**`audit-serve` never serves the ledger without the login** (`admin/auth.py`),
on any host. The guard is deliberately *not* on the bind address: the
deployment that matters is cloudflared terminating TLS and proxying to
`127.0.0.1:8393`, so a loopback bind is no proof of privacy and a host-based
refusal would be a guard that never fires where it is needed. `--sem-login`
waives it and is itself confined to loopback — the `ssh -L` workflow this
started as, now something the operator asks for out loud instead of something
a missing .env line silently produces.

Until 2026-08-18 that guard was implemented as **refusing to start**, and the
distinction between the guard and its implementation is the whole of the
amendment below. Refusing to start was right while a login could only be minted
by someone with a shell. It was wrong for a fleet, because it made first-run
enrolment unreachable on exactly the deployment that needs it: the process did
not exist, so the tenant's page answered 502 and read as a broken deploy. The
server now starts and serves **`/inscrever` and nothing else**, 503 on every
other route. What the old refusal protected is unchanged — no host, public or
loopback, serves the ledger without credentials.

#### First-run enrolment (`admin/inscricao.py`, `/inscrever`)

The **one narrow exception** to "the login is never web-editable", approved
2026-08-10 and built 2026-08-18. Its shape is what keeps the rule intact, and
none of these four is optional:

1. **It requires the login's *absence*, and a session is proof of its
   presence.** The property being protected is that a stolen session must never
   change the login. That is untouched, because the two states are mutually
   exclusive *by construction*: the route is served only while
   `Credentials.load` finds nothing, and the instant it writes one the mode is
   dropped in the same statement that installs the credentials. There is no
   edit path, no reset and no password recovery. Losing a login is still an SSH
   problem.
2. **A bootstrap token gates it**, printed to the container log at startup —
   read with `docker logs` by whoever deployed the tenant and handed over out
   of band. Single-use, 24 h, and a fresh one on every restart while the
   deployment stays unenrolled, so "I lost the code" is a restart rather than a
   support call. It is never rendered on the page, and the page names no
   tenant: an unenrolled hostname discloses that *a* WashFiscal install here is
   unconfigured, which is unavoidable, and nothing about whose.

   **That anonymity is what fixes the shape of the three steps.** The first
   page is generic — what this system does, and what the tenant must have in
   hand (the A1 *as a file*, VendPago credentials, the chave de acesso of a
   nota they already issued by hand, an authenticator) — then the code. The
   termo and the login come only after the code is accepted, because the termo
   names both parties. Before 2026-08-19 the whole thing was a bare password
   form, which asked a laundromat owner to invent a credential for a system
   nobody had described to them; and every prerequisite on that list comes from
   somewhere else, so meeting the third one at step three is an install
   abandoned half-done with a login already minted. The A1 is named as a file
   on purpose: an **A3 cannot work here** (non-exportable key, and this program
   needs the key in memory to sign and to open mTLS), and a tenant who buys the
   wrong certificate finds out after paying for it.
3. **Throttled on the same `auth.Throttle`, the same `_who` key and the same
   ceilings as the login.** An unenrolled admin hostname is the one moment this
   deployment is worth guessing at.
4. **Produção may not skip the second factor.** `exige_segundo_fator` means the
   produção panel refuses to open on a password alone, so an enrolment that let
   it be skipped would mint a login for a page it had just made unreachable.
   The button is absent there, and a hand-made POST asking for it is refused.
   Homologação may skip, for the same reason the relaxation exists at all.

The credential it writes is a marker, `config-admin.json` (0600, atomic), and
`Credentials.load` prefers it over the environment on the same terms as every
other `Grupo` (§4.4d) — **never a merge**: a marker holding a password while
the environment holds a TOTP secret would be a second factor whose first factor
came from somewhere else. A corrupt marker falls back to the environment
**loudly** rather than failing closed, because here "no login" does not mean
"locked" — it means the deployment is handed to `/inscrever`.

Both launchers therefore start `audit-serve` unconditionally. Gating it on the
password line was the same near-miss as `f1ef69f`, one layer out.

**This inverts the publishing order, and only for a self-enrolling tenant.**
The old rule — publish the admin hostname *after* setting the login, because
nothing in the program can catch that order being reversed — assumed the login
arrived over SSH. A tenant who enrols through a browser needs the hostname
first, or there is nothing to open. The rule it replaces is *"never publish a
hostname that would serve the ledger without credentials"*, which is now
enforced by the program rather than by the operator's memory. For a deployment
still provisioned over SSH the old ordering costs nothing and stays the advice
(`docs/vps-traefik.md` §7).

Four properties of that login are load-bearing:

- **A password always; the second factor in produção.**
  `WASHFISCAL_ADMIN_PASSWORD_HASH` (scrypt) is required for the panel to serve
  at all, and `WASHFISCAL_ADMIN_TOTP_SECRET` (RFC 6238, SHA-1/6/30) is
  required *in produção*, where `audit-serve` refuses to start without it
  (`auth.exige_segundo_fator`). Mint them with `washfiscal admin-senha`, which
  prints the lines and **never writes .env**: that file also holds
  `EMIT_SINCE`, and a command that rewrites it in place is one bad regex from
  deleting the cutover guard while changing a password. Both are on the
  SSH-only list below — a page that can re-enrol its own second factor has one
  factor.

  This replaced a flat *"two factors or none"* on 2026-08-13. That rule was
  right for one produção box and wrong for a fleet: the authenticator is
  enrolled by moving a base32 seed from the fleet operator's terminal to the
  tenant's phone, so it made the hardest step of onboarding the *first* one,
  demanded of a deployment that at that moment holds nothing. The requirement
  did not go away, it moved to where it bites. **Four rules keep the
  relaxation from becoming a hole, and none is optional:**

  **No panel form may ask for a code nobody can produce.**
  `auth.sem_segundo_fator` is the single source of truth for that, and every
  confirmation form on the surface goes through it: `/credenciais`,
  `/configuracao`, `/aliquota`, `/termo`, `/certificado`, `/identificar`,
  `/cancelar` and the login itself. **It decides rendering and never
  checking** — `Credentials.check` branches on whether a secret is *enrolled*,
  never on whether a code was submitted, because keying that on the input would
  let anyone skip the second factor by leaving the field blank. So hiding the
  input cannot walk past an authenticator that exists, and where the two would
  disagree the check is the half that decides.

  This is not cosmetic, and it was found on the pilot 2026-08-19. The
  relaxation tells a homologação tenant the authenticator is optional; every
  form then asked for one anyway. On `/credenciais` that is the step which
  connects the sales feed — no feed, no sales read, nothing on the client
  portal, no nota — so the tenant met an unfillable field on the one page they
  had to get past, and read a working page as a wall. The save had accepted the
  password alone the whole time.

  1. **Produção refuses the panel, never the daemon.** Gating emission on a
     login would be a new way for a deployment to stop declaring tax silently.
     The refusal message says so explicitly, because an operator who reads a
     dead panel as a dead deployment starts pulling on the emission path.
  2. **`check` branches on whether a secret is *enrolled*, never on whether a
     code was *sent*.** The other way round, leaving the field blank walks
     past the authenticator. `check` returns `SEM_SEGUNDO_FATOR` (−1, which no
     real TOTP step can equal) and `UsedCodes.claim` treats it as always
     claimable — spending it once would refuse that tenant every act on the
     panel for the life of the process.
  3. **A password may be missing a second factor; a second factor may never
     be missing a password.** `configured` is still false without the hash, so
     nothing is ever reachable on a TOTP secret alone.
  4. **The warning is behind the session.** The checklist item is `ok: false`
     from day one (so `ok`, the conjunction, holds the `/comecar` banner up)
     and the audit page carries a banner naming what the panel reaches — but
     `render_login` never does. Telling an anonymous visitor that this
     deployment is one password away is an invitation.

  Why produção and not everywhere: there the panel reaches the A1 upload
  window, the alíquota on every future nota, whose CPF appears on a client's
  nota and what is subtracted from the statement — over the public internet,
  behind a per-IP throttle keyed on an unvalidated `CF-Connecting-IP`
  (`audit_view._who`). The global ceiling that remains is a flood guard, not a
  brute-force guard, so on that surface the second factor is what the password
  is resting on. In homologação the same panel holds test notas of no fiscal
  value, and that is exactly the deployment someone is trying to get working
  for the first time.
- **A TOTP code is spent when used.** It stays valid up to 90 s (±1 step for
  drift); one read off the operator's phone must not log a second person in
  inside that window.
- **Failures delay, they do not lock out.** The delay is geometric and capped.
  Two things make the "no lockout" half true rather than merely intended, and
  both were missing from the first build. The counter is keyed on the address
  **cloudflared reports** (`Cf-Connecting-Ip`, then `X-Forwarded-For`), not on
  the socket: behind the tunnel every request arrives from 127.0.0.1, so
  counting the socket made one shared bucket that any stranger could fill —
  forty failed logins, trivial to sustain, and the operator's own page answers
  429, the certificate window included. And because that address is an
  unvalidated header, the per-client ceiling is paired with a much higher
  global one (`THROTTLE_GLOBAL_CEILING`): forging the header only splits your
  own bucket, and the global count is what still stops a bot burning the box's
  CPU on scrypt. **`/certificado/janela` has no ceiling at all**, only the
  delay — reaching it takes a live session, so a 429 there could only ever
  lock out the operator, on the one page that renews a certificate whose lapse
  stops emission outright. The residual trade is deliberate and worth knowing:
  while a genuine flood holds the global ceiling, *nobody* can complete a fresh
  login for up to `THROTTLE_WINDOW`. An operator who is already logged in keeps
  the certificate window; one who is not falls back to SSH, which this page has
  never been the only way to reach.
- **Sessions are in memory, never a table.** No admin path writes
  `washfiscal.db` (above) and this is not the file to break that on. A restart
  logs the operator out, which for one person is a feature. The cookie is
  `HttpOnly; SameSite=Strict`, and `Secure` **follows `X-Forwarded-Proto` per
  request, not the bind address** — behind the tunnel the bind is loopback
  while the page is public https, and deciding from the bind would ship the
  session cookie unprotected on exactly that page; deciding unconditionally
  breaks the other direction, where an `ssh -L` browser drops a `Secure`
  cookie in silence and the login loops with no visible error.
- **The response headers are the portal's, not a weaker set.** Both surfaces
  send `default-src 'none'` with `style-src 'unsafe-inline'` and
  `form-action 'self'`, so neither page can run a script or post anywhere else.
  Three directives are pinned beyond that, and the reason differs per
  directive: `object-src 'none'` is **redundant** — it falls back to
  `default-src` — and is written out only because every scanner reports the
  literal directive's absence as a finding, which costs somebody an
  investigation each time. `base-uri 'none'` and `frame-ancestors 'none'` are
  **not** redundant: neither falls back to `default-src`, and the audit view
  sent neither until 2026-08-10, so an injected `<base href>` could retarget
  every relative URL on a page reached with the session that installs
  certificates. Framing was refused by `X-Frame-Options: DENY` alone, which
  every current browser still honours — the gap was real but not the one the
  scan named. Keep the two policies in step; the client portal's is the
  stricter and the one to copy from. There are **two public hostnames now**,
  not three: the Stone webhook was the third and went on 2026-08-14 (§4.6),
  which is the cheapest way to make a surface answer a scan correctly.

The failure message is one string for every wrong factor. Telling a visitor
which one was right is the whole value of having two. **One exception, and only
behind a session:** on `/certificado/janela` a *replayed* code is named as
already used. Logging in spends a code, and the operator who clicks through to
the certificate page seconds later reads the same still-displayed code off
their phone; answering "senha ou código inválido" sends them to check a
password that was never wrong, on the flow that matters most. Reaching that
branch took the right password and a currently-valid code, so it identifies
nothing to a stranger — and it is not counted as a failed attempt.

#### The termo de responsabilidade (`admin/termo.py`, `/termo`)

Built 2026-08-19 from `docs/termo-responsabilidade.md`, whose §5.1 named
`/inscrever` a prerequisite for shipping it. A franchise install had no
artifact recording who decided what: the tenant's A1 sits on a server the fleet
operator has root on, NFS-e go to SEFIN under the tenant's CNPJ at an alíquota
somebody typed once, and nothing told the tenant that the fleet operator does
not check those numbers.

**It cannot move the tax liability** (CTN art. 123 — private agreements are not
opposable to the Fazenda) and does not claim to. What it records is the
*division of decisions*, so that a later dispute has a written answer instead
of a recollection.

Four rules, and the first is the one that matters most:

1. **It never gates emission.** Nothing outside `admin/` may read the marker. A
   tenant who has not accepted keeps declaring tax, because gating the daemon
   on a click would be a new way for a deployment to stop declaring money
   silently — the failure the checklist exists to prevent, inverted. It is a
   `pronto` item and nothing else, and a test enumerates every module that
   mentions it.
2. **The first acceptance rides on `/inscrever`, and that is the whole
   evidentiary point.** On a self-hosted install the tenant has one account; if
   the fleet operator mints it, a marker reading `aceito por <user>` could be
   the fleet operator's own click, and a signature the counterparty can produce
   proves nothing. The enrolment visit is the one moment the person at the
   keyboard is provably the tenant. It is written in the same act as the login,
   so an abandoned enrolment leaves no marker.
3. **Versioned, not dated.** `TERMO_VERSAO` sits beside the hardcoded text, and
   an acceptance of an older version reads as *not accepted*. This is
   deliberately not the alíquota's 90-day staleness: a termo does not rot on a
   calendar, it rots when it is rewritten, and carrying consent forward onto
   words nobody read is the one thing the marker exists not to do.
4. **Re-acceptance on `/termo` takes both factors**, on `/aliquota`'s
   reasoning; *reading* it takes only the session, because a document nobody
   can re-read without a ceremony is one nobody re-reads.

The text is hardcoded on `/privacidade`'s precedent — the identities vary per
deployment, the assertions do not, and a configurable promise is not a promise.
**The fleet operator named in clauses 6–9 is one of those identities**
(2026-11-29): `WASHFISCAL_OPERADOR_NOME` and `_CPF` in the server's `.env`,
never on the panel, because the tenant accepting the termo must not be able to
rewrite who it binds. Both or neither: with either unset (a self-hosted
install, where nobody else administers the server) the clauses say
"terceiro" / "quem administra o servidor" and name nobody. Set to the same
values, the text is byte-identical to what was accepted before, so no
`TERMO_VERSAO` bump was needed. The code used to carry the operator's name and
CPF as constants; it must never again.
Clause 1 names the contribuinte from `Branding`, and falls back to the CNPJ
when `unconfigured` is set: at enrolment the fiscal profile has not been
through the panel yet, and naming *another company* in the clause about who
owes the tax is worse than naming none. `docs/termo-responsabilidade.md` §5.2
still holds the questions for a lawyer (clauses 6, 7 and 8) and the open
business question of operating the fleet as a pessoa física; those change the
text, and changing the text is what `TERMO_VERSAO` is for.

### The certificate upload (`admin/certificado.py`)

The A1 expires yearly and its lapse stops emission outright, so replacing it
cannot stay an SSH-only ritual — not for an operator who is not the author, and
not for a laundromat per container. Four rules hold it:

- **The window.** The upload path does not exist until the operator opens it,
  closes after 15 minutes, and closes again the moment one install succeeds.
  Opening it re-asks for the password *and* a fresh authenticator code: a
  session cookie can be stolen, a live code cannot, and this is the one action
  on the page whose blast radius is every future invoice.
- **The CNPJ in the certificate must match `WASHFISCAL_CNPJ`.** The plausible
  mistake is an operator with two businesses and two `.pfx` files in one
  downloads folder, and it does not fail loudly — SEFIN would authorize
  documents signed by the wrong legal entity under our DPS numbering, and the
  first sign of trouble would be an accountant's question months later. A
  certificate whose CNPJ cannot be read is allowed through: refusing what we
  cannot parse would make an unusual-but-valid A1 impossible to install on the
  day the old one expires.
- **The uploaded file is re-encrypted with the password already in the .env,
  and the operator's export password is discarded.** That is what keeps this
  to *one* file write: a password stored beside the certificate gives every
  install an instant where the pair on disk disagrees, and landing in it means
  nothing can be signed at all. It also keeps the web surface away from .env
  entirely — the file holding `EMIT_SINCE` is not one a form may touch. (The
  re-encryption uses modern PKCS#12 algorithms. Only this program reads that
  file; do not hand it to another tool and expect the legacy cipher.)

  **`WASHFISCAL_PFX_PASSWORD` is the password this deployment stores the A1
  under — never the export password of any particular `.pfx`.** That is the
  whole reason renewal needs no `.env` edit: the operator's export password
  changes every year and differs for every tenant, and re-encryption normalises
  all of them to one value that is set once at install and never again. Two
  installs of this program share nothing here.

  **It must not be empty, and `Config` refuses to start when it is**
  (`_pfx_password`). Empty is not "no password": the re-encryption selects
  `NoEncryption()` and the private key lands in the clear inside the `/data`
  that rides into the weekly backup — with nothing looking wrong, because the
  daemon still signs and the page still installs. `_env` already catches an
  *absent* variable; the likelier state is present and blank, which is exactly
  what `.env.example` shipped until 2026-08-03 — the same template trap as
  `EMIT_SINCE` before 2026-07-28 (§3). The guard is at startup rather than at
  the upload because the upload is the one moment nobody is reading `.env`.
- **Nothing is replaced until the new file parses, dates and matches**, the
  previous certificate is kept (last 3), and the swap is an `os.replace` so no
  reader ever sees half a file. "Dates" is three questions, not one: not
  expired, **not starting in the future** (SEFIN rejects every signature made
  before `notBefore` — the same stopped emission as an expired file and far
  harder to recognise), and **not expiring earlier than the certificate already
  installed**. That last one is the mistake the CNPJ check cannot see: last
  year's `.pfx` from the same downloads folder is valid, is ours, installs
  cleanly, works today, and stops emission on precisely the date the renewal
  existed to move. An installed certificate that cannot be read is not an
  error and never blocks the upload — that is the situation an upload exists
  to fix. And the re-encrypted bytes are **opened again, with the password the
  daemon will use, before anything on disk moves**: `Runner` loads the `.pfx`
  in `__init__`, so installing a file that cannot be reopened is not a bad
  page, it is a fifteen-second crash loop with emission stopped.

**The daemon restarts itself when the `.pfx` changes** (`Runner.certificate_replaced`,
checked once per cycle against the mtime/size of the file it loaded). The
certificate is read once in `__init__` and handed to the Emitter, to
`SefinClient` and to two temp PEM files for mTLS, so a daemon left running
would sign with the old one right through the expiry the renewal existed to
avoid. Rebuilding those in place is the tempting fix and the wrong one — it
swaps the signing identity underneath an emission already in flight. Restart
is a path this program takes constantly and is known to be safe; the
supervisor in `run.sh` brings it back within seconds.

### The nota preview (`admin/nota_preview.py`)

`/emissao` renders **example** notas from this deployment's live configuration:
the fiscal settings as a table, then a wash sem tomador, a wash with an
identified tomador and a recarga — each as a readable summary plus the actual
XML. It answers the question a new tenant really has ("did I set this up
right?") at the only moment the answer is still cheap. A wrong `cTribNac`, a
descrição carrying a dev marker or an alíquota left on someone else's bracket
is otherwise invisible until a nota is authorized, and an authorized nota is
not edited — it is cancelled and substituted by hand.

Four rules, and the first two are the fiscal ones:

- **It reserves nothing.** The `DpsData` comes from `emission.dps_data_for`
  with `SAMPLE_NUMERO` (zero, a número this system never emits) — see §4.2 for
  why the reservation lives only in `_emit`. Tested by making
  `db.next_dps_number` raise, and again against the real `dps_sequence`.
- **It never probes** (the §4.9 rule above): no SEFIN, no ADN, no VendPago.
  Tested by making `socket.socket` raise. This page is refreshed by an
  operator who is *worried*, which is exactly when a probing page hammers a
  service hardest.
- **It is not a fiscal document, and cannot be mistaken for one.** A preview
  has no chave de acesso, because a chave is assigned by SEFIN at
  authorization — so there is nothing to verify at nfse.gov.br and no QR code
  to draw. That is structural, not a disclaimer; it is labelled as well,
  because someone will print it.
- **It shows the document that will actually be emitted, or it is worse than
  nothing.** The fields are parsed back out of the XML `build_dps_xml`
  produced, not described in parallel, and the assembly is shared with `_emit`.
  A preview that agrees with the emitter only by coincidence will one day
  reassure an operator about a nota that no longer looks like that — and it
  will do it silently, on the page they opened *to be sure*.

`/configuracao` embeds the same renderer (`nota_preview.blocos`) under a form
holding values that are *not yet saved*, which is the only difference: the
`Config` handed to it is `replace(cfg, **pending)`, so the four rules above
hold there unchanged. Its alíquota is re-read from the alíquota marker rather
than carried over from the serving process's `Config`, which was built at
startup — a preview quoting a rate the deployment has already left behind would
lie about the one number this system has already got wrong once (nº 1–18).

It is also the seed of the DANFSe this system will eventually have to generate
itself (§6, NT 008/2026): rendering a nota from its own XML is the first
component of that, and the reason the renderer is kept free of config and I/O.
A DANFSe is a legally specified document with mandatory layout, field sizes and
QR placement — this is not one, and must not be dressed up as one until it is.

As this surface grows (certificate renewal, configuration), some
values stay **SSH-only and must never become web-editable**: `EMIT_SINCE` (§3 —
unset does not relax the cutover guard, it deletes it), `LEIAUTE_NT009_DESDE`
(§6 — a wrong date rejects every sale), `AMBIENTE`, `CNPJ`,
`ROLE`, `ADMIN_PASSWORD_HASH`, `ADMIN_TOTP_SECRET`, and anything touching
dedup keys or the DPS sequence. A web form that
can silently turn off the cutover guard is worse than every failure in this
document.

The two admin credentials carry the **one exception on this list**, and it is
deliberately not a softening of it: `/inscrever` may *create* a login where
none exists (§4.9, first-run enrolment), and may never change, reset or reach
one that does. "Not web-editable" is the property; "not web-settable" was only
ever how it was achieved, and it stopped being achievable once the tenant and
the shell-holder were different people. Nothing else on this list has an
equivalent, because nothing else on it has a state in which the value is
absent and the deployment is therefore unusable.

**`WASHFISCAL_PORTALS` is installer-only and must be both portals.** It came
off the panel on 2026-08-19: a laundromat's sales arrive across both feeds, so
reading one is reading half the money, and it is a question with exactly one
right answer. The tenant `.env` template shipped it *empty* until the same day,
because `Config.from_env` used to `SystemExit` when portals were listed with no
VendPago credentials and a brand-new tenant has none. That guard is now
`feed_configurado`, which gates every ERP-touching path on the credentials
themselves — so an empty `PORTALS` no longer buys anything and costs the worst
failure available here: a deployment that reads nothing forever, invisibly from
the panel, with no page able to change it.

**`ALIQUOTA_SN` is deliberately not on that list** (§4.4c), and neither is the
rest of §4.4d's profile. The distinction is not "how scary does it look" but
what the form can reach: these are bounded values, each validated by the same
call the environment goes through, touching no dedup key, no número, no
ambiente and no guard. Their worst outcome is a wrong disclosure or a wrong
classification, to be corrected by substituição — bad, and the reason the pages
re-ask for both factors, but categorically not the class of failure the list
above exists to prevent. The values on that list either delete a guard or
change who this deployment *is*; these state facts about the business that only
the business knows, and keeping them SSH-only is what made them go stale.

### The monthly statement (`admin/extrato.py`)

`/extrato` is the only page here that is a *document* rather than an
instrument. Everything else on the admin surface answers "is this deployment
healthy"; this answers "what did I declare, and what do I still owe" — the
question the tenant's accountant asks, and the one whose answer has to outlive
this program. It is therefore also the only page with an export
(`/extrato.csv`), and the export is the point: a page can be read only where it
is hosted, a file the tenant downloads is theirs.

**The two halves are not symmetric, and the page says which is which.** SEFIN
is the authority on what was declared — lose this database and those notas can
be re-fetched with the certificate. The undeclared half exists nowhere else,
and part of it is unrecoverable by any means: VendPago's
`relatorioRecargasTotensGeral` serves *today* only, with a server-side date
filter that does not work (§6), so a recharge we ingested and have not yet
invoiced is, once the day turns, ours alone to remember. That is the whole
argument for keeping a copy of this database, and it is a different argument
from disaster recovery.

**The halves are keyed on different dates, deliberately.** Declared notas are
grouped by the *local* date of `created_at` (`ledger._local`), which for every
automated path *is* the competência — emission is same-day, so `dCompet` and the
creation date cannot disagree (§4.2). The column is UTC (`datetime('now')`), so
`date(created_at)` is not that date: until 2026-12-09 every nota issued from
21:00 to 23:59 local was counted on the next day, in the audit view, the
extrato, the duplicate worklist and the MCP (September 2026 read R$ 7.942,70
for a competência of R$ 7.996,40). Any new query that buckets notas by day or
month goes through `_local`, never `date()`. Undeclared money is grouped by the day of the sale. Forcing
both onto one date would make one of them wrong: a sale on the 31st invoiced
after midnight belongs to the tenant's takings for the old month and to the
fiscal period of the new one. The page states the rule in its footer instead of
picking a winner.

**What the undeclared half must never contain is the load-bearing part.** It
mirrors `pending_emission` and `pending_recharge_invoices` exactly — the same
`excluded` / `adopted` / Private Label predicates — plus the `EMIT_SINCE` floor.
Every one of those exclusions is money the daemon is *right* never to invoice,
and reinventing the predicates here would put it back on the page: wallet
washes already invoiced as a recharge, rows the operator excluded by hand, and
the entire pre-cutover backlog the operator declared themselves (§3). A
statement that overstates the debt is not a safe direction to err in — it sends
the tenant to their accountant to declare money twice, which is the one outcome
this whole program exists to prevent. The second shape, `nota_falhou`, is the
§4.2 blind spot: phase 1 linked the source row, so the sale has left
`pending_emission` while the money is exactly as undeclared as before. Both
shapes are listed separately because they need different things done about
them, and both are tested in both directions.

`declared_totals` grew `until` rather than the statement growing its own
arithmetic: §4.9's rule that declared money is never a single number is only
checkable if the four numbers are computed in one place. The page and the CSV
are rendered by one handler for the same reason — a spreadsheet that disagreed
with the page it came from would be found by an accountant months later, with
no way to tell which number was wrong.

The CSV is written for the spreadsheet it will actually be opened in:
semicolons, decimal commas, no thousands separator inside a number, and a UTF-8
BOM. This is not cosmetic. A dot or a space inside the number makes the cell
text, silently, and the accountant's `SUM` is then wrong rather than absent.

### The onboarding checklist (`admin/pronto.py`, `/comecar`)

Every other block on this surface answers *"am I running well?"* — it watches a
working deployment for signs that it has stopped. `pronto` answers *"am I
correctly set up?"*, which nothing answered before, and the difference is not
academic: a tenant three minutes into their first install has nothing running,
so every health signal beside it reports the healthy absence of work. It is
§3 of `docs/onboarding.md` and the surface every later onboarding step is
verified through.

Eight items, each with its own `ok` and a `detalhe` written for the tenant
rather than for whoever holds the shell: `certificado`, `login`, `fiscal`,
`aliquota`, `portal`, `ingest`, `cutover`, `policy`. It appears in `status` as
a `pronto` block and renders as `/comecar`.

Three rules hold it, and each exists because its opposite lets a laundromat
believe it is declaring tax when it is not:

- **It reads state; it never probes.** Same rule and same sources as the rest
  of §4.9 — `ingest` is `db.state_age_seconds` on the `runtime_state` row (never
  the `value` column), `certificado` is the mtime-cached parse shared with the
  audit view rather than a second copy of it, and every configuration item is a
  marker file. A page whose purpose is to be refreshed by a worried operator is
  the last one that may reach out when it is.
- **`cutover` and `policy` are items, not warnings, and `ok` is the conjunction
  of all eight.** A tenant in homologação with `POLICY=off` is *correctly
  configured* and *not yet live*, and the page must say both. Making `ok` mean
  only "configured" would let it read `true` on a deployment that has never
  emitted a nota — collapsing the two questions into one boolean is exactly how
  a tenant ends up believing their tax is being declared. The other half is said
  by splitting the render into `ITENS_CONFIGURACAO` and `ITENS_OPERACAO`: the
  first section styles a failure as a defect, the second as a step not yet
  taken. That split lives in the rendering, not in the dict, because a second
  boolean beside `ok` would be a second thing to read wrong.
  Since §4.2c the `policy` item also reads the ambiente: `per_transaction` in
  homologação emits nothing, so the line says so instead of promising "cada
  venda vira uma nota". A green policy line beside a `cutover` line saying
  *nada aqui declara imposto* is the same collapse in miniature, and the tenant
  reads the green one.
- **It never raises.** This is the page a tenant opens *because* something is
  wrong. An unreadable marker or a closed database fails its own item with a
  readable reason and leaves the other seven standing; a traceback there hides
  everything that was fine. That promise extends to **having no database at
  all**: `checklist` takes `conn` as optional and the handler opens it *inside*
  the `try`, because both `run.sh`s start `audit-serve` before the daemon and
  the daemon is what creates `washfiscal.db` — so the newest possible tenant,
  the one this page is written for, is precisely the one with no file to open.
  The audit view proper cannot degrade that far (`collect` reads half the
  schema), so it answers 503 with an explanation instead — never a dropped
  connection, which is the one response nobody can act on.

`login`, `cutover` and `policy` render without a link, deliberately. All three
are set outside the panel — §4.9 keeps the login and `.env` off every web form —
and a link that leads somewhere unable to change the thing is worse than none.
When `docs/onboarding.md` §7 lands, `login` is the item first-run enrolment
reports into.

### 4.9b Owner audit over MCP (`admin/mcp.py`, `mcp-serve`)

Built 2026-12-08 on the operator's request: an AI chat (Meta's Muse was the
one in mind, Claude works the same way) that can answer the owner's audit
questions. **Owner side only.** A client-facing WhatsApp bot that sends a
client their nota is a separate, later decision with its own privacy work
(§4.7's `/privacidade` would have to say so).

It is a remote MCP server: one route, `POST /mcp`, JSON-RPC answered as
`application/json`, stateless, no server-initiated stream (`GET` is 405).
Stdlib only (§8.7); the official SDK's dependency tree is not worth one POST
route on an appliance. Five tools, every one `readOnlyHint`:
`resumo` (sales vs notas per day and the declared money), `pendencias` (the
"is it all declared?" answer: `nao_declarado`, sales with no authorized nota,
held sales, suspected duplicates), `buscar_nota` (by CPF/CNPJ, número, day,
amount), `extrato` (the month, as `ledger.extrato_mes`) and `saude`.

Four rules, none optional:

1. **It reads and never acts.** Everything §4.9 forbids an admin page is
   forbidden here, and more: no write to `washfiscal.db` (opened `mode=ro` per
   call), no marker, no `solicitacoes`, no probe of any external system. The
   panel's acts (identify, cancel, alíquota, certificate) stay on the panel
   behind both factors. The reader is a model that can be prompt-injected by
   whatever text it reads; it must not be able to move money or attach a CPF.
   A test enumerates the write primitives the module may not contain.
2. **Masking happens here, never in the model.** The answer goes to a third
   party. CPF/CNPJ keep three digits (`portal.mask_documento`), a name keeps
   its first word and the last one's initial, the chave keeps its last eight
   digits (a full chave opens the nota at the consulta pública, tomador
   included), SEFIN's response is reduced to its error codes, and **no dedup
   key leaves**: a recharge's carries the client's name. No DANFSe, no XML.
   A document typed into `buscar_nota` is matched, never echoed and never
   logged (§4.7, §7); the log line names the tool only.
3. **§4.9's money rules hold.** One ambiente, the active one, named in every
   answer, with "sem valor fiscal" outside produção; declared money is always
   authorized, cancelled, net and substituted, never one number.
   `ledger.pendencias_dia` is shared with the panel so the two cannot
   disagree about what is pending.
4. **No token, no ledger.** One bearer token, stored as its SHA-256 in
   `WASHFISCAL_MCP_TOKEN_SHA256`, minted by `washfiscal mcp-token`, which
   prints the token and the line and never writes `.env` (`admin-senha`'s
   reason). Unset or malformed means 503 on every request; a wrong token is
   401 through the panel's `auth.Throttle`, keyed like `audit_view._who`.

**One factor, deliberately, and why that is not §4.9's produção rule
broken.** The panel needs two factors in produção because it reaches the A1,
the alíquota, whose CPF goes on a nota and what leaves the statement. This
surface reaches none of that: it reads masked figures. What a stolen token
yields is the masked ledger, and the remedy is a new `mcp-token` and a
restart. If a tool ever gains an act, that premise is gone and so is this
paragraph. A client that needs OAuth (Claude's web connectors) is the next
step, not a reason to weaken the token. That step exists since 2026-12-16 for
AutoNF only (§4.9c): OAuth is a *second* way in, answered only while the
owner's "Conectar ao Muse" connection is on, and every rule above holds for a
token minted that way.

`mcp-serve` binds `127.0.0.1:8394` and the launcher starts it
unconditionally (it answers 503 until a token exists). It is public only
once a tunnel hostname points at it, and that route is the operator's to add.

### 4.9c AutoNF's local panel (`auth.painel_local`, operator 2026-12-16)

AutoNF (the Windows self-install edition) runs the panel on the owner's own
computer, bound to loopback, with no tunnel in front of it. The AutoNF
service sets `WASHFISCAL_PAINEL_LOCAL=1`; **on the box and the VPS it is never
set and nothing in this section exists there** (the pages and POSTs below are
404, the menu does not link them; tested both ways in
`tests/test_autonf_local.py`). `audit_view.build` refuses to start with the
flag on any non-loopback host.

1. **The authenticator is optional there.** `exige_segundo_fator` is false on
   the local panel: produção asks for the password only, unless the owner
   enrolled an authenticator (the wizard offers it, unchecked; the panel's
   `/acesso` turns it on with the QR, the password and a first code, and off
   with the password and a current code). Once enrolled it is always
   demanded (`Credentials.check` is unchanged). Reason: the panel is not
   reachable from outside that computer, and an owner locked out of a phone
   app is a laundromat that stops invoicing. The box/VPS rule (§4.9: two
   factors in produção) is unchanged. On the local panel the login asks
   only the password: there is one login, the installer's, and the server
   supplies its name.
2. **Produção is scheduled from the panel, never written by it.** §4.9's
   "no admin path writes `.env`" holds: `/producao` writes a *request*,
   `dados/virada-producao.json` (version, CNPJ, `agendada_para` = the next
   local midnight, `emit_since` = that date), after the checkbox "Li e
   entendi", the password (and code if enrolled) and a green
   `virada.motivos` (local panel, still homologação, policy
   per_transaction, and pronto's certificate, termo, feed, fiscal, alíquota
   and portal items). While anything is missing the page still shows the
   warning and the caveats, then each missing item with the page that fixes
   it (an alíquota from the installer is still confirmed on `/aliquota`,
   §4.4c). The AutoNF supervisor applies the request through
   `virada.efetiva` when it builds the children's environment, which returns
   the override only once the midnight has passed and only for a marker that
   checks out (CNPJ, version, a local midnight, `emit_since` equal to that
   date — a hand-edited earlier `emit_since` switches nothing). Cancelling
   is possible until midnight (the marker is moved aside, never deleted);
   after it there is no way back short of reinstalling. **§3 is not
   weakened:** `EMIT_SINCE` is the switch date, so no sale from before it is
   ever invoiced in produção, and homologação rows keep their stamp (§4.2c).
   Every act (schedule, cancel, authenticator on/off, Muse on/off/new
   password) is appended to `dados/auditoria-painel.jsonl`.
3. **"Conectar ao Muse"** turns on OAuth on `mcp-serve` (§4.9b) and the
   AutoNF service runs a Cloudflare quick tunnel to the MCP port only — never
   to the panel. The page shows the tunnel address (it changes on every
   restart; the supervisor records it in `dados/muse-tunel.json`) and a
   generated connection password, with copy buttons, "Testar conexão" and the
   Muse steps. The password is made on the first visit and shown while the
   connection is still off (it opens nothing until it is on, and switching on
   keeps it); the address is explained there, since a quick tunnel's exists
   only once it runs. OAuth: dynamic registration accepts only the Muse's and
   Claude's callback addresses (`muse.RETORNOS`), `/authorize` asks the
   connection password through the panel's `auth.Throttle`, PKCE S256 is
   mandatory, codes live minutes in memory, tokens are stored as hashes only,
   and a new password or turning it off revokes every token. Off by default.

## 5. Data model (who writes what)

One SQLite file (WAL). Schema lives in `core/db.py` (executed with
`IF NOT EXISTS` on every connect + additive `_migrate`). On the box:
`/data/washfiscal.db` inside the add-on container.

| Table | Written by | Meaning |
|---|---|---|
| `transactions` | ingest (`ledger.record`), emitters (link `invoice_id`, mark `excluded`) | Every wash/dry row polled from the portals. `adopted=1` = pre-launch backlog, recorded but never emitted. `covered_cents` is legacy (dormant credit model). |
| `recharge_events` | recharge poll (`ledger.record_recharge_event`), emitter (link `invoice_id` / mark `excluded`) | Totem wallet top-ups, the same-day emission source. `stone_key` is dormant since 2026-08-18 (§4.6). |
| `invoices` | `Emitter._emit` / `_transmit` / `resolve_pending` **only** (plus `backfill_client_links`, which writes the non-fiscal `client_id` and nothing else, and `reabrir_rejeitada`, which only moves `rejected` → `unknown` for a rejection that is transient today, §4.2) | One row per DPS. `kind`: `wash` / `recharge`. Statuses: `pending` → `emitted` \| `rejected` \| `unknown`. Never hand-edit. `client_id` = who bought it, **not** who is on the document (§4.7); it never reaches the DPS. |
| `clients` | registry sync, `wallet.upsert_client` / `bind_wallet` / `client_by_documento` / `set_legal_name` | Identity registry. **`cpf`/`cnpj` are the identity key** (11 vs 14 digits; companies register a CNPJ), then `email`/`wallet_user_id`; `name_norm` (accent/case-folded) is only a fallback for rows with none of those, and only when it matches exactly one row — it was UNIQUE until 2026-07-29, which merged people who share a first name and discarded 27 CPFs (§4.4). `source`: `vendpago_registry` > `manual` > `stone_pix` (only the first two are tomador-eligible). `name` is self-typed and never reaches an invoice; only `nome_legal` (Receita, §4.4b) may. `payblu_uplid` is that person's wallet id in the **other** private-label system, linked by email and NULL for almost everyone. |
| `stone_transactions` | **nothing, since 2026-08-18** | Historical: Stone settlement rows (574 of them). Still **read** by `ledger.nao_declarado` and the extrato's undeclared listing, deliberately: an invoice whose only money link is one of these must not drop out of the query that answers "is it all declared?" (§4.2, §4.6). |
| `pix_files` | **nothing, since 2026-08-14** | Historical: Stone Pix CSV URLs the webhook once delivered. Kept because schema changes are additive-only and because it is the record of what Stone sent; the receiver, the download and the importer are all gone (§4.6). Do not repurpose, and do not read `attempts`/`processed_at` as live signals — `recon.health` no longer reports them. |
| `recon_runs` | **nothing, since 2026-08-18** | Historical: 43 runs, 2026-07-07 to 2026-08-17, 41 `ok` and 2 `attention` (both the already-removed Pix request). Kept because it is the evidence for removing the reconciliation (§4.6). |
| `nota_eventos` | `washfiscal cancelada` (CLI) **only** | What the operator did to a nota afterwards at the Emissor Nacional. SEFIN does not report cancellations back (§4.9), so this is the only record. `invoices` is never touched by it. **One event per nota** — idempotent on `(ambiente, chave_acesso)`, and the other tipo is refused rather than added (§4.9); `cancelamento` subtracts from the declared total, `substituicao` does not. |
| `dps_sequence` | `db.next_dps_number` inside the emission transaction **only** | Monotonic per `(ambiente, serie)`. Read without advancing via `db.last_dps_number` — that is how §4.2b asks SEFIN about the next número, and why looking needs a function that cannot reserve. |
| `runtime_state` | `db.mark_state` / `db.clear_state` (daemon) | Operational key/value liveness signals: `last_ingest_ok`, `danfse_failing_since` and `ancora_bloqueada` (§7). **Nothing fiscal**: losing this table must never change what is emitted, and no emission path may read it — the anchor gate reads `Runner._ancora` in memory, and this row exists only so `status` can report it from another process (§4.2b). |
| `payblu_snapshots` | registry sync (`clients._sync_payblu` → `saldo.registrar_payblu`) | The **PayBlu** wallet balances, keyed on PayBlu's own `uplid` and hung on the same sweep id as the VendTEF pass. A separate table because `wallet_snapshots` is keyed `(client_id, sweep_id)` and one person holds a balance in each system (§4.6c). Detection only, like the two below. |
| `wallet_sweeps` / `wallet_snapshots` | registry sync (`clients.sync` → `saldo.registrar_varredura`) | Wallet `Saldo`/`Cashback` read off the listing we already fetch. Change-only: a wallet gets a row when its numbers move, and is valued at every later sweep by the last row at or before it. **Detection only** — no emission path may read these, and an empty read is never recorded (§4.6c). |
| `alertas_saldo` | `saldo.verificar` (insert/refresh/retract), `saldo.resolver` (record the human's answer), `saldo.explicar` (record the portal's) | Wallet credit no feed accounts for. A worklist, never an instruction: unresolved rows are recomputed and may be retracted by a backfilled wash; resolved ones are never touched. `resolucao` says what the operator did at the Emissor Nacional; `explicacao`/`explicado_por` say the portal's extrato accounted for it as a hand-added credit, and are cleared if the residual later moves. Keep the two apart (§4.6c). `carteira` names which wallet system the finding is about, and is **in the uniqueness key** — one person can hold a residual in each at once. |
| `wallet_credits` / `wallet_movements` | dormant | Retired pre-invoiced-credit model; kept in schema in case the accountant mandates it. Do not repurpose. |

## 6. External systems — hard-won facts (do not rediscover these the hard way)

### VendPago / erpvending (operator portals)

- **Reached only through the ERP seam** (`ingest/erp.py`, 2026-11-27). Code
  outside `ingest/` gets its client from `erp.cliente(cfg)` and calls the
  `ClienteERP` surface; a test fails on any module that names
  `VendPagoClient` itself. `WASHFISCAL_ERP` (default `vendpago`, unknown
  refuses to start) selects the client and is **installer-only, like
  `PORTALS`**: dedup keys are per ERP (§4.3), so changing the ERP of an
  installation that has issued notas is a new installation, never a setting.
  The seam is the surface the code calls today, not a redesign; the registry
  sync and the wallet extratos (§4.6c) remain VendPago-specific until a second
  ERP exists to design them against. They run on every installation through
  the seam's client but with methods outside `ClienteERP`, so a second ERP must
  provide both or have those call sites redesigned; what it does without a
  registry (whose CPF goes on the nota) is the operator's decision. An empty
  `WASHFISCAL_ERP=` is unset, not unknown.
- Auth: scripted browser-less handshake — ERP login → scrape rotating SSO
  token from the home page → per-portal token redirect mints that portal's
  session (`ingest/client.py` docstring). Sessions expire; every fetch path
  must handle `SessionExpired` by re-login.
- **A unit is `banco` AND `oid`, never `banco` alone.** The redirect the ERP
  puts on its own home page is
  `/banco_redirect/{banco}/oid/{oid}/client_redirect/`, and this program sent
  it without the `/oid/` half until 2026-08-19. That worked, and the reason it
  worked is the reason it was dangerous: the only login it had ever run against
  owns one operator (`quantidade_operadores: 1`), so the ERP falls back to the
  session's active unit and the fallback is right by luck. A franchisee with
  several units would have been polled on whichever unit their session last had
  active — i.e. a container invoicing another laundromat's sales under this
  tenant's CNPJ, silently. `WASHFISCAL_OID` is **optional and empty means the
  pre-2026-08-19 request byte-for-byte**, so adding it cannot change what an
  installed box ingests; onboarding sets it from the ERP rather than by typing.
  This is what §8's "see §6 on `oid`" was pointing at for the two-filiais case.
  **`WASHFISCAL_BANCO` has no default** (2026-11-27). It fell back to
  `op_lavanderia_x__centro`, which on a franchise-owner login — one that
  reaches every unit — would have read the first shop's sales into another tenant
  and declared them under that tenant's CNPJ. `feed_configurado` now requires
  it, so no sales path reaches the ERP until a unit is chosen; listing the
  units (`conexao`) does not need one. The box sets it explicitly in `.env`.
- **The unit list is readable, and picking from it is onboarding's job.**
  `POST {ERP}/dd-operadores-clientes/getSelecionado/format/json/` returns
  `operadorDefault{operador,oid,banco,suspenso}`, `quantidade_operadores`, and
  the current selection. `client.listar_unidades` reads exactly that and
  **refuses rather than guesses** when the count disagrees with what it parsed:
  a short list handed to a franchisee is how the wrong laundromat gets picked.
  Two rules on that controller:
  - **Never call `setOperador` or `setCliente`.** They are writes that move the
    *tenant's own* ERP session to a different unit. Reading which units exist
    is ours to do; changing what their account has selected is not.
  - **That response also carries an MD5 of the operator's VendPago password**
    plus their session tokens, in `user`. Nothing may store, log or return it —
    take the four unit fields and drop the rest (§7 caps and ships the log).
- Washes: `POST {portal}/relatoriogeral/relatorioVendasGeral/format/json/dia/{YYYY-MM-DD}`
  (XHR header) → `consumos[]`. Works for past days (`poll_days` backfill).
  `WASHFISCAL_POLL_DAYS_INICIO` (unset = `poll_days`) widens only the
  daemon's **first complete poll after it starts**, so an install on a PC
  that is switched off at night (the Windows edition sets 7) catches up the
  days it missed once, instead of polling a week of reports every cycle. A
  failed first poll keeps the wide look for the next cycle. Dedup makes the
  replay a no-op; a wash caught up this way is declared with the competência
  of the day it is emitted (`dCompet` follows `dhEmi`, §4.2), exactly as any
  late emission already is.
- Recharges: `relatorioRecargasTotensGeral/format/json` → `recargas[]` —
  **today only; the `/data/{date}` filter is broken server-side** (every
  format/method returns `[]`, even for the current day; verified
  2026-07-12). Continuous polling covers it; downtime across midnight loses
  the day's feed, and since the Stone reconciliation was removed (§4.6) the
  only thing that still notices is `core/saldo.py` (§4.6c).
- Recharge records carry **no id, NSU or CPF** — only the account name,
  brand, amount, cashback, timestamp.
- `usuario_pl_email`/`usuario_pl_nome` are set **only** on wallet (Private
  Label) payments. A logged-in user paying Pix/card appears only in the
  composite `usuario` string (§4.4.2).
- ~~**`user_pl` is not in the consumos payload at all.**~~ **Wrong, corrected
  2026-08-16.** `user_pl` *is* sent — on wallet sales, which were the rows being
  silently discarded (below), so the 569-of-569 NULL measurement was taken on a
  population that had already excluded every row carrying it. **The email is
  still the wallet key** and `saldo._consumo`'s email-first binding is still
  right; only the stated reason was wrong.
- **A wallet sale has no `idTransacao`**, and `normalize` used to return None
  for any row without one — so every wash paid from balance was dropped before
  reaching the database, without a log line. Measured 2026-08-16: 7 rows in 7
  days, R$125,30, all with `user_pl` set and `bandeira`/`rede`/`nsu` null. They
  are identified by **`vid`** (the sale id, matching the extrato's `venda`),
  which is a **different series from `idTransacao`** — the same integer can be
  both — so their dedup key is namespaced `{system}:pl:{vid}`, a new shape for
  a new row class rather than a change to the existing one (§8.5).
  **They are stamped `payment_brand = 'Private Label'` at normalize time, and
  that stamp is load-bearing**: every guard keeping wallet washes out of
  emission is written `payment_brand IS NOT 'Private Label'`, and SQLite passes
  a **NULL** brand straight through it. Ingesting these rows as they arrive
  would hand washes already invoiced at recharge time to the emitter and
  declare them a second time. Two tests fail if the stamp is removed.
- Registry: `POST {vendtef}/private-label/usuario` → HTML table, `upid` in
  the row links. CPF = any checksum-valid 11-digit matrícula/card value.
  **The listing paginates, and the all-empty form is no longer "list all".**
  VendPago switched on server-side pagination on **2026-09-04**, default page
  10, driven by two hidden inputs the form gained: `pagina` and `limit`. The
  POST that had returned all 818 users began returning the first 10, and
  nothing raised: a short page is indistinguishable from a small registry.
  `limit` is *not* honoured (every value still yields 10), so the only way to
  read the registry is to walk `pagina` to the end — `fetch_registry` pages
  until the reported total (`Mostrando 1–10 de 824 usuários`), an empty page,
  or a page identical to the previous one, that last guard being what stops a
  portal which ignores `pagina` from being paged forever.
  **The same release changed the columns.** Old: `Nome | Matrícula | Nº Cartão
  | Grupos | Saldo | Cashback | Total`. New: `Usuário | Grupos Vinculados |
  Saldo | Cashback | Total | Agendamento | Ações`, with name and document
  merged into the first cell as `<strong class="vendpago-table-title">` plus
  `<span class="vendpago-table-subtitle">Cartão NNN</span>`. So Saldo moved
  from column 5 to column 3 and **Agendamento took the old Cashback slot**.
  Money is therefore read **by header label**, positionally only when the
  listing carries no header row — the same "parse by label, never
  positionally" rule PayBlu has always had, now applied to both tables.
  What this cost, and why it was survivable: for three days the sync read 10
  anonymous users with no balances, which froze `wallet_sweeps` and blinded
  §4.6c (`conferir_saldos` only recomputes on a new sweep id) and cascaded
  PayBlu to zero (it rides the VendTEF sweep). **No data was corrupted and no
  money moved**: the wrong columns yielded no checksum-valid document, so
  `upsert_client` keyed on `upid` and its UPDATE never touches the name, and
  the `saldo is not None and cashback is not None` guard refused to record a
  reading rather than record a wrong one. Degrading to *unparseable* instead
  of to *silently wrong* is the property that made this a three-day blind spot
  and not a fiscal incident — preserve it in any future parser.
- **PayBlu is a SECOND private-label system, not a second view of that one**
  (mapped 2026-08-16). Same form POST, different portal, and nothing else
  matches: 6 wallets against 799, columns `Usuário (Email/Celular) | Nome |
  Cliente | Quota Diária | Saldo | …`, no document anywhere, and the id is
  **`uplid`** — carried in `<tr id="N" data-name= data-email= data-credito=>`
  rather than in a row link. `data-credito` is already cents. **Parse it by
  label, never positionally**: pointing the VendTEF parser at this table stores
  the email as a name and the establishment as a card number, and a document
  would then be read off the wrong column. Its statement is
  `POST /private-label/extratoUsuario/uplid/{uplid}/format/json/ontem/{0|1}` —
  a POST, and today-or-yesterday only (§4.6c). A VendTEF `upid` asked of PayBlu
  answers **HTTP 500**, not 404.
- Data quirks: names are user-typed (misspellings, nicknames — "Graca" is a
  real example); `preco` is cents; PayBlu uses `valor_pago`.

### Stone (acquirer)

- Card settlement XML: available D+1 morning per reference date, **no payer
  documents at all**; credit-card captures can surface days after the sale.
- **The Pix half was removed on 2026-08-14 (§4.6).** What it was, kept so the
  facts are not rediscovered if anyone reconsiders: Pix CSV was **webhook-only**
  (no polling API) — recon fired an async file request and Stone POSTed a
  pre-signed URL to a registered receiver. Payer documents in the CSV are
  **masked** (`***XXXXXX**`), so they can never equal a stored CPF and must
  never be used to "fix" identity. `id` = VendPago's `autorizacao`, while
  `pix_transaction__e2e_id` matches nothing on the VendPago side; a wash paid
  by Pix and a wallet top-up paid by Pix arrive as ordinary rows in the same
  file and **only the key tells them apart** (§4.6b). One webhook per API key.
- **It has been broken on Stone's side since 2026-08-13 regardless.** Every
  conciliation URL returns 403 with an explicit deny in Stone's own
  `arn:aws:iam::225119802328:policy/Zona-Segura-Policy`. An explicit deny
  overrides every allow, so nothing on our side could lift it. Not expiry (the
  URLs were signed valid to 2026-10-01 and the first failure came 24 s after
  delivery), not SigV2 deprecation (the signature validated), not a missing
  object, not our own allowlist. Box egress at the time: 186.218.61.21.
- **The exposure that closed with it.** The pre-signed URL was the one URL in
  the system we did not choose, arriving on a public endpoint, and the response
  was parsed **as transactions** — so an unfiltered fetch was both an SSRF into
  whatever the box can reach and a way to invent washes that were never sold.
  It was allowlisted to exactly `stone-reconciliation-prd.s3.amazonaws.com`
  (https only, exact hostname, port 443, public addresses only). Removing the
  feed removes the sink. **If anything like it is ever reintroduced, the
  allowlist is not optional and must never become a domain suffix** — a
  `*.s3.amazonaws.com` pattern accepts any bucket an attacker can create.

### SEFIN Nacional (gov.br NFS-e)

- mTLS with the ICP-Brasil A1 certificate; XML signed RSA-SHA1 (yes, SHA1 —
  mandated by the standard; do not "upgrade" it).
- **The A1 certificate expires 2026-08-06.** Renew it from the admin page
  (§4.9) or with `washfiscal-cert novo.pfx` before that date, or all emission
  stops — the certificate both signs the DPS and opens the mTLS connection, so
  an expiry fails every transmission at the TLS handshake, which the ledger
  cannot explain. The daemon now counts the days down (§7); do not rely on this
  note staying current.
- **A deploy never overwrites the box's certificate.** `install-on-box.sh`
  copies the bundle's `certificado.pfx` only when the box has none, and
  otherwise leaves it beside the live one as `.pfx.new` — the same rule it
  already applied to `.env`. It used to copy unconditionally, which was
  survivable only because `washfiscal-cert` syncs the repo copy as it installs.
  The admin page cannot do that: it renews on the box, from a browser, with no
  repo in reach. Unconditional, the next `washfiscal-deploy` would silently
  restore the expired file and emission would stop days later for no visible
  reason. To push the repo's copy deliberately, use `washfiscal-cert`.
- **The chave de acesso is 50 characters, not 50 digits.** NT 009 release 3
  (official cronograma of 27/11/2026: produção 07/12/2026, still "inicial")
  builds its nine-digit random code from the DPS série plus four *alphanumeric*
  characters, and the NT 009 schema already admits letters in the CNPJ stretch.
  `fiscal/chave_acesso.py` is the only definition of the shape: the portal's
  `/danfse` and `/recibo`, our DANFSe, `/cancelar`, `/importar` and
  `cancelada --from-file` all ask it. **Never write `\d{50}` or strip letters
  from a chave again**: the nota is authorized either way, and it is the client
  who gets "não encontrada". It stays ASCII `[0-9A-Z]` because the portal uses
  it as a file name. The release's own text was unpublished on 2026-12-02, so
  upper case is taken from the NT 009 schema; check the first real one.
- `E999` = uncatalogued internal SEFIN error, observed environment-wide
  during outages → transient, retryable. `E0207` = tomador document rejected
  against the live Receita registry (see §4.4). HTTP 5xx → retryable.
- **`E0008` ("a data de emissão da DPS não pode ser posterior à data do seu
  processamento") is a race, not a defect.** `dhEmi` is our clock floored to the
  second; the comparison is against SEFIN's, and we lose whenever theirs reads a
  few milliseconds behind ours. Measured on nº 405: a **17 ms** margin, with no
  standing skew — box, dev machine and `sefin.nfse.gov.br`'s `Date` header all
  agreed to the second. So it is unpredictable and recurs, and it is transient
  (§4.2): retransmitting the same signed XML carries the same `dhEmi`, which is
  unambiguously past by the next resolve pass.
  **Do not "fix" this by backdating `dhEmi`.** `dCompet` derives from the same
  timestamp, so a margin subtracted just after midnight moves the competência
  into the previous month — trading a self-healing retry for a silently
  misdated nota, which is the far worse failure.
- **`E0160` ("a opção de situação perante o Simples Nacional, do prestador,
  informada na DPS não está de acordo com o cadastro") is treated as transient**
  (operator's decision, 2026-11-27). It reads like a verdict on our document,
  but on 2026-11-26 produção DPS 2270–2275 (09:51–10:48 -03:00, 6 × R$17,90)
  drew it while DPS 2269 before and 2276 after — same competência, same kind
  of sale, byte-identical `opSimpNac`/`regApTribSN`/`regEspTrib` — were
  authorized: SEFIN's view of the Simples registry flickered for an hour. Those
  six were dead-lettered under the old rule. The accepted cost: if the
  prestador's regime ever *really* changes, sales retry instead of stopping, and
  the signal is `status.nao_declarado` growing in money, not a rejected count.
- **`E0715` / `E1632` / `E1206` do not mean what they say they mean.** Anexo I
  spells each of them out as a list, and the last item is "LCR indisponível ou
  inválida" — so the same number covers "your certificate is bad" and "we could
  not reach the CRL to find out". `E1206` is the transport-level one
  ("Certificado de Transmissão - Erro de acesso a LCR"), `E0715`/`E1632` the
  signature ones. Treated as verdicts they dead-letter money over an outage in
  a third party's revocation list; see §4.2 for how they are classified. The
  general lesson is worth more than the three codes: **read the rule text in
  Anexo I before adding a code to either list** — the `Descricao` SEFIN returns
  is a summary, and several summaries lose the transient half of the rule.
- `E1235` = schema violation. Notably: `toma` without `xNome` (§4.4b). Its
  `Complemento` names the elements the schema expected at that point — that
  message is how the structures in this system were established, so read it
  before guessing at a layout.
- **Two DPS layouts share `DPS_VERSION` 1.01, and no document is valid under
  both.** Produção restrita has required NT SE/CGNFS-e 009 since its XSD of
  20/10/2026 (NotaNaMao drew E1235 there on 17/11 with the older layout, and was
  authorized once it switched). Produção keeps the 09/02/2026 layout until SEFIN
  switches it. gov.br/nfse states **01/12/2026** as the target for NT 009
  releases 1 to 3 in produção, with the older layout in force until 30/11
  (checked 2026-11-17), but also says a formal cronograma is still to be
  published and is what makes the date definitive. For a document shaped like ours,
  NT 009 changes two things: a mandatory `infDPS/finNFSe` (`0`, the only value,
  right after `tpEmit`) and `cNBS` moving **ahead of** `xDescServ` in `cServ`.
  It also renames `vDedRed` to `vAjusteBC` (we emit neither) and makes
  `toma/xNome` optional (§4.4b: we still send it). `cAtvSN` and
  `regApIBSCBSSN` are in the NT but not yet in the XSD; do not add them until
  an XSD does.
  The produção restrita XSD of **24/11/2026** adds one more mandatory element
  for us: `infDPS/indDest`, right before `serv`. We send `0` (the one who
  receives the service is the buyer on the nota, or the anonymous buyer;
  operator, 2026-12-07), which forbids the `dest` group (E0908); `1` would
  require it (E0910). Watch for 2027: with `indDest = 0`, E0243 makes the
  tomador's CPF/CNPJ and address mandatory once IBS/CBS taxation applies,
  which for Simples Nacional the XSD places in 2027. Measured 2026-11-17 against both official sets: our DPS passes
  the older schema and fails NT 009 at `finNFSe`, and with `finNFSe` added it
  passes NT 009 and fails the older schema on that same element. The box's own
  latest produção DPS (nº 2098, with `cNBS`) behaves the same way. **So the
  layout cannot be adopted early: it has to flip when SEFIN does.**

  `WASHFISCAL_LEIAUTE_NT009_DESDE` (local time, a bare date meaning 00:00) is
  that flip, chosen by the operator on 2026-11-17 over a hand edit on the day or
  a daemon that switches itself on the first rejection. `build_dps_xml` picks
  the layout from **the same instant that becomes `dhEmi`**, so a document's
  layout and its timestamp can never disagree. Unset keeps the older layout byte
  for byte (a test pins it against the pre-change builder). An unreadable value
  refuses to start, because either fallback emits in a layout nobody chose.
  Outside produção the layout is always NT 009, which only reaches the preview
  (§4.2c). `status.leiaute` reports the layout in use, the date, and the
  produção E1235 count over 7 days, `ok: false` on either a missing date or
  any such rejection. An E1235 also logs a line naming the layout and the
  setting, which `vigia` forwards verbatim.

  **Sales rejected around the switch are re-issued by hand** (operator,
  2026-11-17), on a série this installation never mints (§4.6d), never by an
  automatic retry (§4.2). SEFIN will not switch at exactly our instant, so a few
  are expected either way. Two shapes reach it: a fresh sale whose DPS met the
  other schema, and an `unknown` archived in the old layout whose identical
  retransmission (§4.2) lands after the switch. Both sit in `nao_declarado`.
  The test suite validates every DPS shape we build against **both** official
  XSD sets (`tests/fixtures/xsd-*`, with the `^...$` pattern quirk undone in
  `conftest.py`, see `xsd-LEIAME.txt`).
- `E999` is genuinely transient and looks alarmingly specific when it is not: a
  homologação probe drew it once and the identical XML was authorized minutes
  later. Repeat a probe before concluding the document is wrong.
- The API validates *documents*, not *names*: it echoes `xNome` and the
  `xDescServ` description onto the NFS-e verbatim. Anything wrong in them is
  wrong on a real invoice — there is no server-side safety net (§4.4b).
- No CPF → nome consult exists on the API (all candidate paths 404), and the
  Emissor Nacional portal's auto-fill is behind a gov.br session, not our
  certificate. SERPRO Consulta CPF is the only automated source.
- **The DANFSe PDF does not come from SefinNacional.** `GET /danfse/{chave}`
  answers **501** there, in *both* ambientes — which is what reached clients as
  a "bad gateway" on the portal until 2026-07-14. The PDF is served by the
  **ADN** (Ambiente de Dados Nacional) over the same mTLS certificate:
  `https://adn.nfse.gov.br/danfse/{chave}` (produção) and
  `https://adn.producaorestrita.nfse.gov.br/...` (homologação), both measured
  returning a real `%PDF`. Ambiente separation holds naturally: a chave from
  the other environment 404s. `Config.danfse_base_url` derives the host from
  the ambiente (`WASHFISCAL_DANFSE_BASE_URL` overrides it if the ADN moves) —
  never build the DANFSe client on `sefin_base_url`.
- **The leiaute and the rejection catalogue are one spreadsheet, and it is not
  where the NTs are.**
  [Anexo I](https://www.gov.br/nfse/pt-br/biblioteca/documentacao-tecnica/documentacao-atual/anexo_i-sefin_adn-dps_nfse-snnfse-v1-01-20260209.xlsx)
  (v1.01 — the `DPS_VERSION` we send) carries the full DPS/NFS-e field table
  *with its enumerations* in `LEIAUTE DPS_NFS-e `, all 428 rejection codes with
  the business rule behind each in `RN DPS_NFS-e`, the 15 transport-level rules
  in `RN_RECEPCAO_DPS`, and the national service list in `MUN.INCID_INFO.SERV.`
  (**141001 = "Tinturaria e lavanderia."**, which is our `cTribNac`; its ISSQN
  incidence is EP, the provider's establishment). It is not linked from the
  documentação-técnica index next to the NTs, which is why this system was
  built without it — **check it before inferring a rule from a rejection
  message or pinning an enum**. It settles the three enums §6b keeps pinned:
  `regEspTrib` 0=Nenhum, `tribISSQN` 1=Operação tributável, `tpRetISSQN` 1=Não
  Retido, all as emitted.
- **That ADN endpoint is being retired, and it is not stopping cleanly.**
  [NT 008/2026](https://www.gov.br/nfse/pt-br/biblioteca/documentacao-tecnica/rtc/nt-008-se-cgnfse-danfse-20260714-v1-02.pdf)
  §1 names **03/08/2026** as the date the DANFSe generation API at
  `adn.nfse.gov.br/danfse` is "sobrestada (suspensa)", handing PDF rendering to
  emitters. The date had already been moved twice (v1.01 30/06, v1.02 14/07),
  so it may move again — plan for the state, not the date. Measured on the day
  itself: **6 of 30 probes over an hour succeeded** (20%), the other 24 answering
  HTTP **502** with a 107-byte body, every success a whole 237.501-byte PDF.
  Two things follow, both counter-intuitive:
  - **They retire it with 502s, not 410.** From outside, "suspended" and
    "briefly broken" are indistinguishable by status code. Availability
    sampled over time is the only signal — never conclude either from one probe.
  - **This is not the §7 blip.** That quirk is short bursts against a service
    that is otherwise up; this is the inverse, failing most of the time with
    brief windows of success. On 2026-08-03 the morning reading was "benign
    burst per §7" on evidence that genuinely supported it (a successful daemon
    fetch, no `danfse_failing_since`); an hour of sampling overturned it.
    Sample before believing a health field either way.
  **We generate the DANFSe ourselves now** (`fiscal/danfse.py`, NT 008/2026),
  and the portal serves it first. What is left of the ADN is a fallback for
  notas whose XML we never archived, behind the PDFs already cached from it.

### 6b. Our DANFSe (`fiscal/danfse.py`)

Rendered from `data/nfse/{chave}.xml` — the NFS-e SEFIN authorized and we
archived — and from nothing else. NT 008/2026 §2.1 is explicit: *"Não poderão
ser impressas informações que não constem do arquivo da NFS-e."* Nothing in the
module reads `Config`, opens a database or makes a network call; the only
inputs are the XML and whether the ledger later recorded a cancelamento or
substituição against that chave.

Followed to the millimetre, because these are the parts a municipality checks:
A4 portrait, one page (§2.2, §2.2.1); 20,40 cm of content inside a 1 pt page
border with 0,5 pt rules (§2.2.3); 7 pt bold uppercase block labels and 6 pt
field labels (§2.4.1–2.4.2); the block order and positions of Anexo I (§2.2.4);
the QR at X 17,48 cm / Y 1,67 cm, at least 1,52 cm, encoding
`https://www.nfse.gov.br/ConsultaPublica/?tpc=1&chave=` + chave, with its
three-line legend (§2.4.3); **"NFS-e SEM VALIDADE JURÍDICA" in red whenever
`tpAmb=2`** (§2.4.3 — getting this backwards hands somebody a document that
looks real and is not); the prescribed sentences for an absent
tomador/destinatário/intermediário (§2.3.1, notas 2–4, and the common path
here); the diagonal ≥50 pt grey watermark for a cancelled or substituted nota
(§2.5.1–2.5.2); a dash for an absent field (nota 12); and the mandatory Lei
12.741/2012 line (nota 10).

Four decisions worth keeping:

- **HTML, not PDF.** The spec constrains the printed artefact — paper, margins,
  font sizes, one page — not the file that produces it. A PDF writer means a
  headless browser or a new dependency in every tenant's container, to gain
  nothing over the browser's own "save as PDF" from a page whose `@page` rules
  *are* the spec's measurements. The NFS-e logo is inlined as a data URI for
  the same reason a poster's QR is: the page has to keep working from a copy
  the client saved.
- **The viewport declares the sheet's width, not the device's.** The corollary
  of the decision above, learned on a phone: at `width=device-width` the browser
  laid the 20,4 cm sheet out at 1:1 — 771 px against a ~390 px screen — so a
  client reading their own nota got a sideways scroll and a pinch. Declaring
  `width=780` makes the phone fit the whole page to the screen the way it does a
  PDF. It is a screen-only hint: desktop browsers ignore it and `@media print`
  never sees it, so the artefact the NT actually measures is byte-identical.
  **Never "fix" mobile by touching the centimetres** — those are the spec.
- **A code is spelled out only where the description is sourced**, and printed
  as the digit otherwise. Same rule as §4.4d and the same reasoning: a
  plausible-looking wrong description is authorized exactly as happily as a
  right one, and this one is printed on a document a municipality reads.
- **The Lei 12.741/2012 line states the Simples aggregate, not a three-way
  split.** Nota 10 fixes the wording "Federais / Estaduais / Municipais"; a
  Simples Nacional ME/EPP nota carries a single `pTotTribSN`, deliberately
  (§4.4c — it is the whole disclosure, which is why we send no `<tribFed>`).
  Dividing one number three ways would be printing a disclosure the XML does
  not make. **This is a live question for the operator's accountant** (§8.4),
  not a gap to be closed in code: if the three-way split is required, it has to
  start in the DPS.

The renderer **refuses rather than rendering holes** (`DanfseIndisponivel`) on
an XML it cannot parse, one with no `infDPS`, or a chave that is not
`chave_acesso.valida`.
A DANFSe assembled from half a document is the one outcome worse than sending
the client to the national consultation, which is what the portal still does
when everything else fails.

## 7. Runtime layout (production)

```
HAOS box in the laundromat  (reached over SSH on a private network)
└── add-on local_washfiscal   (source: /mnt/data/supervisor/apps/local/washfiscal)
    ├── daemon        python -m washfiscal daemon           (ingest+emit)
    ├── portal        python -m washfiscal portal-serve     127.0.0.1:8392
    ├── audit         python -m washfiscal audit-serve      127.0.0.1:8393
    ├── mcp           python -m washfiscal mcp-serve        127.0.0.1:8394
    │                 (§4.9b; 503 until WASHFISCAL_MCP_TOKEN_SHA256 is set)
    └── cloudflared   own tunnel: nfse.… → 8392
        (api.… → 8391 was the Stone Pix webhook, removed 2026-08-14 §4.6;
         the route is deleted, api.… NXDOMAIN as verified 2026-09-14)
        ⚠ a SECOND cloudflared add-on on the box belongs to IT (Home
          Assistant remote access) — NEVER touch it.
        ⚠ runs with --protocol http2: the site's network drops outbound
          UDP/7844, so the default QUIC transport decays into a permanent
          reconnect loop after a few hours. Do not remove the flag.
    config:  /share/washfiscal/.env   (kept across redeploys)
             /share/washfiscal/logo.webp (WASHFISCAL_LOGO_PATH; the packaged
             logo is generic since 2026-11-29, deploy/box/ keeps a copy;
             the palette is WASHFISCAL_COR_* in .env since 2026-11-30)
    state:   /data/washfiscal.db, /data/dps/{ambiente}/, /data/nfse/, /data/danfse/
    logs:    /data/logs/{daemon,webhook,portal,cli}.log  (rotated, capped)
```

- Deploy from the dev machine: `washfiscal-deploy` (fish) — rebuilds the
  bundle from this repo, ships it, rebuilds the add-on image, **keeps the
  box's .env and database**. Brief downtime is safe: the daemon re-polls the
  last `poll_days` days and dedup makes replays no-ops.
- Fiscal knobs live in the box's `.env` (kept across redeploys, so a fix to
  them is an `ssh` edit + restart, not a deploy): `WASHFISCAL_SERPRO_KEY` /
  `_SECRET` (§4.4b) and `WASHFISCAL_PORTAL_RECIBO_HORAS` (default 24, §4.7).
  **Most of the rest are now install-time defaults, not the live values.**
  `ALIQUOTA_SN` (§4.4c), `COD_TRIB_NACIONAL`, `COD_NBS`,
  `COD_MUNICIPIO_PRESTACAO`, `REG_AP_TRIB_SN`, `DESCRICAO_SERVICO` /
  `_RECARGA`, `ENDERECO`, `EMPRESA_*`, `WHATSAPP`, `AVALIACAO_URL` and
  `PORTAL_URL` are all normally set on the panel (`/aliquota`,
  `/configuracao`), which writes markers in the data dir that **override** the
  environment (§4.4d). Editing the `.env` alone changes nothing on a
  deployment whose operator has used the panel — keep the env values correct
  anyway, since they are the documented fallback when a marker cannot be read.
- Ops aliases (fish, dev machine): `washfiscal-status`, `washfiscal-audit
  [--days N]` (per-day sales vs invoices + pendências list),
  `washfiscal-logs`, `washfiscal-ambiente`, `washfiscal-cert`. See
  `docs/box-operations.md`.
- **The log is persisted to `/data/logs/`, and bounded** (`washfiscal/logs.py`,
  installed by `__main__` right after the config loads). `docker logs` — which
  is all `washfiscal-logs` reads — reaches back only to container creation, so
  **a deploy erases the record**, including the record of whatever the deploy
  was fixing. On 2026-07-28 it discarded the logs of the last pre-fix recon
  run, and the six duplicate notas emitted that morning had to be
  reconstructed from the database. Every incident in this document was
  diagnosed from logs.

  stdout is kept as well (the Supervisor's log view and `washfiscal-logs` read
  it, and a silent container looks hung). One file per process, because the
  add-on runs three of them and `RotatingFileHandler` cannot be shared across
  processes. Uncaught tracebacks are routed through logging too, otherwise the
  only trace of a crash is `run.sh` restarting it 15 s later with no reason
  beside it.

  **`audit.log` is the security record and has its own file.** It carries every
  failed login with the address cloudflared reported, every throttle refusal,
  every certificate window opened and every refused privileged POST — and, since
  2026-08-14, the request log names that same address rather than the tunnel's
  127.0.0.1, so what an authenticated session *did* is attributable and not only
  the knock at the door. Both come from an unvalidated header (`Cf-Connecting-Ip`,
  then `X-Forwarded-For`), on the same reasoning as the throttle key: forging it
  only splits the forger's own bucket. **Treat the address as a lead, not as
  evidence.** Until 2026-08-14 `audit-serve` fell through to the shared `cli`
  stream, which put that record in one rotation with `status`, `recon` and every
  other one-shot run, written concurrently from another process.

  **The cap is not optional.** `/data` rides inside the weekly HA backup next
  to a 3 MB database, on an appliance nobody watches: `WASHFISCAL_LOG_MAX_MB`
  (default 1) × `WASHFISCAL_LOG_BACKUPS` + 1 (default 3) × 5 streams = a hard
  **20 MB ceiling**, which at the observed ~20 KB/day holds over a year. (It
  was 12 MB across three streams between the webhook receiver's removal — §4.6
  — and `audit-serve` being given its own file, and 16 MB until `mcp-serve`
  got one too, 2026-12-08, §4.9b.)
  `washfiscal status` reports the current size against that ceiling under
  `logs`, so "bounded" is checkable rather than assumed;
  `WASHFISCAL_LOG_DIR=` (empty) switches file logging off. Logging must never
  raise — an unwritable log falls back to stdout, because losing the log is an
  inconvenience and losing the daemon is money.
- The daily registry refresh runs at the first cycle after `SYNC_HOUR` (05:00
  local), once per date. It lived inside the reconciliation until 2026-08-18
  and is now its own phase: without it `sync_registry` would run only at
  startup, leaving same-day registrations unbound (§4.4) and silencing the
  wallet detector, which only recomputes when a new sweep lands (§4.6c).
- **DANFSe health check** (`Runner.danfse_health`): at startup and once a day,
  the daemon renders the newest invoice's DANFSe exactly as the portal does and
  logs `DANFSe OK` or `DANFSe BROKEN` (ERROR). It is also in
  `washfiscal status` under `danfse`. Rationale: the audit proves the *money*
  is declared but says nothing about whether a **client can retrieve their
  document** — the 501 in §6 broke every download and stayed silent until a
  client complained. The check never raises: a broken DANFSe is a reporting
  failure, not a fiscal one, and must never stop emission.

  **What it probes changed with the thing it is about.** It fetched the ADN's
  PDF until that API was suspended (§6); a client's download does not depend on
  it any more, so probing it would report red, permanently, on the one card an
  operator reads to answer "is anything broken" — and this section is explicit
  that a signal wrong every day is one nobody reads on the day it is right. It
  now renders locally: no network, no certificate, and the two ways it can fail
  are the two real ones (the archived XML is missing, or it will not render).

  **Escalation is on evidence, and the check never sleeps.** Both halves were
  wrong until 2026-07-28. It retried once after `time.sleep(20)` — inside the
  cycle, so a *reporting* problem stalled ingest, emission and
  `resolve_pending` with it, the coupling forbidden two bullets down. And 20 s
  was shorter than the failure it was meant to absorb: the ADN answers 502 in
  bursts that clear within a minute (four on 2026-07-28, two of them at daemon
  startup, each serving a 236 KB PDF on the next probe), so it shouted BROKEN
  through every one. A monitor that is wrong four times a day is one nobody
  reads by the time it is right — the same way a run reporting `ok` stopped
  meaning anything in §4.6b.

  So a failure now re-probes every `DANFSE_RETRY_INTERVAL` (120 s) **on later
  cycles**, is a WARNING until it has survived `DANFSE_BROKEN_AFTER` (600 s),
  and only then is an ERROR — restated hourly, not per probe. Recovery logs how
  long clients were actually affected. Whatever replaces this must keep both
  properties: no sleeping inside a phase, and no catastrophe declared on a
  single probe.

  The daemon also stamps `runtime_state.danfse_failing_since` when a streak
  starts and clears it on recovery, because `status` runs in **its own
  process**: one lucky fetch would otherwise report a healthy ADN in the middle
  of an outage the daemon had been logging for an hour — the same
  absence-of-data-read-as-absence-of-problem that this section keeps warning
  about, just pointing the other way.

  **The clear must happen on any successful probe, not only on one that ends a
  streak this process opened.** The stamp is in the DB and the streak is in
  memory, so a restart separates them, and the recovery path — which exists to
  log how long clients were affected — has nothing to report and returns early.
  Deploying the local renderer on 2026-08-10 did exactly that: it restarted the
  daemon over a stamp left by the NT 008/2026 suspension, and `status` then
  reported `ok: true` beside a four-day-old `daemon_failing_since`, permanently.
  A field that outranks a live probe has to be able to go back to green on its
  own, or the next health check learns to ignore it.

  Between 2026-08-03 and the local renderer, a red `danfse` said nothing about
  this system: the ADN was under a published suspension, so `ok: false` carried
  a `nota` explaining that the money was unaffected. **That note now says the
  opposite**, and had to: a failure here is ours. It still names where the nota
  actually is, because a client who cannot download the document can always
  consult it at nfse.gov.br by the chave.

  The retry machinery is deliberately kept even though a local render does not
  blip like a remote API. A DR rebuild refetches `data/nfse/` over minutes, and
  during that window the newest nota's XML is legitimately absent — the same
  transient state, and the same reason not to shout through it. What must
  **not** happen is silencing the check: the failure it exists to catch is
  precisely a client who cannot get their document.
- **The cycle phases are independently guarded** (`Runner._phase`). Ingest,
  resolve, emit, recharge, recon, pix and the DANFSe check fail for unrelated
  reasons — four different external systems — so each runs in its own
  `try`/`except` and one failure costs only its own phase. The backoff still
  slows the whole cycle while anything is unhealthy.

  They used to share a single `try`, with `ingest_cycle` first. On 2026-07-27
  the VendPago report endpoints went slow enough to blow the 30 s HTTP timeout,
  and for **two hours every cycle died on the first line** — taking emission,
  `resolve_pending` and the reconciliation down with it, over an outage that
  had nothing to do with SEFIN. Nothing was pending that day, so nothing was
  lost; the recovery gap fixed the week before would have been reopened by it.
  **A portal we cannot read must never stop us declaring sales we already
  read.** Do not re-merge the phases.
- **A safety net that reports `ok` while money is wrong is worse than none.**
  The 80 duplicate notas rode in on reconciliation runs that reported `ok` with
  an empty discrepancy list, a whole day's Pix file was abandoned for fifteen
  days without a word, and eight Stone rows sat unclassified throughout. None
  of it was hidden; nobody was asked. That reconciliation is gone (§4.6) and
  the lesson is not: the nets that remain — `nao_declarado` (§4.2), `ancora`
  (§4.2b) and `saldo` (§4.6c) — each report what they have **not** finished,
  and none of them may report a clean number it did not actually check.

  That last number is reported **split**, and the split is the point.
  `explained_by_a_wash` is money an exact acquirer key ties to an already
  declared wash (§4.6b) — recorded wrong, but declared. `unexplained` is the
  number that should worry anyone. Merging them would put a permanent
  non-zero backlog in front of the operator, which is how a signal becomes
  wallpaper. Whatever replaces this check must preserve that distinction.

  For the same reason the block leads with **`configured`** (`Config.
  stone_configured` — API key *and* affiliation code). A deployment that does
  not hold the Stone account has no acquirer feed to reconcile: recon never
  runs, `yesterday_done` never becomes true, and an unqualified `stale` would
  latch on forever as a standing complaint about work nobody can do. So
  `stale` is false when `configured` is false, and **"not applicable" is
  reported as a different thing from "overdue"**. This is not hypothetical —
  it is the shape of every self-hosted install, where the acquirer is the
  tenant's own and may not be Stone at all. The same predicate drives all
  three behaviours so they cannot drift: `maybe_recon` skips silently (it is
  asked every cycle), `Runner.recon_for` — the `washfiscal recon` CLI path —
  **refuses with an explanation** (a human typed it and is owed an answer;
  unguarded it died in a traceback naming neither Stone nor the `.env`), and
  this block reports it.
- **The DPS sequence is anchored before it is used** (`Runner.maybe_check_ancora`,
  `washfiscal status` under `ancora`). Reported here rather than left to the log
  because `ok: false` means emission is **blocked** — the one state in which
  this system deliberately stops declaring money. Everything else in §7 is a
  signal about something that broke; this one is a signal about something the
  daemon is refusing to do, and §4.2 is explicit that a non-emission nobody is
  told about silently cancels the obligation. The full reasoning is §4.2b.
- **The A1 expiry is counted down, not remembered** (`Runner.cert_health` /
  `maybe_check_cert`, daily, plus `washfiscal status` under `certificado`).
  Every other outage in this document announced itself by breaking something;
  this one is on a calendar, and the only thing standing between the business
  and a total emission stop was a date written in §6 and whoever happened to
  recall it. WARNING at 30 days, ERROR at 7 or expired — an A1 renewal is a
  purchase plus a validation appointment, so the warning has to arrive while
  there is still time to act on it. Read-only and never raising: a certificate
  whose validity cannot be parsed must not stop a daemon still signing with it.
- **The disclosed alíquota is counted down like the certificate**
  (`Runner.aliquota_health`, `washfiscal status` under `aliquota`, and a card
  on the audit view beside the A1 countdown). Both are things that stop being
  right on a *calendar* rather than by breaking, and the certificate card is
  the precedent that a countdown in front of the operator is what gets those
  acted on. The difference is that an expired A1 announces itself by stopping
  emission at the TLS handshake, while a stale rate announces nothing at all —
  every nota authorizes, the portal serves it, the audit balances, and the
  disclosure is simply wrong. WARNING only, never an error: emitting at a
  stale rate is corrected by substituição, and refusing to declare money over
  a percentage would be the worse failure (§4.4c).
- **Ingest staleness is a first-class health signal.** `ingest_cycle` stamps
  `runtime_state.last_ingest_ok` on every *successful poll* — including one
  that returned zero rows, because a quiet hour and a blind hour must not look
  alike — and `washfiscal status` reports it under `ingest` with a `stale` flag
  (`STALE_INGEST_SECONDS`, 15 min — defined once in `core/db.py` beside the
  key it judges, since `status` prints the daemon's verdict and the `/comecar`
  checklist's off that same row, and three copies of the number with two
  different comparisons made them contradict each other in one JSON document
  at exactly the boundary). Rationale, the same one twice over: on
  2026-07-27 `status` answered `pending_emission: 0` with a healthy DANFSe
  while the daemon had been blind for two hours, because a sale nobody ingested
  is a sale nobody can call pending — the identical blindness that hid produção
  nº 161 (§4.2). **When adding a health field, ask what it says when the data
  simply stopped arriving.**

  A deployment with `WASHFISCAL_PORTALS` empty polls nothing and therefore
  stamps nothing — deliberately. It reads as `stale: null` with
  `"nenhuma ingestão registrada ainda"`, not as healthy: a tenant whose portal
  list was emptied by accident must not look fine. The same guard is what stops
  a feed-less container logging into the ERP on every cycle (see below).
- **The box is watched from outside, by rules, on transitions**
  (`washfiscal/vigia/`, `deploy/monitor/`, added 2026-09-22). Every health
  check before this was a session somebody remembered to run. The monitoring
  loop of 2026-09-14 lived in a session scratchpad and died with it twice. A
  systemd user timer on the dev machine now runs the probe every five minutes,
  and everything that had been learned about reading the box went into code
  and tests. Four properties carry it:
  - **The probe (`washfiscal vigia`) is read-only by construction.** It
    opens the database `mode=ro`, reads the certificate date without `load_pfx`
    (which writes the decrypted key to `/tmp`), and runs *before*
    `logs.configure`, so 288 runs a day never touch the shared `cli` stream.
    `test_the_probe_holds_no_write_path` holds it structurally, the same kind
    of fence as `saldo.py`.
  - **It reads money through the emitter's own selectors**
    (`pending_emission` / `pending_recharge_invoices` with `EMIT_SINCE`,
    `undeclared`), never through a hand-written query. The two false alarms it
    replaces were both hand-written queries missing a predicate.
  - **It reaches the box on a key that can do nothing else.** The key has no
    passphrase, because a timer cannot type one. It is bound in
    `authorized_keys` to a forced command
    (`/mnt/data/washfiscal-vigia.sh`) that accepts only a validated log cursor,
    so a stolen copy prints the probe's JSON and nothing more.
  - **It speaks on transitions, at measured thresholds, and a log-line
    suppression never covers a money condition.** Suppression applies only to
    log lines whose condition a structured signal already watches (a SEFIN
    timeout by `nao_declarado`, a portal timeout by the ingest age). An
    unreachable box freezes the other conditions rather than clearing them, so
    silence is never reported as recovery. A condition is recorded as
    announced only after its notification has gone out, so a failure while
    delivering repeats an alert instead of losing it. The first real alert
    (saldo, 2026-09-25) was lost exactly that way: the unit inherits
    `LANG=pt_BR`, which Python reads as Latin-1, and the text had an em dash.
    The same codec encodes `notify-send`'s arguments, so on 2026-09-29 every
    run crashed on the container-restart event for two hours, re-showing the
    reboot event before it and never saving. A delivery failure that is
    deterministic repeats forever rather than once; the arguments now go as
    UTF-8 bytes under `LC_ALL=C.UTF-8`.
  It has no remedy path and decides nothing fiscal. It is also blind whenever
  the dev machine is off, and says nothing then. The daily summary failing to
  arrive is the only sign.
- The 2026-07-13 00:00 produção switch is a **transient** systemd timer on
  the HAOS host (`washfiscal-producao-switch.timer` →
  `/mnt/data/washfiscal-producao-switch.sh`, idempotent). It does not
  survive a host reboot before firing — run the script manually if so.

### The second deployment shape (VPS, one container per laundromat)

The layout above is the *box* shape: one laundromat, one appliance, everything
in one container including its own connector. Since 2026-08-05 there is a
second, for franchise tenants — same code, different topology
(`docs/vps-traefik.md`, `deploy/vps/`):

```
VPS
├── ingress            (one per VPS, deploy/vps/ingress/)
│   ├── cloudflared    ONE connector for the whole fleet
│   └── traefik        routes by Host to the tenant containers
│                      trustedIPs must match the pinned ingress subnet
└── washfiscal-<tenant>   (one per laundromat, deploy/vps/tenant/)
    ├── daemon / webhook / portal / audit — all bound 0.0.0.0
    config:  /config/.env  mounted READ-ONLY, owned by uid 10001
    state:   /data  (named volume: db, dps/, certificado.pfx)
```

What differs, and why each difference is load-bearing:

- **Processes bind `0.0.0.0`, not loopback.** Traefik is a different
  container. §4.9 is explicit that a loopback bind was never the guard — the
  guard is that `audit-serve` refuses to start without both credential lines,
  and that is unchanged.
- **No per-tenant cloudflared.** One connector per VPS. `run.sh` *refuses to
  start* if `WASHFISCAL_CLOUDFLARED_TOKEN` is set, because a second tunnel
  would compete for the same hostnames.
- **The certificate lives in `/data`, not beside `.env`.** `/config` is
  read-only precisely because it holds `EMIT_SINCE` and `AMBIENTE` (§4.9), and
  no web form may reach that file — while `/certificado` must be able to
  install a renewal.
- **A container with no usable A1 does not crash-loop.** The HTTP surfaces come
  up, the daemon waits, and installing the .pfx through the admin page starts
  emission on its own. `Runner` loads the .pfx in `__init__`, so without this
  an unprovisioned tenant is a 15-second traceback loop that reads as a broken
  build rather than an unfinished setup.
- **A tenant's `.env` must be owned by uid 10001** — the image runs non-root
  and a bind mount keeps host ownership. Otherwise every process dies on
  `PermissionError: /app/.env`.
- **`/tmp` is a tmpfs, `mode=1777,size=64m`.** `requests` accepts only file
  paths for mTLS, so `certificate.py:_write_secure_temp` writes the A1's
  *decrypted* private key (`NoEncryption()`) to `/tmp` on every `load_pfx` —
  daemon and audit view both. On the overlay layer that is a cleartext key
  persisted to the host disk, cleaned up by an `atexit` that does not run on
  SIGKILL. On a tmpfs it never reaches the disk and never enters a volume or
  host snapshot. It hides nothing from a *live* container — same uid, and host
  root can still read it — which is the whole of what an at-rest measure can
  buy while the daemon signs unattended. **Both options are load-bearing:**
  `mode=1777` because a root-owned `0755` `/tmp` fails `mkstemp` inside
  `load_pfx`, which `run.sh`'s `cert_ready` reads as "no usable certificate" —
  emission stops silently while `/certificado` still shows an installed A1;
  `size=64m` because tmpfs pages are charged to the container's memory cgroup
  and the fleet has no swap. The box shape has the same cleartext write and
  not this mitigation — its `/tmp` is still the container filesystem.
- **`WASHFISCAL_PORTALS` empty means no feed, and nothing may log into the
  ERP.** `ingest_cycle` and `sync_registry` both authenticate *before* looking
  at the portal list, so an empty list used to produce a failed ERP login every
  cycle from a new IP — against the account produção depends on. Guarded, and
  tested for both directions, since 2026-08-05.

Everything fiscal stays per-tenant and per-container: its own CNPJ, `.env`,
database, DPS sequence, certificate and `WASHFISCAL_PORTAL_URL`. Nothing in the
ingress knows anything about money.

**"One container per laundromat" is not the same as "one container per
taxpayer", and the gap is `WASHFISCAL_SERIE_DPS`.** A franchisee whose units are
filiais under one CNPJ gets two containers sharing a CNPJ and a município, and
every template ships `SERIE_DPS=1` — so each mints `dps_id`s the other owns from
its first nota (§4.2b). Give each unit its own série. What they *may* share is
real and worth stating so nobody duplicates it needlessly: the same A1 (one
CNPJ, one certificate — installed twice), the same VendPago credentials
(concurrent sessions coexist, measured cross-IP 2026-08-05), the same alíquota
and fiscal profile. What must differ is the série, the unit being polled
(**both** `WASHFISCAL_BANCO` and `WASHFISCAL_OID` — §6: the slug alone does not
identify a unit), `EMIT_SINCE` and the portal hostname. Two consequences to plan for rather than
discover: the accountant will see two séries under one CNPJ, which is what
série is for but should not be a surprise; and an A1 renewal now has to be
uploaded to every container, since one expiry stops them all.

### Disaster recovery (losing the box)

Every piece of local state has a surviving source of truth, and
`washfiscal dr-rebuild` (`core/dr.py`) reconstructs it:

- **Invoices** come back from SEFIN itself: the DPS id is deterministic
  (município + CNPJ + série + sequential número), so walking números through
  `GET /dps/{id}` enumerates every authorized document *and* the true next
  free número. The recovered descrição (which embeds the sale date), valor
  and tomador are matched back to the rebuilt money by (day, amount) so
  already-declared money is linked, not re-emitted.
- **Money** comes back from the Stone conciliation files (card: per-day GET,
  any past date; Pix: per-day async request via the webhook) and the
  VendPago per-day feed. Only the totem recharge report is unrecoverable
  (today-only) — recharge invoices therefore match against Stone settlement
  rows, with a synthetic `recharge_events` row (`dr:{chave}`) planted when
  the settlement has not landed yet, so the §4.6 matching absorbs it later
  instead of fallback-emitting a second invoice.
- **Identity**: registry sync restores portal-registered clients; recovered
  invoices' xNome values are cached as legal names. Manual bindings are NOT
  invented — the report lists tomador documents left unbound (§4.4).

`dr-rebuild` never emits (§4.2); the default run is a rehearsal against a
snapshot copy of the database, `--apply` writes, and any unexplained state
(an emitted invoice matching no money, missing Pix days, DB rows SEFIN
denies) blocks the all-clear. The residual gap is then emitted by the
existing paths (`recon --date`, the daemon) **after operator review**. The
weekly HA backup (Monday ~05:00 local, 04:53 to 05:44 across the five
retained on 2026-09-14; `partial`, including the `local_washfiscal` add-on's
`/data` and the `share` folder) remains the fast path; dr-rebuild is the
catastrophic path and
doubles as a SEFIN↔DB consistency audit on a healthy system. Full runbook:
`docs/box-operations.md`.

## 8. Rules for changing this codebase

1. **Read §4 first.** If your change touches emission, matching, dedup keys,
   identity binding, or the portal's privacy surface, name the invariant it
   preserves in the commit message.
2. **Tests are the contract's teeth.** `python -m pytest tests/` must pass;
   any new money path or binding rule needs a test proving both the positive
   case and the "must NOT emit / must NOT bind" case. The suite runs against
   a throwaway cert and `FakeSefin` — it never talks to real services.
   **Fixtures are invented, never captured.** Until 2026-11-29 the suite
   carried real customers' names, CPFs, e-mails and companies' CNPJs copied
   from the live feed, plus the laundromat's own CNPJ as `make_cfg`'s; all were
   replaced with generated values (valid check digits, nobody's). A sample
   taken from a real response is trimmed *and* rewritten before it is
   committed.
3. **Never point tests, experiments or manual scripts at produção.** SEFIN
   experiments use homologação; portal-probing scripts use the add-on's own
   session machinery read-only (see `scripts/` precedent).
4. **Fiscal semantics changes** (what gets invoiced, when, for how much,
   under whose CPF, description wording) are **operator/accountant
   decisions** — implement only what the operator explicitly decided; when
   in doubt, ask, don't guess. Emitting less needs a human okay; emitting
   more (double) is never okay.
5. **Schema changes**: additive only (`IF NOT EXISTS` + `_migrate`). The
   production DB predates your change; never assume a fresh database, never
   rename/drop columns without a migration, never change dedup-key formats
   (§4.3). *Loosening* a constraint can still force a table rebuild (SQLite
   cannot drop an inline `UNIQUE`): do it in one transaction with
   `foreign_keys=OFF` + `legacy_alter_table=ON`, assert `PRAGMA
   foreign_key_check` before committing, and **rehearse it against a snapshot of
   the production database** before deploying —
   `_rebuild_invoices_unique_per_ambiente` is the precedent. A table rebuild
   **recreates the table from a DDL in this repo**: any column missing from that
   DDL is dropped, with its data. `tomador_cnpj` was missing from it and was
   silently discarded on every rebuild (the next connect re-added the column
   empty, which is exactly why the shape test never caught it — fixed
   2026-07-14, the rebuild now copies the columns the old table actually has).
   Keep `_INVOICES_NEW_DDL` in step with `SCHEMA`, columns *and* order.
6. **Deploy = `washfiscal-deploy`**, then verify: `washfiscal-logs` shows the
   daemon starting + registry sync; `washfiscal-audit` shows no new
   pendências; the portal answers 200. (The webhook was the third check until
   2026-08-14, §4.6. Its tunnel route has since been deleted and api.… is
   NXDOMAIN as verified on 2026-09-14; if it ever resolves again, a route was
   recreated pointing at nothing.) The repo and
   the box must not drift — deploy what you committed, commit what you
   deployed.
   `make-addon-bundle.sh` gates the build, before it writes anything, on: a
   dependency audit (`scripts/audit-deps.py`), the dev venv matching
   `requirements.txt` exactly, and the full test suite. It is still the
   only gate between the repo and the box, which is why all three run here
   rather than at commit time. Since 2026-11-27 a GitHub Actions job
   (`.github/workflows/tests.yml`) also runs the suite on **Linux and
   Windows** on every push — Windows because AutoNF runs this code
   there, and the suite is only evidence about the platform it ran on. It
   gates nothing on the box; it is what decides whether a Windows build may
   ship. `WASHFISCAL_SKIP_TESTS=1` and
   `WASHFISCAL_SKIP_AUDIT=1` skip them and say so loudly — they exist so nobody
   comments a gate out under pressure and leaves no trace, not because skipping
   is ever routine.
   The audit distinguishes **"found something" from "could not check"**, which
   `pip-audit` alone does not (it exits 1 for both). An advisory against a
   pinned package fails the build; an unreachable advisory database only warns,
   because deploys are sometimes made from the laundromat LAN and no fiscal fix
   should be held off the box by PyPI being down. A run that could not check is
   never reported as clean.
7. **The daemon must stay dependency-light** (stdlib + lxml/signxml/
   requests/cryptography for the fiscal layer, segno for the poster's QR;
   ingestion and core are stdlib-only).
   **Versions are pinned exactly, transitive ones included**, and both images
   (add-on and VPS tenant) build from that one file. Until 2026-08-10 the pins
   were `>=` floors, so every image rebuild installed whatever PyPI served that
   day: the box was signing real notas with `cryptography` 50.0.0 while the
   suite ran against 49.0.0 on the dev machine — the tests were evidence about a
   library that was not in produção, and no image could be rebuilt to what it
   had been. Bump deliberately: edit the file, install on dev, run the suite,
   deploy. **Never bump on the box**, and never relax a pin back to a floor.
   **`pyproject.toml` exists only to build the wheel AutoNF
   vendors** (2026-11-29). It reads its dependencies *from*
   `requirements.txt` rather than restating them, so there is still exactly one
   list of pins; nothing on the box or the VPS reads it. AutoNF pins that wheel
   by version and file hash, which is how "AutoNF depends on WashFiscal, it
   never forks it" stays checkable: the code declaring tax on a franchisee's PC
   is a commit of this repository, byte for byte.
   Dev-machine tooling (pytest, openpyxl, pip-audit) lives in
   `requirements-dev.txt` and is never installed on the box or in a tenant
   container — neither Dockerfile reads it. `scripts/audit-deps.py` audits
   `requirements.txt` for that reason: it is what the images install, while the
   venv also holds tooling that never reaches produção.
   New third-party packages need a strong reason — the add-on image is built
   on the box, and every dependency is an update/supply-chain liability on
   an appliance. `segno` (2026-08-03) is the bar to clear: pure Python, BSD,
   76 kB, no dependencies of its own on 3.13, so it adds no build toolchain
   and behaves identically on amd64 and aarch64 — *and* every alternative was
   barred by an existing rule. An external QR service leaks visitor IPs, an
   in-browser generator needs the scripts the portal's CSP forbids, and a
   bitmap baked in at build time cannot know a hostname that is per-tenant
   runtime config (§4.7).
8. **Don't delete "dormant" things** (wallet_credits, `policy=off`,
   `emit_backlog`, `adopted`) without checking this document and the
   architecture docs for why they exist.
9. **Keep this file current.** A change that alters any statement in here
   updates CONTRACT.md in the same commit.

### Quick "never do" list

- Never run a second daemon/webhook against the same business (dev services
  stay disabled; `WASHFISCAL_ROLE=standby` enforces it, and only a declared
  `dr-takeover` with production unreachable lifts it — §4.1).
- Never emit outside `Emitter._emit`; never hand-edit `invoices` or
  `dps_sequence` (`dr.store_recovered` mirroring SEFIN-authorized documents
  is the one exception — §4.2).
- **Never transmit anything to SEFIN outside produção**, for any reason,
  including proving a certificate works. Never gate emission anywhere but
  `Runner.pode_emitir` (plus the `_emit` backstop): the ambiente and policy
  gates once lived on the wash path alone and the recharge path emitted with
  neither, in homologação, on a deployment reporting `policy: off` (§4.2c).
- Never delete `data/dps/**/*.xml`; never reuse a DPS number; never make
  `dps_id` unique across ambientes again (§4.3).
- Never let the SEFIN anchor treat an unanswered probe as permission, and never
  give it an exit that is only a restart. Never deploy a second installation of
  one CNPJ on the same `WASHFISCAL_SERIE_DPS` — the anchor will catch it, but by
  refusing to declare that tenant's sales until somebody notices (§4.2b).
- Never restore a database volume into a container that can emit. The anchor
  now refuses instead of double-declaring, which turns a silent incident into a
  stopped one — it is a backstop, not a procedure (§4.2b, `docs/box-operations.md`).
- Never auto-retry `rejected` invoices; never dead-letter E999/E0008/E0160/5xx, nor
  E0715/E1632/E1206 while the A1 is in date (§4.2).
- Never adopt a DPS layout before SEFIN's produção does, and never decide the
  layout from any clock but the one that writes `dhEmi`. No document is valid
  under both the 09/02/2026 and NT 009 schemas; E1235 is the result either way,
  and it dead-letters the sale (§6, two layouts).
- Never judge "is the money declared?" by `pending_emission` or by the
  `invoices` status counts alone — a rejected/unknown nota leaves its sale
  linked and reads clean everywhere. Use `status.nao_declarado` (§4.2).
- Never change a dedup-key format without migrating stored keys.
- Never attach a CPF/CNPJ by fuzzy/name matching; never use masked Stone
  documents or `stone_pix` rows as tomador; never put card numbers in
  descriptions.
- Never key `clients` on the name again (`UNIQUE(name_norm)`), and never let a
  name that matches several clients resolve to one of them — twenty registry
  names belong to two or three different people (§4.4).
- Never write a CNPJ into a CPF field (or the reverse): the columns and the
  `toma` elements are exclusive, and SEFIN rejects the document (E0207).
- Never send an `xNome` that is not a Receita legal name (`clients.nome_legal`)
  — SEFIN prints it verbatim; no legal name → sem tomador informado (§4.4b).
- Never ship `pTotTribSN = 0.00` (it declares the service untaxed), and never
  leave a dev marker like `(MOCKUP)` in a produção description (§4.4c).
- Never let the alíquota page write `.env` or the database, never let it store
  a value `Config` would refuse (one `parse_aliquota`, both directions), and
  never leave the daemon running on a rate that has been replaced underneath
  it — a stale `pTotTribSN` is wrong on every nota and breaks nothing (§4.4c).
- Never add a `<tribFed>` block because the Emissor Nacional shows the
  PIS/COFINS fields empty — that is the correct document for this regime, and
  it has already been built once and reverted on the accountant's word (§4.4c).
- Never let an inference over acquirer settlement rows declare money.
  `Emitter.emit_recharge` does not exist and must not return; the whole Stone
  integration was removed on 2026-08-18 (§4.6) and any future acquirer feed
  reports and stops there. Stone says money arrived, never what it was for, and
  inferring "unmatched row = unreported recharge" declared R$1.432,00 twice
  (§4.6b). If a real missed recharge turns up, a human issues it.
- Never drop the `stone_transactions` union out of `ledger.nao_declarado` or
  the extrato's undeclared listing. The table is dormant, not empty: 574
  historical rows remain, and an invoice whose only money link is one of them
  would silently leave the query that answers "is it all declared?" (§4.2, §4.6).
- Never bring back the Stone Pix webhook, its shared secret, or `download()` of
  a pre-signed URL. That was a publicly-reachable receiver writing a money
  table and an SSRF sink whose response was parsed as money; it is gone, not
  disabled (§4.6). If a Pix file is ever needed again, it is a human reading
  Stone's dashboard.
- Never auto-invoice sales dated before `WASHFISCAL_EMIT_SINCE`, and never
  run produção without it — unset is not "no cutoff", it is the guard missing
  (§3). Never widen `CUTOVER_COMMANDS` into the read-only commands: a refusal
  must leave `status` and `audit` working.
- Never invoice cashback, wallet washes, excluded identities, or manual
  credit edits.
- Never let a Stone row reach the recharge fallback on a key VendPago does not
  report — a Pix row without its `id`/`autorizacao` is an unmatchable wash, and
  invoicing it declares the same money twice (§4.6b).
- Never let `recharge_invoice_id` be read as "the Stone path minted this nota":
  it is set by *linking* an existing invoice as well, which is how 86 Stone-path
  notas turned out to be 80 cancelled duplicates plus 6 of VendPago's (§4.6).
- Never let the wallet-balance residual emit, reach the emitter or `invoices`,
  or grow a "declare it for me" button: `Δsaldo` cannot tell a client's recharge
  from credit the owner added by hand, and the owner's is not a sale. Never
  record an empty registry read as a sweep, never parse an unreadable balance
  cell as `0`, and never encode the cashback tiers — they are inferred from
  three samples and are promotional (§4.6c).
- Never probe/retransmit an invoice against the other ambiente's SEFIN.
- Never add cookies/analytics/external assets to the **client portal**, log
  queried documents, or differentiate "invalid CPF" from "no results" — the
  operator admin surface growing a login changes nothing here (§4.9).
- Never let an admin page write `washfiscal.db`, probe an external system on a
  request, sum money across ambientes, or show one "declared" total with the
  cancellations folded in (§4.9). Never let the nota preview reserve a DPS
  número, and never let it describe the document in parallel instead of
  rendering the XML that is actually built (§4.9). Never serve the ledger without
  the login except behind `--sem-login` on loopback, and never tell a failed
  login which factor was wrong (§4.9).
- Never give the MCP server (`admin/mcp.py`) a write path, an act, or a
  probe; never let a full CPF/CNPJ, a full name, a full chave, a dedup key or
  SEFIN's raw response leave through it; never log a tool's arguments; never
  serve it without the token (§4.9b).
- Never make the login credentials web-**editable**. `/inscrever` may create one
  where none exists and nothing may ever change, reset or recover one that does
  — the route requires the login's absence, a session is proof of its presence,
  and the two must stay mutually exclusive by construction rather than by a
  check. Never serve it without the bootstrap token, without the throttle, or
  with the token on the page; never let produção skip the second factor there;
  never let `gravar` overwrite an existing marker (§4.9).
- Never install a certificate whose CNPJ is not ours, nor one already expired,
  nor any of it without an open window and a second factor re-checked at the
  moment it opens. Never let the admin surface write `.env`, and never leave
  the daemon running on a certificate that has been replaced underneath it
  (§4.9).
- Never protect a private file with `chmod`/`fchmod`/`mkstemp` outside
  `segredo.py`: on Windows the first does nothing and the second does not
  exist (§4.4d, credentials).
- Never run with an empty `WASHFISCAL_PFX_PASSWORD`, and never ship a template
  that leaves it blank — it stores the A1's private key unencrypted while
  everything continues to look healthy (§4.9). It is per-deployment and
  permanent; it is not the export password of the `.pfx` being installed.
- Never key `nota_eventos` by `tipo` again, and never join it to `invoices`
  without collapsing it to one row per nota first — two events for one nota
  double-count the invoice and silently stop the cancellation from moving the
  declared total (§4.9).
- Never read a `runtime_state` signal from the `value` column: the signal is
  `updated_at`, `last_ingest_ok` stores no value at all, and the timestamp is
  UTC while the logs beside it are local. Use `db.state_age_seconds` (§4.9).
- Never hardcode a company name, CNPJ, city, phone or logo into `portal.py`
  again, and never make a `/privacidade` *promise* configurable — identity is
  per-deployment, the guarantees are not (§4.7). That includes **defaults**:
  never give a `Branding` value, the termo's operator, or a test fixture a
  real company's, customer's or person's identity — the code is public
  (AutoNF), and real customer CPFs once sat in the test suite (§8).
- Never render a portal page without passing it the ambiente, and never
  default that argument — outside produção the portal describes notas that do
  not exist at SEFIN, and the recibo has no `tpAmb` of its own to notice with.
  This covers `/cartaz` too: `cartaz.render` takes `ambiente` keyword-only and
  required, for the same reason (§4.7).
- Never send a client to the consulta pública **in prose** for a document the
  consulta pública does not have — the "autenticidade" footer and the
  DANFSe-unavailable page are both ambiente-aware for this. The DANFSe's own
  QR is the deliberate exception and stays put in every ambiente: NT §2.4.5
  mandates it, and the document already carries the "SEM VALIDADE JURÍDICA"
  stamp (§2.4.3) that tells the reader what the scan will find (§4.7).
- Never give `WASHFISCAL_PORTAL_URL` a default, never build the poster's QR
  from the request's `Host`, and never hide the **hostname-mismatch** banner
  when printing — a poster is glued to a wall, and all three turn a wrong one
  into a silent one. The **ambiente** banner beside it is the opposite call
  and is print-hidden on purpose: the QR and hostname do not change at the
  cutover, so that sheet is correct and outlives the test, and a warning that
  ages out must not go on the wall with it (§4.7).
- Never let `invoices.client_id` reach the DPS (it is the buyer, not the
  tomador), never key a portal document by `invoices.id` (enumerable), and
  never publish a full name or a full CPF/CNPJ on the portal (§4.7).
- Never put the daemon's cycle phases back under one shared `try` — an
  unreachable portal must not cancel emission, recovery or recon (§7) — and
  never `sleep` inside a phase to wait out an external system: the cycle is
  one thread, so that stalls emission too (§7, DANFSe).
- Never let `runtime_state` influence emission; it is operational only (§5).
- Never give `washfiscal vigia` a write path, a `Runner`, or a file log, and
  never widen its forced command beyond the cursor. Never let the monitor
  suppress a money condition because a log line looked benign (§7, "vigia").
- Never log a CPF or a portal-queried document, and never remove the log size
  cap — the log is now a file in `/data` that rides into the weekly backup
  (§7). `fiscal/serpro.py` is the precedent: it reports a failed lookup
  without printing the CPF.
- Never touch the IT-managed cloudflared add-on on the box.

## 9. Glossary (Brazilian fiscal terms used throughout)

| Term | Meaning |
|---|---|
| **NFS-e** | Nota Fiscal de Serviço eletrônica — the service invoice, issued through the national gateway. |
| **DPS** | Declaração de Prestação de Serviços — the signed XML we submit; one DPS → one NFS-e. |
| **SEFIN (Nacional)** | The government API that authorizes DPS and returns the NFS-e. |
| **tomador** | The service *recipient* on the invoice. "Sem tomador informado" = issued without identifying the customer (legal, and our default when no sanctioned binding exists). |
| **chave de acesso** | 50-character national key of an authorized NFS-e (all digits until NT 009 release 3, which brings letters, §6); publicly verifiable at nfse.gov.br. |
| **DANFSe** | The printable PDF representation of an NFS-e. |
| **homologação / produção** | Test vs real fiscal environment. |
| **competência** | The date the service is deemed rendered (we use the sale date). |
| **CPF / CNPJ** | Personal / company taxpayer ids (11 / 14 digits, mod-11 checksums). |
| **matrícula / Nº cartão** | The VendPago registry fields where clients enter their CPF. |
| **Private Label** | VendPago's wallet payment brand — wash paid from pre-charged balance. |
| **recarga** | Wallet top-up — the fiscal event for wallet money. |
| **NSU / autorização** | Acquirer transaction identifiers used for Stone↔wash matching. |
| **A1** | ICP-Brasil software certificate (.pfx) used for signing and mTLS. |
