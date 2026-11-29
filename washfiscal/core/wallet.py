"""Client registry and the pre-invoiced wallet-credit accounts.

Model (architecture §4b): when a recharge is recorded, the remainder
(recharge − that client's already-invoiced wallet washes) is invoiced once,
identified, and credited here. Wallet washes then consume this balance and
emit nothing until it is exhausted; a partially covered wash emits an NFS-e
only for the uncovered part.
"""
from __future__ import annotations

import logging
import sqlite3
import unicodedata

log = logging.getLogger("washfiscal.wallet")


def normalize_name(name: str) -> str:
    """Accent-insensitive, casefolded key for matching report rows to clients."""
    nfkd = unicodedata.normalize("NFKD", name or "")
    return "".join(c for c in nfkd if not unicodedata.combining(c)).casefold().strip()


def upsert_client(
    conn: sqlite3.Connection,
    name: str,
    *,
    cpf: str | None = None,
    cnpj: str | None = None,
    email: str | None = None,
    wallet_user_id: str | None = None,
    source: str,
) -> int | None:
    """Insert or enrich a client, keyed on the DOCUMENT. Returns the client id,
    or None when there is nothing safe to key on (see below).

    Existing non-null fields are never overwritten with NULL; a document from
    any source fills in a missing one but a conflicting one keeps the stored
    value (registry wins over guesses — resolve conflicts manually).

    **The key is the document, then an account id, and only last the name.**
    Keying on `name_norm` merged two different people whenever they registered
    the same first name: the VendPago registry holds 785 users under 757
    distinct normalized names, so 28 people were folded into someone else's row
    and `COALESCE(cpf, ?)` silently discarded 27 CPFs. That is not a cosmetic
    loss — the recharge path identifies by account name (§4.4.3), so the
    surviving row's CPF and legal name would go onto the *other* person's
    NFS-e, which is exactly the "wrong document is worse than none" failure
    §4.4 exists to prevent.

    A name is used only when it names exactly one row. If there is no document,
    no email and no wallet id, and the name is ambiguous, we refuse and return
    None: we cannot tell which person this is, and guessing is the bug. (The
    caller records the sale regardless — identity is not a precondition for
    declaring money.)
    """
    norm = normalize_name(name)
    documento = cpf or cnpj
    row = None
    if documento:
        col = doc_column(documento)
        row = conn.execute(
            f"SELECT id FROM clients WHERE {col} = ?", (documento,)).fetchone()
    if row is None and email:
        row = conn.execute(
            "SELECT id FROM clients WHERE email = ?", (email,)).fetchone()
    if row is None and wallet_user_id:
        row = conn.execute(
            "SELECT id FROM clients WHERE wallet_user_id = ?",
            (wallet_user_id,)).fetchone()
    if row is None and not documento:
        # Name as a last resort, and only when it is unambiguous.
        candidates = conn.execute(
            "SELECT id FROM clients WHERE name_norm = ?", (norm,)).fetchall()
        if len(candidates) > 1:
            log.warning("%r names %d different clients and carries no document "
                        "or account id — not attaching it to any of them",
                        name, len(candidates))
            return None
        row = candidates[0] if candidates else None
    if row is None:
        cur = conn.execute(
            "INSERT INTO clients (name, name_norm, cpf, cnpj, email, wallet_user_id, "
            "source) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (name, norm, cpf, cnpj, email, wallet_user_id, source),
        )
        return int(cur.lastrowid)
    conn.execute(
        """
        UPDATE clients SET
          cpf            = COALESCE(cpf, ?),
          cnpj           = COALESCE(cnpj, ?),
          email          = COALESCE(email, ?),
          wallet_user_id = COALESCE(wallet_user_id, ?),
          updated_at     = datetime('now')
        WHERE id = ?
        """,
        (cpf, cnpj, email, wallet_user_id, row["id"]),
    )
    return int(row["id"])


def find_client(conn: sqlite3.Connection, name: str | None) -> sqlite3.Row | None:
    """The client for a wallet ACCOUNT name — only when it names exactly one.

    This is the one sanctioned name-based binding (§4.4.3), justified because
    the recharge report's `usuario` IS the wallet account's display name, so
    "both sides come from the same account record". That premise holds only
    while a name maps to one account, and in the live registry twenty names map
    to two or three people each. An ambiguous name therefore resolves to
    nobody: the recharge goes out sem tomador informado, which is always
    correct, instead of carrying whichever CPF happened to be stored first.
    """
    if not name:
        return None
    rows = conn.execute(
        "SELECT * FROM clients WHERE name_norm = ?", (normalize_name(name),)
    ).fetchall()
    if len(rows) > 1:
        log.warning("Account name %r matches %d clients — no tomador (sem "
                    "tomador informado is correct; bind a document to identify)",
                    name, len(rows))
        return None
    return rows[0] if rows else None


# --- document-first identity (names are unreliable: clients mistype their own)

def doc_column(documento: str) -> str:
    """Which column a document belongs in. Length alone decides: 11 digits is a
    CPF, 14 a CNPJ, and each carries its own checksum, so there is no ambiguity
    to resolve and no guessing."""
    return "cnpj" if len(documento) == 14 else "cpf"


def client_by_documento(conn: sqlite3.Connection, documento: str,
                        name: str | None = None) -> sqlite3.Row:
    """Get or create the client row for a CPF/CNPJ. The document is the identity
    key; the row's name is informational only. Created rows use a collision-proof
    name_norm so real names never alias two people."""
    col = doc_column(documento)
    row = conn.execute(f"SELECT * FROM clients WHERE {col} = ?", (documento,)).fetchone()
    if row is not None:
        return row
    conn.execute(
        f"INSERT INTO clients (name, name_norm, {col}, source) "
        "VALUES (?, ?, ?, 'stone_pix')",
        (name or f"{col.upper()} {documento}", f"{col}:{documento}", documento),
    )
    return conn.execute(f"SELECT * FROM clients WHERE {col} = ?", (documento,)).fetchone()


def tomador_client_by_documento(conn: sqlite3.Connection,
                                documento: str) -> sqlite3.Row | None:
    """The identity allowed on an invoice (tomador) for this CPF/CNPJ, or None.

    Only documents backed by a VendPago portal registration or a manual binding
    qualify: one merely observed as a Stone Pix payer is recorded (see
    client_by_documento) but its recharges are emitted 'sem tomador informado'
    until the client registers on the portal."""
    col = doc_column(documento)
    return conn.execute(
        f"SELECT * FROM clients WHERE {col} = ? AND source != 'stone_pix' "
        "ORDER BY (source = 'vendpago_registry') DESC LIMIT 1",
        (documento,),
    ).fetchone()


# --- legal name (the only string allowed to become a tomador's xNome) -------

def legal_name(conn: sqlite3.Connection, documento: str) -> str | None:
    """The Receita-registered name (nome / razão social) cached for this
    CPF/CNPJ, if we have one."""
    col = doc_column(documento)
    row = conn.execute(
        f"SELECT nome_legal FROM clients WHERE {col} = ? AND nome_legal IS NOT NULL "
        "ORDER BY (nome_legal_fonte IN ('serpro', 'receita')) DESC LIMIT 1",
        (documento,),
    ).fetchone()
    return row["nome_legal"] if row else None


def pending_legal_names(conn: sqlite3.Connection, since: str,
                        ambiente: str | None = None) -> list[dict]:
    """Bound CPFs that are transacting but have no legal name, busiest first.

    Each one is a client we could name on an invoice but may not: the binding
    is there, the Receita name is not, so every sale of theirs goes out sem
    tomador informado (§4.4b). Look the name up on the Emissor Nacional portal
    and record it with `washfiscal nome --set`, or contract SERPRO.

    Attribution mirrors emission exactly — washes bind by wallet email / portal
    user id / the CPF typed at the totem, recharges by wallet account name — so
    the counts are the invoices this CPF actually drove, not a name guess.
    `sem_tomador` counts only invoices in `ambiente` (homologação documents are
    void: an anonymous one costs nothing and is not worth a portal lookup).
    """
    from ..ingest.clients import documento_from_customer  # local: ingest imports us

    clients = conn.execute(
        "SELECT COALESCE(cpf, cnpj) AS doc, cpf, cnpj, name, name_norm, email, "
        "wallet_user_id FROM clients "
        "WHERE (cpf IS NOT NULL OR cnpj IS NOT NULL) AND source != 'stone_pix' "
        "AND excluded = 0 AND nome_legal IS NULL"
    ).fetchall()
    pending = {c["doc"]: {"documento": c["doc"], "tipo": "CNPJ" if c["cnpj"] else "CPF",
                          "name": c["name"], "washes": 0, "recargas": 0,
                          "sem_tomador": 0, "last": ""}
               for c in clients}
    by_email = {c["email"]: c["doc"] for c in clients if c["email"]}
    by_wallet_id = {c["wallet_user_id"]: c["doc"] for c in clients if c["wallet_user_id"]}
    # Mirrors find_client: a name shared by several clients identifies none of
    # them, so it must not be credited to whichever one this dict kept.
    by_name: dict[str, str | None] = {}
    for c in clients:
        by_name[c["name_norm"]] = None if c["name_norm"] in by_name else c["doc"]
    anonymous = {r["id"] for r in conn.execute(
        "SELECT id FROM invoices WHERE tomador_cpf IS NULL AND tomador_cnpj IS NULL "
        "AND (? IS NULL OR ambiente = ?)", (ambiente, ambiente))}

    def count(doc: str | None, kind: str, when: str, invoice_id: int | None) -> None:
        if doc is None or doc not in pending:
            return
        row = pending[doc]
        row[kind] += 1
        row["last"] = max(row["last"], (when or "")[:10])
        if invoice_id in anonymous:
            row["sem_tomador"] += 1

    for t in conn.execute(
        "SELECT wallet_user_email, wallet_user_id, customer, paid_at, day, invoice_id "
        "FROM transactions WHERE excluded = 0 AND COALESCE(paid_at, day) >= ?", (since,)
    ):
        cpf, cnpj = documento_from_customer(t["customer"])
        doc = (by_email.get(t["wallet_user_email"])
               or by_wallet_id.get(t["wallet_user_id"])
               or cpf or cnpj)
        count(doc, "washes", t["paid_at"] or t["day"], t["invoice_id"])

    for e in conn.execute(
        "SELECT customer, paid_at, day, invoice_id FROM recharge_events "
        "WHERE excluded = 0 AND COALESCE(paid_at, day) >= ?", (since,)
    ):
        count(by_name.get(normalize_name(e["customer"])), "recargas",
              e["paid_at"] or e["day"], e["invoice_id"])

    active = [r for r in pending.values() if r["washes"] or r["recargas"]]
    return sorted(active, key=lambda r: (r["washes"] + r["recargas"], r["last"]),
                  reverse=True)


def set_legal_name(conn: sqlite3.Connection, documento: str, nome: str,
                   fonte: str) -> None:
    """Cache a legal name for every identity row of this CPF/CNPJ. Queried once
    per document (SERPRO bills per CPF call) and reused for every later invoice."""
    col = doc_column(documento)
    conn.execute(
        f"UPDATE clients SET nome_legal = ?, nome_legal_fonte = ?, "
        "nome_legal_at = datetime('now'), updated_at = datetime('now') "
        f"WHERE {col} = ?",
        (nome, fonte, documento),
    )


def documento_is_excluded(conn: sqlite3.Connection, documento: str) -> bool:
    """Whether ANY identity row for this CPF/CNPJ is flagged admin/self-use."""
    col = doc_column(documento)
    return conn.execute(
        f"SELECT 1 FROM clients WHERE {col} = ? AND excluded = 1", (documento,)
    ).fetchone() is not None


def bind_wallet(conn: sqlite3.Connection, documento: str, email: str | None = None,
                wallet_user_id: str | None = None, name: str | None = None,
                excluded: bool | None = None) -> sqlite3.Row:
    """Bind a wallet account (email is the stable PayBlu key) to a CPF/CNPJ.
    `excluded=True` marks an admin/self-use identity: nothing of theirs is
    ever invoiced (washes at emit time, recharges when the feed reports them).
    `excluded=False` clears that; `None` leaves it alone — the three states are
    distinct because "do not change this" and "set it to false" are different
    instructions, and without the third an exclusion could only be applied,
    never lifted.
    Binding is an operator assertion, so a row first seen as a Stone Pix
    payer is promoted to 'manual' and becomes tomador-eligible."""
    client = client_by_documento(conn, documento, name)
    conn.execute(
        "UPDATE clients SET email = COALESCE(?, email), "
        "wallet_user_id = COALESCE(?, wallet_user_id), "
        "name = CASE WHEN ? IS NOT NULL THEN ? ELSE name END, "
        "excluded = COALESCE(?, excluded), "
        "source = CASE WHEN source = 'stone_pix' THEN 'manual' ELSE source END, "
        "updated_at = datetime('now') WHERE id = ?",
        (email, wallet_user_id, name, name,
         None if excluded is None else int(excluded), client["id"]),
    )
    return conn.execute("SELECT * FROM clients WHERE id = ?", (client["id"],)).fetchone()


def find_bound_client(conn: sqlite3.Connection, email: str | None,
                      wallet_user_id: str | None = None) -> sqlite3.Row | None:
    """The ONLY lookup emission may use to attach a document: an ID-based
    binding (wallet email, or portal user id) on a row that actually has a
    CPF or a CNPJ."""
    if email:
        row = conn.execute(
            "SELECT * FROM clients WHERE email = ? "
            "AND (cpf IS NOT NULL OR cnpj IS NOT NULL)", (email,)
        ).fetchone()
        if row is not None:
            return row
    if wallet_user_id:
        return conn.execute(
            "SELECT * FROM clients WHERE wallet_user_id = ? "
            "AND (cpf IS NOT NULL OR cnpj IS NOT NULL)",
            (wallet_user_id,),
        ).fetchone()
    return None


def balance(conn: sqlite3.Connection, client_id: int) -> int:
    row = conn.execute(
        "SELECT balance_cents FROM wallet_credits WHERE client_id = ?", (client_id,)
    ).fetchone()
    return int(row["balance_cents"]) if row else 0


def add_credit(conn: sqlite3.Connection, client_id: int, cents: int, ref: str) -> None:
    """Credit a recharge remainder (already invoiced) to the client."""
    if cents <= 0:
        return
    conn.execute(
        "INSERT INTO wallet_credits (client_id, balance_cents) VALUES (?, ?) "
        "ON CONFLICT(client_id) DO UPDATE SET balance_cents = balance_cents + ?",
        (client_id, cents, cents),
    )
    conn.execute(
        "INSERT INTO wallet_movements (client_id, delta_cents, kind, ref) "
        "VALUES (?, ?, 'recharge_remainder', ?)",
        (client_id, cents, ref),
    )


def consume(conn: sqlite3.Connection, client_id: int, cents: int, ref: str) -> int:
    """Consume up to `cents` of pre-invoiced credit. Returns cents covered."""
    available = balance(conn, client_id)
    covered = min(available, max(cents, 0))
    if covered > 0:
        conn.execute(
            "UPDATE wallet_credits SET balance_cents = balance_cents - ? WHERE client_id = ?",
            (covered, client_id),
        )
        conn.execute(
            "INSERT INTO wallet_movements (client_id, delta_cents, kind, ref) "
            "VALUES (?, ?, 'wash_consume', ?)",
            (client_id, -covered, ref),
        )
    return covered
