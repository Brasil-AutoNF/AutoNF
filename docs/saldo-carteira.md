# Detecting recharges the today-only feed missed

**Status: built 2026-08-14 (`core/saldo.py`, CONTRACT §4.6c), not yet deployed.
The measurements below are live, taken from the produção box.**

What shipped, against what this document proposed:

| | |
|---|---|
| `Saldo`/`Cashback` parsed in `fetch_registry` | yes, positionally (§2) |
| `wallet_sweeps` + `wallet_snapshots`, change-only | yes, additive (§6) |
| residual + cashback classification | yes (§3b, §4) |
| excluded wallets skipped | yes (§3b) |
| worklist, clearable | `alertas_saldo`, `washfiscal saldo --resolver` |
| surfaced like `nao_declarado` | `status.saldo`, and a daemon `saldo` phase |
| tier 2 (`/extratoUsuario` per ambiguous wallet) | **built 2026-08-15** (`saldo.explicar`) — dismisses only hand-added credits, only on an exact match |
| any emission path | **none, and a test asserts there is none** |

**Two deliberate departures from §3c.** First, the comparison runs on *every*
consecutive pair of sweeps rather than only around a detected outage: we add no
requests — the sweeps are the syncs that already happen — so bracketing bought
nothing, and comparing everything is strictly more coverage. The residual
self-normalises, because on an ordinary night the recargas feed reported the
top-up and it nets out. Second, windows are **recomputed** for four days rather
than scored once, because wallet washes backfill through `poll_days` and a
window scored the moment it closed understates consumption — the under-flagging
direction.

**The blocking question in §7 is still open and was not built around:** a
flagged recharge has no automated way to be declared. The remedy shipped is the
honest half — the operator issues the nota by hand and records it with
`--resolver`. Building the other half is a fiscal-semantics decision.

## 1. The gap this closes

A wallet recharge reaches us two ways, and neither is reliable alone:

- **VendPago's recargas report** (`recharge_events` → `emit_wallet_recharge`)
  serves **today only**, with a server-side date filter that does not work. A
  recharge that lands while the daemon is down across midnight is invisible to
  it *forever*.
- **Stone's conciliation file** (`emit_recharge`) was the nominal backstop for
  exactly that case. **Corrected 2026-08-14, and the correction is why it is
  gone:** an earlier draft of this section said 80 of 87 produção recharge notas
  "came from the Stone path". That misread `recharge_invoice_id`, which recon
  sets when it *links* an invoice the VendPago path already minted, not only
  when it mints one. The 80 were the cancelled duplicates of the 13/07–27/07
  incident; the 7 survivors are all VendPago's. Since the matcher fix on 28/07
  the Stone fallback minted **zero** notas in a month.

Since 2026-08-13 the Stone feed also returned 403 on an explicit deny in
Stone's own IAM policy. So a recharge missed today was undeclared silently, and
`nao_declarado` could not see it: it reports money whose nota failed, not money
no feed ever reported.

This adds a third observer that depends on neither — and, since 2026-08-14, it
is one of the two that remain (§8).

## 2. What the registry already gives us, for free

`ingest/clients.py:fetch_registry` already POSTs `/private-label/usuario` on
every sync and parses `tds[:3]`. The response carries twelve columns:

```
Nome | Matrícula | Número do Cartão | Grupos Vinculados |
Saldo | Cashback | Total | Agendamento de Recarga | (4 vazias)
```

Measured live 2026-08-14, 796 rows:

| | |
|---|---|
| wallets | 796 |
| with a non-zero balance | **49** (R$ 1.316,00 total) |
| with cashback | 7 (R$ 102,00) |
| `Total == Saldo + Cashback` | **796 / 796** |
| largest single balance | R$ 128,40 |
| `Saldo` parses as currency | 796 / 796, no blanks |

Three things follow, and they shape everything below:

- **The balance costs nothing to collect.** Same request, three more columns.
- **Cashback is not a confounder.** It has its own column and `Total` is
  exactly the sum, in every row — so it never silently inflates `Saldo`.
- **Only 49 wallets are live.** Any per-wallet follow-up is cheap by default.

## 3. Why this can never emit a nota

Between two snapshots of one wallet:

```
Δsaldo = recargas + créditos manuais − consumo
```

Three terms, one observable, and **the operator can hand-add credit to a
client's wallet** — a movement that is not a sale and must never be invoiced.
Two further reasons the delta is not a sales figure:

- **Consumption masks recharges.** Recharge R$ 50, wash R$ 50, Δ = 0. A naive
  balance watcher sees nothing at all.
- A credit and a recharge are **identical at the balance level**. Nothing in
  `Saldo` distinguishes them.

So this is a **detector, never an emitter**. It produces a question for a
human, in the same spirit as §4.4's rule that anonymous is always correct and
a guessed identity never is: degrade to *flagging*, never guess money into
existence.

## 3b. Cashback is the discriminator (operator, 2026-08-14)

**Client recharges generate cashback. Credit added by hand by the laundromat
owner does not.** That is the one fact `Saldo` alone could not supply, and it
turns an ambiguous delta into a classifiable one.

Confirmed against our own `recharge_events` — **8 of 8** known client recharges
carry cashback, at a rate tiered by amount:

| recarga | cashback | taxa |
|---|---|---|
| R$ 50 | R$ 2,50 | 5% |
| R$ 100 | R$ 10,00 | 10% |
| R$ 200 | R$ 30,00 | 15% |

So the signal is richer than a flag: the tier **corroborates the amount**. A
wallet that gains R$ 50 of balance and R$ 2,50 of cashback is a 5%-tier
recharge of R$ 50, not a coincidence.

**Do not hardcode the tiers.** Three samples of three tiers is an inferred
table, not a documented one, and the rates are promotional — the operator can
change them. Treat *cashback moved upward* as the signal and the tier as
corroboration; a build that requires an exact tier match will start silently
missing recharges the day a promotion changes.

**Hand-credits are rare, and concentrated on one wallet** (operator,
2026-08-14): the practice is essentially the laundromat owner topping up their
own account. Measured — **exactly one client carries `excluded = 1`**, and it
has both a CPF and a `wallet_user_id`, out of 795 trackable wallets. The flag
already exists and the emission path already honours it.

So **the detector skips excluded wallets**, and that inverts the reading of the
ambiguous branch. On a *non-excluded* wallet, "balance up, cashback flat" is
not "probably a manual credit, flag gently" — it is **probably a recharge whose
cashback was spent inside the window, i.e. probably undeclared tax.** That
branch is the alarm, not the noise.

**The classification stays asymmetric all the same**, because the two errors do
not cost the same, and "probably" is not "certainly":

- `Δcashback > 0` → **a recharge happened.** Only recharges add cashback, so
  this direction is reliable.
- `Δsaldo > 0` and `Δcashback == 0`, on a non-excluded wallet → **flag it
  loudly.** Most likely a recharge; possibly a rare hand-credit or a 0%-rate
  group. A wrongly-ignored recharge is undeclared tax; a wrongly-flagged credit
  is a human glancing at a list.
- **Still never emits.** Rare-but-possible is exactly the case where guessing
  money into existence is wrong (§4.4's rule, applied to recharges).

**A tension that looked worse than it is.** Only **7** wallets hold cashback
while **49** hold a balance, against 87 recharges declared. That reads as
evidence against the rule until you notice the methodological error in the
comparison: those are balances **accumulated over the system's whole life**,
while the detector reads **deltas inside one snapshot window**. A client who
recharged in July and has since spent the cashback shows `saldo > 0,
cashback = 0` today — yet on the July night it happened, both moved together
and the rule classifies it correctly. Current stock says little about the
signal in flow.

Measured 2026-08-14 against a uniform wash price of **R$ 17,90** (500 of 500
washes), the 49 split cleanly:

| | wallets | soma |
|---|---|---|
| saldo < 1 lavagem (unspendable residue) | **25** | R$ 180,30 |
| saldo ≥ 1 lavagem (spendable) | **24** | R$ 1.135,70 |

The low half is stranded change — spent down to a remainder too small to buy a
wash, which is why it sits there and why its cashback is long gone. That
accounts for most of the gap.

**What survives is smaller and still worth knowing: 20 wallets hold a
spendable balance with no cashback.** Those are the genuinely ambiguous class —
hand-added credit, or a recharge whose cashback was fully consumed, or a
zero-rate group. It does not threaten the design, since each would have been
judged when it moved. It is a **prior on how often the ambiguous branch fires**,
and therefore on how much tier 2 costs and how badly the per-client dismissal
in §7 is needed.

## 3c. Bracket the blind window, don't sweep nightly (operator, 2026-08-14)

The proposal was to snapshot **before and after a portal timeout** rather than
comparing every night. That is the better shape, for a reason that is also a
cost argument: the registry listing is **1.75 MB** (measured). Pulling it every
30-second cycle would be ~5 GB/day against the ERP account produção depends on.
It cannot be continuous, so it must be event-driven — and event-driven is
exactly what the problem wants, since the risk only exists during a blind
window.

**One correction: there is no "before" snapshot to take.** At the instant the
portal times out it is, by definition, unreachable — you cannot fetch a balance
from it. So "before" is always **the most recent successful snapshot**, stored
opportunistically on every sync that already happens. The outage does not
trigger the snapshot; it triggers the **comparison**.

**Two blind-window types, with hooks that already exist — and they are NOT
equivalent, which the first draft of this document got wrong:**

- **Daemon down, portal up.** `Runner.loop` already calls `sync_registry()` at
  startup, so the post-outage snapshot is free. Bracket = last snapshot before
  it stopped, first snapshot at startup. **The portal was working the whole
  time**, so clients could recharge *and* the owner could hand-credit: the
  cashback rule of §3b is still needed here, and ambiguity is still possible.
- **Portal unreachable while the daemon runs.** `PortalUnreachable` is already
  caught per-phase in `_phase`, so recovery is detectable. Bracket = last good
  snapshot, snapshot on recovery. **The owner cannot hand-add credit while the
  portal is down** (operator, 2026-08-14 — the mechanism is the portal), so in
  this window a balance increase is a client recharge and nothing else.

That difference matters: the second bracket needs no discriminator at all,
while the first leans on cashback.

**Two honest limits on that, neither of which endangers money:**

- **We cannot tell "the portal is down" from "we cannot reach the portal."** A
  timeout looks identical whether the portal is down for everyone, our box lost
  its route, or the session died — and in the latter two the owner *could*
  still hand-credit. So the second bracket should still **flag rather than
  assert**. The error direction is safe: assuming "increase = recharge" during
  a blind window can only over-flag, and over-flagging costs a glance, because
  nothing here emits.
- **Whether a client can recharge at all while the portal is down is unknown**
  (operator has never seen it). The design is deliberately insensitive to the
  answer: if they cannot, this bracket simply finds nothing and stays quiet; if
  they can, it finds exactly what it was built for. It never needs to know.

**And the scoping win: this only matters when the window crosses midnight.**
The recargas feed serves *today*, so a daemon down from 10:00 to 14:00 the same
day loses nothing — on recovery the feed still lists today's recharges. Money
is only lost when the blind window spans a day boundary in the portal's
timezone. So the comparison fires rarely, which is what keeps it credible.

**Why the arithmetic is clean across a bracket, and is not across a night.**
After recovery, `_days_to_poll` re-polls the last `poll_days` (default 2) days,
so **washes backfill** — but recharges never do. Consumption becomes *known*
and recharges stay *unknown*, which is precisely the shape the residual wants:

```
não_explicado = (saldo_depois − saldo_antes) + consumo_no_período − recargas_vistas
```

A nightly sweep has to net out a full day of ordinary traffic to find the same
number. A bracket nets out only the outage.

## 4. The check

We already know consumption (wallet washes are in `transactions`) and the
recharges we invoiced. So per wallet, per day:

```
esperado      = saldo_anterior + recargas_conhecidas − consumo_conhecido
não_explicado = saldo_observado − esperado
```

`não_explicado > 0` means credit entered that wallet we cannot account for:
either a **recharge the feed missed** (undeclared tax) or a **manual credit**
(correctly not invoiceable). The check cannot tell which — and it does not have
to. It converts an invisible failure into a visible one, which is the whole
point.

`não_explicado < 0` is also worth surfacing: consumption we have no wash for.

## 5. Two tiers, and §3b shrinks the second one

`/extratoUsuario` (per user, via the `upid` we already store) itemises
movements and should distinguish a recharge from a hand-added credit. It is one
request per client, so it must not run over all 796.

1. **Nightly, free:** parse `Saldo`/`Cashback`, snapshot, compute the residual,
   and classify with the cashback rule (§3b).
2. **Only for wallets still ambiguous:** balance up, cashback flat. Fetch that
   user's extrato and classify properly.

Cashback is what makes this cheap. Without it, every non-zero residual needed
tier 2; with it, the confident cases (`Δcashback > 0`) resolve for free and
only the genuinely ambiguous ones cost a request. With 49 live wallets, tier 2
should touch approximately nobody on a normal day — which also means it stays
usable when it does fire, instead of being a queue nobody drains.

## 6. Shape

- Parse three more columns in `fetch_registry`.
- **New table `wallet_snapshots`** — `(client_id, saldo_cents, cashback_cents,
  observed_at)`. Additive only; nothing existing changes, no dedup key moves.
- A nightly job producing a **worklist**, surfaced the way `nao_declarado` is.
- **No emission path, at all.** Not even behind a flag.

## 7. What I could not settle

- **Is cashback spendable, and does spending it move `Saldo`?** Now the most
  important unknown, because §3b rests on it: 7 wallets hold cashback against
  49 holding balance and 87 recharges declared, which suggests it is consumed.
  If it is, `Δcashback` is a net figure too and a recharge's cashback can be
  spent away inside one snapshot window. One statement read answers it.
- **Does any group carry a 0% cashback rate?** The registry has a
  `Grupos Vinculados` column. A zero-rate group would make real recharges look
  like hand-added credit — the one false-negative that costs tax.
- ~~**Does `/extratoUsuario` label a manual credit distinguishably?**~~
  **ANSWERED 2026-08-15, and tier 2 is built on the answer.** The operator added
  R$50 to a wallet by hand and asked whether the portal recorded who did it —
  which gave a known credit on a known wallet to probe against, rather than a
  guess. `GET /private-label/extratoUsuario/upid/{upid}/format/json` returns
  `usuario{...}` plus `historico[]` of:

  ```json
  {"valor": 5000, "usuario": "Ricardo Almeida Neto",
   "descricao": "Adição manual de saldo", "venda": null,
   "total_saldo": 5000, "data": "15/08/2026 07:36:02"}
  ```

  Three independent discriminators, where one was hoped for: the label is
  literal, `venda` is null where a recharge names its sale, and `usuario` names
  the operator. `saldo_bonus` was 0, corroborating §3b from the other side.
  Two traps worth keeping. The HTML page at the same path is an **AJAX shell**
  whose table scrapes as a header row and nothing else — only `/format/json`
  carries data. And **`/quinze-dias/1` is required**: without it the endpoint
  answers for *today only*, the same shape as the recargas feed. Measured
  2026-08-16, the bare URL returned an empty `historico` for a wallet whose
  balance plainly showed the previous day's movements, while `/quinze-dias/1`
  returned both. This paragraph originally claimed the segment changed nothing —
  wrong, and wrong in the way this system's quirks usually are: the first probe
  ran on the day of the movement, when "today" and "the last 15 days" agree.
  `/dia/{YYYY-MM-DD}/format/json` answers for a single date and also works. Implemented as `saldo.explicar`; the four refusals that bound it are
  in CONTRACT §4.6c, and every one of them has a test.
- **Estornos/refunds** — unknown whether they occur and how they present.
- **The remedy is still half a remedy, and this matters most.** If the detector
  flags a genuinely missed recharge, there is **no automated way to declare
  it**: `emit_recharge` is reachable only from the Stone recon path, and the
  panel has no hand-invoice route for a recharge. What shipped is the recording
  half — hand-issue at the Emissor Nacional, then
  `washfiscal saldo --resolver ID --nota "…"`, the shape `/cancelar` settled.
  That is enough for a worklist to be actionable, and it is deliberately *not*
  enough to declare money from a balance delta. Whether the other half should
  exist at all is an operator decision: it would mean an emission path whose
  input is an inference, which is the thing §4.6b was written about.
- Registry sync runs at **startup + 05:00**, so the "before" snapshot can be up
  to ~24 h stale, which widens a bracket that §3c wants tight. Raising the
  cadence costs 1.75 MB per pull against the production ERP account, so the
  honest options are: accept the width, or add a **cheap** balance probe
  (`/private-label/consultaSaldo` per user via the stored `upid`) for the
  handful of wallets that were active recently. Not resolved.
- ~~A wallet hand-credited routinely will flag every day, so the output needs
  to be dismissible per client.~~ **Largely answered 2026-08-14:** hand-crediting
  is essentially confined to the owner's own wallet, which is the single
  `excluded = 1` row and is skipped. Per-client dismissal is no longer needed
  on day one — though the flag should still be *clearable*, since a real
  recharge that gets declared by hand must stop appearing afterwards.

## 8. What this did for Stone — settled the same day

This was the precondition, and it was spent immediately: **the Stone recharge
fallback was removed on 2026-08-14** (CONTRACT §4.6), along with the whole Pix
half. The measurement that decided it: of 87 produção recharge notas, the Stone
path minted 86 — of which **80 were the duplicates of the 13/07–27/07 incident,
all cancelled**. The 6 "survivors" are notas the VendPago same-day path minted
and recon merely *matched* (`recharge_invoice_id` is set by linking as well as
by emitting; do not read it as authorship). After the matcher fix on 28/07 the
fallback minted **zero notas in a month**.

So the two now watch the same event from opposite sides — Stone's settlement
rows (`recon`, `unreconciled_stone`) and the wallet's balance (this) — and
**neither declares anything**. That is the whole change: a missed recharge went
from being silently invoiced on a guess, to being visible on two lists and
declared by a human or not at all.
