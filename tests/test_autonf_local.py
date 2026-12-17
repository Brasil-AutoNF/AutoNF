"""AutoNF Windows (operator 2026-12-16): the optional authenticator, the
production switch scheduled from the panel, and the Muse connection.

All three exist only where `auth.painel_local()` is true. Every rule here is
tested both ways: what the local panel may do, and that the box/VPS panel
still may not.
"""
from __future__ import annotations

import json
import threading
import urllib.parse
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from washfiscal.admin import (acesso, audit_view, auth, inscricao, mcp, muse,
                              pronto, virada)
from washfiscal.core import db

from .test_admin_auth import get, post
from .test_core import make_cfg

TZ = ZoneInfo("America/Sao_Paulo")
SENHA = "senha muito comprida"


@pytest.fixture
def local(monkeypatch):
    monkeypatch.setenv(auth.PAINEL_LOCAL_ENV, "1")


# --- the second factor ----------------------------------------------------------

def test_exige_segundo_fator_follows_the_choice_only_on_the_local_panel(monkeypatch):
    assert auth.exige_segundo_fator("producao") is True
    monkeypatch.setenv(auth.PAINEL_LOCAL_ENV, "1")
    assert auth.exige_segundo_fator("producao") is False
    assert auth.exige_segundo_fator("homologacao") is False
    monkeypatch.setenv(auth.PAINEL_LOCAL_ENV, "0")
    assert auth.exige_segundo_fator("producao") is True


def test_an_enrolled_authenticator_is_still_demanded_on_the_local_panel(local, tmp_path):
    secret = auth.new_totp_secret()
    inscricao.gravar(tmp_path, "dono", auth.hash_password(SENHA), secret)
    creds = auth.Credentials.load(tmp_path)
    assert creds.check("dono", SENHA, "") is None            # blank code
    assert creds.check("dono", SENHA, auth.totp_now(secret)) is not None


def test_the_local_panel_refuses_a_public_bind(local, tmp_path):
    inscricao.gravar(tmp_path, "dono", auth.hash_password(SENHA), None)
    with pytest.raises(SystemExit):
        audit_view.build(make_cfg(tmp_path), "0.0.0.0", 0)


def test_pronto_login_is_green_without_authenticator_only_locally(monkeypatch, tmp_path):
    inscricao.gravar(tmp_path, "dono", auth.hash_password(SENHA), None)
    cfg = make_cfg(tmp_path)
    assert pronto._login(cfg)["ok"] is False
    monkeypatch.setenv(auth.PAINEL_LOCAL_ENV, "1")
    assert pronto._login(cfg)["ok"] is True


def _servidor(tmp_path, cfg=None):
    db.connect(tmp_path / "washfiscal.db").close()
    httpd = audit_view.build(cfg or make_cfg(tmp_path), "127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


def _entrar(base, codigo="") -> dict:
    _, _, resp = post(base, "/entrar", {"usuario": "dono", "senha": SENHA,
                                        "codigo": codigo})
    token = resp.headers["Set-Cookie"].split("=", 1)[1].split(";")[0]
    return {"Cookie": f"wf_admin={token}"}


@pytest.fixture
def painel(local, tmp_path, monkeypatch):
    for var in ("WASHFISCAL_ADMIN_PASSWORD_HASH", "WASHFISCAL_ADMIN_TOTP_SECRET"):
        monkeypatch.delenv(var, raising=False)
    inscricao.gravar(tmp_path, "dono", auth.hash_password(SENHA), None)
    httpd, base = _servidor(tmp_path)
    try:
        yield base
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_turn_the_authenticator_on_then_off(painel, tmp_path):
    cookie = _entrar(painel)
    status, body, _ = get(painel, "/acesso", headers=cookie)
    assert status == 200 and "desligado" in body and "<svg" in body
    secret = auth.new_totp_secret()
    # A wrong first code enrols nothing.
    status, _, _ = post(painel, "/acesso/ligar", {"segredo": secret, "senha": SENHA,
                                                  "codigo_novo": "000000"}, headers=cookie)
    assert status == 400 and not auth.Credentials.load(tmp_path).dois_fatores
    status, body, _ = post(painel, "/acesso/ligar", {
        "segredo": secret, "senha": SENHA, "codigo_novo": auth.totp_now(secret)},
        headers=cookie)
    assert status == 200, body
    creds = auth.Credentials.load(tmp_path)
    assert creds.dois_fatores and creds.user == "dono"
    # A second "ligar" cannot replace it.
    status, _, _ = post(painel, "/acesso/ligar", {
        "segredo": auth.new_totp_secret(), "senha": SENHA, "codigo_novo": "1"},
        headers=cookie)
    assert status == 400 and auth.Credentials.load(tmp_path).totp_secret == secret
    # Off needs the code now: the password alone is refused.
    status, _, _ = post(painel, "/acesso/desligar", {"senha": SENHA}, headers=cookie)
    assert status == 401 and auth.Credentials.load(tmp_path).dois_fatores
    status, _, _ = post(painel, "/acesso/desligar", {
        "senha": SENHA, "codigo": auth.totp_now(secret, at=__import__("time").time() + 30)},
        headers=cookie)
    assert status == 200 and not auth.Credentials.load(tmp_path).dois_fatores
    linhas = (tmp_path / virada.AUDITORIA).read_text().splitlines()
    assert [json.loads(x)["acao"] for x in linhas] == ["autenticador_ligado",
                                                       "autenticador_desligado"]


def test_box_panel_serves_none_of_the_local_pages(tmp_path, monkeypatch):
    monkeypatch.delenv(auth.PAINEL_LOCAL_ENV, raising=False)
    for var in ("WASHFISCAL_ADMIN_PASSWORD_HASH", "WASHFISCAL_ADMIN_TOTP_SECRET"):
        monkeypatch.delenv(var, raising=False)
    inscricao.gravar(tmp_path, "dono", auth.hash_password(SENHA), None)
    httpd, base = _servidor(tmp_path)
    try:
        cookie = _entrar(base)
        for pagina in ("/acesso", "/producao", "/muse"):
            assert get(base, pagina, headers=cookie)[0] == 404
        for acao in audit_view.POSTS_LOCAIS:
            assert post(base, acao, {"senha": SENHA}, headers=cookie)[0] == 404
        assert not (tmp_path / virada.MARKER).exists()
    finally:
        httpd.shutdown()
        httpd.server_close()


# --- the production switch --------------------------------------------------------

def _pronto_verde(monkeypatch, falta=None):
    def checklist(cfg, conn):
        nomes = (*pronto.ITENS_CONFIGURACAO, *pronto.ITENS_OPERACAO, *virada.ITENS_EXIGIDOS)
        itens = {n: {"ok": True, "detalhe": "ok"} for n in nomes}
        if falta:
            itens[falta] = {"ok": False, "detalhe": "vencido"}
        return {"ok": not falta, "itens": itens}
    monkeypatch.setattr(pronto, "checklist", checklist)


def test_proxima_meia_noite_is_local_midnight():
    agora = datetime(2026, 12, 16, 23, 59, tzinfo=TZ)
    assert virada.proxima_meia_noite(agora, TZ) == datetime(2026, 12, 17, tzinfo=TZ)
    # 02:30 UTC on the 17th is still the 16th in São Paulo.
    from datetime import timezone
    agora = datetime(2026, 12, 17, 2, 30, tzinfo=timezone.utc)
    assert virada.proxima_meia_noite(agora, TZ) == datetime(2026, 12, 17, tzinfo=TZ)


def test_schedule_then_takes_effect_at_midnight_and_not_before(local, tmp_path, monkeypatch):
    _pronto_verde(monkeypatch)
    cfg = make_cfg(tmp_path)
    agora = datetime(2026, 12, 16, 15, 0, tzinfo=TZ)
    dados = virada.agendar(cfg, "dono", agora)
    assert dados["emit_since"] == "2026-12-17"
    assert virada.efetiva(tmp_path, cfg.cnpj, agora) is None
    assert virada.efetiva(tmp_path, cfg.cnpj, datetime(2026, 12, 16, 23, 59, 59, tzinfo=TZ)) is None
    assert virada.efetiva(tmp_path, cfg.cnpj, datetime(2026, 12, 17, 0, 0, tzinfo=TZ)) == {
        "WASHFISCAL_AMBIENTE": "producao", "WASHFISCAL_EMIT_SINCE": "2026-12-17"}
    acoes = [json.loads(x)["acao"] for x in (tmp_path / virada.AUDITORIA).read_text().splitlines()]
    assert acoes == ["producao_agendada"]


def test_cancel_before_midnight_only(local, tmp_path, monkeypatch):
    _pronto_verde(monkeypatch)
    cfg = make_cfg(tmp_path)
    virada.agendar(cfg, "dono", datetime(2026, 12, 16, 15, 0, tzinfo=TZ))
    with pytest.raises(virada.ViradaRecusada):
        virada.cancelar(cfg, "dono", datetime(2026, 12, 17, 0, 0, 1, tzinfo=TZ))
    assert virada.ler(tmp_path) is not None
    virada.cancelar(cfg, "dono", datetime(2026, 12, 16, 23, 0, tzinfo=TZ))
    assert virada.ler(tmp_path) is None
    assert virada.efetiva(tmp_path, cfg.cnpj, datetime(2026, 12, 18, tzinfo=TZ)) is None
    assert list(tmp_path.glob("virada-producao.cancelada-*.json"))


@pytest.mark.parametrize("mexer", [
    lambda d: d.update(cnpj="99999999000199"),
    lambda d: d.update(emit_since="2026-01-01"),        # earlier than the switch
    lambda d: d.update(agendada_para="2026-12-17T10:00:00-03:00"),
    lambda d: d.update(versao=2),
    lambda d: d.pop("agendada_para"),
])
def test_a_marker_that_does_not_check_out_switches_nothing(local, tmp_path, monkeypatch, mexer):
    _pronto_verde(monkeypatch)
    cfg = make_cfg(tmp_path)
    dados = virada.agendar(cfg, "dono", datetime(2026, 12, 16, 15, 0, tzinfo=TZ))
    mexer(dados)
    (tmp_path / virada.MARKER).write_text(json.dumps(dados))
    assert virada.efetiva(tmp_path, cfg.cnpj, datetime(2027, 1, 1, tzinfo=TZ)) is None


def test_refused_unless_ready_local_and_in_homologacao(tmp_path, monkeypatch):
    _pronto_verde(monkeypatch)
    cfg = make_cfg(tmp_path)
    assert virada.motivos(cfg)          # box/VPS: never from the panel
    monkeypatch.setenv(auth.PAINEL_LOCAL_ENV, "1")
    assert virada.motivos(cfg) == []
    assert virada.motivos(make_cfg(tmp_path, ambiente="producao"))
    _pronto_verde(monkeypatch, falta="certificado")
    with pytest.raises(virada.ViradaRecusada, match="Certificado A1"):
        virada.agendar(cfg, "dono")
    assert not (tmp_path / virada.MARKER).exists()
    _pronto_verde(monkeypatch)
    from dataclasses import replace
    assert virada.motivos(replace(cfg, policy="off"))


def test_producao_page_needs_the_tick_and_the_password(painel, tmp_path, monkeypatch):
    _pronto_verde(monkeypatch)
    cookie = _entrar(painel)
    status, body, _ = get(painel, "/producao", headers=cookie)
    assert status == 200 and "serão emitidas de verdade na SEFIN Nacional" in body
    assert post(painel, "/producao/agendar", {"senha": "errada", "aceite": "1"},
                headers=cookie)[0] == 401
    assert post(painel, "/producao/agendar", {"senha": SENHA}, headers=cookie)[0] == 400
    assert not (tmp_path / virada.MARKER).exists()
    status, body, _ = post(painel, "/producao/agendar", {"senha": SENHA, "aceite": "1"},
                           headers=cookie)
    assert status == 200 and "Produção agendada para" in body
    assert virada.ler(tmp_path)["agendada_por"] == "dono"
    status, body, _ = get(painel, "/producao", headers=cookie)
    assert "Cancelar a passagem" in body
    status, _, _ = post(painel, "/producao/cancelar", {"senha": SENHA}, headers=cookie)
    assert status == 200 and virada.ler(tmp_path) is None


# --- the Muse connection -----------------------------------------------------------

def test_new_password_or_off_revokes_every_token(tmp_path):
    muse.gravar_conexao(tmp_path, ligar=True, nova=False, quem="dono")
    senha = muse.ler_conexao(tmp_path)["senha"]
    estado = muse.EstadoOAuth(tmp_path)
    t = estado.emitir("c", 1000.0)["access_token"]
    assert estado.token_valido(t, 1001.0)
    muse.gravar_conexao(tmp_path, ligar=True, nova=False, quem="dono")
    assert estado.token_valido(t, 1001.0) and muse.ler_conexao(tmp_path)["senha"] == senha
    muse.gravar_conexao(tmp_path, ligar=True, nova=True, quem="dono")
    assert not estado.token_valido(t, 1001.0)
    assert muse.ler_conexao(tmp_path)["senha"] != senha
    t = estado.emitir("c", 1000.0)["access_token"]
    muse.gravar_conexao(tmp_path, ligar=False, nova=False, quem="dono")
    assert not estado.token_valido(t, 1001.0) and not muse.ligado(tmp_path)


def test_tokens_are_stored_as_hashes_only(tmp_path):
    t = muse.EstadoOAuth(tmp_path).emitir("c", 1000.0)
    texto = (tmp_path / muse.TOKENS).read_text()
    assert t["access_token"] not in texto and t["refresh_token"] not in texto


@pytest.fixture
def servidor_mcp(tmp_path, monkeypatch):
    monkeypatch.delenv(mcp.TOKEN_ENV, raising=False)
    db.connect(tmp_path / "washfiscal.db").close()
    srv = mcp.build(make_cfg(tmp_path), "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


def _json_post(base, caminho, corpo, headers=None):
    import urllib.error
    import urllib.request
    req = urllib.request.Request(base + caminho, data=json.dumps(corpo).encode(),
                                 headers={"Content-Type": "application/json",
                                          **(headers or {})})
    try:
        r = urllib.request.urlopen(req)
        return r.status, json.loads(r.read() or b"null"), r
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null"), e


def test_mcp_without_token_or_connection_answers_503(servidor_mcp):
    assert _json_post(servidor_mcp, "/mcp", {"jsonrpc": "2.0", "id": 1,
                                             "method": "tools/list"})[0] == 503
    assert post(servidor_mcp, "/register", {})[0] == 404


def test_the_whole_oauth_flow_with_pkce(servidor_mcp, tmp_path):
    (tmp_path / muse.TUNEL).write_text(json.dumps({"url": "https://abc.trycloudflare.com"}))
    muse.gravar_conexao(tmp_path, ligar=True, nova=False, quem="dono")
    senha = muse.ler_conexao(tmp_path)["senha"]
    status, _, resp = _json_post(servidor_mcp, "/mcp", {"jsonrpc": "2.0", "id": 1,
                                                        "method": "tools/list"})
    assert status == 401 and "resource_metadata" in resp.headers["WWW-Authenticate"]
    status, meta, _ = get(servidor_mcp, "/.well-known/oauth-protected-resource")
    assert json.loads(meta)["resource"] == "https://abc.trycloudflare.com/mcp"
    # A return address that is not the Muse's (or Claude's) is refused.
    assert _json_post(servidor_mcp, "/register",
                      {"redirect_uris": ["https://evil.example/cb"]})[0] == 400
    retorno = muse.RETORNOS[0]
    status, cliente, _ = _json_post(servidor_mcp, "/register",
                                    {"client_name": "Muse", "redirect_uris": [retorno]})
    assert status == 201
    verificador = "v" * 50
    campos = {"client_id": cliente["client_id"], "redirect_uri": retorno,
              "response_type": "code", "code_challenge": muse.pkce(verificador),
              "code_challenge_method": "S256", "state": "xyz"}
    status, pagina, _ = get(servidor_mcp, "/authorize?" + urllib.parse.urlencode(campos))
    assert status == 200 and "Senha de conexão" in pagina
    assert post(servidor_mcp, "/authorize", {**campos, "senha": "errada"})[0] == 401
    status, _, resp = post(servidor_mcp, "/authorize", {**campos, "senha": senha})
    assert status == 302
    destino = urllib.parse.urlsplit(resp.headers["Location"])
    q = urllib.parse.parse_qs(destino.query)
    assert destino.geturl().startswith(retorno) and q["state"] == ["xyz"]
    # Wrong verifier: refused, and the code is spent.
    assert post(servidor_mcp, "/token", {"grant_type": "authorization_code",
                                         "code": q["code"][0],
                                         "code_verifier": "x" * 50})[0] == 400
    status, _, resp = post(servidor_mcp, "/authorize", {**campos, "senha": senha})
    code = urllib.parse.parse_qs(urllib.parse.urlsplit(resp.headers["Location"]).query)["code"][0]
    status, corpo, _ = post(servidor_mcp, "/token", {"grant_type": "authorization_code",
                                                     "code": code,
                                                     "code_verifier": verificador})
    assert status == 200
    token = json.loads(corpo)["access_token"]
    status, resp_json, _ = _json_post(servidor_mcp, "/mcp", {
        "jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={"Authorization": f"Bearer {token}"})
    assert status == 200 and resp_json["result"]["tools"]
    # A new password disconnects it.
    muse.gravar_conexao(tmp_path, ligar=True, nova=True, quem="dono")
    assert _json_post(servidor_mcp, "/mcp", {"jsonrpc": "2.0", "id": 2,
                                             "method": "tools/list"},
                      headers={"Authorization": f"Bearer {token}"})[0] == 401


def test_muse_page_shows_the_password_before_the_tunnel_and_the_address_after(
        painel, tmp_path):
    cookie = _entrar(painel)
    status, body, _ = get(painel, "/muse", headers=cookie)
    # 0.1.6 test: off, the page already names the address and shows the
    # password, which opens nothing until the connection is on.
    assert status == 200 and "desligada" in body
    assert "endereço do conector" in body and "senha de conexão" in body
    antes = muse.ler_conexao(tmp_path)["senha"]
    assert antes in body and not muse.ligado(tmp_path)
    assert not muse.senha_confere(tmp_path, antes)
    status, body, _ = post(painel, "/muse/ligar", {"senha": SENHA}, headers=cookie)
    assert status == 200 and muse.ligado(tmp_path)
    (tmp_path / muse.TUNEL).write_text(json.dumps({"url": "https://abc.trycloudflare.com"}))
    _, body, _ = get(painel, "/muse", headers=cookie)
    assert "https://abc.trycloudflare.com/mcp" in body
    # Switching on keeps the password the owner already copied.
    assert muse.ler_conexao(tmp_path)["senha"] == antes and antes in body
    assert 'data-copiar="p"' in body
    assert post(painel, "/muse/desligar", {"senha": SENHA}, headers=cookie)[0] == 200
    assert not muse.ligado(tmp_path)


def test_testar_reports_without_raising(tmp_path):
    cfg = make_cfg(tmp_path)
    assert muse.testar(cfg)[0] is False
    (tmp_path / muse.TUNEL).write_text(json.dumps({"url": "https://abc.trycloudflare.com"}))

    class Resp:
        def __init__(self, corpo):
            self.corpo = corpo
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def read(self, n):
            return self.corpo

    certo = lambda url, timeout: Resp(json.dumps(  # noqa: E731
        {"resource": "https://abc.trycloudflare.com/mcp"}).encode())
    assert muse.testar(cfg, certo)[0] is True

    def falha(url, timeout):
        raise OSError("sem rede")
    assert muse.testar(cfg, falha) == (False, "O endereço não respondeu: OSError")


def test_acesso_refuses_off_the_local_panel(tmp_path):
    inscricao.gravar(tmp_path, "dono", auth.hash_password(SENHA), None)
    with pytest.raises(acesso.AcessoRecusado):
        acesso.trocar_segundo_fator(tmp_path, auth.Credentials.load(tmp_path),
                                    auth.new_totp_secret())


def test_the_switch_never_reaches_the_daemon_config_from_the_panel(local, tmp_path, monkeypatch):
    """What the page writes is a request in the data dir, never `.env`."""
    _pronto_verde(monkeypatch)
    virada.agendar(make_cfg(tmp_path), "dono", datetime(2026, 12, 16, 15, 0, tzinfo=TZ))
    assert sorted(p.name for p in tmp_path.iterdir()) == [virada.AUDITORIA, virada.MARKER]
    assert timedelta(0) < datetime.fromisoformat(virada.ler(tmp_path)["agendada_para"]) - \
        datetime(2026, 12, 16, 15, 0, tzinfo=TZ) <= timedelta(hours=9)


def test_local_login_asks_only_the_password(painel):
    status, body, _ = get(painel, "/entrar")
    assert status == 200 and 'name="senha"' in body
    assert 'name="usuario"' not in body and 'name="codigo"' not in body
    status, body, _ = post(painel, "/entrar", {"senha": "errada"})
    assert status == 401 and "Senha ou código inválido." in body
    assert 'name="usuario"' not in body
    _, _, resp = post(painel, "/entrar", {"senha": SENHA})
    assert "wf_admin=" in resp.headers.get("Set-Cookie", "")


def test_login_off_the_local_panel_still_asks_the_user(tmp_path, monkeypatch):
    monkeypatch.delenv(auth.PAINEL_LOCAL_ENV, raising=False)
    for var in ("WASHFISCAL_ADMIN_PASSWORD_HASH", "WASHFISCAL_ADMIN_TOTP_SECRET"):
        monkeypatch.delenv(var, raising=False)
    inscricao.gravar(tmp_path, "dono", auth.hash_password(SENHA), None)
    httpd, base = _servidor(tmp_path)
    try:
        _, body, _ = get(base, "/entrar")
        assert 'name="usuario"' in body
        # Without the user, the password alone opens nothing there.
        _, _, resp = post(base, "/entrar", {"senha": SENHA})
        assert "wf_admin=" not in (resp.headers.get("Set-Cookie") or "")
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_producao_page_shows_the_warning_and_links_what_is_missing(
        painel, monkeypatch):
    _pronto_verde(monkeypatch, falta="aliquota")
    cookie = _entrar(painel)
    status, body, _ = get(painel, "/producao", headers=cookie)
    assert status == 200
    assert "serão emitidas de verdade na SEFIN Nacional" in body
    assert "declaradas duas vezes" in body
    assert '<a href="/aliquota">Alíquota declarada' in body
    assert "aliquota:" not in body
    assert "/producao/agendar" not in body
