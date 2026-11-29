# GovAPI — architecture & integration contract

> Part of the **WashFiscal** program. This document describes `GovAPI`, the
> **fiscal-issuance component**: it turns an HTTP event into an authorized
> NFS-e (Nota Fiscal de Serviço eletrônica) via the Brazilian national NFS-e
> system (SEFIN Nacional). The component lives in its own repo:
> `~/Projects/GovAPI`.

## 1. Role in WashFiscal

GovAPI is the *other end* of the pipeline described in
`VendPagoFetch-architecture.md`: something upstream says "a sale happened /
issue an invoice", and GovAPI performs the legally-valid fiscal emission for
**the laundromat's company** (CNPJ 11.222.333/0001-81, an example,
Simples Nacional ME/EPP).

```
  upstream event                GovAPI                      gov.br (SEFIN Nacional)
 ┌───────────────┐    ┌────────────────────────────┐        ┌────────────────────┐
 │ trigger JSON  │───▶│ build DPS XML ─ sign (A1)  │ mTLS   │ POST /nfse         │
 │ (HTTP POST)   │    │ gzip+b64 ─ POST ─ persist  │◀──────▶│ sync: chaveAcesso  │
 └───────────────┘    └────────────────────────────┘  HTTPS │  + NFS-e XML       │
                                                            └────────────────────┘
```

Emission is **synchronous**: one POST to SEFIN returns either the authorized
NFS-e (with its 50-char `chaveAcesso`) or a list of validation errors. There
is no async polling on the happy path.

**Status: proven end-to-end in produção restrita** (homologação) on
2026-07-08 — both an unidentified-tomador invoice and a CPF-identified one
were authorized and consulted back. Production is one env-var flip away, but
the service description and price are still mock values.

## 2. The fiscal pipeline (what emission actually involves)

For every invoice, GovAPI:

1. **Reserves a sequential DPS number** — the DPS (Declaração de Prestação de
   Serviços) is the signed "request to issue" document. Numbering must be
   sequential *per série*; GovAPI owns **série 1** (the national web portal,
   used manually until now, owns série 70000 — the two never collide).
2. **Builds the DPS XML** (national layout v1.01, namespace
   `http://www.sped.fazenda.gov.br/nfse`) with the business's fixed fiscal
   profile baked in: service code **14.10.01** (Tinturaria e lavanderia,
   `cTribNac=141001`), NBS 126019000, `opSimpNac=3` (Simples ME/EPP),
   `regApTribSN=1`, ISSQN não retido, município 3205309 (Vitória, as an example).
3. **Signs it** — enveloped XMLDSIG, **RSA-SHA1** (still mandated by the
   fiscal standard), referencing the 45-char `infDPS/@Id`
   (`"DPS" + município(7) + "2" + CNPJ(14) + série(5) + nº(15)`).
4. **Transmits** — gzip + base64 the signed XML into
   `{"dpsXmlGZipB64": …}`, `POST {SEFIN}/nfse` over **mTLS**. The same
   ICP-Brasil A1 certificate (.pfx) does both the signature and the TLS
   client auth; SEFIN returns 403 to anything without it.
5. **Persists** — the sent DPS to `data/dps/{id}.xml`, the authorized NFS-e
   to `data/nfse/{chaveAcesso}.xml`, and the counter to
   `data/dps_sequence.json`.

### Hard-won SEFIN validator rules (cost us real round-trips)

- **E0712**: an ME/EPP must NOT send `indTotTrib`; the XSD still *requires*
  the `totTrib` group, so the correct form is `<pTotTribSN>0.00</pTotTribSN>`.
- **E0207**: tomador CPF/CNPJ is validated against the **live Receita
  registry even in homologação** — synthetic-but-valid CPFs are rejected.
  Test identified-client flows only with real documents.
- signxml ≥5 refuses SHA1 by default; GovAPI subclasses `XMLSigner` to allow
  it (`govapi/signer.py`).

## 3. Internal design

Python 3.13 + FastAPI. Modules (all under `govapi/`):

| Module | Responsibility |
|---|---|
| `config.py`      | `.env`-driven settings: certificate, ambiente, CNPJ/município, série, service defaults (price, description, codes). |
| `certificate.py` | Loads the A1 `.pfx` once; yields PEMs for signing and 0600 temp files for requests' mTLS. |
| `dps.py`         | `DpsData`/`Tomador` dataclasses → DPS XML (element order is schema-validated by SEFIN; don't reorder). |
| `signer.py`      | Enveloped RSA-SHA1 XMLDSIG over `infDPS`. |
| `client.py`      | `SefinClient`: mTLS session, `emit_dps`, `get_nfse(chave)`, `get_dps(id)` (idempotency probe after timeouts). |
| `sequence.py`    | Persistent DPS counter per `(ambiente, série)`, flock-guarded JSON. |
| `app.py`         | FastAPI wiring: the endpoints below. |

### Environments

| | homologação (default) | produção |
|---|---|---|
| Base URL | `sefin.producaorestrita.nfse.gov.br/SefinNacional` | `sefin.nfse.gov.br/SefinNacional` |
| `tpAmb` in DPS | 2 | 1 |
| Fiscal validity | none (safe playground) | **real invoices** |

Selected by `GOVAPI_AMBIENTE`; the DPS counter is namespaced per ambiente so
homologação testing never burns production numbers.

## 4. The trigger contract (what GovAPI consumes)

`POST /invoice` — body JSON, **all fields optional**; config supplies the
defaults (fixed price, mock description, no tomador):

```json
{
  "valor": "17.90",
  "descricao": "override text (optional)",
  "tomador": { "nome": "Fulano de Tal", "cpf": "52998224725" }
}
```

- `tomador` takes exactly one of `cpf`/`cnpj`; omit the whole object for
  "tomador não identificado" (valid and common for this business).
- Success →
  `{"status": "emitted", "chaveAcesso": "3201506…", "dps": {"serie": "1", "numero": 6, "id": "DPS…"}, "ambiente": "homologacao"}`
- SEFIN rejection → HTTP 502 with `sefinResponse.erros[]` (code +
  description) passed through verbatim; the reserved DPS number is consumed
  (gaps are legal).

Also: `GET /invoice/{chaveAcesso}` (consult at SEFIN), `GET /health`
(ambiente + base URL).

> ⚠️ **GovAPI is not yet idempotent.** Two identical POSTs emit two invoices.
> The upstream contract (VendPagoFetch) is *at-least-once* with retries — the
> merge MUST add dedup keyed on `dedup_key` before wiring them together.
> This is the single most important gap; see §6.

## 5. Operational notes

- **Runtime:** `uvicorn govapi.app:app` (127.0.0.1:8080 by default), venv-based.
- **Secrets:** the `.pfx` certificate sits in the repo root and its password
  in `.env` — both git-ignored. The certificate expires like any A1 (check
  yearly renewal); emission dies loudly if it can't load.
- **State:** flat files under `data/` (counter + XML archive). No DB yet.
- **Numbering discipline:** never emit under série 70000 (portal's), never
  reset `data/dps_sequence.json` in production, and if SEFIN times out,
  consult `GET /dps/{id}` before retrying — the DPS may have been authorized.

## 6. Open items that affect WashFiscal

- **Idempotency/ledger (blocking):** persist `dedup_key → chaveAcesso` with a
  unique constraint before accepting VendPagoFetch events.
- **Invoice granularity is undecided:** VendPagoFetch emits per-transaction
  (R$ ~17.90 each); the manually-issued sample invoice was a **weekly
  aggregate** (R$ 1.856,60, "entre os dias 29/06 a 05/07"). Per-sale vs
  periodic aggregation changes the trigger shape entirely (event-driven vs
  scheduled roll-up over stored events).
- **Description & price are mocks** — real text (and whether it embeds a date
  range) pending the granularity decision.
- **Wallet sales (`payment_brand == "Private Label"`):** service is rendered
  at wash time, money was collected at top-up time (invisible to us). Fiscal
  treatment to confirm — presumably NFS-e at wash time regardless of payment
  path, but needs an explicit decision (ideally accountant-backed).
- **Tomador:** VendPagoFetch events carry only a customer *name* (often "Nao
  informado"), no CPF/CNPJ → as-is, all automated invoices would be
  unidentified. Fine fiscally; identification would need a customer registry.
- **Failure buffering:** if SEFIN is down, VendPagoFetch retries cover the
  short term, but a rejected-vs-retryable distinction (and a dead-letter
  queue for permanently rejected events) belongs in the merged design.
