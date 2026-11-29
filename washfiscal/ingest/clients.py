"""Private-label client registry sync (the CPF source for card/wallet sales).

Discovered 2026-07-08 against the live VendTEF portal:
  POST /private-label/usuario  with form fields
       matricula, nome, grupo, numero_cartao, pesquisa (all empty = list all)
  → HTML table: Nome | Matrícula | Número do Cartão | Grupos | Saldo | ...
Users register with their CPF as matricula and/or card number, so any
well-formed 11-digit value in either column is taken as the client's CPF
(checksum-validated — SEFIN rule E0207 rejects invalid documents against the
live Receita registry, so garbage must never reach an invoice).

Row action links carry `upid/{id}` — kept as the portal user id for the
balance/extrato endpoints (/private-label/consultaSaldo, /extratoUsuario).
"""
from __future__ import annotations

import logging
import re
import sqlite3
import unicodedata
from dataclasses import dataclass

from ..config import PORTAL_BASE_URLS
from ..core import wallet
from ..core.saldo import (agora, parse_moeda_cents, registrar_payblu,
                          registrar_varredura)
from .client import VendPagoClient

log = logging.getLogger("washfiscal.clients")

_ROW_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S | re.I)
_TD_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.S | re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_UPID_RE = re.compile(r"upid/(\d+)")


def cpf_is_valid(cpf: str) -> bool:
    """Standard CPF checksum (mod-11 over both verifier digits)."""
    if not re.fullmatch(r"\d{11}", cpf) or cpf == cpf[0] * 11:
        return False
    for n in (9, 10):
        total = sum(int(d) * w for d, w in zip(cpf[:n], range(n + 1, 1, -1)))
        digit = (total * 10) % 11 % 10
        if digit != int(cpf[n]):
            return False
    return True


def cnpj_is_valid(cnpj: str) -> bool:
    """Standard CNPJ checksum (mod-11, weights 2..9 cycling from the right)."""
    if not re.fullmatch(r"\d{14}", cnpj) or cnpj == cnpj[0] * 14:
        return False
    for n in (12, 13):
        weights = [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2][-n:]
        rest = sum(int(d) * w for d, w in zip(cnpj[:n], weights)) % 11
        digit = 0 if rest < 2 else 11 - rest
        if digit != int(cnpj[n]):
            return False
    return True


_CUSTOMER_ID_RE = re.compile(r"(?:cart[ãa]o|matr[íi]cula)\s*:\s*([\d.\-\s/]+)", re.I)


def documento_from_customer(customer: str | None) -> tuple[str | None, str | None]:
    """(cpf, cnpj) embedded in a consumption row's free-text `usuario` field.

    When a registered client logs in at the totem but pays with Pix/card
    (`user_pl` stays null), VendTEF renders the identity as
    'Name - Nº Cartão: NNN - Matrícula: NNN'. Card number and matrícula are
    the registry keys described above — values the client typed to log in,
    not an operator-guessed name — so a checksum-valid one is an ID-based
    binding on par with a wallet id. Companies register their CNPJ in the same
    fields (four do today), and 11 vs 14 digits tells them apart with no
    ambiguity: each length has its own checksum."""
    for candidate in _CUSTOMER_ID_RE.findall(customer or ""):
        digits = re.sub(r"\D", "", candidate)
        if cpf_is_valid(digits):
            return digits, None
        if cnpj_is_valid(digits):
            return None, digits
    return None, None


def cpf_from_customer(customer: str | None) -> str | None:
    return documento_from_customer(customer)[0]


@dataclass(frozen=True)
class RegistryUser:
    name: str
    matricula: str | None
    card_number: str | None
    upid: str | None
    # Columns 5 and 6 of the same listing, free of charge (core/saldo.py). None
    # means the cell did not parse as money — deliberately not 0, because a
    # wallet recorded as empty when we merely failed to read it would report its
    # entire real balance as an unexplained credit on the next sweep.
    saldo_cents: int | None = None
    cashback_cents: int | None = None

    @property
    def cpf(self) -> str | None:
        for candidate in (self.matricula, self.card_number):
            digits = re.sub(r"\D", "", candidate or "")
            if cpf_is_valid(digits):
                return digits
        return None

    @property
    def cnpj(self) -> str | None:
        """PJ clients put their CNPJ where a person puts a CPF — today all four
        of them use the Nº Cartão column."""
        for candidate in (self.matricula, self.card_number):
            digits = re.sub(r"\D", "", candidate or "")
            if cnpj_is_valid(digits):
                return digits
        return None


@dataclass(frozen=True)
class PaybluWallet:
    """One row of the PayBlu private-label registry.

    A different system from the VendTEF registry above, not another view of it
    (measured 2026-08-16): 6 users against 799, keyed on **email** rather than
    on a CPF-bearing matrícula, and identified by **`uplid`** — a VendTEF `upid`
    asked of PayBlu answers HTTP 500. No CPF is parsed from here on purpose:
    the columns hold an email, a display name and the establishment, and §4.4 is
    explicit that a document reaches an invoice only through an identifier the
    client established themselves.
    """

    uplid: str
    email: str | None
    nome: str | None
    saldo_cents: int | None


# PayBlu renders each row with its own id and a full set of data-* attributes,
# so this reads the labelled values instead of counting columns. That is not a
# style preference: the VendTEF parser below is positional because its table
# offers nothing else, and pointing that positional code at PayBlu — whose
# column order is entirely different — would store the email as a name and the
# establishment as a card number. Anything that looks like a document would then
# be read off the wrong column.
_PAYBLU_ROW_RE = re.compile(r"<tr\s+id=\"(\d+)\"([^>]*)>", re.I)
_PAYBLU_ATTR_RE = re.compile(r"data-(\w+)=\"([^\"]*)\"", re.I)


def fetch_payblu_wallets(client: VendPagoClient) -> list[PaybluWallet]:
    """The PayBlu private-label registry: one row per wallet, with its balance.

    Same form POST as the VendTEF listing, different portal and a different
    table. `data-credito` is the balance in cents already, so it needs no
    currency parsing — but it is read through `int()` guarded, because a layout
    change must read as unparseable rather than as silently wrong money.
    """
    base = PORTAL_BASE_URLS["payblu"]
    fields = {"matricula": "", "nome": "", "grupo": "", "numero_cartao": "",
              "pesquisa": ""}
    html = client._post(f"{base}/private-label/usuario", fields).read().decode(
        "utf-8", "replace")

    carteiras: list[PaybluWallet] = []
    for uplid, attrs_html in _PAYBLU_ROW_RE.findall(html):
        attrs = dict(_PAYBLU_ATTR_RE.findall(attrs_html))
        if "credito" not in attrs and "email" not in attrs:
            continue  # not a wallet row
        try:
            saldo = int(attrs["credito"])
        except (KeyError, ValueError):
            saldo = None
        carteiras.append(PaybluWallet(
            uplid=uplid,
            email=(attrs.get("email") or "").strip() or None,
            nome=(attrs.get("name") or "").strip() or None,
            saldo_cents=saldo,
        ))
    return carteiras


_TH_RE = re.compile(r"<th[^>]*>(.*?)</th>", re.S | re.I)
_THEAD_RE = re.compile(r"<thead.*?</thead>", re.S | re.I)
_TITLE_RE = re.compile(r"<[^>]*vendpago-table-title[^>]*>(.*?)</\w+>", re.S | re.I)
_SUBTITLE_RE = re.compile(r"<[^>]*vendpago-table-subtitle[^>]*>(.*?)</\w+>", re.S | re.I)
_TOTAL_RE = re.compile(r"Mostrando[^<]*?\bde\s*([\d.,]+)", re.I)

# The listing paginates server-side since 2026-09-04 (§6). `limit` is sent in
# case the portal ever honours it; today it caps every page at 10, so the loop
# trusts the rows it actually received and never the size it asked for.
_PAGE_LIMIT = 100
_MAX_PAGES = 500

# Legacy column positions, used only when the listing carries no usable header
# row. Kept because that is exactly what this parser did before 2026-09-07: a
# header-less table keeps its old meaning instead of quietly losing balances.
_LEGACY_SALDO, _LEGACY_CASHBACK = 4, 5


def _slug(texto: str) -> str:
    """Accent-free lowercase label, for matching header cells."""
    limpo = unicodedata.normalize("NFKD", _TAG_RE.sub(" ", texto or ""))
    limpo = "".join(c for c in limpo if not unicodedata.combining(c))
    return " ".join(limpo.split()).lower()


def _header_map(html: str) -> dict[str, int]:
    """Column label -> index, read off the listing's own header row.

    Both layouts carry one, which is what makes this a fix rather than a
    rewrite. On 2026-09-04 VendPago moved Saldo from column 5 to column 3 and
    put Agendamento where Cashback had been; a positional parser cannot tell
    that from a wallet that really is empty, and a label can.
    """
    cabecalho = _THEAD_RE.search(html)
    cols: dict[str, int] = {}
    for i, th in enumerate(_TH_RE.findall(cabecalho.group(0) if cabecalho else html)):
        rotulo = _slug(th)
        if rotulo and rotulo not in cols:
            cols[rotulo] = i
    return cols


def _coluna_moeda(tds: list[str], idx: int | None) -> int | None:
    if idx is None or idx >= len(tds):
        return None
    return parse_moeda_cents(_TAG_RE.sub(" ", tds[idx]).strip())


def _indices_moeda(cols: dict[str, int]) -> tuple[int | None, int | None]:
    """Where Saldo and Cashback live, or None when we cannot tell.

    All-or-nothing on purpose. Falling back to the legacy positions *per
    column* would let a listing that labels one of them and renames the other
    read the Total column as the balance — wrong by an amount equal to the
    cashback, which is exactly the shape of a false "unexplained credit"
    (§4.6c). Positional reading is therefore only for a listing with no header
    row at all, which is what this parser faced before 2026-09-07."""
    if not cols:
        return _LEGACY_SALDO, _LEGACY_CASHBACK
    return cols.get("saldo"), cols.get("cashback")


def _identidade(td_html: str) -> tuple[str, str | None, str | None] | None:
    """(nome, matrícula, cartão) out of the merged identity cell, or None.

    Since 2026-09-04 the first column renders as
    `<strong class="vendpago-table-title">Nome</strong>` plus
    `<span class="vendpago-table-subtitle">Cartão 13760096840</span>`,
    where there used to be three separate cells. None means "not this shape",
    and the caller then reads the first three columns as it always did.

    The document is taken as digits and handed to `RegistryUser.cpf`/`.cnpj`,
    which checksum-validate it — the label only decides *which* field it lands
    in, never whether it is trustworthy (§4.4).
    """
    titulo = _TITLE_RE.search(td_html)
    if titulo is None:
        return None
    nome = _TAG_RE.sub(" ", titulo.group(1)).strip()
    matricula = cartao = None
    for sub in _SUBTITLE_RE.findall(td_html):
        texto = _TAG_RE.sub(" ", sub).strip()
        digitos = re.sub(r"\D", "", texto)
        if not digitos:
            continue
        if _slug(texto).startswith("matr"):
            matricula = matricula or digitos
        else:
            cartao = cartao or digitos
    return nome, matricula, cartao


def _parse_users(html: str) -> list[RegistryUser]:
    idx_saldo, idx_cashback = _indices_moeda(_header_map(html))
    users: list[RegistryUser] = []
    for row_html in _ROW_RE.findall(html):
        tds = _TD_RE.findall(row_html)
        if len(tds) < 3:
            continue  # header or layout row
        identidade = _identidade(tds[0])
        if identidade is None:
            name, matricula, card = (_TAG_RE.sub(" ", td).strip() for td in tds[:3])
        else:
            name, matricula, card = identidade
        if not name:
            continue
        upid_match = _UPID_RE.search(row_html)
        users.append(RegistryUser(
            name=name,
            matricula=matricula or None,
            card_number=card or None,
            upid=upid_match.group(1) if upid_match else None,
            # By label where the listing offers one, positional only where it
            # does not. A column that is missing, empty or not money reads as
            # None and never as 0, so `sync` records no balance rather than a
            # wrong one — the same "unparseable, never silently wrong"
            # guarantee this parser has always had (§4.6c).
            saldo_cents=_coluna_moeda(tds, idx_saldo),
            cashback_cents=_coluna_moeda(tds, idx_cashback),
        ))
    return users


def _total_informado(html: str) -> int | None:
    """The count in 'Mostrando 1–10 de 824 usuários', or None."""
    m = _TOTAL_RE.search(html)
    if not m:
        return None
    digitos = re.sub(r"\D", "", m.group(1))
    return int(digitos) if digitos else None


def fetch_registry(client: VendPagoClient, portal: str = "vendtef") -> list[RegistryUser]:
    """Every user in the private-label registry, paging until the list ends.

    **The listing paginates.** VendPago switched on server-side pagination on
    2026-09-04 with a default page of 10, and the all-empty form POST that had
    returned all 818 users began returning the first 10 — silently, because a
    short page is indistinguishable from a small registry. Asking for a bigger
    `limit` does not help (the portal caps it), so the only way to read the
    whole registry is to walk `pagina` to the end.

    Three stop conditions, because a paging loop against someone else's server
    must not be able to run forever: the reported total, an empty page, and a
    page identical to the one before it (which is what a portal that ignores
    `pagina` would serve).
    """
    base = PORTAL_BASE_URLS[portal]
    users: list[RegistryUser] = []
    vistos: set[str] = set()
    total: int | None = None
    anterior: tuple | None = None
    pagina = 1

    while pagina <= _MAX_PAGES:
        fields = {"matricula": "", "nome": "", "grupo": "", "numero_cartao": "",
                  "pesquisa": "", "pagina": str(pagina), "limit": str(_PAGE_LIMIT)}
        html = client._post(f"{base}/private-label/usuario", fields).read().decode(
            "utf-8", "replace")
        if total is None:
            total = _total_informado(html)

        pagina_users = _parse_users(html)
        if not pagina_users:
            break
        assinatura = tuple((u.upid, u.name) for u in pagina_users)
        if assinatura == anterior:
            log.warning("Registry: página %d repetiu a anterior — o portal "
                        "ignorou `pagina`; parando com %d usuário(s)",
                        pagina, len(users))
            break
        anterior = assinatura

        # Dedup on upid: an overlapping page would otherwise snapshot the same
        # wallet twice in one sweep, which reads as a duplicate balance.
        novos = []
        for u in pagina_users:
            if u.upid is not None:
                if u.upid in vistos:
                    continue
                vistos.add(u.upid)
            novos.append(u)
        if not novos:
            break
        users.extend(novos)

        if total is not None and len(users) >= total:
            break
        pagina += 1
    else:
        log.warning("Registry: parei no limite de %d páginas com %d usuário(s)",
                    _MAX_PAGES, len(users))

    if total is not None and len(users) != total:
        # Logged, not raised: a short read must degrade to "fewer wallets seen"
        # rather than to a sync that refuses to run. It is loud because a
        # registry read that silently shrank is precisely what went unnoticed
        # for three days in September 2026.
        log.warning("Registry: li %d usuário(s), portal informou %d",
                    len(users), total)
    return users


def sync(conn: sqlite3.Connection, client: VendPagoClient,
         tzname: str = "America/Sao_Paulo") -> dict:
    """Pull the registry and upsert every user into the clients table.

    `tzname` stamps the balance sweep, and must be the same zone the sale
    timestamps are built in — see `saldo.agora`."""
    users = fetch_registry(client)
    with_cpf = with_cnpj = 0
    leituras: list[tuple[int, int, int]] = []
    for user in users:
        cpf, cnpj = user.cpf, user.cnpj
        with_cpf += bool(cpf)
        with_cnpj += bool(cnpj)
        client_id = wallet.upsert_client(
            conn, user.name, cpf=cpf, cnpj=cnpj,
            wallet_user_id=user.upid, source="vendpago_registry")
        # A wallet we could not attribute to one client (an ambiguous name with
        # no document — upsert_client returns None) is left out rather than
        # attached to whoever came first: crediting one person's balance change
        # to another would invent an unexplained credit on one wallet and hide a
        # real one on the other.
        if client_id is not None and user.saldo_cents is not None \
                and user.cashback_cents is not None:
            leituras.append((client_id, user.saldo_cents, user.cashback_cents))
    sweep_id = registrar_varredura(conn, leituras, agora(tzname))
    payblu = _sync_payblu(conn, client, sweep_id)
    conn.commit()
    stats = {"users": len(users), "with_cpf": with_cpf, "with_cnpj": with_cnpj,
             "saldos": len(leituras), "payblu": payblu}
    log.info("Registry sync: %(users)d users, %(with_cpf)d with valid CPF, "
             "%(with_cnpj)d with valid CNPJ, %(saldos)d balances snapshotted, "
             "%(payblu)d PayBlu wallets read", stats)
    return stats


def _sync_payblu(conn: sqlite3.Connection, client: VendPagoClient,
                 sweep_id: int | None) -> int:
    """Link PayBlu wallets to clients by email and snapshot their balances.

    Rides the VendTEF sweep's id so both series are valued at the same instant;
    with no sweep there is nothing to hang a reading on and this does nothing.

    **Never creates a client row.** PayBlu identifies people by email and holds
    no document at all, so a wallet whose email matches nobody is left unlinked
    rather than upserted: `upsert_client` on an email alone would mint an
    identity with no CPF and a display name that is really an address, and §4.4
    keeps `clients` keyed on the document. The cost of not linking is that the
    wallet is not scored — an under-report, which is visible here in the log
    rather than silently absorbed.

    **Never raises.** PayBlu is a second portal and this is a detector: a
    listing that will not load must not take the CPF sync down with it.
    """
    if sweep_id is None:
        return 0
    try:
        carteiras = fetch_payblu_wallets(client)
    except Exception:
        log.exception("PayBlu wallet listing failed; VendTEF sync stands")
        return 0

    leituras: list[tuple[str, int]] = []
    sem_dono = 0
    for c in carteiras:
        if c.saldo_cents is None:
            continue
        dono = None
        if c.email:
            dono = conn.execute(
                "SELECT id FROM clients WHERE email = ? COLLATE NOCASE",
                (c.email,)).fetchone()
        if dono is None:
            sem_dono += 1
            continue
        conn.execute("UPDATE clients SET payblu_uplid = ? WHERE id = ?",
                     (c.uplid, int(dono["id"])))
        leituras.append((c.uplid, c.saldo_cents))
    if sem_dono:
        log.info("PayBlu: %d wallet(s) match no client by email — not scored",
                 sem_dono)
    alterados = registrar_payblu(conn, leituras, sweep_id)
    # Read *and* changed, never just changed. `registrar_payblu` is change-only,
    # so a healthy sweep of wallets that simply did not move returns 0 — and
    # logging that alone printed "0 PayBlu wallets" one cycle after "2", which
    # reads as the listing having stopped working. Same distinction §7 keeps
    # drawing: a quiet hour and a blind hour must not look alike.
    log.info("PayBlu: %d wallet(s) read, %d with movement", len(leituras),
             alterados)
    return len(leituras)
