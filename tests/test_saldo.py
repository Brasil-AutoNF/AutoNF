"""The wallet-balance residual (core/saldo.py, CONTRACT §4.6c).

Two halves, and the second is the important one. The detect tests prove it sees
a recharge no feed reported; the must-NOT tests prove that seeing one changes
nothing about what gets declared. A detector that quietly grew an emission path
would be the single worst outcome available here — it would declare money on a
*guess*, which is the failure §4.4 and §4.6b both exist to prevent.
"""
import sqlite3
from datetime import date, timedelta

import pytest

from washfiscal.core import db, saldo, wallet
from washfiscal.ingest.clients import fetch_registry

from .conftest import codigo_sem_texto

# These fixtures used to be pinned to 2026-08-13..16, which is how the whole
# file quietly went red on 2026-08-19: `saldo.verificar` only recomputes the
# last `RECOMPUTA_DIAS` (4) days, so a sweep dated in a literal ages out of the
# window and the alert it should raise stops existing. The tests then fail
# everywhere, on every commit, including the ones where the code was correct —
# which is exactly what makes that failure mode expensive: it reads like a
# standing defect in `saldo` and it is a defect in the calendar.
#
# Anchoring to today keeps the *relationships* the tests are about (a sweep,
# then a later sweep, with a wash or a recharge between them) and makes them
# independent of when they run.
D0 = date.today().isoformat()
D1 = (date.today() - timedelta(days=1)).isoformat()
D2 = (date.today() - timedelta(days=2)).isoformat()
D3 = (date.today() - timedelta(days=3)).isoformat()

# The wallet extrato speaks DD/MM/YYYY, so the same days need a second spelling.
def _br(iso: str) -> str:
    a, m, d = iso.split("-")
    return f"{d}/{m}/{a}"

B0, B1, B2, B3 = _br(D0), _br(D1), _br(D2), _br(D3)


@pytest.fixture
def conn(tmp_path) -> sqlite3.Connection:
    return db.connect(tmp_path / "t.db")


def cliente(conn, nome: str, upid: str, cpf: str | None = None,
            email: str | None = None, excluded: bool = False) -> int:
    cid = wallet.upsert_client(conn, nome, cpf=cpf, email=email,
                               wallet_user_id=upid, source="vendpago_registry")
    if excluded:
        conn.execute("UPDATE clients SET excluded = 1 WHERE id = ?", (cid,))
    return cid


def varredura(conn, quando: str, leituras) -> sqlite3.Row:
    saldo.registrar_varredura(conn, leituras, observed_at=quando)
    return conn.execute(
        "SELECT * FROM wallet_sweeps ORDER BY id DESC LIMIT 1").fetchone()


def lavagem(conn, quando: str, cents: int = 1790, chave: str = "a", *,
            email: str | None = None, upid: str | None = None,
            nome: str | None = None) -> None:
    """A wallet wash. Note what it carries: on the live box `wallet_user_id` is
    NULL on every single transaction and the email is what identifies the
    account, so the default here is email-only — a fixture that filled in the id
    would have hidden the bug this signature exists to pin."""
    conn.execute(
        "INSERT INTO transactions (dedup_key, system, id_transacao, day, paid_at, "
        "amount_cents, payment_brand, wallet_user_email, wallet_user_id, "
        "wallet_user_name, raw) "
        "VALUES (?, 'vendtef', 1, ?, ?, ?, 'Private Label', ?, ?, ?, '{}')",
        (chave, quando[:10], quando, cents, email, upid, nome))


def recarga(conn, nome: str, quando: str, cents: int, cashback: int,
            chave: str = "r") -> None:
    conn.execute(
        "INSERT INTO recharge_events (dedup_key, day, paid_at, amount_cents, "
        "cashback_cents, customer, raw) VALUES (?, ?, ?, ?, ?, ?, '{}')",
        (chave, quando[:10], quando, cents, cashback, nome))


# --- parsing ---------------------------------------------------------------

@pytest.mark.parametrize("texto,esperado", [
    ("R$ 17,90", 1790),
    ("17,90", 1790),
    ("R$ 1.135,70", 113570),
    ("R$ 0,00", 0),
    ("128,40", 12840),
    ("-R$ 5,00", -500),
    ("R$ 1.135", 113500),   # thousands separator, not a decimal point
    ("$1,135.70", 113570),  # the other convention, same answer
])
def test_moeda_parses_both_conventions(texto, esperado):
    assert saldo.parse_moeda_cents(texto) == esperado


@pytest.mark.parametrize("texto", ["", None, "-", "n/d", "  ", "R$"])
def test_unreadable_balance_is_none_not_zero(texto):
    """None, never 0.

    A wallet recorded as empty because we failed to read it would report its
    whole real balance as an unexplained credit on the very next sweep — a
    false alarm big enough to make the operator stop reading the list.
    """
    assert saldo.parse_moeda_cents(texto) is None


def test_registry_row_carries_the_balance_columns():
    html = """<table><tr>
      <td>Fulano</td><td></td><td>52998224725</td><td>Grupo</td>
      <td>R$ 50,00</td><td>R$ 2,50</td><td>R$ 52,50</td><td></td>
      <td><a href="/private-label/usuario/upid/771">ver</a></td>
    </tr></table>"""
    (u,) = fetch_registry(_ClienteFalso(html))
    assert (u.name, u.upid) == ("Fulano", "771")
    assert (u.saldo_cents, u.cashback_cents) == (5000, 250)


def test_short_row_does_not_invent_a_balance():
    """The three-column parse must keep working on a listing without the money
    columns — an absent column is unknown, and unknown is None."""
    html = "<table><tr><td>Fulano</td><td></td><td>52998224725</td></tr></table>"
    (u,) = fetch_registry(_ClienteFalso(html))
    assert (u.saldo_cents, u.cashback_cents) == (None, None)


# --- the 2026-09-04 portal redesign (pagination + new column layout) --------

def _linha_nova(nome, doc, saldo, cashback, upid, agendamento=""):
    """One row in the layout VendPago shipped on 2026-09-04.

    Name and document are merged into the first cell, and Agendamento sits
    where Cashback used to be — the two changes that between them made the
    registry read as 10 anonymous users with no balances.
    """
    return f"""<tr>
      <td><strong class="vendpago-table-title">{nome}</strong>
          <span class="vendpago-table-subtitle">Cartão {doc}</span></td>
      <td>LAVANDERIA X - CENTRO</td>
      <td>{saldo}</td><td>{cashback}</td><td>R$ 0,00</td>
      <td>{agendamento}</td>
      <td><a href="/private-label/inativa-usuario/upid/{upid}">x</a></td>
    </tr>"""


_CABECALHO_NOVO = ("<thead><tr><th>Usuário</th><th>Grupos Vinculados</th>"
                   "<th>Saldo</th><th>Cashback</th><th>Total</th>"
                   "<th>Agendamento</th><th>Ações</th></tr></thead>")


def _pagina_nova(linhas, mostrando=None):
    info = f'<span>Mostrando {mostrando}</span>' if mostrando else ""
    return f"<table>{_CABECALHO_NOVO}<tbody>{''.join(linhas)}</tbody></table>{info}"


def test_new_layout_reads_name_document_and_balances_by_label():
    """The redesign moved Saldo to column 3 and merged the identity cell.

    Reading it positionally gave a name of 'Fulano Cartão 52998224725', a
    matrícula of 'LAVANDERIA X - CENTRO' and no cashback at all, which is why
    817 wallets became 0 balances snapshotted.
    """
    html = _pagina_nova([_linha_nova("Fulano", "52998224725",
                                     "R$ 50,00", "R$ 2,50", "771")])
    (u,) = fetch_registry(_ClientePaginado([html]))
    assert u.name == "Fulano"
    assert u.cpf == "52998224725"
    assert u.upid == "771"
    assert (u.saldo_cents, u.cashback_cents) == (5000, 250)


def test_new_layout_never_reads_agendamento_as_money():
    """The must-NOT case: Agendamento occupies the old Cashback position.

    A parser that kept counting columns would read the old Total column as the
    balance and an empty scheduling cell as the cashback. None keeps `sync`
    from recording a reading at all, which is the right answer when we cannot
    tell — a wallet booked as empty reports its whole real balance as an
    unexplained credit on the next sweep (§4.6c).
    """
    html = _pagina_nova([_linha_nova("Fulano", "52998224725",
                                     "R$ 50,00", "R$ 2,50", "771",
                                     agendamento="Toda segunda")])
    (u,) = fetch_registry(_ClientePaginado([html]))
    assert (u.saldo_cents, u.cashback_cents) == (5000, 250)
    assert u.saldo_cents != 0


def test_labelled_listing_never_falls_back_to_a_positional_money_column():
    """A header row that labels Saldo but renames Cashback must not guess.

    Falling back per column would put the legacy Cashback index (5) on
    whatever now sits there, and the legacy Saldo index (4) on Total — a
    balance wrong by exactly the cashback, which reads downstream as an
    unexplained credit. Once a listing labels its columns, an unlabelled one
    is unknown, and unknown is None (§4.6c).
    """
    html = """<table>
      <thead><tr><th>Usuário</th><th>Grupos</th><th>Saldo</th>
                 <th>Agendado</th><th>Total</th></tr></thead>
      <tbody><tr>
        <td><strong class="vendpago-table-title">Fulano</strong>
            <span class="vendpago-table-subtitle">Cartão 52998224725</span></td>
        <td>Grupo</td><td>R$ 50,00</td><td>Toda segunda</td><td>R$ 52,50</td>
        <td><a href="/private-label/usuario/upid/771">ver</a></td>
      </tr></tbody></table>"""
    (u,) = fetch_registry(_ClientePaginado([html]))
    assert u.saldo_cents == 5000       # the labelled column, not Total
    assert u.saldo_cents != 5250       # Total, i.e. the legacy position
    assert u.cashback_cents is None    # unlabelled: unknown, never 0


def test_registry_pages_until_the_reported_total_is_reached():
    """818 users behind a 10-row default page is the whole 2026-09-04 outage."""
    paginas = [
        _pagina_nova([_linha_nova(f"User{i}", "", "R$ 1,00", "R$ 0,00", str(i))
                      for i in range(0, 10)], mostrando="1–10 de 25 usuários"),
        _pagina_nova([_linha_nova(f"User{i}", "", "R$ 1,00", "R$ 0,00", str(i))
                      for i in range(10, 20)], mostrando="11–20 de 25 usuários"),
        _pagina_nova([_linha_nova(f"User{i}", "", "R$ 1,00", "R$ 0,00", str(i))
                      for i in range(20, 25)], mostrando="21–25 de 25 usuários"),
    ]
    cliente = _ClientePaginado(paginas)
    users = fetch_registry(cliente)
    assert len(users) == 25
    assert [u.upid for u in users] == [str(i) for i in range(25)]
    assert cliente.paginas_pedidas == ["1", "2", "3"]


def test_registry_stops_when_the_portal_ignores_the_page_parameter():
    """A portal that serves page 1 forever must not be paged forever."""
    uma = _pagina_nova([_linha_nova("Fulano", "52998224725",
                                    "R$ 1,00", "R$ 0,00", "771")],
                       mostrando="1–1 de 9999 usuários")
    cliente = _ClientePaginado([uma] * 50, repetir_ultima=True)
    users = fetch_registry(cliente)
    assert len(users) == 1
    assert len(cliente.paginas_pedidas) == 2  # asked twice, saw the repeat, stopped


def test_legacy_layout_without_headers_still_parses():
    """The pre-redesign table had no labelled money columns in our fixtures;
    it must keep its old positional meaning rather than lose its balances."""
    html = """<table><tr>
      <td>Fulano</td><td></td><td>52998224725</td><td>Grupo</td>
      <td>R$ 50,00</td><td>R$ 2,50</td><td>R$ 52,50</td>
      <td><a href="/private-label/usuario/upid/771">ver</a></td>
    </tr></table>"""
    (u,) = fetch_registry(_ClientePaginado([html]))
    assert (u.name, u.cpf, u.upid) == ("Fulano", "52998224725", "771")
    assert (u.saldo_cents, u.cashback_cents) == (5000, 250)


class _ClientePaginado:
    """Serves one HTML per `pagina`, recording which pages were asked for."""

    def __init__(self, paginas, repetir_ultima: bool = False):
        self._paginas = list(paginas)
        self._repetir = repetir_ultima
        self.paginas_pedidas: list[str] = []

    def _post(self, url, fields):
        pagina = fields.get("pagina", "1")
        self.paginas_pedidas.append(pagina)
        idx = int(pagina) - 1
        if idx >= len(self._paginas):
            if self._repetir:
                idx = len(self._paginas) - 1
            else:
                return _Resposta("<table></table>")
        return _Resposta(self._paginas[idx])


class _ClienteFalso:
    def __init__(self, html: str):
        self._html = html

    def _post(self, url, fields):
        return _Resposta(self._html)


class _Resposta:
    def __init__(self, html: str):
        self._html = html

    def read(self) -> bytes:
        return self._html.encode()


# --- sweeps ----------------------------------------------------------------

def test_only_changed_wallets_get_a_row(conn):
    a, b = cliente(conn, "A", "1"), cliente(conn, "B", "2")
    varredura(conn, f"{D2}T05:00:00", [(a, 5000, 250), (b, 0, 0)])
    varredura(conn, f"{D2}T17:00:00", [(a, 5000, 250), (b, 1000, 0)])
    linhas = conn.execute("SELECT COUNT(*) FROM wallet_snapshots").fetchone()[0]
    assert linhas == 3  # two on the first sweep, only B on the second


def test_an_unchanged_wallet_keeps_its_value_at_a_later_sweep(conn):
    a = cliente(conn, "A", "1")
    varredura(conn, f"{D2}T05:00:00", [(a, 5000, 250)])
    s2 = varredura(conn, f"{D1}T05:00:00", [(a, 5000, 250)])
    assert saldo._valores_em(conn, s2["id"])[a] == (5000, 250)


def test_an_empty_read_is_not_recorded_as_a_sweep(conn):
    """A failed fetch must not become "every wallet dropped to zero" — the next
    sweep would then read the real balances back and report all of them."""
    assert saldo.registrar_varredura(conn, [], f"{D2}T05:00:00") is None
    assert conn.execute("SELECT COUNT(*) FROM wallet_sweeps").fetchone()[0] == 0


# --- the residual ----------------------------------------------------------

def test_a_recharge_the_feed_missed_is_detected(conn):
    """The case the whole module exists for: the daemon was down across
    midnight, so the today-only recargas report never listed this top-up."""
    a = cliente(conn, "Fulano", "1")
    s1 = varredura(conn, f"{D3}T05:00:00", [(a, 0, 0)])
    s2 = varredura(conn, f"{D2}T05:00:00", [(a, 5000, 250)])
    (achado,) = saldo.analisar(conn, s1, s2)
    assert achado["classificacao"] == saldo.RECARGA_NAO_DECLARADA
    assert achado["nao_explicado_cents"] == 5000
    assert achado["cashback_nao_explicado_cents"] == 250


def test_a_recharge_we_did_see_is_not_flagged(conn):
    """The self-normalising half: on an ordinary night the recargas feed
    reported the top-up, so it nets out and the list stays empty. A detector
    that fired every night would be switched off within a week."""
    a = cliente(conn, "Fulano", "1")
    s1 = varredura(conn, f"{D3}T05:00:00", [(a, 0, 0)])
    recarga(conn, "Fulano", f"{D3}T19:00:00", 5000, 250)
    s2 = varredura(conn, f"{D2}T05:00:00", [(a, 5000, 250)])
    assert saldo.analisar(conn, s1, s2) == []


def test_consumption_unmasks_a_recharge_it_hid(conn):
    """Recharge R$50, washes R$50, Δsaldo = 0. A naive balance watcher sees
    nothing at all; netting the known consumption back in recovers it."""
    a = cliente(conn, "Fulano", "1", email="fulano@ex.com")
    s1 = varredura(conn, f"{D3}T05:00:00", [(a, 0, 0)])
    for i in range(2):
        lavagem(conn, f"{D3}T1{i}:00:00", 2500, chave=f"w{i}",
                email="fulano@ex.com")
    s2 = varredura(conn, f"{D2}T05:00:00", [(a, 0, 250)])
    (achado,) = saldo.analisar(conn, s1, s2)
    assert achado["nao_explicado_cents"] == 5000
    assert achado["classificacao"] == saldo.RECARGA_NAO_DECLARADA


def test_balance_up_with_flat_cashback_is_still_flagged(conn):
    """The ambiguous branch — a hand-added credit and a recharge whose cashback
    was spent look identical here. It flags anyway: a wrongly-ignored recharge
    is undeclared tax, a wrongly-flagged credit is a glance at a list."""
    a = cliente(conn, "Fulano", "1")
    s1 = varredura(conn, f"{D3}T05:00:00", [(a, 0, 0)])
    s2 = varredura(conn, f"{D2}T05:00:00", [(a, 5000, 0)])
    (achado,) = saldo.analisar(conn, s1, s2)
    assert achado["classificacao"] == saldo.CREDITO_NAO_EXPLICADO
    assert achado["nao_explicado_cents"] == 5000


def test_an_excluded_wallet_is_skipped(conn):
    """§4.5: nothing of an excluded identity is ever invoiced, so credit
    appearing there is not a question about tax. It is also the laundromat
    owner's own wallet, which is where hand-crediting actually happens."""
    a = cliente(conn, "Proprietário", "1", excluded=True)
    s1 = varredura(conn, f"{D3}T05:00:00", [(a, 0, 0)])
    s2 = varredura(conn, f"{D2}T05:00:00", [(a, 20000, 0)])
    assert saldo.analisar(conn, s1, s2) == []


def test_spend_with_no_wash_behind_it_is_reported_separately(conn):
    a = cliente(conn, "Fulano", "1")
    s1 = varredura(conn, f"{D3}T05:00:00", [(a, 5000, 0)])
    s2 = varredura(conn, f"{D2}T05:00:00", [(a, 3210, 0)])
    (achado,) = saldo.analisar(conn, s1, s2)
    assert achado["classificacao"] == saldo.CONSUMO_NAO_EXPLICADO
    assert achado["nao_explicado_cents"] == -1790


def test_a_pix_wash_is_not_netted_as_wallet_consumption(conn):
    """Only Private Label rows come out of the balance. Netting a Pix wash here
    would invent a residual the size of the wash on a wallet nothing happened
    to."""
    a = cliente(conn, "Fulano", "1", email="fulano@ex.com")
    conn.execute(
        "INSERT INTO transactions (dedup_key, system, id_transacao, day, paid_at, "
        "amount_cents, payment_brand, wallet_user_email, raw) "
        "VALUES ('p', 'vendtef', 2, '2026-08-13', '2026-08-13T12:00:00', 1790, "
        "'Pix', 'fulano@ex.com', '{}')")
    s1 = varredura(conn, f"{D3}T05:00:00", [(a, 0, 0)])
    s2 = varredura(conn, f"{D2}T05:00:00", [(a, 0, 0)])
    assert saldo.analisar(conn, s1, s2) == []


def test_an_ambiguous_account_name_does_not_net_someone_elses_wallet(conn):
    """Two people share a name, so `find_client` refuses to pick one (§4.4.3).
    The recharge nets out of nobody — which flags a wallet, and flagging is
    always allowed. Crediting it to the wrong person would have hidden a real
    residual on one wallet and invented one on the other."""
    a = cliente(conn, "Maria", "1", cpf="52998224725")
    cliente(conn, "Maria", "2", cpf="11144477735")
    s1 = varredura(conn, f"{D3}T05:00:00", [(a, 0, 0)])
    recarga(conn, "Maria", f"{D3}T19:00:00", 5000, 250)
    s2 = varredura(conn, f"{D2}T05:00:00", [(a, 5000, 250)])
    (achado,) = saldo.analisar(conn, s1, s2)
    assert achado["nao_explicado_cents"] == 5000


def test_a_wallet_wash_is_netted_by_email_not_by_the_absent_id(conn):
    """Regression, found in review before deploy (2026-08-14).

    VendPago's consumption records carry `usuario_pl_email` and
    `usuario_pl_nome` but no `user_pl` at all: `wallet_user_id` is NULL on
    every one of the 569 transactions on the live box, including all 16 wallet
    washes. Keying consumption on the id therefore netted *nothing* — and that
    does not fail loudly. It turns every wallet wash into a
    `consumo_nao_explicado` alert and silently loses the recharge-masking case,
    which is the capability this module is for. The row here is shaped like a
    real one: an email, and no id.
    """
    a = cliente(conn, "Fulano", "1", email="fulano@ex.com")
    s1 = varredura(conn, f"{D3}T05:00:00", [(a, 5000, 0)])
    lavagem(conn, f"{D3}T12:00:00", email="fulano@ex.com")
    s2 = varredura(conn, f"{D2}T05:00:00", [(a, 3210, 0)])
    assert saldo.analisar(conn, s1, s2) == []


def test_a_wallet_wash_falls_back_to_an_unambiguous_account_name(conn):
    """Last resort, and only when the name belongs to one person — the same
    binding recharges already use (§4.4.3), on the same premise: the wash's
    `usuario_pl_nome` IS the wallet account's display name."""
    a = cliente(conn, "Fulano", "1")
    s1 = varredura(conn, f"{D3}T05:00:00", [(a, 5000, 0)])
    lavagem(conn, f"{D3}T12:00:00", nome="Fulano")
    s2 = varredura(conn, f"{D2}T05:00:00", [(a, 3210, 0)])
    assert saldo.analisar(conn, s1, s2) == []


def test_a_wash_on_a_shared_name_is_not_netted_off_the_wrong_wallet(conn):
    """`find_client` refuses a name held by two people, so the wash nets off
    nobody. That leaves a wallet looking unexplained — a flag, which is always
    allowed — instead of subtracting one person's wash from another's balance,
    which would hide a real residual behind an invented one."""
    a = cliente(conn, "Maria", "1", cpf="52998224725")
    cliente(conn, "Maria", "2", cpf="11144477735")
    s1 = varredura(conn, f"{D3}T05:00:00", [(a, 5000, 0)])
    lavagem(conn, f"{D3}T12:00:00", nome="Maria")
    s2 = varredura(conn, f"{D2}T05:00:00", [(a, 3210, 0)])
    (achado,) = saldo.analisar(conn, s1, s2)
    assert achado["classificacao"] == saldo.CONSUMO_NAO_EXPLICADO


def test_the_sweep_clock_orders_against_real_sale_timestamps(conn):
    """Regression, found in the same review.

    Window membership is a string comparison against `paid_at`, which is built
    in `cfg.timezone` and carries an offset (`2026-08-14T11:36:16-03:00`). A
    bare `datetime.now()` follows the *container's* TZ instead — they coincide
    on the box, which sets `TZ=America/Sao_Paulo`, and would sit three hours
    apart on a fleet container that does not. That shifts a band of consumption
    into the neighbouring window, making one side over-flag and the other
    under-flag. Coinciding by deployment config is not being correct.
    """
    from washfiscal.ingest.models import normalize
    carimbo = saldo.agora("America/Sao_Paulo")
    assert carimbo[:19] == carimbo[:19].replace(" ", "T")  # ISO, no space
    assert len(carimbo) > 19, "the sweep clock must carry its offset"
    venda = normalize("vendtef", {"idTransacao": 1, "data": f"{B2}",
                                  "hora": "11:36:16", "preco": "17,90"},
                      "America/Sao_Paulo")
    # The shared YYYY-MM-DDTHH:MM:SS prefix is what decides the comparison, so
    # the offset suffix must not reorder anything.
    assert (venda.paid_at < carimbo) == (venda.paid_at[:19] < carimbo[:19])


# --- the worklist ----------------------------------------------------------

def test_verificar_is_idempotent(conn):
    a = cliente(conn, "Fulano", "1")
    varredura(conn, f"{D3}T05:00:00", [(a, 0, 0)])
    varredura(conn, f"{D2}T05:00:00", [(a, 5000, 250)])
    primeiro = saldo.verificar(conn)
    segundo = saldo.verificar(conn)
    assert (primeiro["novos"], segundo["novos"]) == (1, 0)
    assert len(saldo.alertas(conn)) == 1


def test_a_backfilled_wash_withdraws_its_own_alert(conn):
    """Wallet washes backfill for `poll_days` while recharges never do, so a
    window scored the moment it closed sees less consumption than happened —
    the *under*-flagging direction. Recomputation covers it, and here it also
    has to retract: the wash arrived late and explains the whole movement."""
    a = cliente(conn, "Fulano", "1", email="fulano@ex.com")
    varredura(conn, f"{D3}T05:00:00", [(a, 5000, 0)])
    varredura(conn, f"{D2}T05:00:00", [(a, 3210, 0)])
    assert saldo.verificar(conn)["novos"] == 1
    lavagem(conn, f"{D3}T12:00:00", email="fulano@ex.com")
    saldo.verificar(conn)
    assert saldo.alertas(conn) == []


def test_a_resolved_alert_survives_recomputation(conn):
    """It records what a human did. Recomputing the arithmetic must never erase
    that, or the same question comes back every cycle forever."""
    a = cliente(conn, "Fulano", "1", email="fulano@ex.com")
    varredura(conn, f"{D3}T05:00:00", [(a, 5000, 0)])
    varredura(conn, f"{D2}T05:00:00", [(a, 3210, 0)])
    saldo.verificar(conn)
    (alerta,) = saldo.alertas(conn)
    assert saldo.resolver(conn, alerta["id"], "crédito manual do proprietário")
    lavagem(conn, f"{D3}T12:00:00", email="fulano@ex.com")
    saldo.verificar(conn)
    assert saldo.alertas(conn) == []                    # no longer open
    assert len(saldo.alertas(conn, abertos=False)) == 1  # still recorded


def test_resolving_requires_saying_what_was_done(conn):
    a = cliente(conn, "Fulano", "1")
    varredura(conn, f"{D3}T05:00:00", [(a, 0, 0)])
    varredura(conn, f"{D2}T05:00:00", [(a, 5000, 250)])
    saldo.verificar(conn)
    (alerta,) = saldo.alertas(conn)
    with pytest.raises(ValueError):
        saldo.resolver(conn, alerta["id"], "   ")


def test_resolving_twice_is_refused(conn):
    a = cliente(conn, "Fulano", "1")
    varredura(conn, f"{D3}T05:00:00", [(a, 0, 0)])
    varredura(conn, f"{D2}T05:00:00", [(a, 5000, 250)])
    saldo.verificar(conn)
    (alerta,) = saldo.alertas(conn)
    assert saldo.resolver(conn, alerta["id"], "emitida à mão nº 612")
    assert not saldo.resolver(conn, alerta["id"], "de novo")


def test_health_distinguishes_quiet_from_blind(conn):
    """Zero findings from a detector that stopped sweeping reads exactly like
    zero from a healthy one — the confusion this module exists to end, so it
    must not reproduce it in its own health signal."""
    assert saldo.health(conn)["ultima_varredura"] is None
    a = cliente(conn, "Fulano", "1")
    varredura(conn, f"{D2}T05:00:00", [(a, 0, 0)])
    saude = saldo.health(conn)
    assert saude["ultima_varredura"] == f"{D2}T05:00:00"
    assert saude["ok"] and saude["carteiras_lidas"] == 1


# --- and the half that matters: it must NOT emit ---------------------------

def test_detecting_a_missed_recharge_emits_nothing(conn):
    """The must-NOT case. A residual is a question for a human, and the
    difference between asking it and answering it is the difference between
    this module and a bug that declares money on a guess."""
    a = cliente(conn, "Fulano", "1", cpf="52998224725")
    varredura(conn, f"{D3}T05:00:00", [(a, 0, 0)])
    varredura(conn, f"{D2}T05:00:00", [(a, 20000, 3000)])
    saldo.verificar(conn)
    assert saldo.alertas(conn)  # it did detect it
    for tabela in ("invoices", "dps_sequence", "recharge_events", "transactions"):
        assert conn.execute(f"SELECT COUNT(*) FROM {tabela}").fetchone()[0] == 0


def test_resolving_an_alert_emits_nothing_either(conn):
    """The remedy records what the operator did at the Emissor Nacional. It is
    not a shortcut to doing it for them, and must never become one."""
    a = cliente(conn, "Fulano", "1")
    varredura(conn, f"{D3}T05:00:00", [(a, 0, 0)])
    varredura(conn, f"{D2}T05:00:00", [(a, 5000, 250)])
    saldo.verificar(conn)
    (alerta,) = saldo.alertas(conn)
    saldo.resolver(conn, alerta["id"], "emitida à mão nº 612")
    assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM dps_sequence").fetchone()[0] == 0


def test_the_module_holds_no_emission_path(conn):
    """Structural, not behavioural, and deliberately so: the tests above prove
    today's code does not emit, this one is aimed at the change that would make
    it. `saldo.py` may not reach the emitter, the DPS sequence or the invoice
    table at all — if a future edit needs one of them, it needs this test
    deleted first, and that is the conversation to have (§4.6c)."""
    corpo = codigo_sem_texto(saldo.__file__)
    for proibido in ("Emitter", "emit_recharge", "next_dps_number",
                     "INSERT INTO invoices", "dps_sequence"):
        assert proibido not in corpo, f"saldo.py must not reach {proibido}"


# --- tier 2: the portal's own extrato ----------------------------------------
#
# The tier-2 tests below are written against a dict, not a mock: `explicar`
# takes its fetcher as an argument precisely so a test can describe a portal
# rather than patch one. The must-NOT cases are the point of this block — an
# automatic dismissal is the one thing in this module that can make money stop
# being reported, so every way of NOT dismissing has a test.

CREDITO_MANUAL = "Adição manual de saldo"


def extrato(*entradas) -> dict:
    """A portal statement, shaped exactly as the live one measured 2026-08-15."""
    return {"usuario": {"upid": 762, "nome": "Marcos Teixeira"},
            "historico": list(entradas)}


def credito(cents: int, quando: str, por: str = "Ricardo Almeida Neto",
            descricao: str = CREDITO_MANUAL, venda=None) -> dict:
    return {"valor": cents, "usuario": por, "descricao": descricao,
            "venda": venda, "total_saldo": cents, "data": quando}


@pytest.fixture
def alerta_de_credito(conn):
    """One open `credito_nao_explicado` of R$50 on a wallet with a upid.

    The window brackets 07:36 rather than ending at 05:00, which is not
    cosmetic: the live credit this was built from landed *after* that morning's
    sweep, so it falls in the following window. A fixture that put the credit
    before the closing sweep would have tested a case that cannot happen.
    """
    cid = cliente(conn, "Marcos Teixeira", "762")
    varredura(conn, f"{D1}T05:00:00-03:00", [(cid, 0, 0)])
    varredura(conn, f"{D1}T12:00:00-03:00", [(cid, 5000, 0)])
    saldo.verificar(conn)
    linha = conn.execute("SELECT * FROM alertas_saldo").fetchone()
    assert linha["classificacao"] == saldo.CREDITO_NAO_EXPLICADO
    assert linha["nao_explicado_cents"] == 5000
    return linha


def test_a_hand_added_credit_explains_its_alert(conn, alerta_de_credito):
    r = saldo.explicar(conn, lambda upid, carteira=saldo.VENDTEF: extrato(
        credito(5000, f"{B1} 07:36:02")))
    assert r == {"consultados": 1, "explicados": 1, "sem_upid": 0,
                 "parciais": 0, "sem_credito": 0, "falhas": 0}
    linha = conn.execute("SELECT * FROM alertas_saldo").fetchone()
    assert linha["explicado_em"] is not None
    assert linha["explicado_por"] == "Ricardo Almeida Neto"
    assert "50,00" in linha["explicacao"]
    # …and it is off the worklist without ever having been "resolved".
    assert linha["resolvido_em"] is None
    assert saldo.alertas(conn, abertos=True) == []
    assert saldo.health(conn)["ok"] is True
    assert saldo.health(conn)["explicados"] == 1


def test_a_real_recharge_in_the_extrato_never_explains_anything(
        conn, alerta_de_credito):
    """The must-NOT case. An entry carrying a sale is a recharge — the money
    this module exists to catch — and it must not talk us out of the alert
    even when its amount matches to the cent."""
    r = saldo.explicar(conn, lambda upid, carteira=saldo.VENDTEF: extrato(
        credito(5000, f"{B1} 07:36:02", descricao="Recarga", venda=91234)))
    assert r["explicados"] == 0 and r["sem_credito"] == 1
    assert conn.execute(
        "SELECT explicado_em FROM alertas_saldo").fetchone()["explicado_em"] is None
    assert len(saldo.alertas(conn, abertos=True)) == 1


def test_a_manual_label_carrying_a_sale_is_still_refused(conn, alerta_de_credito):
    """Both discriminators are required, not either: a row labelled as manual
    but carrying a sale is contradictory, and the safe reading of a
    contradiction is the one that keeps the money reported."""
    r = saldo.explicar(conn, lambda upid, carteira=saldo.VENDTEF: extrato(
        credito(5000, f"{B1} 07:36:02", venda=91234)))
    assert r["explicados"] == 0


def test_a_partial_match_leaves_the_alert_open(conn, alerta_de_credito):
    """R$30 of hand-added credit against a R$50 residual means R$20 came from
    somewhere else, and the somewhere else is the part that might be tax."""
    r = saldo.explicar(conn, lambda upid, carteira=saldo.VENDTEF: extrato(
        credito(3000, f"{B1} 07:36:02")))
    assert r["explicados"] == 0 and r["parciais"] == 1
    assert len(saldo.alertas(conn, abertos=True)) == 1


def test_a_credit_outside_the_window_does_not_count(conn, alerta_de_credito):
    """Dated before the window opened: it is already inside `saldo_antes`, so
    counting it would explain the residual twice."""
    r = saldo.explicar(conn, lambda upid, carteira=saldo.VENDTEF: extrato(
        credito(5000, f"{B3} 09:00:00")))
    assert r["explicados"] == 0 and r["sem_credito"] == 1


def test_two_credits_summing_to_the_residual_explain_it(conn, alerta_de_credito):
    r = saldo.explicar(conn, lambda upid, carteira=saldo.VENDTEF: extrato(
        credito(2000, f"{B1} 06:00:00"),
        credito(3000, f"{B1} 08:00:00")))
    assert r["explicados"] == 1


def test_an_unreachable_portal_leaves_the_alert_open(conn, alerta_de_credito):
    """A detector must not break the cycle it rides on, and must not dismiss
    what it failed to check."""
    def morto(upid):
        raise RuntimeError("portal fora do ar")

    r = saldo.explicar(conn, morto)
    assert r == {"consultados": 0, "explicados": 0, "sem_upid": 0,
                 "parciais": 0, "sem_credito": 0, "falhas": 1}
    assert len(saldo.alertas(conn, abertos=True)) == 1


def test_a_recharge_alert_is_never_offered_to_the_portal(conn):
    """`recarga_nao_declarada` means cashback moved, and only a real recharge
    moves cashback. That branch is not up for automatic dismissal at all — the
    fetcher must not even be called for it."""
    cid = cliente(conn, "Alguém", "900")
    varredura(conn, f"{D2}T17:00:00-03:00", [(cid, 0, 0)])
    varredura(conn, f"{D1}T05:00:00-03:00", [(cid, 5000, 250)])
    saldo.verificar(conn)
    assert conn.execute("SELECT classificacao FROM alertas_saldo"
                        ).fetchone()[0] == saldo.RECARGA_NAO_DECLARADA

    chamadas = []

    def registrar(upid):
        chamadas.append(upid)
        return extrato(credito(5000, f"{B1} 07:36:02"))

    r = saldo.explicar(conn, registrar)
    assert chamadas == [], "the recharge branch was sent to the portal"
    assert r["explicados"] == 0
    assert len(saldo.alertas(conn, abertos=True)) == 1


def test_a_wallet_with_no_upid_is_counted_not_dismissed(conn):
    cid = wallet.upsert_client(conn, "Sem Portal", source="stone_pix")
    varredura(conn, f"{D2}T17:00:00-03:00", [(cid, 0, 0)])
    varredura(conn, f"{D1}T05:00:00-03:00", [(cid, 5000, 0)])
    saldo.verificar(conn)
    r = saldo.explicar(conn, lambda upid, carteira=saldo.VENDTEF: extrato())
    assert r["sem_upid"] == 1 and r["explicados"] == 0
    assert len(saldo.alertas(conn, abertos=True)) == 1


def test_a_moved_residual_retracts_its_automatic_explanation(
        conn, alerta_de_credito):
    """The explanation was accepted because the credits matched to the cent. A
    late-arriving wash changes the residual, so the arithmetic behind the
    dismissal no longer holds and the row has to be checked again."""
    saldo.explicar(conn, lambda upid, carteira=saldo.VENDTEF: extrato(credito(5000, f"{B1} 07:36:02")))
    assert conn.execute(
        "SELECT explicado_em FROM alertas_saldo").fetchone()["explicado_em"]

    lavagem(conn, f"{D1}T09:00:00-03:00", cents=1790, chave="tardia",
            nome="Marcos Teixeira")
    saldo.verificar(conn)
    linha = conn.execute("SELECT * FROM alertas_saldo").fetchone()
    assert linha["nao_explicado_cents"] == 6790
    assert linha["explicado_em"] is None, "a stale dismissal survived"
    assert len(saldo.alertas(conn, abertos=True)) == 1


def test_a_humans_resolution_is_never_overwritten(conn, alerta_de_credito):
    """`resolucao` records what a person did. Recomputation may refresh the
    numbers around it, but the automatic path must not touch it."""
    saldo.resolver(conn, alerta_de_credito["id"], "emitida à mão nº 412")
    r = saldo.explicar(conn, lambda upid, carteira=saldo.VENDTEF: extrato(
        credito(5000, f"{B1} 07:36:02")))
    assert r["explicados"] == 0, "an already-resolved alert was re-decided"
    linha = conn.execute("SELECT * FROM alertas_saldo").fetchone()
    assert linha["resolucao"] == "emitida à mão nº 412"
    assert linha["explicado_em"] is None


def test_an_old_database_gains_the_tier2_columns(tmp_path):
    """Schema changes are additive (CONTRACT §8.5): a box database written
    before tier 2 existed must gain the three columns on connect, and end up
    the same shape as one created fresh — or `explicar` would raise on the one
    machine that matters."""
    caminho = tmp_path / "antiga.db"
    # Built by rolling the real schema back one step rather than by hand: the
    # rest of the database has to stay exactly as a box's is, or the migration
    # under test never gets reached.
    antiga = db.connect(caminho)
    antiga.executescript("""
        CREATE TABLE alertas_saldo_v1 (
          id INTEGER PRIMARY KEY,
          client_id INTEGER NOT NULL REFERENCES clients(id),
          janela_inicio TEXT NOT NULL, janela_fim TEXT NOT NULL,
          saldo_antes_cents INTEGER NOT NULL, saldo_depois_cents INTEGER NOT NULL,
          consumo_cents INTEGER NOT NULL, recargas_vistas_cents INTEGER NOT NULL,
          nao_explicado_cents INTEGER NOT NULL,
          cashback_nao_explicado_cents INTEGER NOT NULL,
          classificacao TEXT NOT NULL,
          criado_em TEXT NOT NULL DEFAULT (datetime('now')),
          resolvido_em TEXT, resolucao TEXT);
        DROP TABLE alertas_saldo;
        ALTER TABLE alertas_saldo_v1 RENAME TO alertas_saldo;
    """)
    antiga.commit()
    antiga.close()

    def colunas(conn):
        return [r["name"] for r in conn.execute(
            "PRAGMA table_info(alertas_saldo)")]

    migrada = db.connect(caminho)
    fresca = db.connect(tmp_path / "nova.db")
    assert colunas(migrada) == colunas(fresca)
    assert "explicado_em" in colunas(migrada)
    # Idempotent: a second connect must not try to add them again.
    migrada.close()
    assert colunas(db.connect(caminho)) == colunas(fresca)


def test_the_extrato_url_asks_for_more_than_today():
    """The `/quinze-dias/1` segment is what makes the endpoint answer for more
    than the current day, and dropping it fails silently: `explicar` would find
    no credit and leave every alert older than today open forever. Measured
    2026-08-16 — the bare URL returned an empty historico for a wallet whose
    balance showed the previous day's movements."""
    import inspect

    from washfiscal.ingest.client import VendPagoClient

    fonte = inspect.getsource(VendPagoClient.fetch_extrato)
    corpo = fonte.split('"""')[-1]        # past the docstring, which explains it
    assert "quinze-dias" in corpo, (
        "fetch_extrato is asking the extrato for today only")


# --- tier 1: cashback that paid part of a wash -------------------------------
#
# Built from finding #7 on the box (2026-09-25): balance R$17,30, one R$17,90
# wallet wash, balance to zero, cashback 12,50 → 11,90. Like tier 2, the
# must-NOT cases are the point: this can make a finding stop being reported.

def _cashback_gasto(conn, *, saldo_depois=0, cash_depois=1190, washes=(1790,)):
    cid = cliente(conn, "Marcos Zanon", "619", email="gz@ex.com")
    varredura(conn, f"{D1}T05:00:00-03:00", [(cid, 1730, 1250)])
    for i, cents in enumerate(washes):
        lavagem(conn, f"{D1}T12:2{i}:00-03:00", cents, chave=f"gz{i}",
                email="gz@ex.com")
    varredura(conn, f"{D1}T18:00:00-03:00", [(cid, saldo_depois, cash_depois)])
    saldo.verificar(conn)
    return conn.execute("SELECT * FROM alertas_saldo").fetchone()


def test_cashback_that_paid_part_of_a_wash_explains_its_alert(conn):
    linha = _cashback_gasto(conn)
    assert linha["classificacao"] == saldo.CREDITO_NAO_EXPLICADO
    assert (linha["nao_explicado_cents"], linha["cashback_nao_explicado_cents"]) \
        == (60, -60)
    assert saldo.explicar_cashback(conn) == 1
    linha = conn.execute("SELECT * FROM alertas_saldo").fetchone()
    assert linha["explicado_em"] is not None and "0,60" in linha["explicacao"]
    assert linha["explicado_por"] is None
    assert linha["resolvido_em"] is None, "a machine answer recorded as a human's"
    assert saldo.alertas(conn, abertos=True) == []
    assert saldo.health(conn)["ok"] is True
    assert saldo.health(conn)["explicados"] == 1
    assert saldo.explicar_cashback(conn) == 0, "explained twice"


def test_a_credit_with_flat_cashback_is_not_explained_by_this(conn):
    """The loud branch stays loud: no cashback moved, so nothing paid a wash."""
    a = cliente(conn, "Fulano", "1")
    varredura(conn, f"{D1}T05:00:00-03:00", [(a, 0, 0)])
    varredura(conn, f"{D1}T18:00:00-03:00", [(a, 5000, 0)])
    saldo.verificar(conn)
    assert saldo.explicar_cashback(conn) == 0
    assert len(saldo.alertas(conn, abertos=True)) == 1


def test_a_cashback_drop_short_of_the_credit_explains_nothing(conn):
    """R$0,60 of credit, R$0,50 of cashback gone: the other ten cents moved
    that balance too, and they are the part that might be tax."""
    linha = _cashback_gasto(conn, cash_depois=1200)
    assert (linha["nao_explicado_cents"], linha["cashback_nao_explicado_cents"]) \
        == (60, -50)
    assert saldo.explicar_cashback(conn) == 0
    assert len(saldo.alertas(conn, abertos=True)) == 1


def test_a_missed_recharge_breaks_the_cancellation(conn):
    """The case this must never hide. Cashback paid R$0,60 of the wash, and a
    R$20,00 recharge below the cashback tier landed unseen: the credit is now
    R$20,60 against a R$0,60 cashback drop."""
    linha = _cashback_gasto(conn, saldo_depois=2000)
    assert linha["nao_explicado_cents"] == 2060
    assert saldo.explicar_cashback(conn) == 0
    assert len(saldo.alertas(conn, abertos=True)) == 1


def test_a_credit_larger_than_the_washes_seen_is_not_cashback(conn):
    """Balance up R$20,00, cashback down R$20,00, and no wash at all: they
    cancel, but cashback can only have paid for consumption we saw."""
    a = cliente(conn, "Fulano", "1")
    varredura(conn, f"{D1}T05:00:00-03:00", [(a, 0, 2000)])
    varredura(conn, f"{D1}T18:00:00-03:00", [(a, 2000, 0)])
    saldo.verificar(conn)
    linha = conn.execute("SELECT * FROM alertas_saldo").fetchone()
    assert (linha["nao_explicado_cents"], linha["cashback_nao_explicado_cents"],
            linha["consumo_cents"]) == (2000, -2000, 0)
    assert saldo.explicar_cashback(conn) == 0
    assert len(saldo.alertas(conn, abertos=True)) == 1


def test_a_payblu_finding_is_never_explained_by_cashback(conn):
    """PayBlu publishes no cashback column, so there is no evidence to read."""
    _cashback_gasto(conn)
    conn.execute("UPDATE alertas_saldo SET carteira = 'payblu'")
    assert saldo.explicar_cashback(conn) == 0


def test_a_resolved_finding_is_not_re_decided_by_cashback(conn):
    linha = _cashback_gasto(conn)
    saldo.resolver(conn, linha["id"], "nada a declarar (operador)")
    assert saldo.explicar_cashback(conn) == 0
    linha = conn.execute("SELECT * FROM alertas_saldo").fetchone()
    assert linha["explicado_em"] is None
    assert linha["resolucao"] == "nada a declarar (operador)"


def test_a_late_wash_retracts_a_cashback_explanation(conn):
    """A second wash backfills into the window: the credit becomes R$18,50
    against the same R$0,60 cashback drop, so the dismissal must not stand."""
    _cashback_gasto(conn)
    assert saldo.explicar_cashback(conn) == 1
    lavagem(conn, f"{D1}T15:00:00-03:00", 1790, chave="tardia", email="gz@ex.com")
    saldo.verificar(conn)
    assert saldo.explicar_cashback(conn) == 0
    linha = conn.execute("SELECT * FROM alertas_saldo").fetchone()
    assert linha["nao_explicado_cents"] == 1850
    assert linha["explicado_em"] is None, "a stale dismissal survived"


def test_a_moved_cashback_residual_alone_retracts_the_explanation(conn):
    """Tier 1 reads the cashback residual, so a refresh that moves only that
    number must reopen the finding as well."""
    linha = _cashback_gasto(conn)
    saldo.explicar_cashback(conn)
    achado = {k: linha[k] for k in linha.keys()}
    achado["cashback_nao_explicado_cents"] = -50
    saldo._gravar_alerta(conn, achado)
    assert conn.execute(
        "SELECT explicado_em FROM alertas_saldo").fetchone()["explicado_em"] is None


def test_the_daemon_phase_runs_tier_1_without_a_portal(conn):
    """`conferir_saldos` runs tier 1 on every new sweep, even with no feed
    configured, and the warning it logs is computed after it."""
    from types import SimpleNamespace

    from washfiscal.core import runner as runner_module

    _cashback_gasto(conn)

    class R:
        cfg = SimpleNamespace(feed_configurado=False)
        _saldo_sweep = None
        conferir_saldos = runner_module.Runner.conferir_saldos

    r = R()
    r.conn = conn
    resultado = r.conferir_saldos()
    assert resultado["cashback"] == 1
    assert saldo.alertas(conn, abertos=True) == []


# --- PayBlu: a second wallet system, scored on its own balances --------------
#
# The bug these pin, measured on the box 2026-08-16: the operator's two PayBlu
# washes were netted against their VENDTEF balance, which is permanently zero,
# and the residual reported R$35,80 of credit that never existed. Nothing could
# have been emitted from it — but §4.6c is explicit that a worklist which cries
# wolf stops being read, and this one had started.

PAYBLU_HTML = """<table>
<tr id="1" data-name="Outro" data-email="outro@ex.com" data-credito="500"></tr>
<tr id="4" data-name="Ricardo Almeida Neto" data-email="dono@ex.com"
    data-cliente="Estoque - LAVANDERIA X - CENTRO" data-quota="10000"
    data-credito="22750" data-exibicao="Cr&eacute;dito(s)"></tr>
</table>"""


def lavagem_payblu(conn, quando: str, cents: int = 1790, chave: str = "p",
                   *, nome: str | None = None, email: str | None = None) -> None:
    """A wash paid from a PayBlu wallet: `system='payblu'`, brand stamped."""
    conn.execute(
        "INSERT INTO transactions (dedup_key, system, id_transacao, day, paid_at, "
        "amount_cents, payment_brand, wallet_user_email, wallet_user_id, "
        "wallet_user_name, raw) "
        "VALUES (?, 'payblu', 0, ?, ?, ?, 'Private Label', ?, NULL, ?, '{}')",
        (chave, quando[:10], quando, cents, email, nome))


def test_the_payblu_listing_is_parsed_by_label_not_by_column(conn):
    """Its columns are email | nome | cliente — nothing like VendTEF's. Read
    positionally, the email lands in `name` and the establishment in the column
    a CPF is looked for."""
    from washfiscal.ingest.clients import fetch_payblu_wallets

    carteiras = fetch_payblu_wallets(_ClienteFalso(PAYBLU_HTML))
    dono = [c for c in carteiras if c.uplid == "4"][0]
    assert dono.email == "dono@ex.com"
    assert dono.nome == "Ricardo Almeida Neto"
    assert dono.saldo_cents == 22750


def test_payblu_consumption_is_not_scored_against_the_vendtef_balance(conn):
    """The regression, stated as arithmetic: a VendTEF wallet flat at zero and
    a PayBlu wash must produce NO finding on the VendTEF series."""
    a = cliente(conn, "Ricardo", "284", email="dono@ex.com")
    s1 = varredura(conn, f"{D1}T05:00:00", [(a, 0, 0)])
    lavagem_payblu(conn, f"{D1}T07:32:36", 1790, "p1",
                   email="dono@ex.com")
    lavagem_payblu(conn, f"{D1}T07:57:26", 1790, "p2",
                   email="dono@ex.com")
    s2 = varredura(conn, f"{D1}T08:44:01", [(a, 0, 0)])

    vendtef = [x for x in saldo.analisar(conn, s1, s2)
               if x.get("carteira") == saldo.VENDTEF]
    assert vendtef == []


def test_a_payblu_wallet_is_scored_against_its_own_balance(conn):
    """And the same washes DO net out correctly once the PayBlu balance is
    observed: 22750 → 19170 is exactly the R$35,80 that was spent."""
    a = cliente(conn, "Ricardo", "284", email="dono@ex.com")
    conn.execute("UPDATE clients SET payblu_uplid = '4' WHERE id = ?", (a,))
    s1 = varredura(conn, f"{D1}T05:00:00", [(a, 0, 0)])
    saldo.registrar_payblu(conn, [("4", 22750)], s1["id"])
    lavagem_payblu(conn, f"{D1}T07:32:36", 1790, "p1",
                   email="dono@ex.com")
    lavagem_payblu(conn, f"{D1}T07:57:26", 1790, "p2",
                   email="dono@ex.com")
    s2 = varredura(conn, f"{D1}T08:44:01", [(a, 0, 0)])
    saldo.registrar_payblu(conn, [("4", 22750 - 3580)], s2["id"])

    assert saldo.analisar(conn, s1, s2) == []


def test_an_unexplained_payblu_credit_is_still_flagged(conn):
    """The detector must not go blind on this series — that was the point of
    sweeping it. Balance up with no recharge and no wash is a question."""
    a = cliente(conn, "Ricardo", "284", email="dono@ex.com")
    conn.execute("UPDATE clients SET payblu_uplid = '4' WHERE id = ?", (a,))
    s1 = varredura(conn, f"{D0}T05:00:00", [(a, 0, 0)])
    saldo.registrar_payblu(conn, [("4", 22750)], s1["id"])
    s2 = varredura(conn, f"{D0}T13:00:00", [(a, 0, 0)])
    saldo.registrar_payblu(conn, [("4", 22850)], s2["id"])

    (achado,) = saldo.analisar(conn, s1, s2)
    assert achado["carteira"] == saldo.PAYBLU
    assert achado["classificacao"] == saldo.CREDITO_NAO_EXPLICADO
    assert achado["nao_explicado_cents"] == 100


def test_an_excluded_client_is_skipped_on_the_payblu_series_too(conn):
    """§4.5 applies to both wallets, or exclusion would depend on which system
    the money moved in."""
    a = cliente(conn, "Dono", "284", email="dono@ex.com", excluded=True)
    conn.execute("UPDATE clients SET payblu_uplid = '4' WHERE id = ?", (a,))
    s1 = varredura(conn, f"{D0}T05:00:00", [(a, 0, 0)])
    saldo.registrar_payblu(conn, [("4", 0)], s1["id"])
    s2 = varredura(conn, f"{D0}T13:00:00", [(a, 0, 0)])
    saldo.registrar_payblu(conn, [("4", 9900)], s2["id"])
    assert saldo.analisar(conn, s1, s2) == []


def test_both_wallets_of_one_person_can_hold_a_finding_at_once(conn):
    """Keyed on the client alone, the second finding would overwrite the first
    and only one of the two questions would ever be asked."""
    a = cliente(conn, "Ricardo", "284", email="dono@ex.com")
    conn.execute("UPDATE clients SET payblu_uplid = '4' WHERE id = ?", (a,))
    s1 = varredura(conn, f"{D0}T05:00:00", [(a, 0, 0)])
    saldo.registrar_payblu(conn, [("4", 0)], s1["id"])
    s2 = varredura(conn, f"{D0}T13:00:00", [(a, 7000, 0)])
    saldo.registrar_payblu(conn, [("4", 100)], s2["id"])

    saldo.verificar(conn)
    linhas = conn.execute(
        "SELECT carteira, nao_explicado_cents FROM alertas_saldo "
        "ORDER BY carteira").fetchall()
    assert [(r["carteira"], r["nao_explicado_cents"]) for r in linhas] == [
        ("payblu", 100), ("vendtef", 7000)]


def test_a_payblu_alert_is_asked_of_payblu_with_the_payblu_id(conn):
    """Crossing the ids is not a near-miss: a VendTEF upid asked of PayBlu
    answers HTTP 500, and a PayBlu uplid asked of VendTEF describes a different
    person's wallet."""
    a = cliente(conn, "Ricardo", "284", email="dono@ex.com")
    conn.execute("UPDATE clients SET payblu_uplid = '4' WHERE id = ?", (a,))
    conn.execute(
        "INSERT INTO alertas_saldo (client_id, carteira, janela_inicio, "
        "janela_fim, saldo_antes_cents, saldo_depois_cents, consumo_cents, "
        "recargas_vistas_cents, nao_explicado_cents, "
        "cashback_nao_explicado_cents, classificacao) "
        f"VALUES (?, 'payblu', '{D0}T05:00:00', '{D0}T23:00:00', "
        "0, 100, 0, 0, 100, 0, ?)", (a, saldo.CREDITO_NAO_EXPLICADO))

    pedidos: list[tuple[str, str]] = []

    def buscar(portal_id, carteira):
        pedidos.append((portal_id, carteira))
        return extrato(credito(100, f"{B0} 12:41:43"))

    r = saldo.explicar(conn, buscar)
    assert pedidos == [("4", "payblu")]
    assert r["explicados"] == 1


def test_the_real_payblu_credit_needs_no_new_parsing(conn):
    """Measured 2026-08-16: PayBlu writes the SAME literal as VendTEF, so
    `creditos_manuais` reads it unchanged. Pinned because the retrieval had to
    be rewritten entirely and it would be easy to assume the payload did too."""
    linha = {"valor": 100, "data": f"{B0} 12:41:43",
             "usuario": "Ricardo Almeida Neto",
             "descricao": "Adição manual de saldo",
             "total_credito": 22850, "venda": None, "cliente": None}
    consumo = {"valor": 1790, "data": f"{B1} 07:32:36",
               "usuario": "Sistema", "descricao": "Consumo",
               "total_credito": 26330, "venda": 681,
               "cliente": "Estoque - LAVANDERIA X - CENTRO"}
    achados = saldo.creditos_manuais(
        [linha, consumo], f"{D0}T00:00:00", f"{D0}T23:59:59")
    assert achados == [{"cents": 100, "quando": f"{B0} 12:41:43",
                        "por": "Ricardo Almeida Neto"}]


def test_a_payblu_wallet_seen_for_the_first_time_is_not_a_credit(conn):
    """The defect the deploy exposed, 2026-08-16: two wallets appeared on the
    first sweep that read them and their whole standing balance was reported as
    credit that had just arrived — R$281,20 of pure noise, on a list whose
    value is that everything on it is a real question.

    Same rule as `registrar_varredura`'s refusal to record an empty read, seen
    from the other side: never let "we had not looked yet" mean "it was zero".
    """
    a = cliente(conn, "Ricardo", "284", email="dono@ex.com")
    conn.execute("UPDATE clients SET payblu_uplid = '4' WHERE id = ?", (a,))
    s1 = varredura(conn, f"{D0}T11:40:55", [(a, 0, 0)])   # no PayBlu read
    s2 = varredura(conn, f"{D0}T13:21:50", [(a, 0, 0)])
    saldo.registrar_payblu(conn, [("4", 22850)], s2["id"])     # first sighting

    assert saldo.analisar(conn, s1, s2) == []


def test_the_window_after_a_first_sighting_is_scored_normally(conn):
    """The guard defers one window, it does not blind the wallet: a credit
    landing after the baseline exists is still caught."""
    a = cliente(conn, "Ricardo", "284", email="dono@ex.com")
    conn.execute("UPDATE clients SET payblu_uplid = '4' WHERE id = ?", (a,))
    s1 = varredura(conn, f"{D0}T11:40:55", [(a, 0, 0)])
    saldo.registrar_payblu(conn, [("4", 22750)], s1["id"])     # baseline
    s2 = varredura(conn, f"{D0}T13:21:50", [(a, 0, 0)])
    saldo.registrar_payblu(conn, [("4", 22850)], s2["id"])     # +R$1,00

    (achado,) = saldo.analisar(conn, s1, s2)
    assert achado["carteira"] == saldo.PAYBLU
    assert achado["nao_explicado_cents"] == 100
