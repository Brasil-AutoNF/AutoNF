# Replicating this system — a recipe for another laundromat

> 🇧🇷 Versão em português: [`REPLICACAO.md`](REPLICACAO.md) · operator
> step-by-step guide (PT-BR): [`TUTORIAL.md`](TUTORIAL.md)

> **What this is.** A step-by-step contract for building an automatic NFS-e
> issuer for a self-service laundromat: it watches your sales, declares each
> one to the Brazilian national gateway (SEFIN Nacional) in real time,
> reconciles daily against your acquirer, and publishes a read-only portal
> where a client can find their own invoice. It is written so that **you and
> your AI assistant can build it from this document alone**, and so that if
> you can get a copy of the reference implementation you can instead just
> configure and deploy it (Appendix B).
>
> **What it is not.** It is not fiscal advice, and it does not decide anything
> fiscal for you. Every number that ends up on an invoice — your alíquota,
> your service code, your município, whose CPF gets named — is a decision for
> you and your accountant. This document tells you *which* decisions exist and
> what happens if you get them wrong.
>
> **Who it assumes you are.** A laundromat operator running the **VendPago /
> erpvending** payment system (VendTEF and/or PayBlu portals), with a
> **conciliation API at your acquirer** (Stone is the worked example; §9
> states what any other acquirer must provide), your **own ICP-Brasil A1
> certificate**, and a **Linux box that runs Docker** on site.
>
> Written 2026-07-27, after two weeks of continuous produção operation on the
> reference deployment (~380 real invoices) and three months of build. The
> incidents quoted throughout are real and each one cost money or hours.

---

## 0. Read this first: the one rule

**This program declares taxes. A bug does not merely crash.** It either
declares the same money twice — you pay tax twice and must formally cancel
real fiscal documents — or it fails to declare money, which is tax evasion.
There is no third failure mode that matters.

Every invariant in this document exists to prevent one of those two outcomes.
When your AI assistant proposes a refactor that is cleaner but touches
emission, matching, dedup keys or identity: **correctness outranks elegance,
every time.** Make the assistant say, in its own words, which invariant its
change preserves before it writes the code.

Corollary, learned the expensive way: **emitting less than you should needs a
human decision. Emitting more is never acceptable.** When the system is
unsure, the correct behavior is always to stop and report, never to guess and
emit.

---

## 1. What you must have before writing any code

Gather all of this first. Several items have lead times measured in days, and
two of them (the certificate, the municipal authorization) can silently block
you at the very end.

### 1.1 Fiscal and legal

| Item | Where it comes from | Notes |
|---|---|---|
| CNPJ of the operating company | You have it | Digits only, 14 chars, in every DPS |
| Municipal inscription / authorization to issue NFS-e nationally | Your município's fazenda, via the **Emissor Nacional** (nfse.gov.br) | Confirm your município is **adhered to the national system**. If it still runs its own municipal ISS system, this whole design does not apply — you would be integrating with a different API |
| **ICP-Brasil A1 certificate** (`.pfx`) | Any certifying authority (Serasa, Certisign, Soluti…) | ~R$150–250/year. **A1 = software file, valid 1 year.** Not A3/token — the daemon needs an unattended file. Buy it early; issuance requires a video or in-person validation appointment |
| `cTribNac` — national service code | Your accountant | The classification of "lavanderia self-service". Wrong code = wrongly taxed invoices |
| `cNBS` (optional) | Your accountant | |
| `cLocEmi` — IBGE município code, 7 digits | IBGE table | Also becomes part of every DPS id |
| Your **Simples Nacional alíquota**, in percent | Your accountant, and it **changes** with your 12-month revenue bracket | See §6.6. This number is printed on every invoice as the approximate tax burden |
| Regime confirmation: Simples Nacional ME/EPP? | Your accountant | The reference implementation hardcodes `opSimpNac=3`, `regApTribSN=1`, `regEspTrib=0`. A different regime changes the `regTrib` block and the `totTrib` block |
| The exact **wording** of the service description | You | It is printed verbatim on real invoices. §6.5 |

### 1.2 Accounts and credentials

| Item | Notes |
|---|---|
| VendPago/erpvending operator login | The same one you use in the browser |
| Your "banco" slug | The operator identifier in the portal URLs (`op_<something>`). Find it in the URL after logging in |
| Acquirer conciliation API key | Stone: *Portal → Perfil → Chaves de autenticação → "API de Conciliação Stone"*. Also your affiliation code (Stone Code) and the CNPJ used for Pix files |
| A tunnel or public HTTPS endpoint | Cloudflare Tunnel (free, used here), or a VPS reverse proxy. Needed for the acquirer's Pix webhook and the client portal |
| Two DNS names | e.g. `nfse.<yourdomain>` (portal) and `api.<yourdomain>` (webhook) |
| **SERPRO Consulta CPF** contract — *optional* | The only automated CPF → legal-name source, billed per query. Without it, every invoice for a natural person goes out *sem tomador informado*, which is legal and fine. See §7 before you spend money on this |

### 1.3 Hardware

- A small always-on Linux host running Docker — **either a box at the
  laundromat or a cloud VM; the system has no on-premises dependency
  whatsoever** (§16.5). Anything from a Raspberry Pi 4 or a 1 vCPU / 1 GB
  instance upward. The reference runs on a Home Assistant OS mini PC on site
  because one was already there (Appendix A), not because it needs to be.
- **A dev machine that is not the box.** You will test here. It must be
  configured so it can never emit (§10.3).
- Remote access to the box that survives an IP change. The reference uses
  Tailscale; the LAN IP was DHCP and changed twice. A DHCP reservation plus a
  VPN is the minimum sane setup.
- **Automatic backups of the box's data volume.** Weekly is the floor.

---

## 2. The decisions only you can make

Answer these **with your accountant, in writing, before building**. Your AI
assistant must not invent any of them, and it should refuse to guess. Each one
changes what the code does.

1. **What is the fiscal event?** Reference answer: every individual wash/dry
   paid by card or Pix is one invoice, issued in real time. Wallet top-ups
   ("recargas") are one invoice at top-up time.
2. **Which money is *not* invoiced?** Reference answer: washes paid from
   pre-charged wallet balance (already declared at recharge time); cashback
   bonuses (not money received); manual credit adjustments by the operator (no
   money moved); the owner's own self-use.
3. **Per transaction, or aggregated daily?** Reference answer: per
   transaction. Aggregating is cheaper on invoice count but makes a client's
   "where is my nota" question unanswerable.
4. **From what date do you start?** You need a hard cutover date. Sales before
   it are declared by hand or by your accountant; the system must **never**
   auto-invoice them. §11.
5. **Who gets named on the invoice?** Reference answer: nobody, unless the
   client established their own identity through a sanctioned binding **and**
   you have their Receita legal name. Everything else goes out *sem tomador
   informado*. §7 — read it before choosing anything else, it is the section
   people get wrong.
6. **Do you name a client only on request?** Reference operator's rule: a CPF
   goes on a nota only when that client explicitly asked for it. Never
   bulk-fill, never infer consent from the fact that you happen to know
   someone's CPF.
7. **Exact description wording** printed on every invoice.
8. **Your alíquota**, and who updates it when the bracket moves.
9. **Série** number for your DPS. `1` unless your accountant says otherwise.

Write the answers into your project's contract file (§14) as decisions, with
dates. When the code and the contract disagree later, the contract is what you
argue from.

---

## 3. The architecture, in one page

One process, one SQLite file, three jobs in one ~30-second loop:

```
   ┌─────────────────────── every ~30 s ───────────────────────┐
   │                                                            │
   │  1. INGEST   poll operator portals → ledger (dedup by key) │
   │  2. RESOLVE  settle anything the gateway left us unsure of  │
   │  3. EMIT     one signed DPS per new fiscal event → SEFIN    │
   │  4. RECHARGE poll top-ups → emit                            │
   │  5. RECON    once a day after 05:00: yesterday vs acquirer  │
   │  6. HEALTH   once a day: can a client download a PDF?       │
   └────────────────────────────────────────────────────────────┘

   Alongside, in the same container:
     webhook receiver  ← acquirer POSTs Pix file URLs here
     client portal     → read-only invoice lookup by CPF/CNPJ
     tunnel            → publishes both over HTTPS
```

Deliberate design choices worth copying:

- **One process, one SQLite file.** No message queue, no Postgres, no web
  framework. The whole thing is ~5,700 lines of Python; the daemon and core
  are stdlib-only, and the only third-party dependencies are for the fiscal
  layer (`lxml`, `signxml`, `requests`, `cryptography`). This runs unattended
  on an appliance for months — every dependency is an update liability.
- **Idempotency lives in primary keys**, not in application logic. Re-polls,
  crash replays and duplicate webhook deliveries are all harmless no-ops
  because the key already exists.
- **The reconciliation is an auditor, not an emitter.** It confirms that every
  cent of settled money maps to exactly one invoice, and only emits for money
  that nothing else explained.
- **Degrade to anonymous, never to wrong.** Any uncertainty about identity
  resolves to *sem tomador informado*.
- **Guard every phase of the loop on its own.** The six steps fail for
  unrelated reasons — your portals, the gateway, your acquirer and the PDF host
  are four separate outages — so each gets its own `try`/`except` and a failure
  costs only its own phase. The obvious shape (one `try` around the cycle) puts
  ingestion first and lets a slow portal cancel *emission and recovery*, which
  have nothing to do with it. The reference implementation shipped it that way
  and paid: on 2026-07-27 the portal's report endpoints went slow enough to
  blow a 30 s HTTP timeout and **every cycle died on the first line for two
  hours**, taking the recovery step of §6.2 down with it. **A portal you cannot
  read must never stop you declaring sales you already read.**

---

## 4. The money model — the heart of it

Draw this table for **your** laundromat before writing code. Every path money
takes must have **exactly one** place where it becomes an invoice.

| Money path | Detected by | Invoiced by | When |
|---|---|---|---|
| Direct wash/dry (card or Pix at the machine) | Portal sales report poll → `transactions` | wash emitter | real time (~30 s) |
| Wallet recharge (top-up at the totem) | Portal recharge report poll → `recharge_events` | recharge emitter | same day, real time |
| Wallet wash (paid from pre-charged balance) | Portal sales poll → `transactions` | **never** | its money was declared at recharge |
| Money the acquirer settled that no portal record explains | Daily reconciliation | fallback emitter | D+1, after review |

Two amounts that are never invoiced: **cashback** on recharges (bonus credit,
not money received) and anything belonging to an **excluded identity** (the
owner's own self-use).

The invariant you are protecting: **every cent, exactly one invoice.** Write
that sentence at the top of your reconciliation module.

> **Why wallet washes are the trap.** A wallet wash *looks* exactly like a
> sale: same report, same row shape, an amount and a timestamp. If you invoice
> it, you have declared that money twice — once when the client topped up,
> once when they spent it. The reference implementation excludes it in the row
> selector *and* re-checks the payment brand inside the emitter, because one
> guard on a double-declaration path is not enough.

---

## 5. The data model

One SQLite file in WAL mode. Create with `IF NOT EXISTS` on every connect,
plus an additive migration function. Core tables:

| Table | Key | Holds |
|---|---|---|
| `transactions` | `dedup_key` = `"{portal}:{transaction_id}"` | every wash/dry row polled |
| `recharge_events` | `dedup_key` = `"{paid_at}\|{terminal}\|{customer}\|{cents}"` | totem top-ups (the report has no id — you must synthesize one) |
| `invoices` | `UNIQUE (ambiente, dps_id)` | one row per DPS; `status` ∈ pending/emitted/rejected/unknown |
| `clients` | `name_norm` unique; `cpf`/`cnpj` | identity registry |
| `acquirer_transactions` | `"card:{nsu}"` / `"pix:{e2e_id}"` | settlement rows |
| `pix_files` | `reference_date` | webhook-delivered CSV URLs |
| `recon_runs` | id | one row per daily run, with a JSON discrepancy list |
| `dps_sequence` | `(ambiente, serie)` | the monotonic invoice number |

### 5.1 Dedup keys are sacred

**Changing any key format makes every previously-seen record look new on the
next poll → mass double-emission.** If a format ever must change, the same
release must migrate the stored keys. Put this in your contract file as a
never-do.

The recharge key is a composite because that report carries no id, no NSU and
no document — only an account name, a brand, an amount and a timestamp. Choose
the components so that two genuinely distinct top-ups can never collide, and
so that the same top-up always produces the same string.

### 5.2 Amounts are integer cents, end to end

Never let a float into storage or arithmetic. Format to a decimal string only
at the very edge, when building XML or rendering HTML.

### 5.3 Schema changes are additive only

The production database predates every change you will make. Never assume a
fresh database, never rename or drop a column without a migration.

> **War story — the rebuild that ate a column.** SQLite cannot drop an inline
> `UNIQUE`, so *loosening* a constraint forces a full table rebuild: create the
> new table, copy, drop, rename. The reference implementation's rebuild copied
> a **hardcoded column list**, and one column added by a later migration was
> missing from it. Every rebuild silently discarded that column and its data —
> and the next connect re-added it, empty, which is exactly why the schema
> shape test never noticed. Copy the columns the old table *actually has*
> (`PRAGMA table_info`), never a list you typed. Rebuild inside one
> transaction with `foreign_keys=OFF`, assert `PRAGMA foreign_key_check`
> before committing, and **rehearse against a snapshot of the real database.**

---

## 6. The emission pipeline

### 6.1 Two-phase emission — the crash-safety contract

This is the most important piece of code in the system. Exactly one function
may create invoices, and its contract is:

**Phase 1 — one SQLite transaction, committed *before* any network call:**
reserve the next DPS number, build the XML, sign it, **write the signed XML to
disk**, insert the `invoices` row as `pending`, and link it to its source row
(transaction / recharge event / settlement row). All atomic.

**Phase 2 — transmit:** POST to the gateway; update status to `emitted`,
`rejected`, or `unknown`.

**Phase 3 — recovery:** for every `pending`/`unknown` invoice of the active
ambiente, consult `GET /dps/{dps_id}`. Authorized → mark emitted and adopt the
returned chave. Not found → **retransmit the exact same signed XML, with the
same number, from disk.**

Why this shape: the number and the signed document exist on disk before
anything can go wrong, so a crash anywhere leaves a recoverable state, and the
recovery is a *consult*, never a re-issue. Retransmitting an identical DPS id
is safe — the gateway treats it as the same document.

Consequences you must preserve:

- **Never delete the archived DPS XML files.** They are the retransmission
  source. Partition the archive **by ambiente** (see 6.3).
- **Never reuse or reset a DPS number.** Gaps from rejected emissions are
  legal and expected.
- **`rejected` is a dead-letter queue.** Schema and rule errors do not heal;
  retry only manually after fixing the cause. **Never auto-retry rejected.**
- **Gateway-internal failures (HTTP 5xx, error code `E999`) must stay
  retryable** — mark them `unknown`, never dead-letter them.

### 6.2 Run recovery in the loop, not only at startup

> **War story — six days of undeclared money.** Recovery ran exactly once, at
> daemon startup. A read timeout left produção invoice nº 161 as `unknown`;
> the box then ran for thirteen days without a restart. The invoice sat
> stranded for six days and R$17,90 went undeclared. The gateway had in fact
> never generated it (`E2404`).
>
> What made it invisible: `unknown` is the one state that means *money may be
> undeclared*, and it is hidden from every other safety net — the transaction
> is already linked to that invoice, so it has dropped out of the
> "needs emission" query and no other path will ever pick it up. The daily
> status report showed a clean `pending_emission: 0`. Only the audit
> command's pendências list showed it, and nothing escalated.

Call recovery **inside the loop**, before the step that mints new numbers.
Throttle it (5 minutes is right — the usual cause of `unknown` is a gateway
outage, and re-POSTing through one every 30 seconds is pointless load), and
make it **never raise**: recovery is best-effort and must not stop the cycle
that declares today's sales.

### 6.3 Ambiente separation

Two environments: **homologação** (test; invoices are legally void) and
**produção** (real). One environment variable selects: the gateway base URL,
the `tpAmb` field, the DPS number sequence, the signed-XML archive directory,
and which invoices recovery is allowed to touch.

> **War story — the collision that stopped emission dead.** The DPS id is
> `"DPS" + município(7) + tipo(1) + CNPJ(14) + série(5) + número(15)` — 45
> characters that embed **no ambiente**. Produção restarts numbering at 1,
> straight into ids that homologação already spent. The schema declared
> `dps_id TEXT NOT NULL UNIQUE` globally. On the second day of produção, the
> first número homologação had already used hit that constraint, the emission
> transaction rolled back, and **produção emission stopped completely** — a
> 30-second retry loop that could never succeed, with sales going undeclared
> until someone noticed.
>
> Uniqueness must be `UNIQUE (ambiente, dps_id)`. The same trap applies to the
> XML archive on disk: a flat directory lets produção's file overwrite
> homologação's for the same número. Partition it as
> `dps/{ambiente}/{dps_id}.xml`.

And: **recovery must be scoped to the active ambiente.** Probing a leftover
homologação invoice against the produção gateway, or worse retransmitting it
there, is how you push a void test document into the real registry.

### 6.4 Building and signing the DPS

The national NFS-e layout, version 1.01, namespace
`http://www.sped.fazenda.gov.br/nfse`. Field order matters — the schema is
sequence-validated. For a Simples Nacional ME/EPP prestador the minimal
document is:

```
DPS[versao=1.01]
└── infDPS[Id=<45-char dps id>]
    ├── tpAmb            1=produção, 2=homologação
    ├── dhEmi            ISO-8601 with offset, seconds precision
    ├── verAplic         your application identifier
    ├── serie, nDPS
    ├── dCompet          competência (we use the sale date)
    ├── tpEmit           1 = emitted by the prestador
    ├── cLocEmi          IBGE município code
    ├── prest
    │   ├── CNPJ
    │   └── regTrib  { opSimpNac=3, regApTribSN=1, regEspTrib=0 }
    ├── toma             OPTIONAL — omit entirely for sem tomador informado
    │   ├── CPF | CNPJ   exactly one
    │   └── xNome        MANDATORY when toma is present
    ├── serv
    │   ├── locPrest/cLocPrestacao
    │   └── cServ { cTribNac, xDescServ, cNBS? }
    └── valores
        ├── vServPrest/vServ
        └── trib
            ├── tribMun { tribISSQN=1, tpRetISSQN=1 }
            └── totTrib/pTotTribSN      ← your alíquota, never 0
```

**Signature:** XMLDSIG *enveloped*, **RSA-SHA1** with SHA-1 digest and
Canonical XML 1.0, referencing `#<the infDPS Id>`. Yes, SHA-1 — it is what the
national standard mandates. Your crypto library will fight you about it; the
reference implementation subclasses the signer to disable the deprecation
check. Do not "upgrade" it to SHA-256; the gateway will reject the document.
The schema also expects a bare `<Signature>` with no namespace prefix.

**Transmission:** `POST {base}/nfse` with a JSON body carrying the signed XML
**gzipped then base64-encoded**. A success returns the `chaveAcesso` (50
digits) and the authorized NFS-e XML, similarly encoded — archive that too.

Endpoints you need:

| Purpose | Call |
|---|---|
| Emit | `POST {sefin}/nfse` |
| Consult by DPS id (recovery) | `GET {sefin}/dps/{dps_id}` |
| Consult by chave | `GET {sefin}/nfse/{chave}` |
| **DANFSe PDF** | `GET {adn}/danfse/{chave}` — **different host**, see §12.2 |

All over **mTLS with your A1 certificate**. Load the `.pfx` once at startup,
extract key and cert to `0600` temp files (HTTP libraries generally want file
paths), and delete them at exit.

Gateway error codes worth knowing before you meet them:

| Code | Meaning | Treat as |
|---|---|---|
| `E999` | uncatalogued internal error, seen environment-wide during outages | **transient**, retry |
| HTTP 5xx | gateway internal | **transient**, retry |
| `E0207` | tomador document rejected against the live Receita registry | permanent — your binding is wrong |
| `E1235` | schema violation (notably `toma` without `xNome`) | permanent |
| `E0712` | `indTotTrib` is forbidden for ME/EPP | permanent |
| `E2404` | no NFS-e exists for that DPS id | **proof it was never authorized** — safe to retransmit |

### 6.5 The description is printed verbatim

Whatever you put in `xDescServ` appears on a real fiscal document. The gateway
does not check it. Validate your template at config-load time: reject unknown
placeholders (a formatting error mid-emission would wedge the daemon) and
reject dev markers like `(MOCKUP)` when the ambiente is produção.

Also: **never let card numbers or registry metadata leak into the
description.** Portal payer names arrive as strings like
`"Name - Nº Cartão: 13688169085 - Matrícula: "`. Strip that before it becomes
`{payer}`.

### 6.6 The disclosed tax rate is never zero

Every NFS-e must state the approximate total tax burden (Lei 12.741/2012). For
a Simples Nacional ME/EPP that is `<totTrib><pTotTribSN>`, and it is the
*only* disclosure available to you — `indTotTrib` is forbidden for ME/EPP.

> **War story.** It shipped hardcoded to `0.00`. Every produção invoice up to
> nº 18 declares the service **untaxed**, which is not what the operator's own
> hand-made invoice said (6,00%). Those had to be corrected by hand.

Make it configuration, not a constant — it moves with your revenue bracket —
and have the config loader **refuse to start** on a value outside `(0, 100]`.

### 6.7 When an invoice comes out wrong

Sooner or later one will: a wrong alíquota, a wrong tomador, a description you
regret, a client who asks for their CPF *after* the nota was issued. Decide the
procedure before you need it, because you will need it under time pressure.

**The system does not cancel and does not substitute.** That is deliberate.
Cancellation and substitution are rare, judgment-heavy, deadline-bound
operations on documents that already exist in the government's registry —
exactly the kind of thing that must not happen automatically at 3 AM because a
retry loop decided it should. Your emitter creates fiscal documents; nothing in
it destroys or replaces them.

So the correction happens **by hand, in the Emissor Nacional portal**, by you or
your accountant. Which remedy applies, within what deadline, and for which
kinds of error, is fiscal rule, not software — confirm it with your accountant
rather than with your AI.

**The part that is software, and the part that bites:** after you fix a
document by hand, your database and reality have diverged, and the automation
does not know. Three rules keep that from becoming a double declaration.

1. **Reconcile the source row, not the invoice row.** Never hand-edit the
   `invoices` table (§6.1's rule that only the emitter writes it still holds —
   a hand-edited invoice row is a fiscal record you have quietly falsified).
   Instead mark the **transaction or recharge event** that produced it, using
   the same `excluded` mechanism the owner's self-use identity uses, and record
   why and when. That is what stops the daemon from seeing the sale as
   un-invoiced and emitting a second nota for it.
2. **A cancelled invoice means the money is undeclared again.** Cancelling
   without re-declaring is how a correction turns into evasion. Decide
   explicitly, per case, whether the sale gets a new nota — and if it does,
   emit it through the normal path, not by hand-inserting a row.
3. **Check which série the portal uses before emitting anything by hand.** Your
   daemon owns a número sequence per `(ambiente, série)`, and the DPS id is
   built from série + número (§6.3). If a hand-made nota consumes a número the
   daemon still believes is free, the next automatic emission collides — the
   same class of failure that stopped produção dead in §6.3's war story. **The
   safe default is a separate série for everything manual**, which also makes
   your manual work trivially auditable later.

Two habits worth adopting from the start: keep a plain-text log of every manual
fiscal action (date, invoice number, what was wrong, what you did, which rows
you marked), and make the first question on any correction *"is this money
currently declared, once?"* — not *"how do I make the error disappear?"*

---

## 7. Identity: who gets named on an invoice

This is the section that is most tempting to get wrong, because being helpful
here is exactly the failure mode.

### 7.1 The rule

Naming a tomador takes **two independent things**, and missing either means
the invoice goes out **sem tomador informado**:

1. **An ID-based binding** — a document the client themselves established.
2. **A Receita legal name** for that document.

*Sem tomador informado* is legal, correct, and the right default. **A wrong
document or a wrong name on a real fiscal document is worse than no
identification at all.**

### 7.2 Sanctioned bindings — and only these

A CPF or CNPJ may reach an invoice only through an identifier the client
established, **never** through name matching:

1. **Wallet id** — the wallet account email or portal user id on the
   transaction.
2. **Totem login echo** — a registered client paying by Pix/card at the totem
   has no wallet id, but the portal embeds their registry card number or
   matrícula in a free-text field. That is an ID the client typed.
3. **Account-name join, for recharge events only** — the recharge report's
   customer string *is* the wallet account's own display name, the same string
   the registry lists. Joining on it is an account-id binding, not a name
   guess, because both sides come from the same account record. A payer name
   observed on a *bank statement* must never satisfy this join.
4. **Manual binding by the operator** — an explicit assertion, recorded.

A document merely *observed* as a Pix payer on a settlement file is recorded
for possible later binding but is **not tomador-eligible**. Acquirer files
also mask payer documents (`***XXXXXX**`), so they can never equal a stored
document anyway — do not try to "fix" identity with them.

Both CPF and CNPJ are handled identically, told apart **by length alone** (11
vs 14 digits, each with its own mod-11 checksum). They live in exclusive
columns and exclusive XML elements: **a CNPJ in a CPF field is a broken
NFS-e**, and the gateway rejects it.

### 7.3 The legal name — the gateway prints what you send

Two facts, both established against the live gateway:

- **`xNome` is mandatory** inside `toma`. Sending only the document is
  rejected (`E1235`). There is no "let the government fill it in" mode, and
  the API exposes **no** CPF → nome consult.
- **The gateway copies `xNome` verbatim** onto the authorized NFS-e. A probe
  sent the literal string `"NOME QUE NAO DEVE APARECER"` with a valid CPF and
  it came back **authorized, carrying that text**. It validates the
  *document*, never the name.

Therefore: **whatever you send *is* the invoice's Nome/Razão Social.**

> **War story.** The client registry's `name` field is self-typed by clients
> at registration. In the reference deployment's registry it is routinely a
> bare first name, a nickname, a misspelling, or a company name typed with a
> letter missing. Using that field as `xNome` stated a false legal name on
> real fiscal documents. Eighteen consecutive invoices went out that way
> before this rule existed, and needed formal substitution.

So keep a **separate** `nome_legal` column, cached per document, filled from
exactly three sources:

| Document | Source | Cost |
|---|---|---|
| CNPJ | Receita's **public** CNPJ base (razão social is public data) | **free**, no contract |
| CPF | SERPRO Consulta CPF | contracted, billed per query |
| either | the operator, reading the name off the Emissor Nacional portal | manual work |

That asymmetry is why companies are easy and people are hard. The free CNPJ
mirrors rate-limit (measured on one afternoon: one returned 429, one 503, one
worked), so try a configurable list in order and cache the answer forever.

**With no legal name, emit sem tomador informado.** Degrading to anonymity is
always correct; degrading to a guessed name never is.

Build a worklist command that lists bound documents currently transacting
*without* a legal name — those are exactly the clients whose invoices are
going out anonymous. It is a worklist, not a workaround.

### 7.4 Never fix this by editing names in the operator portal

It defeats the rule (a self-typed field is indistinguishable from a verified
one) **and it corrupts the money**: the registry syncs clients on the
normalized name while wallet balances hang off the client row id. Renaming a
client inserts a *second* client row — recharge credit lands on the new one,
wallet washes keep consuming from the old one, and washes already paid for at
recharge time get invoiced a second time.

The operator portal is a place to *read* names, never a place to write them.

### 7.5 Excluded identities

Mark the owner's own account (and any other self-use identity) as excluded.
**Every** emission path must check it — wash emitter, recharge emitter, and
the reconciliation fallback. Add a name-based filter at ingest as defense in
depth.

---

## 8. Ingestion — VendPago / erpvending

Concrete, because you have the same system. Expect the details to drift; the
*shape* is what to copy.

### 8.1 The auth handshake

No browser needed. Plain HTTP with a cookie jar:

1. `GET {erp}/auth/login/index` → initial session cookie
2. `POST {erp}/auth/login/index` with `username` / `password` / `login`
3. `GET {erp}/` → **scrape the rotating SSO token** out of the home page HTML
   (it appears inside portal URLs of the form `/token/{hex}/`)
4. `GET {portal}/token/{TOKEN}/link_redirect/;/banco_redirect/{banco}/client_redirect/`
   → mints that portal's own session

Sessions expire. **Every fetch path must catch that and re-login.** Detect
expiry two ways: an HTTP 301/302/401/403, *and* a 200 whose content type is
HTML instead of JSON (a logged-out session serves the login shell with a
success status).

Distinguish **session expiry** (re-login) from **network unreachable** (retry
later, session may still be fine) — they need different responses, and
conflating them means a flaky DNS lookup burns a login on every cycle.

### 8.2 The endpoints

| What | Call |
|---|---|
| Washes, one day | `POST {portal}/relatoriogeral/relatorioVendasGeral/format/json/dia/{YYYY-MM-DD}` with header `X-Requested-With: XMLHttpRequest` → `consumos[]` |
| Recharges | `POST {portal}/relatoriogeral/relatorioRecargasTotensGeral/format/json` → `recargas[]` |
| Client registry | `POST {portal}/private-label/usuario` with an all-empty form = list all → HTML table (Nome, Matrícula, Nº Cartão, and the portal user id in the row links) |

> **Quirk that shapes the design: the recharge report serves TODAY ONLY.** Its
> `/data/{date}` filter is **broken server-side** — every format, every
> method, every date, including the current day, returns an empty list. So
> recharges can only be captured by continuous polling. If your daemon is down
> across midnight, that day's recharge feed is **gone forever** — which is
> precisely why the acquirer reconciliation exists as a fallback for money no
> portal record explains.

Poll the sales report for the **last 2 days**, not just today: it works for
past days, late-settling rows appear, and dedup makes the replay free.

### 8.3 Data quirks

- Names are user-typed. Misspellings and nicknames are the norm.
- Wallet fields are populated **only** on wallet-brand payments. A logged-in
  client paying by Pix or card appears only inside the composite free-text
  customer string.
- Recharge records carry no id, no NSU, no document — only account name,
  brand, amount, cashback, timestamp.
- Amounts arrive under different field names per portal, some in cents.
  Normalize at the boundary into one internal model, and **store the raw
  payload** in the row. You will need it when something looks wrong six weeks
  later.

---

## 9. The acquirer — what any bank must give you

Stone is the worked example. If you are on another acquirer, this is the
interface you need to satisfy; the rest of the system does not care.

**Your acquirer layer must produce**, for a given reference date, a list of
settlement rows with:

| Field | Required? | Used for |
|---|---|---|
| A **stable unique key** | **yes** | dedup: `"card:{nsu}"` / `"pix:{e2e_id}"` |
| amount in cents | **yes** | matching, totals |
| reference date | **yes** | which day's recon |
| NSU / authorization code | for cards | matching against portal washes |
| **a key the OPERATOR PORTAL also reports** | **yes, for every payment type** | telling a wash apart from a top-up (§9.1b) |
| payer name / document | Pix only, if offered | identity *observation* only (§7.2) |
| capture timestamp | nice | |

Nothing else in the system touches the acquirer.

### 9.1b The dedup key and the matching key are not the same key

> **This one cost two weeks of duplicated invoices. Read it twice.**

A settlement row needs **two** identifiers, and they are usually different
fields:
>
> - the **dedup key**, which only has to be unique and stable *within the
>   acquirer's own data* (for Pix, the e2e id is the natural choice);
> - the **matching key**, which must be a value the **operator portal also
>   reports on the same sale**. Its only job is to answer "is this row a wash
>   the portal already told me about, or new money?"

For cards these coincide often enough that you may never notice. For Pix they
do not. In the worked example the Pix file's e2e id (`E1823…`) appears
**nowhere** in the operator portal, while the acquirer's own transaction id
(`A3086…`, a *different column in the same CSV*) is byte-identical to the
field the portal calls `autorizacao`. Take the wrong column and every Pix wash
becomes unmatchable.

**Prove the mapping with real data before you trust it.** For each payment
type your machines accept, take one real sale and find the same identifier on
both sides — acquirer file and portal report. If you cannot find one, do not
ship the reconciliation fallback for that payment type; leave those rows for a
human. Write the mapping down in your contract document, because it is
invisible in the code: it looks like an ordinary column name.

Two traps around this:

- **Fuzzy header matching will betray you.** These CSVs have columns named
  `id`, `pix_transaction__e2e_id`, `transaction_id`. A loose "does the header
  contain `id`" match silently picks the wrong one — and it will keep matching
  after a header change, so nothing ever errors. Match the column name
  **exactly**, and unit-test that a file *without* that column yields an empty
  key rather than a plausible-looking wrong one.
- **A payment type can arrive on both paths.** A wash paid by Pix and a wallet
  top-up paid by Pix land in the same file, looking identical apart from the
  key. "Pix means top-up" is a wrong assumption that reads as an obvious one.

### 9.1 Stone specifics

- **Card settlement XML**: available D+1 morning per reference date, fetched
  by a plain GET. Contains **no payer documents at all**. Credit-card captures
  can surface **days** after the sale.
- **Pix CSV**: **webhook-only — there is no polling API.** You fire an async
  file request; Stone later POSTs a **pre-signed, expiring URL** to a webhook
  you registered. So you need a public HTTPS receiver before Pix
  reconciliation works at all. Payer documents in the CSV are **masked**.
- **One webhook per API key** (409 means one already exists — use the update
  call to move it). Stone validates the URL at registration time with a POST
  that must get a 2xx **within 3 seconds**, so the receiver must be live
  *before* you register.

### 9.2 The reconciliation

Once a day, after 05:00 local (files are ready around 04:00 Brasília), for
yesterday, exactly once per date:

1. Import settlement rows (dedup by key).
2. **Match washes**: settlement row → portal transaction by NSU, then by
   authorization code, then — only if exactly one candidate exists — by
   amount+day.
3. **Everything unmatched is a recharge.** Tie it to the recharge event it
   settles: oldest same-amount event not yet tied, looking **backward** up to
   35 days (credit captures are late). Once tied, permanent.
   - If that event's own invoice is still pending, **wait** — revisit next
     run. Emitting from the settlement side here would double-invoice.
   - Only money that **no event ever reported** gets a fallback invoice.
4. **Totals sanity**: money settled vs money invoiced. Differences go into a
   discrepancy list.

**Nothing in the reconciliation is ever auto-fixed.** Discrepancies are
recorded as JSON for a human to read. A daily report that quietly repairs
things is a daily report nobody reads.

#### Step 3 is the most dangerous line of code in the system

"Everything unmatched is a recharge" is an **assumption about the quality of
step 2**. When step 2 silently stops matching a whole payment type, step 3
does not fail — it cheerfully invoices money that was already invoiced, once
per day, forever. That is the failure mode described in §9.1b, and it ran for
two weeks before anyone noticed.

Two things make it survivable:

- **A same-amount fallback will not save you.** If all your sales are the same
  price, "match by amount when exactly one candidate exists" never fires,
  because candidates are never unique. Do not count it as a safety net; it is
  only a convenience for the rare odd amount.
- **Add a tripwire that speaks up when step 3 fires on something suspicious.**
  Before invoicing a fallback row, check whether it lands on the amount of an
  *already-invoiced* wash within a few minutes. If it does, record it in the
  discrepancy list and force the run's status to "needs attention".

Make the tripwire **report, never suppress.** It is tempting to just skip the
emission — resist that. The check is a heuristic, and a wrongly skipped
top-up under-declares real revenue, which is a worse problem than a flagged
duplicate you can cancel. Flag it and let the human decide.

And make sure the flag reaches the human: if part of your reconciliation
completes **asynchronously** (a webhook-delivered file arriving after the
morning run has already closed and written its "ok"), its findings must be
pushed back into that day's report. Otherwise the tripwire fires into a log
nobody reads — which is exactly how two weeks went by.

---

## 10. Exactly one daemon writes

### 10.1 The rule

Two daemons share no state and would each emit an invoice for every sale.
This is the single fastest way to double-declare a month of revenue.

### 10.2 Give the rule teeth in code

An environment variable is not enough — someone will run a command on the
wrong machine at 2 AM during an outage. The reference implementation:

- Every machine has a **role**: `production` (default) or `standby`.
- On a standby machine, **every command that can emit, ingest, reconcile,
  receive webhooks or repoint them refuses to start**, with an error message
  that tells you what to do instead.
- The sanctioned override is an explicit **disaster-recovery takeover**, which
  writes a marker **file** in the data directory — not an env var, so it
  survives restarts during the emergency but cannot be silently left on in a
  committed config.
- Declaring a takeover **first TCP-probes the production box** and refuses
  while it still answers. A `--force` exists for "the box is up but its disk
  is gone", and it should be awkward to type.
- `status` shows the role and any active takeover, so you can tell the two
  machines apart at a glance.

### 10.3 The client portal opens the database read-only

`file:...?mode=ro`. It serves the public internet; it must never be able to
write.

---

## 11. Bring-up: the phased plan

Do not go from empty repo to real invoices. Each phase has a gate you must
pass before the next.

### Phase 0 — dev machine, no network to anything real
Repo, venv, schema, config loader, the test suite skeleton. Generate a
**throwaway self-signed certificate** for tests. Set `role=standby` in your
dev `.env` **on day one**, before the emitter exists — it is much harder to
retrofit that discipline later.

*Gate:* tests run.

### Phase 1 — ingest only
Portal handshake, polling, normalization, the ledger, dedup keys. Set the
policy to **`off`**: record everything, emit nothing.

*Gate:* run it for a full day. The rows in your ledger match what you can see
by hand in the portal, including a wallet wash, a card wash and a recharge. No
duplicates after restarts.

### Phase 2 — homologação emission
Point at the **homologação** gateway with your real certificate. Turn the
policy to per-transaction. Homologação invoices are legally void — this is
where you break things.

*Gate:* an invoice authorizes end to end; you have deliberately produced and
recovered from each of a timeout, a rejection, and a mid-emission kill (`kill
-9` the process between phase 1 and phase 2 and confirm recovery retransmits
the same number). Check the resulting XML against what your accountant
expects, field by field, at least once.

### Phase 3 — reconciliation
Acquirer API, the webhook receiver, a public URL, the daily run.

*Gate:* a full day reconciles to zero discrepancies, and you have watched a
Pix CSV arrive by webhook and import itself.

### Phase 4 — the portal
Read-only lookup, DANFSe fetch and cache. §12.

*Gate:* you can look up a real (homologação) invoice by document and download
its PDF.

### Phase 5 — the cutover to produção

This is a **fiscal epoch**, and it is one-way. Get it right:

- Pick the cutover **date** with your accountant.
- Set an **emit-since** cutoff: sales dated **strictly before** that date are
  **never auto-invoiced by any path** — not the wash emitter, not the recharge
  emitter, not the reconciliation fallback. That backlog gets declared by
  hand. The reconciliation should still *report* such money as "emit manually"
  so nothing is forgotten.
- Expect produção numbering to **start at 1** — see the collision war story in
  §6.3 and make sure your uniqueness is per-ambiente **before** you flip.
- Flip, then watch the first invoice authorize. Verify it on nfse.gov.br by
  its chave, as a client would.

> **The backlog rule, stated bluntly.** Money you already declared by hand
> must be permanently excluded from automation. The reference deployment's
> operator hand-invoiced everything before the cutover; the emit-since cutoff
> is what stops the daemon from declaring it a second time, forever. Anything
> you invoice manually later — a correction, a substitution — needs the same
> treatment: mark the source rows excluded in the database, with a note.

---

## 12. The client portal

A read-only public page where a client types their CPF or CNPJ and finds their
invoices. It is worth building: it turns "where is my nota?" from a WhatsApp
message into a link, and it is what makes the whole system visible to your
customers.

### 12.1 Its promises are load-bearing

- **Read-only** database connection. No session state.
- **No cookies, no client-side storage, no analytics, no external assets.**
  Self-host fonts and images — a Google Fonts link discloses your visitors' IPs
  to a third party. If you publish a privacy page asserting this (you should,
  under the LGPD), then any future change that adds a cookie is a conscious
  legal decision, not a styling tweak.
- **Documents are checksum-validated, and malformed input and empty results
  return the *same* generic answer.** Otherwise the portal becomes an oracle
  for "is this CPF a customer here?".
- **Do not log queried documents.**
- Per-IP rate limiting.
- Invoices issued to unregistered strangers carry no tomador and are
  intentionally **unfindable** — the empty answer nudges registration.

### 12.2 The DANFSe PDF comes from a different host

> **War story — the silent "bad gateway".** `GET /danfse/{chave}` against the
> main gateway answers **501**, in *both* ambientes. That is what reached
> clients as a broken download for weeks, and nobody noticed until a client
> complained. The PDF is served by the **ADN** (Ambiente de Dados Nacional),
> over the same mTLS certificate: `https://adn.nfse.gov.br/danfse/{chave}`
> (produção), `https://adn.producaorestrita.nfse.gov.br/...` (homologação).
> Derive that host from the ambiente as its own setting — **never build the
> DANFSe client on the emission base URL.**

Serve PDFs **only** for chaves present in your own invoices table (never an
open proxy), and cache them on disk. The ADN is intermittently flaky — a 502
was observed seconds after a successful fetch — so retry once before
concluding anything is broken.

### 12.3 Health check: prove a client can actually download

Your audit proves the *money* is declared. It says nothing about whether a
client can retrieve their document. Add a daily check that downloads the
newest invoice's PDF **exactly the way the portal does** and logs OK or
BROKEN. Retry once before crying wolf (a monitor that screams on every blip
gets ignored, which leaves you where you started). It must never raise: a
broken DANFSe is a reporting failure, not a fiscal one, and must never stop
emission.

### 12.4 If you offer a receipt for anonymous invoices

A *registered* client whose invoice went out anonymous for want of a legal
name is not the same as an unregistered stranger — they did bind a document,
and answering "nothing found" punishes them for a gap on your side. The
reference implementation gives them a **recibo de atendimento**: printable
HTML, generated on demand, stored nowhere. If you copy it:

- It is **not a fiscal document** and must say so, prominently. Print the real
  invoice's número and chave so the client can verify the (anonymous) nota at
  nfse.gov.br. **Never let a client believe their CPF is on a nota when it is
  not.**
- Track *who bought* an invoice separately from *who is on the document* —
  two different columns with two different meanings. **The buyer id must never
  reach the DPS.**
- Key it by the **chave de acesso, never by a sequential row id** — an
  id-keyed URL lets anyone enumerate `/recibo/1,2,3…` and harvest names.
- Expire it (24 h is right), enforced **on the route**, not merely by hiding
  the link, so a saved URL stops working.
- Publish **first name only** and the document masked to its last digits.

---

## 13. Testing — the contract's teeth

**Rule: every money path needs a test for the positive case *and* the "must
NOT emit" case.** The second one is the test that saves you. Concretely, the
suite should prove at minimum:

- A wallet wash produces **no** invoice.
- Cashback is **not** invoiced.
- An excluded identity emits nothing, on **every** path.
- A sale before the cutover date is never auto-invoiced, on every path.
- A re-poll of the same transaction creates no second invoice.
- A timeout leaves `unknown`, and recovery **retransmits the same número with
  the same signed XML** when the gateway has no such DPS…
- …and **does not retransmit** when the gateway says it was authorized — it
  adopts the returned chave instead.
- A rejection is **not** auto-retried.
- **A failing ingest still emits what is already in the ledger** — the phase
  isolation of §3, and the one test that would have caught the 2026-07-27 bug.
- A poll returning **zero rows still counts as a successful look** (§17.2), so
  a quiet hour cannot be mistaken for a blind one.
- A settlement row that settles an already-invoiced recharge event links
  instead of emitting.
- **A wash already invoiced in real time produces no second invoice when its
  settlement row is reconciled — for every payment type your machines
  accept, one test each** (§9.1b). Assert on the *classification* too, not
  only the invoice count: a row that emits nothing today because some other
  guard caught it will start emitting the day that guard moves.
- The acquirer parser puts the **portal-matchable** id in the matching field,
  and a file missing that column yields an empty key rather than a
  wrong-but-plausible one.
- An unbound document never becomes a tomador; a self-typed name never becomes
  `xNome`.
- A CNPJ never lands in a CPF field.
- The portal returns the same generic answer for an invalid document and for a
  valid one with no results.
- The schema migration is idempotent, and a migrated database has the same
  column set **and order** as a fresh one.

The suite must run against a **throwaway certificate** and a **fake gateway**.
It must never talk to a real service, and **never, under any circumstance,
point a test or an experiment at produção.**

Run the full suite before considering any change done. Wire it into whatever
your AI assistant treats as "done".

---

## 14. Set your AI assistant up to not hurt you

Put two files in the repo root and make them non-negotiable.

**`CONTRACT.md`** — your version of the invariants: your money model, your
dedup keys, your tomador rule, your cutover date, your never-do list, and the
operator decisions from §2 with dates. This document is your starting point;
rewrite it in your own terms as you build, and **update it in the same commit
as any change that affects it.** When a future assistant argues with a rule,
the contract is what you point at — and the war stories are why it should keep
the rule rather than "simplify" it.

**`CLAUDE.md`** (or your assistant's equivalent) — short, and mostly a pointer:

```markdown
# <project> — instructions for AI assistants

**Before proposing or making ANY change, read CONTRACT.md in full.** It is the
authoritative description of this system: the money model, the hard invariants
(dedup keys, two-phase emission, tomador rule, ambiente separation, the
produção cutover), the external-system quirks, and the "never do" list. This
program declares taxes for a real business — a bug double-declares money or
evades tax, so correctness rules outrank any refactoring instinct.

- Run the full test suite before considering any change done; money paths need
  tests for both the emit and the must-NOT-emit case.
- Production runs on <the box>; deploy only via <the deploy command>. Never
  start the dev-machine daemon/webhook services.
- Schema changes are additive-only; never change dedup-key formats.
- Fiscal semantics (what/when/how much/whose CPF gets invoiced) are the
  operator's decisions — ask, don't guess.
- Update CONTRACT.md in the same commit as any change that affects it.
```

Two habits that paid for themselves in the reference build:

- **Make the assistant name the invariant** its change preserves, in the
  commit message, whenever it touches emission, matching, dedup or identity.
- **Make it write the "must NOT" test first.** An assistant that has just
  written a test proving money is *not* declared twice argues very differently
  about the refactor than one that has not.

---

## 15. Configuration

One `.env`, one namespace, loaded at startup. Group it so a reader can see
what is fiscal (dangerous) and what is operational (safe):

```ini
# --- Operator portals (ingestion) ---
<NS>_VENDPAGO_USERNAME=
<NS>_VENDPAGO_PASSWORD=
<NS>_BANCO=                 # your operator slug from the portal URLs
<NS>_PORTALS=vendtef,payblu
<NS>_POLL_INTERVAL=30
<NS>_POLL_DAYS=2

# --- Fiscal ---
<NS>_AMBIENTE=homologacao   # homologacao | producao
<NS>_PFX_PATH=certificado.pfx
<NS>_PFX_PASSWORD=
<NS>_CNPJ=                  # digits only
<NS>_COD_MUNICIPIO=         # IBGE, 7 digits
<NS>_SERIE_DPS=1
<NS>_COD_TRIB_NACIONAL=     # from your accountant
<NS>_COD_NBS=
<NS>_ALIQUOTA_SN=6.00       # your Simples bracket. NEVER 0. Config must reject 0.
<NS>_DESCRICAO_SERVICO=     # printed verbatim on real invoices
<NS>_DESCRICAO_RECARGA=
<NS>_EMIT_SINCE=YYYY-MM-DD  # the cutover; earlier sales are NEVER auto-invoiced

# --- Acquirer ---
<NS>_STONE_API_KEY=
<NS>_STONE_AFFILIATION_CODE=
<NS>_STONE_DOCUMENT=
<NS>_WEBHOOK_SECRET=        # set BEFORE registering the webhook

# --- Identity (optional) ---
<NS>_SERPRO_KEY=            # unset = every CPF invoice goes sem tomador informado
<NS>_SERPRO_SECRET=
# <NS>_CNPJ_SOURCES=        # free public mirrors, tried in order

# --- Portal ---
<NS>_ENDERECO=
# <NS>_PORTAL_HISTORY_DAYS=7
# <NS>_PORTAL_RECIBO_HORAS=24

# --- Policy / safety ---
<NS>_POLICY=off             # off = ingest only; per_transaction = real emission
<NS>_EXCLUDED_CUSTOMERS=    # owner self-use, semicolon separated
<NS>_ROLE=standby           # on the DEV machine. The box uses production.
<NS>_PRODUCTION_HOST=       # probed before a DR takeover is allowed
<NS>_CLOUDFLARED_TOKEN=
```

Validate aggressively at load time and **exit** on anything wrong. A config
error at startup is free; the same error discovered mid-emission is a wedged
daemon and undeclared sales.

**Keep the fiscal knobs in the box's own config file, preserved across
redeploys**, so correcting your alíquota is an SSH edit and a restart, not a
full deploy.

---

## 16. Deploying to your box (Docker)

### 16.1 Layout

```
/opt/<project>/
├── .env                      ← config, mode 600, NOT in git
├── certificado.pfx           ← mode 600, NOT in git
├── docker-compose.yml
└── data/                     ← the volume that must survive everything
    ├── <project>.db
    ├── dps/{ambiente}/*.xml  ← the retransmission source. NEVER delete.
    ├── nfse/*.xml
    └── danfse/*.pdf
```

### 16.2 Compose

```yaml
services:
  fiscal:
    build: .
    restart: unless-stopped
    environment:
      TZ: America/Sao_Paulo
    env_file: .env
    volumes:
      - ./data:/data
      - ./certificado.pfx:/app/certificado.pfx:ro
    # No ports published: the tunnel reaches the processes over localhost.
```

One container runs four supervised processes — daemon, webhook receiver,
portal, tunnel — each restarted on exit by a small launcher script. Keeping
them together means one deploy, one log stream, and no chance of the portal
running against a database the daemon has moved.

Base your image on a real Python image (`python:3.13-slim-bookworm` or
similar). Install dependencies, copy the app, set `PYTHONUNBUFFERED=1` and
your timezone.

### 16.3 The tunnel

Cloudflare Tunnel is free and outbound-only, so it needs no port forwarding
and it **follows whichever machine runs it** — which is exactly what makes the
disaster-recovery story work. Point `nfse.<domain>` at the portal port and
`api.<domain>` at the webhook port. Turn on Always-HTTPS and HSTS.

> **War story — the tunnel that died every few hours.** The default transport
> is QUIC over **UDP/7844**. The laundromat's network dropped outbound UDP, so
> connections timed out and decayed into a permanent reconnect loop after a
> few hours — intermittently, which is the worst way to fail. Run the tunnel
> with `--protocol http2`; it rides TCP/443, which every network allows.
>
> Also: **edge reconnects and version-nag messages in the tunnel log are
> normal.** Learn what your own noise looks like early, or you will chase it.

### 16.4 Deploy procedure

Make it **one command** that you run from the dev machine, and make it
preserve the box's `.env` and database. Then **verify, every time**:

1. the daemon logged its startup line with the expected ambiente;
2. the audit shows no new pendências;
3. the portal and webhook both answer 200.

**The repo and the box must not drift: deploy what you committed, commit what
you deployed.** When you fix something urgently by SSH, commit it the same
day, or the next deploy silently reverts your fix.

---

### 16.5 On site or in the cloud — the system does not care

**There is no on-premises dependency.** The daemon never talks to a washer, a
dryer or a totem. Every external endpoint is a public URL: the operator portal
(itself a cloud service), the SEFIN gateway, the ADN, the acquirer API and the
tunnel. The only loopback addresses in the code are the tunnel reaching the
webhook and portal inside the same container.

So a cloud VM is a first-class deployment target, not a compromise. The
reference deployment sits in the laundromat because a box was already there.

| | Box on site | Cloud VM |
|---|---|---|
| Cost | one-off hardware + UPS | small monthly fee |
| Survives a power cut at the shop | only with a UPS | yes |
| Survives the shop's internet going down | no | yes |
| Theft, flood, heat | a real risk | not yours |
| Backups | you build them | snapshots |
| Where the A1 certificate lives | with you | on someone else's computer |
| Network work | DHCP reservation, VPN, tunnel | almost none |

Size it small: this is one Python process and one SQLite file. 1 vCPU / 1 GB is
ample. **Do not** let it grow into a managed database or a Kubernetes cluster —
§3's dependency-light rule is what makes it maintainable by one person.

If you go to the cloud, four things change:

1. **Region.** Keep it in Brazil. The database holds customer CPFs; domestic
   residency keeps the LGPD conversation simple.
2. **Timezone — a real bug if you skip it.** Cloud images default to UTC, three
   hours ahead of Brazilian time. The daemon derives the days to poll and the
   daily reconciliation hour from local wall-clock time, so under UTC a 21:30
   sale lands on the wrong day and the recon fires at the wrong hour. Set
   `TZ=America/Sao_Paulo` in the container **and** verify it.
3. **A new failure mode: billing.** A suspended account is a stopped emitter.
   Turn on auto-pay and a spend alert. A box on site cannot fail this way.
4. **The certificate now lives on someone else's computer.** That is the one
   genuine trade-off, and it is a judgment call, not a technical one: the A1 is
   your company's digital identity. Mitigate with an encrypted disk, key-only
   SSH, no public snapshots, and the `.pfx` password held as a secret rather
   than in a file next to it. If that trade is unacceptable to you, use a box
   on site — that is a legitimate reason to.

One thing gets easier: the QUIC/UDP tunnel decay in §16.3 is a
laundromat-network problem. Datacenters do not block outbound UDP. Keep
`--protocol http2` anyway — it costs nothing and survives a future migration.

**What does not change:** everything in §10. A cloud VM makes it *easier* to
accidentally run a second emitter (spinning up another instance is a click), so
the role guard matters more, not less.

## 17. Day-2 operations

### 17.1 Build these commands early

They are what turn the system from a black box into something you can trust:

| Command | What it answers |
|---|---|
| `status` | ledger/invoice/wallet summary, ambiente, machine role, DANFSe health, pending emission count |
| `audit --days N` | **per day: money vs invoices, plus a list of pendências.** The single most valuable command — it is what surfaced the six-day `unknown` |
| `resolve` | settle pending/unknown invoices now |
| `recon --date` | re-run one day's reconciliation |
| `bind` | manually bind a document to an account; mark an identity excluded |
| `nome --pending` / `--set` / `--fetch` | the legal-name worklist |
| `ambiente [value]` | show or switch environment (and restart) |
| `logs` | follow the live logs |
| `deploy` | rebuild and ship |
| `cert <novo.pfx>` | install a renewed certificate |

Wrap the remote ones as shell aliases on the dev machine so they are one word
each. In fish:

```fish
function fiscal-audit --description "Per-day sales vs invoices on the box"
    ssh <box> docker exec <container> python -m <project> audit $argv
end
```

### 17.2 `status` must not be able to look clean while money is undeclared

When you design the status output, ask of every failure state: *would this show
up here?* Two have already answered no, for the same underlying reason.

**An `unknown` invoice did not show up**, because it was already linked to its
transaction and so had dropped out of the "pending emission" count (§6.2).
Surface `unknown` explicitly and treat a non-zero count as an alarm.

**Nor did being blind.** On 2026-07-27 the reference deployment's ingestion
failed for two hours and `status` still answered `pending_emission: 0` with a
healthy PDF check — because *a sale nobody ingested is a sale nobody can call
pending*. Every counter was truthful and the overall picture was a lie.

The generalization is worth writing on the wall: **absence of data must never
render as absence of problems.** So publish a liveness signal, not just
counters:

- Stamp a timestamp on every **successful poll** and report its age with a
  `stale` flag. Persist it (a tiny operational key/value table) — a CLI run
  from another process cannot see the daemon's memory.
- **Stamp it on a poll that returned zero rows too.** If you only stamp when
  new sales arrive, a quiet Tuesday morning and a dead portal look identical,
  and you have built a monitor that cries wolf every night and stays silent
  during the real outage.
- Keep that table strictly operational: nothing fiscal stored in it, no
  emission path reading it, so losing it can never change what is emitted.

### 17.3 The certificate expires in one year

Put the expiry date in your calendar **with a 30-day warning**, and check it
from the box (not from a note) at each review. When it lapses, **all emission
stops** — mTLS fails, every POST fails, and sales pile up undeclared.

Make certificate installation a single scripted command that: validates the
new file locally (password and expiry) **before** touching the box, copies it,
verifies the checksum after transfer, updates the password in the config, and
restarts. Doing this by hand under time pressure is how you end up with a
half-installed certificate.

### 17.4 Noise that is not a problem

Learn your own baseline. In the reference deployment these recur daily and are
benign: **isolated** portal DNS/SSL/read timeouts, tunnel edge reconnects and
version nags, and single PDF-host 502s that succeed on retry.

**But the difference between noise and outage is duration, not kind, and it is
the same log line either way.** The 2026-07-27 incident looked exactly like the
timeouts that had been harmless for two weeks — the only distinguishing feature
was that they did not stop. Two consequences:

- Judge portal errors by **how long since the last success**, never by whether
  errors are present. That is precisely what the staleness signal in §17.2 is
  for; without it you are reading a log and guessing.
- **Exponential backoff hides the escalation.** As failures accumulate, retries
  space out — in the reference implementation up to a 10-minute cap — so a
  worsening outage produces *fewer* log lines per hour, not more. Do not read
  a quietening log as a recovering system.

A practical knob before you conclude the upstream is down: your HTTP timeout.
30 s was marginal against a degraded portal; raising it restored ingestion
immediately. Make it configuration, and put it in the config the box keeps
across deploys (§15) so the fix is an edit and a restart.

What is *never* benign: a rejected invoice, a non-zero `unknown` count, a stale
ingest signal, a reconciliation with discrepancies you have not read, and any
gap in the audit's per-day invoice count.

---

## 18. Disaster recovery

Assume the box is stolen, drowned or dead. **Every piece of local state must
have a surviving source of truth.**

| Lost state | Comes back from |
|---|---|
| Invoices | **The gateway itself.** The DPS id is deterministic (município + CNPJ + série + sequential número), so walking números through `GET /dps/{id}` enumerates every authorized document *and* the true next free número — with no listing endpoint needed |
| Money (card + Pix) | The acquirer's conciliation files: per-day fetch for any past date |
| Money (washes) | The portal's per-day sales report, back to the cutover |
| Money (recharges) | **Unrecoverable** — that report is today-only. Recover them via the acquirer settlement rows instead |
| Identity | Registry re-sync; recovered invoices' `xNome` values re-cached as legal names. **Manual bindings are not invented** — they are listed as unbound for the operator to redo |

Build a `dr-rebuild` command with these properties:

- **It never emits.** It reconstructs and links; the residual gap is then
  emitted by the normal, tested paths after you have reviewed it.
- **The default run is a rehearsal** against a snapshot copy of the database.
  `--apply` is the explicit flag.
- **Any unexplained state blocks the all-clear**: an emitted invoice matching
  no money, a missing day of Pix files, a database row the gateway denies.
- When a settlement has not landed yet, plant a synthetic recharge event so
  the normal one-to-one matching absorbs it later, instead of fallback-emitting
  a second invoice.

Two other things that make it work:

- **A restored backup is stale**, and that is dangerous: transactions invoiced
  after the backup look un-invoiced and would be emitted again. **Never let
  the daemon start emitting against a restored database before running the
  rebuild against it.**
- Because the tunnel is outbound, your public URLs follow whichever machine
  runs it — so the standby machine can take over the webhook and portal with
  no DNS change.

Rehearse it. On a healthy system the rebuild doubles as a
gateway↔database consistency audit, which is a good reason to run it
quarterly rather than never.

---

## 19. The never-do list

Copy this into your own contract, then add your own as you earn them.

- Never run a second daemon against the same business.
- Never create an invoice outside the one two-phase emission function.
- Never hand-edit the invoices table or the number sequence.
- Never delete archived DPS XML; never reuse a DPS number.
- Never make the DPS id unique across ambientes.
- Never auto-retry a rejected invoice; never dead-letter a 5xx or E999.
- Never change a dedup-key format without migrating stored keys.
- Never attach a document by fuzzy or name matching; never use masked payer
  documents from settlement files as a tomador.
- Never write a CNPJ into a CPF field, or the reverse.
- Never send an `xNome` that is not a Receita legal name — the gateway prints
  it verbatim. No legal name → sem tomador informado.
- Never ship a zero disclosed tax rate; never leave a dev marker in a produção
  description.
- Never auto-invoice a sale dated before the cutover.
- Never invoice cashback, wallet washes, excluded identities, or manual credit
  adjustments.
- Never probe or retransmit an invoice against the other ambiente's gateway.
- Never point a test or an experiment at produção.
- Never add cookies, analytics or external assets to the portal; never log
  queried documents; never differentiate "invalid document" from "no results".
- Never let the internal buyer id reach the DPS; never key a public document
  by a sequential id; never publish a full name or a full document.
- Never fix an identity problem by editing names in the operator portal.

---

## Appendix A — Home Assistant OS variant

If your always-on box already runs Home Assistant OS (a common situation in a
small business — one mini PC doing cameras and automations), you can run this
as a **local add-on** instead of plain Docker. It gets you boot-on-start,
inclusion in HA's weekly backups, and one less machine.

- Add-on folder with `config.yaml`, `Dockerfile`, `run.sh`, and the app source
  embedded — the Supervisor builds the image **on the box**.
- `startup: services`, `boot: auto`, `map: [share:rw]`. Config lives in
  `/share/<project>/.env` (survives redeploys); state in `/data` (persists
  across updates and is included in HA backups).
- Deploy by copying the folder to the box's local add-ons directory, then
  `ha addons reload` + `ha addons rebuild` + `ha addons restart`.

Box quirks that cost real time on the reference deployment:

- **The Supervisor may ignore `build.yaml`** and substitute its own Alpine
  base, which lacks apt and Python. Hardcode `FROM python:3.13-slim-bookworm`
  in the Dockerfile.
- Supervisor DNS failed to resolve during image builds until it was pointed at
  a public resolver.
- Enable persistent root SSH on port 22222 via the HAOS USB `CONFIG` import
  (label a pendrive partition `CONFIG`, put your `authorized_keys` on it, run
  `ha os import`). The Supervisor never resets it.
- **If someone else's tunnel or add-on is already on that box — for example
  your IT provider's remote-access tunnel — never touch it.** Run your own,
  separately. Sharing it will eventually break both.
- `/root/.ssh/authorized_keys` may contain other people's keys. **Append,
  never overwrite.**

---

## Appendix B — the fast path: adapting the reference implementation

If you obtained the reference code, you do not need to build any of §5–§12.
Do this instead:

1. **Read its `CONTRACT.md` in full.** All of it. Then read this document's
   §2, §7 and §11.
2. `cp .env.example .env` and fill it. Change at minimum: the operator
   credentials and `BANCO` slug, `CNPJ`, `COD_MUNICIPIO`,
   `COD_TRIB_NACIONAL`, `COD_NBS`, `ALIQUOTA_SN`, both description templates,
   `EMIT_SINCE`, the acquirer keys, and `EXCLUDED_CUSTOMERS`.
3. Put **your** `.pfx` in place. Set `ROLE=standby` on the dev machine.
4. Run the test suite. It uses a throwaway certificate and a fake gateway, so
   it should pass before you have configured anything real.
5. Grep out the previous operator's specifics: their CNPJ, their município,
   their portal slug, their domains, and their `docs/` (posters, box runbook,
   architecture blueprints).
6. Delete or replace their historical database. **Do not inherit another
   business's ledger** — its DPS numbers belong to their CNPJ's registry.
7. Homologação first (§11 phase 2 gate), then follow phases 3–5.
8. Rewrite `CONTRACT.md` as *your* contract: your cutover date, your decisions
   from §2, your incidents as you earn them.

Things that are theirs and must not be carried over: the CNPJ and município,
the domain names and tunnel token, the certificate, the client registry and
any bound documents, the DPS sequence, `EMIT_SINCE`, and their excluded
identities.

---

## Appendix C — glossary

| Term | Meaning |
|---|---|
| **NFS-e** | Nota Fiscal de Serviço eletrônica — the service invoice |
| **DPS** | Declaração de Prestação de Serviços — the signed XML you submit; one DPS → one NFS-e |
| **SEFIN Nacional** | The government API that authorizes a DPS and returns the NFS-e |
| **ADN** | Ambiente de Dados Nacional — where the DANFSe PDF actually lives |
| **tomador** | The service recipient named on the invoice. *Sem tomador informado* = issued without identifying the customer — legal, and the correct default |
| **prestador** | You, the service provider |
| **chave de acesso** | 50-digit national key of an authorized NFS-e; publicly verifiable at nfse.gov.br |
| **DANFSe** | The printable PDF representation of an NFS-e |
| **homologação / produção** | Test vs real fiscal environment |
| **competência** | The date the service is deemed rendered |
| **CPF / CNPJ** | Personal / company taxpayer ids, 11 / 14 digits, mod-11 checksums |
| **matrícula / Nº cartão** | Operator-portal registry fields where clients type their document |
| **recarga** | Wallet top-up — the fiscal event for wallet money |
| **NSU / autorização** | Acquirer transaction identifiers, used to match settlements to sales |
| **A1** | ICP-Brasil software certificate (`.pfx`), 1-year validity, used for signing and mTLS |
| **Simples Nacional ME/EPP** | Simplified tax regime; determines the `regTrib` and `totTrib` blocks |

---

## Appendix D — the shortest possible summary

If you read nothing else:

1. Every cent takes exactly one path to exactly one invoice. Draw that table
   first.
2. Commit the number and the signed XML to disk **before** you call the
   gateway, and recover by **consulting**, never by re-issuing.
3. Run recovery **in the loop**, and make `unknown` visible in your status.
4. Idempotency is a primary key. Never change a key format.
5. No legal name → no tomador. Anonymous is correct; guessed is not.
6. Exactly one machine emits, enforced in code.
7. The cutover date is permanent: never auto-invoice anything before it.
8. Test the "must NOT emit" case. That is the test that saves you.
9. Reconciliation reports; it does not repair.
10. "Unmatched means new money" holds only while matching works. Match on a key
    **both** sides report, and prove it with a real sale, one payment type at a
    time.
11. Write the contract down, and update it in the same commit as the code.
