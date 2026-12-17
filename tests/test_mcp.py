"""The owner-audit MCP server (§4.9b): what it answers, and what must never
leave this machine through it.

Its answers go to a third party's AI, so the must-NOT cases are the point:
no full CPF/CNPJ, no full name, no full chave, no recharge dedup key (it
carries the client's name), no raw SEFIN text, no other ambiente's money, no
write, and no ledger without the token. Fixtures are invented (§8.2).
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from washfiscal.admin import mcp
from washfiscal.core import db

from .test_core import make_cfg

CPF = "52998224725"          # valid check digits, nobody's
CNPJ = "33311387000156"   # valid check digits, nobody's
NOME = "Mariana Teixeira Albuquerque"


def nota(conn, n, cents, *, ambiente="producao", kind="wash", cpf=None,
         cnpj=None, nome=None, status="emitted", resposta=None,
         created="2026-12-08 13:00:00"):
    chave = f"{n:050d}"
    cur = conn.execute(
        "INSERT INTO invoices (ambiente, serie, n_dps, dps_id, kind, descricao, "
        "total_cents, status, chave_acesso, created_at, tomador_cpf, "
        "tomador_cnpj, tomador_nome, sefin_response) "
        "VALUES (?, '1', ?, ?, ?, 'x', ?, ?, ?, ?, ?, ?, ?, ?)",
        (ambiente, n, f"{ambiente}-{n}", kind, cents, status, chave, created,
         cpf, cnpj, nome, resposta))
    conn.commit()
    return cur.lastrowid, chave


@pytest.fixture
def cfg(tmp_path):
    return make_cfg(tmp_path, ambiente="producao")


@pytest.fixture
def conn(cfg):
    c = db.connect(cfg.data_dir / "washfiscal.db")
    yield c
    c.close()


def call(cfg, nome, **args):
    r = mcp.despachar(cfg, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {"name": nome, "arguments": args}})
    return r["result"]


def texto(resultado) -> str:
    return json.dumps(resultado, ensure_ascii=False)


# --- protocol ------------------------------------------------------------------

def test_initialize_echoes_a_known_version_and_offers_the_latest_otherwise(cfg):
    r = mcp.despachar(cfg, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                            "params": {"protocolVersion": "2025-06-18"}})
    assert r["result"]["protocolVersion"] == "2025-06-18"
    assert "tools" in r["result"]["capabilities"]
    r = mcp.despachar(cfg, {"jsonrpc": "2.0", "id": 2, "method": "initialize",
                            "params": {"protocolVersion": "1999-01-01"}})
    assert r["result"]["protocolVersion"] == mcp.PROTOCOLOS[0]


def test_every_tool_is_declared_read_only(cfg):
    r = mcp.despachar(cfg, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    tools = r["result"]["tools"]
    assert {t["name"] for t in tools} == {"resumo", "pendencias", "buscar_nota",
                                          "extrato", "saude"}
    for t in tools:
        assert t["annotations"]["readOnlyHint"] is True
        assert t["annotations"]["destructiveHint"] is False


def test_notifications_get_no_response_and_unknowns_are_errors(cfg):
    assert mcp.despachar(cfg, {"jsonrpc": "2.0",
                               "method": "notifications/initialized"}) is None
    r = mcp.despachar(cfg, {"jsonrpc": "2.0", "id": 3, "method": "resources/list"})
    assert r["error"]["code"] == -32601
    r = mcp.despachar(cfg, {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                            "params": {"name": "emitir"}})
    assert r["error"]["code"] == -32602


def test_no_database_is_a_readable_refusal(cfg):
    r = call(cfg, "saude")
    assert r["isError"] is True
    assert "banco" in r["content"][0]["text"]


# --- masking: what must never leave --------------------------------------------

def test_search_by_document_finds_the_nota_and_never_returns_the_document(
        cfg, conn):
    nota(conn, 10, 1790, cpf=CPF, nome=NOME)
    nota(conn, 11, 1790)
    r = call(cfg, "buscar_nota", documento="529.982.247-25")
    assert r["isError"] is False
    out = texto(r)
    assert [n["numero"] for n in r["structuredContent"]["notas"]] == [10]
    assert CPF not in out and "529.982" not in out
    assert "Teixeira" not in out and "Albuquerque" not in out
    assert f"{10:050d}" not in out
    tomador = r["structuredContent"]["notas"][0]["tomador"]
    assert tomador["nome"] == "Mariana A."
    assert tomador["documento"].endswith("7-25")
    assert r["structuredContent"]["notas"][0]["chave_final"] == "…00000010"


def test_a_cnpj_tomador_is_masked_too(cfg, conn):
    nota(conn, 12, 5000, cnpj=CNPJ, nome="Lavanderia Exemplo Ltda")
    out = texto(call(cfg, "buscar_nota", numero=12))
    assert CNPJ not in out and "33.311.387" not in out


def test_the_queried_document_is_not_logged(cfg, conn, caplog):
    nota(conn, 10, 1790, cpf=CPF, nome=NOME)
    with caplog.at_level(logging.DEBUG):
        call(cfg, "buscar_nota", documento=CPF)
    assert CPF not in caplog.text


def test_pending_recharges_never_carry_their_dedup_key(cfg, conn):
    dia = mcp._hoje(cfg).isoformat()
    chave = f"{dia}T10:00:00-03:00|totem smart|{NOME}"
    conn.execute(
        "INSERT INTO recharge_events (dedup_key, day, amount_cents, raw, "
        "customer, excluded) VALUES (?, ?, 5000, '{}', ?, 0)",
        (chave, dia, NOME))
    conn.commit()
    r = call(cfg, "pendencias")
    vendas = r["structuredContent"]["sem_nota_ou_com_problema"]["vendas"]
    assert vendas == [{"dia": dia, "tipo": "recarga", "valor": "R$ 50,00",
                       "situacao": "sem nota"}]
    assert "Mariana" not in texto(r) and "totem" not in texto(r)


def test_undeclared_money_is_reported_with_codes_not_sefin_text(cfg, conn):
    resposta = ("{'idDPS': 'DPS" + CPF + "000405', 'erros': [{'Codigo': "
                "'E0008', 'Descricao': 'tomador " + CPF + "'}]}")
    inv, _ = nota(conn, 405, 1790, status="rejected", resposta=resposta)
    dia = mcp._hoje(cfg).isoformat()
    conn.execute(
        "INSERT INTO transactions (dedup_key, system, id_transacao, day, "
        "amount_cents, raw, invoice_id, excluded, adopted, payment_brand) "
        "VALUES ('vendtef:1', 'vendtef', 1, ?, 1790, '{}', ?, 0, 0, 'Pix')",
        (dia, inv))
    conn.commit()
    r = call(cfg, "pendencias")
    nd = r["structuredContent"]["nao_declarado"]
    assert nd["quantidade"] == 1 and nd["valor"] == "R$ 17,90"
    assert nd["notas"][0]["codigos_sefin"] == ["E0008"]
    assert CPF not in texto(r)


# --- ambiente scoping -------------------------------------------------------------

def test_the_other_ambientes_notas_are_invisible(cfg, conn):
    nota(conn, 20, 1790, ambiente="homologacao", cpf=CPF)
    nota(conn, 21, 1790, ambiente="producao")
    r = call(cfg, "buscar_nota", valor="17,90")
    assert [n["numero"] for n in r["structuredContent"]["notas"]] == [21]
    assert r["structuredContent"]["ambiente"] == "producao"
    assert "aviso" not in r["structuredContent"]


def test_homologacao_says_so_on_every_answer(tmp_path):
    cfg = make_cfg(tmp_path)   # homologação
    db.connect(cfg.data_dir / "washfiscal.db").close()
    for nome in ("resumo", "pendencias", "extrato", "saude"):
        assert "sem valor fiscal" in call(cfg, nome)["structuredContent"]["aviso"]


def test_month_money_is_never_one_number(cfg, conn):
    nota(conn, 30, 1790)
    nota(conn, 31, 2000)
    conn.execute("INSERT INTO nota_eventos (ambiente, chave_acesso, tipo, "
                 "registrado_em) VALUES ('producao', ?, 'cancelamento', "
                 "'2026-12-08')", (f"{31:050d}",))
    conn.commit()
    d = call(cfg, "extrato", mes="2026-12")["structuredContent"]["declarado"]
    assert d["autorizadas"] == "R$ 37,90"
    assert d["canceladas"] == "R$ 20,00"
    assert d["liquidas"] == "R$ 17,90"


def test_bad_arguments_are_refusals_the_model_can_read(cfg, conn):
    assert call(cfg, "buscar_nota")["isError"] is True
    assert call(cfg, "buscar_nota", documento="123")["isError"] is True
    assert call(cfg, "resumo", dias=1000)["isError"] is True
    assert call(cfg, "extrato", mes="12/2026")["isError"] is True


# --- read-only ------------------------------------------------------------------

def test_no_tool_changes_the_database(cfg, conn):
    nota(conn, 10, 1790, cpf=CPF, nome=NOME)
    conn.close()
    caminho = cfg.data_dir / "washfiscal.db"
    antes = hashlib.sha256(caminho.read_bytes()).hexdigest()
    for nome, args in (("resumo", {"dias": 90}), ("pendencias", {}),
                       ("buscar_nota", {"documento": CPF}),
                       ("extrato", {}), ("saude", {})):
        assert call(cfg, nome, **args)["isError"] is False, nome
    assert hashlib.sha256(caminho.read_bytes()).hexdigest() == antes


def test_the_module_has_no_write_path():
    fonte = Path(mcp.__file__).read_text()
    for proibido in ("INSERT", "UPDATE ", "DELETE FROM", "solicitacoes",
                     "Emitter", "Runner", "db.connect(", "commit("):
        assert proibido not in fonte, proibido
    assert "mode=ro" in fonte


# --- HTTP and the token -------------------------------------------------------------

@pytest.fixture
def servidor(cfg, monkeypatch):
    def iniciar(token_hash):
        if token_hash is None:
            monkeypatch.delenv(mcp.TOKEN_ENV, raising=False)
        else:
            monkeypatch.setenv(mcp.TOKEN_ENV, token_hash)
        srv = mcp.build(cfg, "127.0.0.1", 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        iniciados.append(srv)
        return f"http://127.0.0.1:{srv.server_address[1]}"
    iniciados: list = []
    yield iniciar
    for srv in iniciados:
        srv.shutdown()
        srv.server_close()


def post(url, corpo, token=None, path=mcp.PATH):
    req = urllib.request.Request(url + path, data=json.dumps(corpo).encode(),
                                 headers={"Content-Type": "application/json"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


PING = {"jsonrpc": "2.0", "id": 1, "method": "ping"}


def test_without_a_configured_token_nothing_is_served(servidor):
    url = servidor(None)
    assert post(url, PING, token="qualquer")[0] == 503


def test_a_wrong_or_missing_token_is_refused(servidor):
    token, linha = mcp.novo_token()
    url = servidor(linha.split("=", 1)[1])
    assert post(url, PING)[0] == 401
    assert post(url, PING, token=token + "x")[0] == 401


def test_the_right_token_gets_the_answer(servidor, conn):
    token, linha = mcp.novo_token()
    assert linha.startswith(mcp.TOKEN_ENV + "=") and token not in linha
    url = servidor(linha.split("=", 1)[1])
    status, corpo = post(url, PING, token=token)
    assert status == 200 and json.loads(corpo)["result"] == {}
    status, corpo = post(url, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                               "params": {"name": "saude", "arguments": {}}},
                         token=token)
    assert status == 200
    assert json.loads(corpo)["result"]["isError"] is False
    assert post(url, {"jsonrpc": "2.0", "method": "notifications/initialized"},
                token=token)[0] == 202
    assert post(url, PING, token=token, path="/outra")[0] == 404
