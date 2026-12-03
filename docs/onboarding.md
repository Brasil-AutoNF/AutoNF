# Onboarding a new laundromat — specification

Status: **spec, 2026-08-10 — §3 built 2026-08-11, the rest not.** It supersedes
the 2026-08-10 proposal, which had two claims in its §5 that the code does not
support (below) and one open question the probe has since answered. Build state
is tracked per section in §9.

The problem it solves: today a tenant is brought up by copying
`tenants/piloto/.env.example`, filling **17 values**, and remembering what the
comments said. Correctness is enforced in three unrelated places — the app's
own guards, `run.sh`'s `if [ -n … ]` tests, and the operator's memory — and
nothing checks the tenant as a whole. On 2026-08-10 a security fix (`8074c4e`)
turned an empty `WASHFISCAL_WEBHOOK_SECRET` into a refusal, which made every
mid-onboarding tenant a 15-second restart storm until `f1ef69f` gated the
launcher. That near-miss is the argument for this document.

## 1. Decisions this implements

Made by the operator, 2026-08-10:

1. **Stone comes out of onboarding.** It is a defence layer, not a
   prerequisite — recommend it on the panel, with instructions for fetching
   the key from the Stone portal.
2. **Bootstrap the fiscal parameters from a `chave de acesso`** of a nota the
   laundromat already issued by hand.
3. **The tenant sets their own login and authenticator during onboarding** —
   the §4.9 amendment in §7 is **approved as scoped**, including the
   log-printed bootstrap token.
4. **An owner with several laundromats gets one place to audit them.** That
   view is **for the franchisee-owner**, not for the fleet administrator.
5. **Both CNPJ shapes occur** — some franchisees hold separate CNPJs, others
   run filiais under one. The aggregator may assume neither (§8).

## 2. What the probe settled, and what it cost the plan

The previous version flagged one unknown: whether `GET /nfse/{chave}` returns a
nota issued through the Emissor Nacional **web portal** rather than by an API
client. Probed 2026-08-10 against produção with a real hand-issued chave
(`3201506…590574`, the substituta for nº 531/534):

**It does.** HTTP 200, `nfseXmlGZipB64` present, full `infDPS` embedded. The
mechanism in §5 is buildable. The document was re-read three times on
2026-08-10 to enumerate its actual element paths, which is what the table below
is built from — the first pass guessed at the nesting and reported fields
"empty" that are simply one level deeper than guessed. Anything in this
document claiming a field is absent means *no such element*, verified.

| the nota says | path under `infDPS` | what onboarding does with it |
|---|---|---|
| `cTribNac` `141001` | `serv/cServ/cTribNac` | **proposes** `cod_trib_nacional` |
| `cNBS` `126019000` | `serv/cServ/cNBS` | **proposes** `cod_nbs` |
| `pTotTribSN` `6.00` | `valores/trib/totTrib/pTotTribSN` | **proposes** the alíquota, onto `/aliquota` |
| `regApTribSN` `1` | `prest/regTrib/regApTribSN` | **proposes** `reg_ap_trib_sn` |
| `cLocPrestacao` `3201506` | `serv/locPrest/cLocPrestacao` | **proposes** `cod_municipio_prestacao` |
| prestador `CNPJ` | `prest/CNPJ` | **verifies** against `WASHFISCAL_CNPJ` — mismatch is fatal |
| `cLocEmi` `3201506` | `cLocEmi` | **verifies** against `WASHFISCAL_COD_MUNICIPIO` — mismatch is fatal |
| `dhEmi` | `dhEmi` | **displays** an `EMIT_SINCE` floor; cannot write it (§5.4) |
| `série` `70000` / `nDPS` `45` | `serie`, `nDPS` | **displayed and discarded** (§5.3) |
| `tribFed/piscofins` | `valores/trib/tribFed/…` | **ignored entirely** (§5.3) |

Three findings shape the design, and only the last was in the original plan:

- **`prest/IM` is genuinely absent** — no inscrição municipal element at all.
  So branding and the IM cannot be bootstrapped from the nota; `xNome` and the
  endereço on this document belong to the *tomador*, not the prestador. The
  portal group stays hand-filled.
- **Hand-issued notas use série 70000, nDPS 45**, against our série 1 — a
  sequence entirely separate from ours, confirming the discard rule in §5.3 was
  necessary rather than theoretical. Note the chave's own número (`…602…`) is
  SEFIN's national count for this CNPJ and is not the emitter's `nDPS`; neither
  is ours to reuse.
- **`cod_municipio` cannot be proposed at all.** `cLocEmi` is concatenated into
  the DPS id (`fiscal/dps.py:74-83`), which puts it under §4.9's "anything
  touching dedup keys or the DPS sequence" — and `perfil.py:19-22` already says
  so in as many words. There is no `cod_municipio` field in `CAMPOS_FISCAL` and
  there must not be one. The old §5 table listed it as something the bootstrap
  sets. It is something the bootstrap **checks**.

So the bootstrap **proposes five values and verifies two**. The verification
half is arguably the better one: a certificate that does not belong to the CNPJ
in the `.env` is a failure whose current detection path is an accountant's
question months later (§4.9, the certificate upload).

## 3. Definition of done

Onboarding is finished when the deployment can answer *"am I correctly set
up?"* — a question nothing answers today. `status` answers *"am I running
well?"*, which is a different question and stays where it is.

Add a `pronto` block to `status`, and a `/comecar` page that renders it as a
checklist:

```json
"pronto": {
  "ok": false,
  "itens": {
    "certificado":  {"ok": true,  "detalhe": "válido até 2027-08-05"},
    "login":        {"ok": true,  "detalhe": "operador, inscrito em 2026-08-10"},
    "fiscal":       {"ok": false, "detalhe": "ainda vindo do .env, não confirmado no painel"},
    "aliquota":     {"ok": true,  "detalhe": "6,00% (marcador), confirmada há 0 dias"},
    "portal":       {"ok": false, "detalhe": "nome fantasia não definido"},
    "ingest":       {"ok": true,  "detalhe": "última coleta há 12 s"},
    "cutover":      {"ok": false, "detalhe": "homologação — sem valor fiscal"},
    "policy":       {"ok": false, "detalhe": "off — nada é emitido"}
  }
}
```

Two rules on it:

- **`cutover` and `policy` are items, not warnings.** A tenant in homologação
  with `POLICY=off` is *correctly* set up and *not yet live*, and the page must
  say both. Collapsing them into one "ready" boolean is how a tenant ends up
  believing they are declaring tax when they are not.
- **It reads state; it never probes** (§4.9). `ingest` comes from
  `db.state_age_seconds`, `certificado` from the cached mtime — same sources
  the audit view already uses.

## 4. Ordering is forced by the certificate

The A1 goes in **first**, before any fiscal parameter. Two reasons, and the
second is the one that shapes the design:

- The daemon cannot sign or open mTLS without it (`run.sh` already waits for a
  usable `.pfx` rather than crash-looping).
- **The §5 bootstrap is an authenticated SEFIN call.** It uses the tenant's own
  certificate, so the fact that it succeeds is itself evidence the A1 belongs
  to the CNPJ that issued the nota.

Order: container up → `/inscrever` (§7) → `/certificado` → `/importar` (§5) →
`/credenciais` (§6) → cutover, by hand, out of band.

## 5. `/importar` — bootstrap from a nota they already have

**BUILT 2026-08-19 as `admin/importar.py`, with one change of shape.** It is a
block at the **top of `/configuracao`**, not a route of its own — the operator's
placement, and it deletes most of §5.1: a proposal *is* a pre-filled form, so
there is no in-memory state keyed to the session, no `/importar/aplicar`, and
no second factor on the proposal (the existing save already has both). §5.2's
validation order, §5.3's three rules and §5.4's cutover display are built as
written. The alíquota is displayed and never applied; see the bullet above.


### 5.1 Route and states

| method | path | requires | does |
|---|---|---|---|
| `GET` | `/importar` | session | the form: one field, the chave |
| `POST` | `/importar` | session | fetches, verifies, renders the proposal — **stores nothing** |
| `POST` | `/importar/aplicar` | session + password + fresh TOTP | writes the markers |

The proposal lives **in memory, keyed to the session**, like `Sessions` itself.
It is not a file and never the database (§4.9): it is unconfirmed data whose
only purpose is to be shown to a human, and it should die with a restart.

`POST /importar` asks for no second factor — it reads one document and changes
nothing. `POST /importar/aplicar` asks for both, on the same reasoning as
`/credenciais`: it sets what every future nota declares. Validation runs
**before** the code is claimed (`Grupo.validar` is split from `gravar` for
exactly this — a typo must not cost a fresh code off the phone).

### 5.2 Validation, in order

1. **Shape.** 50 characters (digits, and letters from NT 009 release 3) after stripping spaces and dots. Nothing is parsed out
   of the chave beyond that — the field layout is SEFIN's, and re-implementing
   it here would be a second source of truth for values the XML states
   authoritatively. The check exists only to avoid spending a SEFIN call on a
   typo.
2. **Fetch** via `SefinClient.get_nfse` on the **produção** base URL, not
   `cfg.sefin_base_url` (corrected 2026-08-20: the tenant's hand-issued notas
   are real documents and exist only there, while the install is still in
   homologação). Their certificate. Rate-limited per session on `conexao.INTERVALO`
   grounds: this is an authenticated call to a government API.
3. **Parse.** Extend `dr.parse_nfse`'s paths rather than writing a second
   parser; the fields needed are siblings of ones it already reads.
4. **Prestador CNPJ must equal `WASHFISCAL_CNPJ`.** Fatal.
5. **`cLocEmi` must equal `WASHFISCAL_COD_MUNICIPIO`.** Fatal.
6. **Every proposed value goes through `perfil.FISCAL.validar`** — the same
   call the environment goes through, so no value exists that this page accepts
   and the next boot rejects.

### 5.3 Three rules, or this industrialises a mistake

- **It proposes; a human confirms.** It reads one nota, and that nota may be
  wrong. Produção nº 1–18 here disclosed `pTotTribSN` 0,00% — a bootstrap that
  auto-applied would have copied that into a new tenant with a straight face.
  Every field lands pre-filled and labelled *"é isto que a sua nota nº N de
  DD/MM diz"*, never *"isto está correto"*. **An alíquota of 0,00 is called out
  in red**, naming our own incident, because it is the one value that is both
  plausible-looking and catastrophic.
- **The alíquota is proposed here and confirmed somewhere else.** Decided by
  the operator 2026-08-19: importing a rate off a nota does **not** satisfy
  `/aliquota`, and does not start the 90-day staleness clock. The tenant makes
  a separate trip to that page and confirms the number there, so
  `confirmado_por` names a human who was asked *"is this still your Simples
  bracket?"* rather than one who accepted a page-full of imported values. The
  distinction is the whole point of §4.4c: what goes stale is the
  *confirmation*, not the digits, and a rate that arrived by import has never
  been confirmed at all. Mechanically this means `/importar/aplicar` writes the
  fiscal and portal markers and **not** the alíquota marker; the imported rate
  is displayed, called out in red at 0,00, and carried to `/aliquota` as a
  pre-filled value the tenant still has to submit.

- **It never seeds a DPS number.** `nDPS` and `série` are displayed — so the
  operator can see we read the right document — and discarded. Our sequence is
  local and starts at 1 per ambiente (§4.3); importing someone else's number is
  the restore-double-declare failure. The probe makes this concrete: their nota
  is série 70000 nº 45; ours is série 1, counting from 1 in each ambiente.
- **A CNPJ or município mismatch stops everything.** Not a warning, not a
  proceed-anyway checkbox. Either the chave is not theirs or the A1 is not
  theirs, and both are worth a human.
- **It reads an allowlist of fields, never "whatever the nota has".** The
  probed document carries `valores/trib/tribFed/piscofins` (CST `00`,
  `tpRetPisCofins` `0`), because the Emissor Nacional's web form emits one.
  **We send no `<tribFed>`, and the accountant settled on 2026-07-29 that this
  is correct** — a build that added it was reverted (`9ba000c`). A bootstrap
  that copied the fetched document's tax blocks would silently re-introduce
  that, sourced from a nota rather than from a decision, in a tenant nobody is
  watching. The parser therefore names the fields in the §2 table and ignores
  every other element, including ones added to the leiaute later.

### 5.4 What it cannot do, and must say so

`EMIT_SINCE` lives in `.env`, mounted read-only at `/config/.env` precisely so
no web form can reach it (§4.9). So the page **displays** the floor and does not
set it:

> Sua última nota feita à mão saiu em **10/08/2026 às 10:26**. O corte
> (`WASHFISCAL_EMIT_SINCE`) precisa ser igual ou posterior a isso, e quem
> instalou o sistema é quem edita esse arquivo. Se você emitiu outras notas à
> mão depois desta, use a data da última delas.

And it errs **late**, deliberately. A cutover set too early double-declares
money already on the books, which costs a cancelamento and a substituição per
nota. Set too late it under-declares, which the `nao_declarado` block surfaces
and the operator closes by hand. Those are not symmetric.

(If `docs/cutover-agendado.md` is ever accepted, this is the page that would
grow the scheduled date. Not before.)

## 6. `/credenciais` — Stone becomes a recommendation

Stone is reconciliation and the Pix-file path: `recon` skips entirely without
`stone_api_key`, and washes still emit per-transaction from VendPago without
it. Second line of defence, exactly as the operator said, and not on the
critical path to going live.

The mechanism is largely built — `/credenciais` already writes
`config-credenciais.json` (0600, marker wins over env) and already carries
`stone_api_key`, `stone_affiliation_code`, `stone_document` and
`webhook_secret`. Four changes:

- **Delete the five Stone lines from the tenant `.env` template.** Panel-only.
- **The tenant never sees the webhook secret.** Saving a Stone key generates
  one (`secrets.token_hex(32)`), stores it in the marker, and registers the
  webhook — one action, no shared string to invent, mistype, or leave blank.
  Today's failure mode stops existing rather than being documented around.
  `credenciais.aviso_pos_save` keeps its warning for the case that remains: an
  operator who *rotates* a secret still has to re-register.
- **Say where the key is**: Portal Stone → Perfil → Chaves de autenticação →
  "API de Conciliação Stone".
- **Start the webhook without a container restart.** `run.sh` decides whether
  to serve the webhook once, at boot (`f1ef69f`). A tenant who adds Stone later
  saves the key and gets nothing until someone restarts them. The alíquota page
  solved the same problem with `Runner.aliquota_changed` restarting by *value*;
  the webhook needs the equivalent, **or** the page must say plainly that it
  takes effect on restart. Silently doing nothing is the one option that is not
  acceptable — it looks identical to working.

That takes the `.env` from 17 values to **six**: `AMBIENTE`, `EMIT_SINCE`,
`ROLE`, `POLICY`, `PORTAL_URL`, `PFX_PASSWORD`. Every one of them is either on
§4.9's SSH-only list or needed before any page can be trusted.

## 7. `/inscrever` — the tenant's own login

**Built 2026-08-18. Extended 2026-08-19 to three steps**, which is the shape
that actually ships:

1. **What this is and what to have ready**, then the code. Generic and
   anonymous — no company name, no CNPJ, no ambiente — because whoever finds an
   unenrolled hostname may read it. The prerequisites are here rather than
   discovered one at a time: each comes from somewhere else (a certificadora,
   another company's portal, a nota already issued), so meeting the third one
   at step three is an install abandoned half-done with a login already minted.
   The A1 is named **as a file**, and an A3 named as unusable, because a tenant
   who buys the wrong certificate finds out after paying for it.
2. **The termo, then the login.** Behind the code, because the termo names both
   parties. Acceptance is required to continue and is written in the same act
   as the login — see `docs/termo-responsabilidade.md`, whose §5.1 is why this
   is here and not on a page behind the session.
3. **The second factor**, per `exige_segundo_fator`.

`Credentials.from_env` (`admin/auth.py:184`) reads only the environment, and
§4.9 states the rule: *nothing in the program writes these; a web form must
never be able to change them.* The amendment, **approved 2026-08-10**, is
narrow:

> **First-run enrolment only.** With no credentials configured, and only then,
> `/inscrever` accepts a one-time bootstrap token, takes a password, shows the
> `otpauth://` QR, and requires one valid TOTP code before writing
> `config-admin.json` (0600) in the data dir. Once written, the page is gone
> for good: changing an existing login stays out-of-band (`admin-senha` plus a
> deploy), exactly as today.

The property §4.9 is actually protecting — **a stolen session must never be
able to change the login** — is untouched, because the page requires the
*absence* of a login and a session is proof of its presence. The two are
mutually exclusive by construction, not by a check that could be forgotten.

### 7.1 What has to change around it

The amendment is three lines; the consequences are not. Two of them are easy to
miss:

- **`Credentials` needs a `load(data_dir)` that prefers the marker**, on the
  same terms as every other `Grupo`: 0600, atomic replace, unreadable file
  falls back loudly. `from_env` stays and becomes the fallback, so a tenant
  provisioned the old way is unaffected.
- **`audit-serve` currently refuses to start without a login**, which would
  make `/inscrever` unreachable on exactly the deployment that needs it. It
  must instead start and serve **`/inscrever` and nothing else** — every other
  route answers 503 with the enrolment link. `--sem-login` is unaffected.
- **Both launchers gate `audit-serve` on the two env vars being set**
  (`run.sh`, both shapes). That gate has to become "start it always", or
  enrolment is dead on arrival. This is the same shape as the `f1ef69f`
  near-miss and deserves the same test.

### 7.2 The token

Printed once to the container log at first start, when no credentials exist:

```
INSCRIÇÃO: nenhum login configurado. Para criar o seu, abra
https://<host>/inscrever e informe o código: 7f2a-9c14-be05
```

Whoever deploys the tenant reads it from `docker logs` and hands it over; the
tenant cannot reach it from the internet. It is single-use, expires in 24 h,
and a new one is printed on every restart while the deployment stays
unenrolled — so the recovery from "I lost the code" is a restart, not a
support call.

Throttled on the existing `auth.Throttle`, keyed the same way (`Cf-Connecting-Ip`,
with the global ceiling), because an unenrolled deployment is the one moment
this hostname is worth guessing at.

## 8. The consolidated view — for the franchisee-owner

Now designable, given decisions 4 and 5. One container per laundromat stays
non-negotiable: separate A1, separate CNPJ *or* separate inscrição municipal,
separate DPS sequence, separate database, one writer each (§4.1). The
consolidated view is therefore an **aggregator, never a shared database** — a
read-only service that pulls each unit's `status` and daily declared totals
over the internal network with a per-unit read token, and renders one page.

Four constraints, each falling out of a rule that already exists:

- **A unit is not a CNPJ.** Because both shapes occur, two units may share one
  CNPJ and one A1 while being distinct establishments with distinct notas. The
  aggregator keys on an opaque unit id with a tenant-chosen label; the CNPJ is
  a column, never the identity. *This also weakens §5's CNPJ check for filiais:
  it stays necessary and stops being sufficient, and the `cLocEmi` check in
  §5.2 is what still separates two filiais in different municípios. Two filiais
  in the **same** município are indistinguishable to both checks — flagged, not
  solved, and it needs a real case before it is designed for.*
- **It aggregates money and health, never clients.** Drill-down links out to
  each unit's own audit view, where that unit's own login applies. A tomador's
  CPF must not become visible across establishments because the same person
  owns both (§4.7).
- **It writes nothing, ever.** No certificate, no ERP credential. It cannot
  emit, and a compromise of it cannot declare tax anywhere.
- **Money is never summed across ambientes** (§4.9), which here means never
  summed across units in different ambientes either — a franchisee with one
  unit live and one still in homologação must not see one total. Same rule, one
  dimension further out.

Because the audience is the owner rather than the fleet administrator, it needs
**its own login** with the same two factors, and it is a real product surface
with real LGPD exposure. It is the largest piece of this document and the
furthest from being needed: build it when a second unit exists.

## 9. Build order

Nothing here depends on anything after it.

1. **§3 `pronto` + `/comecar`.** Small, standalone, and it is how every later
   step is verified. Doing it first means the rest is testable.
   **BUILT 2026-08-11** — `admin/pronto.py`, the `pronto` block in `status`,
   `/comecar` behind the session, and a line on the audit page that appears
   only while a configuration item is missing. Recorded in CONTRACT §4.9. Two
   details settled in the build and worth knowing before §5–§7 lean on it:
   `ok` is the conjunction of every item (so a homologação pilot never
   reads `ok: true`), and the configuration/operação split that keeps such a
   pilot from *looking broken* lives in the rendering rather than in the dict.
2. **§5 `/importar`.** The biggest reduction in what a tenant must know. Its
   input, the chave de acesso of a nota the tenant already issued by hand, is
   now named as a prerequisite on the first page of `/inscrever`, so a tenant
   arrives at this step already holding it.
3. **§6 Stone off the critical path**, and the `.env` down to six values.
4. **§7 `/inscrever`**, with the §4.9 amendment landing in the same commit as
   the code — plus the two consequences in §7.1, which is where the risk is.
   **BUILT 2026-08-18** — `admin/inscricao.py`, the enrolment mode in
   `audit_view.build`, `Credentials.load` preferring the marker, both launchers
   ungated, and the CONTRACT §4.9 amendment. Three things settled in the build
   and worth knowing:
   - **The second factor follows `exige_segundo_fator`, not §7's sketch.** That
     sketch predates `5c62e2b` and required TOTP unconditionally. Produção must
     enrol it — a password-only login there is one the produção panel then
     refuses to open — and homologação may skip, which is the entire reason
     that relaxation exists.
   - **The old `SystemExit` was the guard's *implementation*, not the guard.**
     Two tests asserted the refusal by name; both now assert the property
     instead (no host serves the ledger without credentials), which is what
     they were always for.
   - **The publishing order inverts for a self-enrolling tenant**: the admin
     hostname has to exist *before* the login now, which is the opposite of
     `vps-traefik.md` §7 and is safe only because the program enforces what the
     operator used to have to remember.
5. **§8 the aggregator**, when a second unit exists.

## 10. What this does not touch

The produção cutover (§3), the tomador rule (§4.4), two-phase emission (§4.2),
dedup keys (§4.3), and one-writer-per-deployment (§4.1) are unchanged. If any
step here appears to require changing one of them, the step is wrong.

## 11. Still open

- **`opSimpNac` and `regEspTrib` are readable but stay pinned.** The nota
  carries `opSimpNac` `3` and `regEspTrib` `0`. `perfil.py:24-34` pins
  `regEspTrib` deliberately: its allowed values are documented inconsistently
  outside the official leiaute, and a wrong-but-valid code is *authorized*
  rather than rejected. Reading one from a nota does not resolve that — it
  makes one document the source of a classification nobody chose. The official
  table is now in hand (Anexo I, linked from CONTRACT.md §6 "SEFIN
  Nacional"), so promoting
  these is answerable — but as a separate, deliberate change with its own
  tests, not as a side effect of onboarding.
- **Two filiais in the same município** defeat both §5 verification checks
  (§8). No case exists yet.
- The Lei 12.741/2012 three-way split vs the single `pTotTribSN` — already with
  the accountant, unrelated to this work but it lands on the same `/aliquota`
  page.
