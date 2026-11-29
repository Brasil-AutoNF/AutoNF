# Tenant-scheduled produção cutover — proposal

**Status: proposal. Nothing here is implemented.** It asks for one deliberate
amendment to CONTRACT §4.9, which currently forbids it. Read §1 and decide the
semantics before any code moves.

---

## 1. The decision being asked for

Today the produção cutover is an SSH ritual: edit two lines in the box's
`.env` (`WASHFISCAL_AMBIENTE=producao`, `WASHFISCAL_EMIT_SINCE=<date>`),
restart, verify. CONTRACT §4.9 lists `AMBIENTE` and `EMIT_SINCE` among values
that are **SSH-only and must never become web-editable**, with the rationale:

> A web form that can silently turn off the cutover guard is worse than every
> failure in this document.

The proposal is that a tenant, on their own admin panel, schedules their own
cutover: *"start produção on DD/MM"*, forward-dated, and the container switches
itself when that day arrives.

**This is a fiscal-semantics decision, not an engineering one.** It changes who
decides that a business begins issuing real tax documents. The engineering
below only describes how to make the chosen semantics hold.

## 2. Why the §4.9 rationale does not condemn this design

The sentence in §4.9 is aimed at a **free-form config editor** — a form that
can unset `EMIT_SINCE`, or set it to an arbitrary past date. That form would be
indefensible, and it stays forbidden.

A **forward-only, single-value, one-way** switch is a different object, and it
is *safer than the SSH path it replaces* on the two counts §3 actually cares
about:

- **The two variables can no longer disagree.** Today they are two independent
  lines a human types; the failure mode §3 spends a page on is one of them
  being wrong or absent. Here one stored date **derives both**, so there is no
  state in which `AMBIENTE=producao` coexists with an absent or mismatched
  `EMIT_SINCE`. The fail-closed guard in `role.require_cutover` becomes
  unreachable rather than merely respected.
- **A future date cannot reach back over hand-issued notas.** §3's standing
  warning — *"never earlier than their last hand-issued nota"* — describes the
  catastrophic case: a backdated `EMIT_SINCE` auto-declares money the operator
  already declared by hand, producing authorized documents at SEFIN that no
  database edit retracts. If the form refuses any date that is not in the
  future, that case is excluded **by construction**, not by warning text.
  Nothing stops a tired human typing last month's date over SSH at 23:00.

There is also precedent: the real 13/07 cutover was executed exactly this way —
a systemd transient timer on the HAOS host that fired at midnight, set both
variables in the box's `.env` atomically and restarted the add-on (§3). This
proposal is that proven mechanism with a panel as the trigger instead of a
hand-written shell script.

**The liability argument.** When the fleet administrator flips the switch over
SSH, they implicitly vouch that the tenant is ready to start declaring tax.
When the tenant schedules it, they own a decision that is theirs — their CNPJ,
their obligation, their accountant. For a multi-tenant product
(`vps-multitenant-plan`, 10–15 laundromats) that is not merely more convenient;
it puts the decision with the person who is legally answerable for it.

## 3. Proposed CONTRACT §4.9 amendment

Replace the closing paragraph of §4.9 ("As this surface grows…") with:

> As this surface grows (certificate renewal, configuration), some values stay
> **SSH-only and must never become web-editable**: `CNPJ`, `ROLE`,
> `ADMIN_PASSWORD_HASH`, `ADMIN_TOTP_SECRET`, anything touching dedup keys or
> the DPS sequence, and **any reversal of the ambiente** (produção back to
> homologação silently stops declaring real money, and is the direction no
> tenant has a reason to take alone). A web form that can turn off the cutover
> guard, or set it to an arbitrary date, is worse than every failure in this
> document.
>
> **The one exception is the scheduled cutover** (`admin/cutover.py`), and it
> is an exception because it removes the failure §3 warns about rather than
> introducing it. A tenant may schedule their own produção start under all of
> the following, none of which are negotiable:
>
> - **The date is strictly in the future** — tomorrow at the earliest. Never a
>   past date, which is what would re-declare hand-issued notas; never today,
>   which would put one day's sales on both sides of the epoch.
> - **One stored value derives both** `ambiente` and `emit_since`. They are
>   never stored, written or edited separately, so the state where produção
>   runs without a cutover date cannot be represented.
> - **It is one-way.** Reverting is SSH-only, per the list above.
> - **It writes a marker file in the data dir, never `.env`.** The precedent is
>   `DR_TAKEOVER` (§4.1): a marker survives restarts but cannot sit silently in
>   a committed config, and the certificate upload was likewise built so that no
>   web surface touches the file holding `EMIT_SINCE`.
> - **Scheduling re-asks for the password and a fresh authenticator code**, on
>   the same reasoning as the certificate window: a stolen cookie must not
>   reach the one action whose blast radius is every future invoice.
> - **It refuses unless the deployment could emit today** — see the prechecks
>   below. A cutover scheduled onto a dead certificate produces a system that
>   stops at the TLS handshake while every page still looks healthy.
> - **It is cancellable until it fires**, and every operator-facing surface
>   states the pending date until then.

§3 gains a cross-reference: the epoch may now be set by the tenant under these
conditions, and is still a date before which nothing is ever auto-invoiced.

## 4. Mechanism

### 4.1 The stored value

A single file in `cfg.data_dir`, written only by the admin surface:

```
CUTOVER_PRODUCAO        {"date": "2026-09-01",
                         "scheduled_at": "2026-08-12T14:02:11Z",
                         "scheduled_by": "<admin user>"}
```

`Config.load` reads it after the environment and resolves:

| stored date | today | `ambiente` | `emit_since` |
|---|---|---|---|
| absent | — | from env (default `homologacao`) | from env |
| `D` | `< D` | `homologacao` | *(unused in homologação)* |
| `D` | `>= D` | `producao` | `D` |

The env vars remain the mechanism for the existing box and for anything the
administrator sets by hand; the marker takes precedence when present. A
deployment that already has `WASHFISCAL_AMBIENTE=producao` in `.env` — the
first deployment's box — is unaffected and must stay unaffected.

**One derivation, in `Config`, is the whole safety argument.** Every consumer
(`sefin_base_url`, `tp_amb`, `dps_sequence` keying, `pending_emission`,
`require_cutover`, the audit view, the portal's ambiente banner) keeps reading
the fields it already reads and needs no change. Resist any later convenience
that lets the two be set independently.

### 4.2 Prechecks, evaluated when scheduling is submitted

Refuse, with the specific reason, unless all hold:

1. **Certificate present, parses, not expired, `notBefore` in the past, CNPJ
   matches `WASHFISCAL_CNPJ`** — the checks `admin/certificado.py` already
   performs on upload, reused.
2. **The certificate does not expire before the requested date.** Scheduling
   produção for after your A1 dies is a silent non-emission.
3. **SEFIN produção reachable** over mTLS with this certificate — a
   connectivity probe, emitting nothing. Homologação working proves nothing
   about produção credentials.
4. **`ROLE=production`** and no DR takeover active (§4.1).
5. **Ingest is fresh** (`Runner.ingest_health`). A tenant whose portal
   credentials are broken would cut over into declaring nothing.
6. **No produção invoice already exists** in this database — that state means
   the cutover already happened and something is confused.

Prechecks run **again** the moment the marker fires, and a failure there logs
at ERROR and leaves the deployment in homologação rather than emitting into a
broken configuration. Failing to start produção is recoverable; emitting badly
is not (§8.4).

### 4.3 Firing

The daemon already handles the certificate changing on disk this way
(`Runner.certificate_replaced`, comparing `(st_mtime_ns, st_size)` at the top
of each cycle): it logs and **returns from the loop**, and `run.sh`'s restart
loop brings the daemon back a few seconds later with a freshly built `Config`.

The marker uses that same pattern — each cycle, compare the ambiente this
process was configured with against what the marker now resolves to; if they
differ, log and return. Never mutate a live `Runner`: that would swap the SEFIN
endpoint and the DPS sequence under an in-flight emission, which is the same
reasoning that made the certificate path a restart rather than a rebuild.

The restart is what makes the switch atomic in practice: the new process
re-reads `Config` from scratch and every ambiente-keyed decision is made once,
at startup, from a consistent value.

The restart is what makes the switch atomic in practice: the new process
re-reads `Config` from scratch and every ambiente-keyed decision is made once,
### 4.4 What the tenant sees

- **Before:** the current ambiente, stated plainly, and a form to schedule.
- **On the form:** that sales dated **before** the chosen day are never
  auto-declared, and that anything they have been invoicing by hand up to that
  day stays theirs to close out. This is the one thing a tenant can still get
  wrong, and it is a sentence on a page, not a guard — see §5.
- **After scheduling:** *"Produção agendada para DD/MM"* on the audit view, the
  admin home, and in `washfiscal status`, with a cancel action, until it fires.
- **After firing:** the ordinary produção state, and the homologação banner
  gone from the portal and the preview.

## 5. What this does *not* make safe

Stated plainly, because a design document that only lists its strengths is how
the next incident gets written:

- **The gap between scheduling and firing.** Sales in that window are before
  `emit_since` and will never be auto-declared. That is inherent to any cutover
  — it was true of 13/07 too — but a tenant who schedules three weeks out and
  forgets has three weeks of money to hand-invoice. The pending-state banner is
  the mitigation; consider also listing the accumulating undeclared total next
  to it, since `ledger.undeclared` already computes exactly that.
- **A tenant who schedules before they are ready.** No precheck can read
  whether an accountant has signed off, whether the municipal registration is
  complete, or whether the aliquota is right. The prechecks establish that the
  *system* can emit, never that the *business* should.
- **A tenant who picks the wrong date for a right reason** — e.g. wanting the
  epoch at the start of a competência and choosing the 1st while their last
  hand-issued nota covers the 3rd. Forward-only prevents the catastrophic
  version; it does not make date choice thoughtless.

## 6. Implementation order

Each step is independently testable and none of the early ones can emit:

1. `Config` reads the marker and derives the two fields; env-only deployments
   unchanged. Tests: absent marker, future marker, arrived marker, marker
   alongside an existing `.env` produção setting.
2. `washfiscal cutover --agendar <date>` / `--cancelar` / `--status` on the
   CLI, with the prechecks. Gives the administrator the whole feature over SSH
   and lets the semantics be exercised before any web surface exists.
3. The daemon's restart-on-change, mirroring the certificate path.
4. Status and audit-view reporting of the pending date.
5. The panel form, behind password + fresh TOTP, calling the same code path as
   the CLI.
6. Tests for the must-NOT cases throughout: a past date is refused, today is
   refused, a marker never yields produção without `emit_since`, an arrived
   marker with a failing precheck stays in homologação, and cancellation
   before the date leaves no trace.

CONTRACT.md is amended in the **same commit** as step 1, per §8.

## 7. Open questions for the operator

1. **Is the semantic change accepted at all** — tenants deciding their own
   fiscal epoch, rather than the fleet administrator deciding it for them?
2. **Minimum notice.** Tomorrow, or something longer (e.g. three days) so a
   mistaken schedule has room to be noticed and cancelled?
3. **Should the administrator be notified** when a tenant schedules or cancels?
   There is no notification channel in this system today; adding one is its own
   piece of work.
4. **Does the first deployment's box adopt this**, or stay on its `.env`? Recommendation:
   stay. It is already in produção, the marker would be inert, and the box is
   not the deployment this feature exists for.

## 8. The 1-day produção trial (operator request, 2026-08-11)

Question 1 above is answered: **yes**, tenants schedule their own cutover. The
request extends it — the container starts in homologação, the tenant asks for a
**one-day produção trial**, it runs produção for that day and **returns to
homologação by itself**, so the tenant can then decide whether to go live.

Everything up to the revert is already this document: forward-dated, one stored
value deriving both fields, prechecks, restart-on-change. **The automatic
revert is the part that does not work, and the reason is not engineering.**

### 8.1 A produção nota is not a test

There is no trial mode at SEFIN. Every nota emitted during that day is a real,
authorized fiscal document in the tenant's CNPJ: it declares ISS actually owed,
it is served to the client on the portal, and it consumes `dps_sequence`
numbers that never come back (§4.3). Reverting the ambiente **undoes the
configuration and leaves every one of those documents standing.** Undoing them
is a manual substituição/cancelamento at the Emissor Nacional, one nota at a
time — the produção nº 1–18 backlog and the 80 Pix duplicates are what that
costs in practice.

So the auto-revert's promise is false in the only sense that matters. It tells
a tenant the trial was undone when the tax documents remain.

### 8.2 The revert is worse than not trialling

Day 1 declared, days 2..N not. When the tenant later cuts over for real at date
`D`, `EMIT_SINCE=D` blocks everything before it from auto-emission **forever**,
by design (§3, and `homolog-manual-backlog`). The trial therefore manufactures
exactly the condition this system spent a month clearing: a declared island,
then a gap of real revenue that only hand-invoicing can close. A tenant who
never trialled has no gap.

It also opens a competência. One day of notas means a month with a filing, ISS
to pay and accessory obligations, for one day of revenue — work that lands on
the tenant's accountant, not on this system.

### 8.3 The direction of an automatic timer

§3's amendment forbids web-editable ambiente *reversal* on its own reasoning:
*produção back to homologação silently stops declaring real money.* An
automatic revert is that, minus the human. A clock whose default action is
"stop declaring" is the most dangerous object that could be added here, and its
failure modes are asymmetric — fire late and you emit an extra day (annoying,
recoverable); fire early or twice, or read the boundary in UTC while the
business day is local (`runtime-state-is-an-age`), and money goes undeclared
while every page looks healthy.

### 8.4 What the tenant actually wants, and two ways to give it

The want is legitimate: *let me see it work for real before I commit.* Note
what homologação genuinely cannot prove — that the **produção** endpoint
accepts this certificate and this inscrição municipal. Precheck 3 (§4.2)
already proves that with an mTLS probe that emits nothing.

**Option A — "dia de demonstração", no fiscal effect (recommended).** A day in
homologação where the panel shows, from real transactions, every nota that
*would* have been issued: values, totals, the tomador decision on each, the
disclosed alíquota. `admin/nota_preview.py` already renders a nota; this is a
day of them plus the produção-connectivity probe. It answers "does this work
and are the numbers right" completely, costs nothing, and is reversible because
nothing happened.

**Option B — a real trial, one-way, with an explicit decision.** The cutover
fires as designed. At the end of day 1 the panel *asks* rather than acts:
continue, or stop. Three rules make it safe:

- **The default on no answer is continue.** Silence must never stop emission.
- **"Stop" is not automatic and not silent.** It produces a worklist — *these N
  notas are real and must be cancelled at the Emissor Nacional* — and the
  ambiente reversal itself stays SSH-only (§3), i.e. it needs the fleet
  operator. That is correct, because the part that matters is manual anyway.
- **The termo must say it.** The tenant accepts, in writing, that trial notas
  are real (`termo-responsabilidade.md` §4.1/§4.2).

Recommendation: **A**, and offer B only to a tenant who has already seen A and
asks. Building A does not preclude B; B without A is the design that hands a
franchisee an unbounded manual cleanup on their first day.

**Operator decision, 2026-08-11: A.** B is not built.

### 8.5 A precondition A revealed: the portal does not say "homologação"

Asked while deciding: *does the portal show a client a receipt when there is no
real invoice behind it?* It does. `query_invoices` (`portal.py:226`) is scoped
to `cfg.ambiente`, so in homologação the portal serves homologação notas to
whoever queries, and **no portal page names the ambiente** — the string
`homolog` does not occur in `portal.py`. Specifically:

- The results card reads *"NFS-e nº 3 — R$ 17,90"* with a **"Ver nota fiscal"**
  link, unlabelled.
- The **recibo** is the weak one: `render_recibo` builds from the `invoices`
  row rather than the XML, so it has no `tpAmb` to key on. *"Não substitui a
  nota fiscal"* says it is not itself fiscal; it does not say the nota behind
  it does not exist.
- The footer says *"Autenticidade: nfse.gov.br > consulta pública, pela chave
  de acesso"* — a homologação chave is not there, so the instruction for
  verifying the document is what exposes it, after the client went looking.
- **The DANFSe is already correct** and is the artifact that leaves the
  building: `danfse.py:559` stamps *"NFS-e SEM VALIDADE JURÍDICA"* in red for
  `tpAmb=2` and prints the Tipo de Ambiente (NT §2.4.3). `nota_preview.py:236`
  has a banner too — but that is the admin preview, not the client's portal.

Nothing is exposed today (the box is produção; the pilot has no ingest
credentials, so `invoices` is empty). The trigger is this onboarding flow: a
tenant in homologação with real transactions and the QR posters already up.

Two consequences:

1. **The demonstração day is preview-only.** `POLICY=off`, nothing written to
   `invoices`, so the portal has nothing to serve. Not a preference — the
   feature is only safe in this shape.
2. **The portal gets an ambiente banner regardless**, on the results page, the
   recibo and the footer's authenticity line. A tenant can set
   `POLICY=per_transaction` in homologação with no demonstração involved, and
   it is the obvious thing to try. §4.7's promises are hardcoded because they
   hold for every deployment; "this document is real" is one of them.
