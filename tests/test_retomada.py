"""§4.2d: hold sales after a stop and across a month (core/retomada.py).

Every gate here only delays an emission or hands it to the operator, so each
behaviour is tested both ways: held while it should be, emitted once released.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from washfiscal.core import db, ledger, retomada
from washfiscal.core.emission import Emitter
from washfiscal.ingest.models import normalize

from .test_core import TZ, FakeSefin, FakeSerpro, _phase_runner, make_cfg

SP = ZoneInfo(TZ)


def venda(quando: datetime, id_=1, cents=1790):
    local = quando.astimezone(SP)
    rec = {
        "idTransacao": id_, "preco": cents, "produto": "Lavagem",
        "cod_produto": "1 - LAVAR - 1", "data": f"{local:%d/%m/%Y}",
        "hora": f"{local:%H:%M:%S}", "rede": "Stone", "bandeira": "Pix",
        "tipo_cartao": "Pix", "nsu": "", "autorizacao": f"A{id_}",
        "usuario": "Joao Pereira", "usuario_pl_nome": None,
        "usuario_pl_email": None, "cliente": "Estoque",
    }
    return normalize("vendtef", rec, TZ)


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "t.db")


def cfg_(tmp_path, parada=30, virada=False):
    return replace(make_cfg(tmp_path, ambiente="producao"),
                   reter_apos_parada_min=parada, reter_virada_mes=virada)


def runner_(conn, cfg, throwaway_cert):
    em = Emitter(cfg, conn, throwaway_cert, FakeSefin(), serpro=FakeSerpro())
    r = _phase_runner(conn, em)
    r.cfg = cfg
    return r


def notas(conn):
    return conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0]


AGORA = datetime.now(timezone.utc)


# --- the start --------------------------------------------------------------

def test_off_by_default_nothing_is_ever_held(conn, tmp_path):
    cfg = make_cfg(tmp_path, ambiente="producao")
    assert cfg.reter_apos_parada_min == 0 and not cfg.reter_virada_mes
    ledger.record(conn, venda(AGORA - timedelta(hours=1)), excluded=False)
    assert retomada.registrar_inicio(conn, cfg) is None
    assert retomada.retidas(conn, cfg) == []


def test_a_short_restart_is_not_a_stop(conn, tmp_path):
    cfg = cfg_(tmp_path)
    retomada.bater(conn, AGORA - timedelta(minutes=5))
    assert retomada.registrar_inicio(conn, cfg, AGORA) is None


def test_a_night_off_opens_a_retomada(conn, tmp_path):
    cfg = cfg_(tmp_path)
    retomada.bater(conn, AGORA - timedelta(hours=10))
    assert retomada.registrar_inicio(conn, cfg, AGORA) is not None


def test_the_log_says_the_stop_in_local_time(conn, tmp_path, caplog):
    """The daemon log is in local time; the stored values stay UTC. The PC
    went off at 21:42 local and the log said 00:42 (operator, 2026-12-08)."""
    cfg = cfg_(tmp_path)
    agora = datetime(2026, 12, 8, 11, 34, 0, tzinfo=timezone.utc)  # 08:34 local
    retomada.bater(conn, datetime(2026, 12, 8, 0, 42, 0, tzinfo=timezone.utc))
    with caplog.at_level("WARNING", logger=retomada.log.name):
        retomada.registrar_inicio(conn, cfg, agora)
    linha = caplog.records[-1].getMessage()
    assert "parado desde 2026-12-07 21:42:00" in linha
    assert "anteriores a 2026-12-08 08:34:00" in linha
    assert tuple(conn.execute("SELECT parada_desde, retomada_em FROM retomadas"
                              ).fetchone()) == ("2026-12-08 00:42:00",
                                               "2026-12-08 11:34:00")


def test_a_first_start_on_an_empty_database_holds_nothing(conn, tmp_path):
    assert retomada.registrar_inicio(conn, cfg_(tmp_path), AGORA) is None


def test_no_heartbeat_but_money_recorded_fails_closed(conn, tmp_path):
    """An upgrade to a version with the gate: we cannot tell how long it was
    down, so it asks."""
    ledger.record(conn, venda(AGORA - timedelta(hours=1)), excluded=False)
    assert retomada.registrar_inicio(conn, cfg_(tmp_path), AGORA) is not None


# --- emit / must-not-emit -----------------------------------------------------

def test_sales_before_the_restart_are_held_and_later_ones_emit(
        conn, tmp_path, throwaway_cert):
    cfg = cfg_(tmp_path)
    retomada.bater(conn, AGORA - timedelta(hours=10))
    retomada.registrar_inicio(conn, cfg, AGORA)
    ledger.record(conn, venda(AGORA - timedelta(hours=2), 1), excluded=False)
    ledger.record(conn, venda(AGORA + timedelta(seconds=5), 2), excluded=False)
    r = runner_(conn, cfg, throwaway_cert)
    r.emit_pending()
    assert notas(conn) == 1
    emitida = conn.execute("SELECT dedup_key FROM transactions "
                           "WHERE invoice_id IS NOT NULL").fetchone()[0]
    assert emitida == "vendtef:2"
    held = retomada.retidas(conn, cfg)
    assert [h.dedup_key for h in held] == ["vendtef:1"]
    assert held[0].motivo == retomada.APOS_PARADA


def test_released_sales_emit_and_hand_issued_ones_never_do(
        conn, tmp_path, throwaway_cert):
    cfg = cfg_(tmp_path)
    retomada.bater(conn, AGORA - timedelta(hours=10))
    rid = retomada.registrar_inicio(conn, cfg, AGORA)
    ledger.record(conn, venda(AGORA - timedelta(hours=3), 1), excluded=False)
    ledger.record(conn, venda(AGORA - timedelta(hours=2), 2), excluded=False)
    retomada.registrar_decisao(tmp_path, liberar=[rid],
                               emitidas_a_mao=[("transactions", "vendtef:1")],
                               quem="admin")
    assert retomada.aplicar_decisoes(conn, tmp_path) == 1
    r = runner_(conn, cfg, throwaway_cert)
    r.emit_pending()
    linhas = {k: (inv, ad) for k, inv, ad in conn.execute(
        "SELECT dedup_key, invoice_id, adopted FROM transactions")}
    assert linhas["vendtef:1"] == (None, 1)        # by hand: never minted
    assert linhas["vendtef:2"][0] is not None      # released: emitted
    assert retomada.retidas(conn, cfg) == []
    # Hand-issued money is declared money: it leaves the undeclared count.
    assert all(t["dedup_key"] != "vendtef:1"
               for t in ledger.pending_emission(conn))
    quem = conn.execute("SELECT decidido_por FROM retencao_decisoes").fetchone()
    assert quem[0] == "admin"


def test_a_marker_for_a_sale_that_already_has_a_nota_is_refused_whole(
        conn, tmp_path, throwaway_cert):
    cfg = cfg_(tmp_path)
    retomada.bater(conn, AGORA - timedelta(hours=10))
    rid = retomada.registrar_inicio(conn, cfg, AGORA)
    retomada.registrar_decisao(tmp_path, liberar=[rid],
                               emitidas_a_mao=[("transactions", "vendtef:99")],
                               quem="admin")
    assert retomada.aplicar_decisoes(conn, tmp_path) == 0
    # The release in the same marker did not happen either.
    assert retomada.retomadas_abertas(conn)
    assert retomada.recusadas(tmp_path)[0]["resultado"].startswith("Essa venda")


def test_another_months_sale_is_never_emitted_by_the_system(
        conn, tmp_path, throwaway_cert):
    cfg = cfg_(tmp_path, parada=0, virada=True)
    local = AGORA.astimezone(SP)
    mes_passado = (local.replace(day=1) - timedelta(days=1)).replace(hour=12)
    ledger.record(conn, venda(mes_passado, 1), excluded=False)
    ledger.record(conn, venda(AGORA - timedelta(minutes=1), 2), excluded=False)
    r = runner_(conn, cfg, throwaway_cert)
    r.emit_pending()
    assert notas(conn) == 1
    held = retomada.retidas(conn, cfg)
    assert [(h.dedup_key, h.motivo) for h in held] == [
        ("vendtef:1", retomada.VIRADA_MES)]
    # Releasing a retomada does not release it: only "issued by hand" does.
    retomada.registrar_decisao(tmp_path, liberar=[],
                               emitidas_a_mao=[("transactions", "vendtef:1")],
                               quem="admin")
    retomada.aplicar_decisoes(conn, tmp_path)
    r.emit_pending()
    assert notas(conn) == 1
    assert retomada.retidas(conn, cfg) == []


def test_an_unparseable_time_is_held(conn, tmp_path):
    cfg = cfg_(tmp_path)
    retomada.bater(conn, AGORA - timedelta(hours=10))
    retomada.registrar_inicio(conn, cfg, AGORA)
    row = {"day": AGORA.astimezone(SP).strftime("%Y-%m-%d"), "paid_at": None}
    assert retomada.motivo(row, cfg, retomada.retomadas_abertas(conn)) \
        == retomada.APOS_PARADA


def test_an_empty_decision_is_refused_before_anything_is_written(tmp_path):
    with pytest.raises(retomada.DecisaoInvalida):
        retomada.registrar_decisao(tmp_path, liberar=[], emitidas_a_mao=[],
                                   quem="admin")
    assert retomada.pendentes(tmp_path) == 0


class _VP:
    def __init__(self, recs):
        self.recs = recs

    def ensure_authenticated(self):
        pass

    def fetch_recharges(self, portal):
        return self.recs


def test_a_recharge_from_before_the_restart_is_held_then_released(
        conn, tmp_path, throwaway_cert):
    from .test_core import recharge_rec
    cfg = cfg_(tmp_path)
    retomada.bater(conn, AGORA - timedelta(hours=10))
    rid = retomada.registrar_inicio(conn, cfg, AGORA)
    antes = (AGORA - timedelta(hours=1)).astimezone(SP)
    r = runner_(conn, cfg, throwaway_cert)
    r.vendpago = _VP([recharge_rec(data=f"{antes:%d/%m/%Y %H:%M:%S}")])
    r._is_excluded = lambda *a: False
    r.recharge_cycle()
    assert notas(conn) == 0
    assert [h.tabela for h in retomada.retidas(conn, cfg)] == ["recharge_events"]
    retomada.registrar_decisao(tmp_path, liberar=[rid], emitidas_a_mao=[],
                               quem="admin")
    retomada.aplicar_decisoes(conn, tmp_path)
    r.recharge_cycle()
    assert notas(conn) == 1


# --- the panel page (§4.9: it writes a marker, never the database) ------------

@pytest.fixture
def painel(tmp_path, monkeypatch):
    import threading

    from washfiscal.admin import audit_view, auth

    from .test_solicitacoes import SECRET, SENHA
    audit_view._cert_cache.clear()
    monkeypatch.setenv("WASHFISCAL_ADMIN_USER", "operador")
    monkeypatch.setenv("WASHFISCAL_ADMIN_PASSWORD_HASH", auth.hash_password(SENHA))
    monkeypatch.setenv("WASHFISCAL_ADMIN_TOTP_SECRET", SECRET)
    cfg = cfg_(tmp_path, virada=True)
    conn = db.connect(cfg.db_path)
    retomada.bater(conn, AGORA - timedelta(hours=10))
    retomada.registrar_inicio(conn, cfg, AGORA)
    ledger.record(conn, venda(AGORA - timedelta(hours=2), 1), excluded=False)
    ledger.record(conn, venda(AGORA - timedelta(hours=1), 2), excluded=False)
    conn.commit()
    conn.close()
    httpd = audit_view.build(cfg, "127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}", cfg
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_the_page_lists_the_held_sales_behind_the_session(painel):
    from .test_admin_auth import get
    from .test_solicitacoes import _token
    base, _ = painel
    _, body, _ = get(base, "/retidas")
    assert 'name="usuario"' in body and "mao[]" not in body
    _, body, _ = get(base, "/retidas",
                     headers={"Cookie": f"wf_admin={_token(base)}"})
    assert body.count('name="mao[]"') == 2
    assert "emitir as não" in body


@pytest.mark.parametrize("ambiente,emite", [("producao", True),
                                            ("homologacao", False),
                                            ("outro", False)])
def test_an_empty_page_promises_emission_only_in_producao(tmp_path, ambiente,
                                                          emite):
    """§4.2c: outside produção nothing is ever transmitted, so "nothing held"
    must not read as "everything is being emitted"."""
    from washfiscal.admin import retidas
    cfg = replace(cfg_(tmp_path), ambiente=ambiente)
    db.connect(cfg.db_path).close()
    body = retidas.render(cfg)
    assert "Nenhuma venda retida" in body
    assert ("está sendo emitido normalmente" in body) is emite
    assert ("não emite nenhuma nota" in body) is not emite


def test_a_decision_needs_both_factors_and_lands_as_a_marker(painel):
    from washfiscal.admin import retidas

    from .test_admin_auth import post
    from .test_solicitacoes import SENHA, _next_code, _token
    base, cfg = painel
    token = _token(base)
    itens, _ = retidas.ler(cfg)
    alvo = next(r for r in itens if r.dedup_key == "vendtef:1")
    campos = {"mao[]": retidas.valor(alvo), "retomada[]": "1",
              "acao": "liberar"}
    status, _, _ = post(base, "/retidas", {**campos, "senha": "errada",
                                           "codigo": "000000"},
                        headers={"Cookie": f"wf_admin={token}"})
    assert status == 401 and retomada.pendentes(cfg.data_dir) == 0
    status, body, _ = post(base, "/retidas",
                           {**campos, "senha": SENHA, "codigo": _next_code()},
                           headers={"Cookie": f"wf_admin={token}"})
    assert status == 200, body
    assert retomada.pendentes(cfg.data_dir) == 1
    conn = db.connect(cfg.db_path)
    retomada.aplicar_decisoes(conn, cfg.data_dir)
    assert [r.dedup_key for r in retomada.retidas(conn, cfg)] == []
    assert conn.execute("SELECT adopted FROM transactions WHERE dedup_key = "
                        "'vendtef:1'").fetchone()[0] == 1


def test_a_forged_sale_id_is_refused(painel):
    from .test_admin_auth import post
    from .test_solicitacoes import SENHA, _next_code, _token
    base, cfg = painel
    status, body, _ = post(base, "/retidas",
                           {"mao[]": "f" * 20, "acao": "mao", "senha": SENHA,
                            "codigo": _next_code()},
                           headers={"Cookie": f"wf_admin={_token(base)}"})
    assert status == 400 and "não está mais retida" in body
    assert retomada.pendentes(cfg.data_dir) == 0
