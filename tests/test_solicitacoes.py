"""Tenant requests: `/identificar`, `/cancelar`, and the daemon that drains them.

Both paths move money or move a name onto a real fiscal document, so every one
of them is tested twice — once for the case that must apply, and once for the
case that must **not**:

- a legal name reaches `clients.nome_legal` only for a document that already
  has a client row, in this ambiente, with a checksum that passes;
- a cancelamento subtracts from the statement only for a chave this
  installation actually emitted.

The refusals are the load-bearing half. A request that cannot be applied must
end up visible to the tenant who made it rather than retried forever or
silently dropped, because the page already told them it was registered.
"""
from __future__ import annotations

import json
from dataclasses import replace

import pytest

from washfiscal.admin import audit_view, solicitar
from washfiscal.core import db, ledger, solicitacoes, wallet

from .test_core import make_cfg
from .test_extrato import nota

CPF = "52998224725"          # checksum-valid
CNPJ = "12345678000195"
CPF_RUIM = "12345678901"     # right length, wrong verifier digits


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "washfiscal.db")


@pytest.fixture
def cfg(tmp_path):
    return replace(make_cfg(tmp_path), ambiente="producao")


def registrar(cfg, **kw):
    campos = {"documento": CPF, "nome_legal": "FULANO DE TAL SOUZA",
              "pedido": "pediu no balcão em 12/08", "quem": "operador"}
    campos.update(kw)
    return solicitacoes.registrar_identificacao(
        cfg.data_dir, cfg.ambiente, **campos)


def estados(cfg) -> dict[str, int]:
    return {e: len(solicitacoes.listar(cfg.data_dir, e))
            for e in (solicitacoes.PENDENTES, solicitacoes.APLICADAS,
                      solicitacoes.RECUSADAS)}


# --- identification: the case that must apply -------------------------------

def test_a_named_client_gets_their_legal_name_on_future_notas(cfg, conn):
    wallet.bind_wallet(conn, CPF, email="j@ex.com", name="Fulano")
    registrar(cfg)
    assert estados(cfg)[solicitacoes.PENDENTES] == 1

    contagem = solicitacoes.aplicar_pendentes(conn, cfg.data_dir, cfg.ambiente)

    assert contagem == {"aplicadas": 1, "recusadas": 0}
    row = conn.execute(
        "SELECT nome_legal, nome_legal_fonte FROM clients WHERE cpf = ?",
        (CPF,)).fetchone()
    assert row["nome_legal"] == "FULANO DE TAL SOUZA"
    # `manual` is the provenance §4.4b reserves for a human reading the Emissor
    # Nacional — never `serpro`, which would claim we resolved it ourselves.
    assert row["nome_legal_fonte"] == "manual"
    assert estados(cfg) == {solicitacoes.PENDENTES: 0,
                            solicitacoes.APLICADAS: 1,
                            solicitacoes.RECUSADAS: 0}


def test_the_newest_request_for_a_document_wins(cfg, conn):
    """How a tenant fixes a name they mistyped, without us defining an edit."""
    wallet.bind_wallet(conn, CPF, email="j@ex.com", name="Fulano")
    registrar(cfg, nome_legal="NOME ERRADO")
    registrar(cfg, nome_legal="NOME CERTO DA RECEITA")

    solicitacoes.aplicar_pendentes(conn, cfg.data_dir, cfg.ambiente)

    assert conn.execute("SELECT nome_legal FROM clients WHERE cpf = ?",
                        (CPF,)).fetchone()[0] == "NOME CERTO DA RECEITA"


# --- identification: the cases that must NOT apply --------------------------

def test_an_unknown_document_is_refused_instead_of_silently_doing_nothing(
        cfg, conn):
    """`set_legal_name` UPDATEs zero rows and says nothing, so without this the
    tenant waits forever for a nota in a name nothing will ever produce."""
    registrar(cfg)                       # no client row for this CPF at all

    contagem = solicitacoes.aplicar_pendentes(conn, cfg.data_dir, cfg.ambiente)

    assert contagem == {"aplicadas": 0, "recusadas": 1}
    recusada, = solicitacoes.listar(cfg.data_dir, solicitacoes.RECUSADAS)
    assert "nenhum cliente cadastrado" in recusada.motivo_recusa
    assert conn.execute("SELECT COUNT(*) FROM clients").fetchone()[0] == 0


def test_a_document_that_fails_its_checksum_is_never_written(cfg):
    """§4.4: a wrong document on an invoice is worse than none — SEFIN
    validates it against the live Receita registry (E0207)."""
    with pytest.raises(solicitacoes.SolicitacaoInvalida) as exc:
        registrar(cfg, documento=CPF_RUIM)
    assert "não é válido" in str(exc.value)
    assert estados(cfg)[solicitacoes.PENDENTES] == 0


def test_identification_without_a_recorded_request_is_refused(cfg):
    """The consent field. On 2026-07-15 the operator reversed a hand-fill of 25
    CPFs because those people were identified without being asked; an empty
    `pedido` is that same act, so it never reaches disk."""
    for vazio in ("", "   ", "x"):
        with pytest.raises(solicitacoes.SolicitacaoInvalida) as exc:
            registrar(cfg, pedido=vazio)
        assert "pediu" in str(exc.value)
    assert estados(cfg)[solicitacoes.PENDENTES] == 0


def test_a_request_from_another_ambiente_is_refused(cfg, conn):
    """A homologação decision must never reach produção data."""
    wallet.bind_wallet(conn, CPF, email="j@ex.com", name="Fulano")
    solicitacoes.registrar_identificacao(
        cfg.data_dir, "homologacao", documento=CPF, nome_legal="NOME TESTE",
        pedido="teste", quem="operador")

    contagem = solicitacoes.aplicar_pendentes(conn, cfg.data_dir, "producao")

    assert contagem == {"aplicadas": 0, "recusadas": 1}
    assert conn.execute("SELECT nome_legal FROM clients WHERE cpf = ?",
                        (CPF,)).fetchone()[0] is None


# --- cancellation: apply, and must-NOT-apply --------------------------------

def test_a_hand_cancelled_nota_is_recorded_against_the_statement(cfg, conn):
    _, chave = nota(conn, 7, 1790, ambiente="producao")
    solicitacoes.registrar_cancelamento(
        cfg.data_dir, "producao", chave=chave, tipo="cancelamento",
        motivo="cliente pediu", quem="operador")

    contagem = solicitacoes.aplicar_pendentes(conn, cfg.data_dir, "producao")

    assert contagem == {"aplicadas": 1, "recusadas": 0}
    evento, = ledger.nota_eventos(conn, "producao")
    assert evento["tipo"] == "cancelamento"
    # Who recorded it survives into the ledger: the panel and the CLI are
    # different acts by different people and the record says which.
    assert evento["registrado_por"] == "painel:operador"


def test_a_chave_we_never_emitted_is_refused(cfg, conn):
    """The money must-NOT. Recording an event for a foreign chave subtracts
    from the statement an amount no nota of ours ever declared."""
    nota(conn, 7, 1790, ambiente="producao")
    solicitacoes.registrar_cancelamento(
        cfg.data_dir, "producao", chave="9" * 50, tipo="cancelamento",
        quem="operador")

    contagem = solicitacoes.aplicar_pendentes(conn, cfg.data_dir, "producao")

    assert contagem == {"aplicadas": 0, "recusadas": 1}
    assert ledger.nota_eventos(conn, "producao") == []
    recusada, = solicitacoes.listar(cfg.data_dir, solicitacoes.RECUSADAS)
    assert "não corresponde a nenhuma nota" in recusada.motivo_recusa


def test_the_panel_never_reclassifies_an_event_it_disagrees_with(cfg, conn):
    """`corrigir=True` stays a deliberate CLI act: the two tipos move different
    money and only a human knows which one happened."""
    _, chave = nota(conn, 7, 1790, ambiente="producao")
    ledger.record_nota_evento(conn, "producao", chave, "cancelamento",
                              registrado_por="cli")
    conn.commit()
    solicitacoes.registrar_cancelamento(
        cfg.data_dir, "producao", chave=chave, tipo="substituicao",
        substituta="8" * 50, quem="operador")

    contagem = solicitacoes.aplicar_pendentes(conn, cfg.data_dir, "producao")

    assert contagem == {"aplicadas": 0, "recusadas": 1}
    evento, = ledger.nota_eventos(conn, "producao")
    assert evento["tipo"] == "cancelamento"          # unchanged


def test_a_substituicao_needs_the_nota_that_replaced_it(cfg):
    with pytest.raises(solicitacoes.SolicitacaoInvalida):
        solicitacoes.registrar_cancelamento(
            cfg.data_dir, "producao", chave="1" * 50, tipo="substituicao",
            quem="operador")


# --- draining is safe to repeat ---------------------------------------------

def test_a_refused_request_is_not_retried_forever(cfg, conn):
    registrar(cfg)
    solicitacoes.aplicar_pendentes(conn, cfg.data_dir, cfg.ambiente)
    antes = estados(cfg)

    solicitacoes.aplicar_pendentes(conn, cfg.data_dir, cfg.ambiente)

    assert estados(cfg) == antes
    assert antes[solicitacoes.RECUSADAS] == 1


def test_a_damaged_marker_is_refused_without_stopping_the_others(cfg, conn):
    wallet.bind_wallet(conn, CPF, email="j@ex.com", name="Fulano")
    registrar(cfg)
    ruim = solicitacoes._dir(cfg.data_dir, solicitacoes.PENDENTES) / \
        "identificacao-00000000000-20260101T000000Z.json"
    ruim.write_bytes(b"{isto nao e json")

    contagem = solicitacoes.aplicar_pendentes(conn, cfg.data_dir, cfg.ambiente)

    assert contagem == {"aplicadas": 1, "recusadas": 1}
    assert conn.execute("SELECT nome_legal FROM clients WHERE cpf = ?",
                        (CPF,)).fetchone()[0] == "FULANO DE TAL SOUZA"


def test_draining_an_empty_data_dir_is_a_no_op(cfg, conn):
    assert solicitacoes.aplicar_pendentes(conn, cfg.data_dir, cfg.ambiente) == \
        {"aplicadas": 0, "recusadas": 0}


def test_the_consent_trail_survives_into_the_applied_marker(cfg, conn):
    """Why these are files and not log lines: the record of *how* the client
    asked has to outlive the request that carried it."""
    wallet.bind_wallet(conn, CPF, email="j@ex.com", name="Fulano")
    registrar(cfg, pedido="pediu no balcão em 12/08, com a esposa")
    solicitacoes.aplicar_pendentes(conn, cfg.data_dir, cfg.ambiente)

    aplicada, = solicitacoes.listar(cfg.data_dir, solicitacoes.APLICADAS)
    dados = json.loads(aplicada.arquivo.read_text(encoding="utf-8"))
    assert dados["pedido"] == "pediu no balcão em 12/08, com a esposa"
    assert dados["confirmado_por"] == "operador"
    assert dados["aplicado_em"]


# --- the pages --------------------------------------------------------------

def test_the_identification_page_never_lists_who_could_be_identified(cfg, conn):
    """§4.4b's worklist is a bulk-fill button as a page. The form starts from
    the document the tenant was asked about and goes no wider."""
    wallet.bind_wallet(conn, CPF, email="j@ex.com", name="Wilson")
    wallet.bind_wallet(conn, CNPJ, email="c@ex.com", name="Obras")

    pagina = solicitar.render_identificar(cfg)

    assert CPF not in pagina
    assert CNPJ not in pagina
    assert "Wilson" not in pagina
    assert "a pedido do cliente" in pagina


def test_the_cancellation_page_says_it_cancels_nothing(cfg):
    """The costliest misreading of that page, answered above the form."""
    pagina = solicitar.render_cancelar(cfg)
    assert "Esta página não cancela nada" in pagina
    assert "Emissor Nacional" in pagina


def test_a_refused_request_is_shown_back_to_whoever_made_it(cfg, conn):
    registrar(cfg)
    solicitacoes.aplicar_pendentes(conn, cfg.data_dir, cfg.ambiente)

    pagina = solicitar.render_identificar(cfg)

    assert "Não foi possível aplicar" in pagina
    assert "nenhum cliente cadastrado" in pagina


# --- through a real socket --------------------------------------------------

SENHA = "senha muito comprida"
SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"


@pytest.fixture
def server(tmp_path, monkeypatch):
    import threading

    from washfiscal.admin import auth

    audit_view._cert_cache.clear()
    monkeypatch.setenv("WASHFISCAL_ADMIN_USER", "operador")
    monkeypatch.setenv("WASHFISCAL_ADMIN_PASSWORD_HASH",
                       auth.hash_password(SENHA))
    monkeypatch.setenv("WASHFISCAL_ADMIN_TOTP_SECRET", SECRET)
    cfg = replace(make_cfg(tmp_path), ambiente="producao")
    db.connect(cfg.db_path).close()
    httpd = audit_view.build(cfg, "127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}", cfg
    finally:
        httpd.shutdown()
        httpd.server_close()


def _token(base):
    from washfiscal.admin import auth

    from .test_admin_auth import post
    _, _, resp = post(base, "/entrar",
                      {"usuario": "operador", "senha": SENHA,
                       "codigo": auth.totp_now(SECRET)})
    return resp.headers["Set-Cookie"].split("=", 1)[1].split(";")[0]


def test_identifying_a_client_needs_both_factors(server):
    """A stolen cookie must not be able to put a stranger's CPF on every future
    nota — the certificate page's reasoning, on a field just as durable."""
    base, cfg = server
    from .test_admin_auth import post

    status, _, _ = post(base, "/identificar",
                        {"documento": CPF, "nome_legal": "FULANO DE TAL",
                         "pedido": "pediu no balcão", "senha": "errada",
                         "codigo": "000000"},
                        headers={"Cookie": f"wf_admin={_token(base)}"})

    assert status == 401
    assert estados(cfg)[solicitacoes.PENDENTES] == 0


def _next_code() -> str:
    """A code from the *next* TOTP step.

    Logging in spends one (§4.9), so replaying it is refused as already used.
    `verify_totp` accepts ±1 step of drift, so the next step's code is both
    valid and unspent — deterministic, where sleeping to a real 30-second
    boundary is slow and still racy.
    """
    import time as _t

    from washfiscal.admin import auth
    return auth.totp_now(SECRET, _t.time() + auth.TOTP_PERIOD)


def test_the_pages_are_behind_the_session(server):
    """`get` follows the 303, so what an anonymous visitor lands on is the
    login form — and, crucially, never the form that names a client."""
    base, _ = server
    from .test_admin_auth import get
    for path in ("/identificar", "/cancelar"):
        _, body, _ = get(base, path)
        assert 'name="usuario"' in body, path
        assert 'name="documento"' not in body, path
        assert 'name="chave"' not in body, path


def test_a_valid_submission_lands_as_a_pending_marker(server):
    base, cfg = server
    from .test_admin_auth import post
    token = _token(base)
    status, body, _ = post(
        base, "/identificar",
        {"documento": "529.982.247-25", "nome_legal": "FULANO DE TAL SOUZA",
         "pedido": "pediu no balcão em 12/08", "senha": SENHA,
         "codigo": _next_code()},
        headers={"Cookie": f"wf_admin={token}"})

    assert status == 200
    assert "Identificação registrada" in body
    pendente, = solicitacoes.listar(cfg.data_dir, solicitacoes.PENDENTES)
    # Punctuation the tenant reads off a document is stripped on the way in.
    assert pendente.dados["documento"] == CPF
