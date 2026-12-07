"""The onboarding checklist (`docs/onboarding.md` §3).

Two properties carry the whole feature and both are asserted here: that `ok`
is never true while anything is missing — including while nothing is being
emitted — and that a correctly-configured tenant in homologação is reported as
*not live* rather than as *broken*.
"""
from __future__ import annotations

import json
from dataclasses import replace

import pytest

from washfiscal.admin import audit_view, pronto
from washfiscal.core import db

from .test_core import make_cfg


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "washfiscal.db")


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """A deployment with nothing set up: no certificate, no login, no markers.

    `_cert_cache` is cleared because it is module state keyed on an mtime, and
    a previous test's tmp_path can hand this one a stale entry.
    """
    audit_view._cert_cache.clear()
    monkeypatch.delenv("WASHFISCAL_ADMIN_PASSWORD_HASH", raising=False)
    monkeypatch.delenv("WASHFISCAL_ADMIN_TOTP_SECRET", raising=False)
    return make_cfg(tmp_path)


def itens(cfg, conn) -> dict:
    return pronto.checklist(cfg, conn)["itens"]


# --- the conjunction --------------------------------------------------------

def test_a_bare_deployment_is_not_pronto(cfg, conn):
    """Nothing installed and nothing confirmed: every configuration item fails,
    and none of them raises on the file it cannot find.

    `portals` is cleared here because `make_cfg` carries VendPago credentials —
    a bare deployment has no sales feed either, and leaving the fixture's
    credentials in place would make this test assert "every item fails" while
    quietly excusing the one item that did not.
    """
    p = pronto.checklist(replace(cfg, vendpago_username=""), conn)
    assert p["ok"] is False
    assert set(p["itens"]) == set(pronto.ITENS_CONFIGURACAO + pronto.ITENS_OPERACAO)
    assert not any(p["itens"][k]["ok"] for k in pronto.ITENS_CONFIGURACAO)
    assert all(i["detalhe"] for i in p["itens"].values())


def test_ok_is_false_while_nothing_is_being_emitted(cfg, conn, monkeypatch):
    """The must-NOT of this feature.

    Everything a page could plausibly call "configured" is true here — the
    tenant is in produção, past their cutover, with the panel filled in — and
    `POLICY=off` means not one nota has ever been emitted. `ok: true` on that
    state is a tenant believing they declare tax when they do not, which is the
    failure §3 exists to prevent.
    """
    _confirmar_tudo(cfg, conn, monkeypatch)
    vivo = replace(cfg, ambiente="producao", emit_since="2026-07-13",
                   policy="off")
    p = pronto.checklist(vivo, conn)
    assert p["itens"]["cutover"]["ok"] is True
    assert all(p["itens"][k]["ok"] for k in pronto.ITENS_CONFIGURACAO)
    assert p["itens"]["policy"]["ok"] is False
    assert p["ok"] is False

    emitindo = replace(vivo, policy="per_transaction")
    assert pronto.checklist(emitindo, conn)["ok"] is True


# --- homologação is a state, not a defect ------------------------------------

def test_homologacao_is_reported_as_not_yet_live(cfg, conn, monkeypatch):
    """A fully-configured pilot: the six configuration items pass, and the two
    operação items say what is missing without calling it an error."""
    _confirmar_tudo(cfg, conn, monkeypatch)
    p = pronto.checklist(cfg, conn)
    assert all(p["itens"][k]["ok"] for k in pronto.ITENS_CONFIGURACAO)
    assert p["itens"]["cutover"]["ok"] is False
    assert "homologação" in p["itens"]["cutover"]["detalhe"]
    assert p["ok"] is False


def test_homologacao_does_not_promise_a_nota_per_sale(cfg, conn, monkeypatch):
    """§4.2c: `per_transaction` in homologação emits nothing, so the policy line
    must not read "cada venda vira uma nota" on a green item. That sentence is
    how a tenant decides whether they are declaring tax, and next to a `cutover`
    line saying the opposite it is worse than silence.
    """
    _confirmar_tudo(cfg, conn, monkeypatch)
    p = pronto.checklist(replace(cfg, policy="per_transaction"), conn)
    assert p["itens"]["policy"]["ok"] is False
    assert "nada é emitido" in p["itens"]["policy"]["detalhe"]
    assert "cada venda vira uma nota" not in p["itens"]["policy"]["detalhe"]


def test_the_two_sections_are_disjoint_and_cover_every_item(cfg, conn):
    """`cutover` and `policy` are alone in the second section — the split is
    what lets the page render them as pending rather than red."""
    assert set(pronto.ITENS_OPERACAO) == {"cutover", "policy"}
    assert not set(pronto.ITENS_CONFIGURACAO) & set(pronto.ITENS_OPERACAO)


# --- individual items --------------------------------------------------------

def test_ingest_reads_the_row_age_not_its_value(cfg, conn):
    """`last_ingest_ok` is stamped with no value at all (§4.9). Reading the
    `value` column reports "nunca" on a healthy deployment, permanently."""
    assert itens(cfg, conn)["ingest"]["ok"] is False

    db.mark_state(conn, db.INGEST_OK_KEY)
    conn.commit()
    assert conn.execute(
        "SELECT value FROM runtime_state WHERE key = ?",
        (db.INGEST_OK_KEY,)).fetchone()[0] is None      # the trap, made explicit
    item = itens(cfg, conn)["ingest"]
    assert item["ok"] is True
    assert "última coleta" in item["detalhe"]


def test_a_stale_ingest_fails_the_item(cfg, conn):
    conn.execute(
        "INSERT INTO runtime_state (key, value, updated_at) "
        "VALUES (?, NULL, datetime('now', '-3 hours'))", (db.INGEST_OK_KEY,))
    conn.commit()
    item = itens(cfg, conn)["ingest"]
    assert item["ok"] is False
    assert "3 h" in item["detalhe"]


def test_an_unconfirmed_aliquota_is_not_ok_even_when_the_number_is_right(cfg, conn):
    """6,00% from the environment is the right rate that nobody has stood
    behind — the distinction §4.4c exists for."""
    item = itens(cfg, conn)["aliquota"]
    assert item["ok"] is False
    assert "6,00%" in item["detalhe"]
    assert "veio da instalação" in item["detalhe"]


def test_a_zero_aliquota_is_called_out_as_isento(cfg, conn):
    """Produção nº 1–18 disclosed 0,00% and nothing else looked wrong."""
    item = itens(replace(cfg, aliquota_sn="0.00"), conn)["aliquota"]
    assert item["ok"] is False
    assert "isento" in item["detalhe"]


def test_a_confirmed_aliquota_passes(cfg, conn):
    from washfiscal.admin import aliquota
    aliquota.confirmar(cfg, "6,00", "teste")
    item = itens(cfg, conn)["aliquota"]
    assert item["ok"] is True
    assert "marcador" in item["detalhe"]


def test_a_stored_field_that_no_longer_validates_is_named(cfg, conn):
    """The one degradation invisible from every other angle: the panel still
    displays what it saved while the deployment runs on the environment's
    value (`Grupo.aplicar`)."""
    from washfiscal import perfil
    perfil.FISCAL.gravar(cfg.data_dir, _fiscal_valores(), "teste", cfg.ambiente)
    caminho = cfg.data_dir / perfil.FISCAL.marker
    dados = json.loads(caminho.read_text(encoding="utf-8"))
    dados["campos"]["cod_trib_nacional"] = "nao-e-um-codigo"
    caminho.write_text(json.dumps(dados))

    item = itens(cfg, conn)["fiscal"]
    assert item["ok"] is False
    assert "Código de tributação nacional" in item["detalhe"]


def test_the_login_item_needs_both_factors(cfg, conn, monkeypatch):
    """Half a login is not a login (§4.9) — one factor must not read as ok."""
    monkeypatch.setenv("WASHFISCAL_ADMIN_PASSWORD_HASH", "scrypt$x$y$z")
    assert itens(cfg, conn)["login"]["ok"] is False
    monkeypatch.setenv("WASHFISCAL_ADMIN_TOTP_SECRET", "A" * 32)
    assert itens(cfg, conn)["login"]["ok"] is True


def test_producao_without_a_cutover_fails(cfg, conn):
    item = itens(replace(cfg, ambiente="producao", emit_since=None),
                 conn)["cutover"]
    assert item["ok"] is False
    assert "EMIT_SINCE" in item["detalhe"]


def test_the_checklist_never_probes(cfg, conn, monkeypatch):
    """§4.9: the page reads state. A checklist that opened a socket would do it
    on every refresh, from the one operator most likely to be refreshing."""
    import socket

    def refuse(*a, **k):
        raise AssertionError("pronto.checklist opened a socket")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    pronto.checklist(cfg, conn)


def test_a_broken_database_fails_one_item_not_the_page(cfg, conn):
    """Never raises: this is the page a tenant opens *because* something is
    wrong, so a bad read must not hide the seven items that were fine."""
    conn.close()
    p = pronto.checklist(cfg, conn)
    assert p["itens"]["ingest"]["ok"] is False
    # Unaffected by the database: this item reads the config and nothing else.
    # It is not `ok` on this fixture because the ambiente is homologação
    # (§4.2c) — also a config fact, and equally out of a dead connection's reach.
    assert "por transação" in p["itens"]["policy"]["detalhe"]


def test_a_damaged_marker_falls_back_instead_of_raising(cfg, conn):
    """`_grupo` has no `except` of its own: `perfil` catches everything and
    falls back to the environment, so a corrupted file surfaces as "not
    confirmed in the panel". The handler that used to sit here could never
    fire, and its message claimed the tenant had confirmed nothing.

    Asserted rather than assumed, because removing it moved the never-raises
    promise onto `perfil` — if that ever stops being true, this fails here.
    """
    from washfiscal import perfil

    perfil.FISCAL.gravar(cfg.data_dir, _fiscal_valores(), "teste", cfg.ambiente)
    marcador = next(cfg.data_dir.glob("*fiscal*.json"))
    marcador.write_bytes(b"{isto nao e json")

    it = pronto.checklist(cfg, conn)["itens"]
    assert it["fiscal"]["ok"] is False
    assert "ninguém conferiu nesta página" in it["fiscal"]["detalhe"]


def test_no_database_at_all_fails_one_item_not_the_page(cfg):
    """The fresh-container case: the daemon has not run, so there is no file to
    open. `audit-serve` starts before it (run.sh), so this is the state the
    checklist is opened in — and it must still report the other seven."""
    p = pronto.checklist(cfg, None)
    assert p["itens"]["ingest"]["ok"] is False
    assert "ainda não houve nenhuma coleta" in p["itens"]["ingest"]["detalhe"]
    assert "por transação" in p["itens"]["policy"]["detalhe"]


# --- written for the tenant, so it has to read like Portuguese ---------------

def test_one_missing_step_says_falta_not_faltam(cfg, conn, monkeypatch):
    """One item left is the commonest state of this page and the last thing a
    tenant reads before finishing."""
    _confirmar_tudo(cfg, conn, monkeypatch)
    monkeypatch.setattr(audit_view, "cert_details",
                        lambda _cfg: {"days": None, "titular": "",
                                      "expira": ""})
    html = audit_view.render_comecar({"pronto": pronto.checklist(cfg, conn)})
    assert "Falta 1 passo " in html
    assert "Faltam 1" not in html


def test_two_missing_steps_still_say_faltam(cfg, conn):
    html = audit_view.render_comecar({"pronto": pronto.checklist(cfg, conn)})
    assert "Faltam " in html
    assert "passos" in html


def test_a_single_day_is_never_rendered_as_dias(cfg, conn, monkeypatch):
    """`_idade` got this right and the other two did not, which put both forms
    on one page."""
    _confirmar_tudo(cfg, conn, monkeypatch)
    monkeypatch.setattr(audit_view, "cert_details",
                        lambda _cfg: {"days": 1, "titular": "TESTE",
                                      "expira": "2026-08-12"})
    monkeypatch.setattr(pronto, "aliquota_estado",
                        lambda _cfg: {"valor": 6.0, "fonte": "marcador",
                                      "dias": 1, "stale": False})
    it = pronto.checklist(cfg, conn)["itens"]
    assert "1 dia restante)" in it["certificado"]["detalhe"]
    assert "confirmada há 1 dia" in it["aliquota"]["detalhe"]
    assert "1 dias" not in it["certificado"]["detalhe"]
    assert "1 dias" not in it["aliquota"]["detalhe"]


# --- the rendered page -------------------------------------------------------

def test_the_page_does_not_render_homologacao_in_red(cfg, conn, monkeypatch):
    """The rule from §3: a correctly-configured tenant that has not gone live
    must not look broken. `falta` is the defect styling; `ainda não` is not."""
    _confirmar_tudo(cfg, conn, monkeypatch)
    html_ = audit_view.render_comecar({"pronto": pronto.checklist(cfg, conn)})
    assert "ainda não" in html_
    assert 'class="pill att">falta' not in html_
    assert "A configuração está completa" in html_


def test_the_page_lists_what_is_missing(cfg, conn):
    html_ = audit_view.render_comecar({"pronto": pronto.checklist(cfg, conn)})
    assert "passos" in html_
    assert 'href="/certificado"' in html_ and 'href="/aliquota"' in html_
    # Set outside the panel — a link that cannot change the thing is worse
    # than none (§4.9 keeps the login and .env off every web form).
    assert "Login do operador" in html_
    assert 'href="/inscrever"' not in html_


def test_the_audit_page_points_at_the_checklist_only_while_it_is_incomplete(
        cfg, conn, monkeypatch):
    d = audit_view.collect(conn, cfg, 7)
    assert "itens pendentes" in audit_view.render(d, logged_in=True)

    _confirmar_tudo(cfg, conn, monkeypatch)
    d = audit_view.collect(conn, cfg, 7)
    corpo = audit_view.render(d, logged_in=True)
    assert "itens pendentes" not in corpo and "item pendente" not in corpo
    # …and the link stays, because the second list still has something to say.
    # Since 0.1.5 it is the menu's (Configuração > Primeiros passos).
    from washfiscal.admin import casca
    assert 'href="/comecar"' in casca.menu("/configuracao", "x")


# --- through a real socket, with no database on disk -------------------------
#
# The render-level tests above all hand `checklist` a live connection, which is
# why the handler could open one outside its `try` and answer a fresh container
# with a dropped connection. These start the server the way `audit-serve` does,
# against a data dir the daemon has never written.

SENHA = "senha muito comprida"
SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"


@pytest.fixture
def server_sem_banco(tmp_path, monkeypatch):
    import threading

    from washfiscal.admin import auth

    from .test_core import make_cfg

    audit_view._cert_cache.clear()
    monkeypatch.setenv("WASHFISCAL_ADMIN_USER", "operador")
    monkeypatch.setenv("WASHFISCAL_ADMIN_PASSWORD_HASH",
                       auth.hash_password(SENHA))
    monkeypatch.setenv("WASHFISCAL_ADMIN_TOTP_SECRET", SECRET)
    cfg = make_cfg(tmp_path)
    assert not cfg.db_path.exists()      # the point of the fixture
    httpd = audit_view.build(cfg, "127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()


def _login(base):
    from washfiscal.admin import auth

    from .test_admin_auth import post
    _, _, resp = post(base, "/entrar",
                      {"usuario": "operador", "senha": SENHA,
                       "codigo": auth.totp_now(SECRET)})
    return resp.headers["Set-Cookie"].split("=", 1)[1].split(";")[0]


def test_the_checklist_answers_before_the_daemon_creates_the_database(
        server_sem_banco):
    """`run.sh` starts `audit-serve` before the daemon, and the daemon is what
    creates `washfiscal.db` — so this is the state a new tenant opens the page
    in, and it used to close the connection without answering at all."""
    from .test_admin_auth import get

    status, body, _ = get(server_sem_banco, "/comecar",
                          token=_login(server_sem_banco))
    assert status == 200
    assert "ainda não houve nenhuma coleta" in body
    assert "Alíquota" in body          # the other items still rendered


def test_the_audit_page_explains_itself_instead_of_dropping_the_connection(
        server_sem_banco):
    """`collect` has nothing to show without the database, but "no answer at
    all" is the one response the operator cannot act on."""
    from .test_admin_auth import get

    status, body, _ = get(server_sem_banco, "/",
                          token=_login(server_sem_banco))
    assert status == 503
    assert "O banco de dados ainda não existe" in body
    assert 'href="/comecar"' in body


# --- helpers -----------------------------------------------------------------

def _fiscal_valores() -> dict[str, str]:
    return {
        "cod_trib_nacional": "141001",
        "cod_nbs": "126019000",
        "cod_municipio_prestacao": "",
        "reg_ap_trib_sn": "1",
        "descricao_servico": "Lavagem em {paid_at}",
        "descricao_recarga": "Credito pre-pago em {date}",
    }


def _portal_valores() -> dict[str, str]:
    return {
        "empresa_nome": "Lavanderia Teste",
        "empresa_razao": "Lavanderia Teste LTDA",
        "empresa_cidade": "Vitória/ES",
    }


def _confirmar_tudo(cfg, conn, monkeypatch) -> None:
    """Every configuration item satisfied — certificate, login, the termo,
    both marker groups, the alíquota and a fresh ingest stamp."""
    from washfiscal import perfil
    from washfiscal.admin import aliquota, termo

    monkeypatch.setenv("WASHFISCAL_ADMIN_PASSWORD_HASH", "scrypt$x$y$z")
    monkeypatch.setenv("WASHFISCAL_ADMIN_TOTP_SECRET", "A" * 32)
    perfil.FISCAL.gravar(cfg.data_dir, _fiscal_valores(), "teste", cfg.ambiente)
    perfil.PORTAL.gravar(cfg.data_dir, _portal_valores(), "teste", cfg.ambiente)
    aliquota.confirmar(cfg, "6,00", "teste")
    termo.registrar(cfg.data_dir, "teste")
    db.mark_state(conn, db.INGEST_OK_KEY)
    conn.commit()
    # The certificate is the one item that is not a marker file: stub the
    # mtime-cached parse rather than minting a .pfx, which is what
    # `test_certificado` is for.
    monkeypatch.setattr(audit_view, "cert_details",
                        lambda _cfg: {"days": 300, "titular": "TESTE",
                                      "expira": "2027-08-05"})


# --- the sales feed, and the guided order -----------------------------------

def test_an_unconnected_sales_feed_is_its_own_item(cfg, conn):
    """The gap this closed: a tenant with no VendPago credentials had NO item
    saying so. `ingest` reported the downstream symptom, no database, which
    reads as a broken daemon rather than as a step nobody has done."""
    item = itens(replace(cfg, vendpago_username="", vendpago_password=""),
                 conn)["feed"]
    assert item["ok"] is False
    assert "sem usuário e senha da VendPago" in item["detalhe"]
    # and it says why it matters, in the tenant's terms
    assert "nada aparece para o cliente" in item["detalhe"]


def test_credentials_without_a_chosen_shop_is_its_own_step(cfg, conn):
    """Half-configured is its own state: the login works and no laundromat has
    been picked, so nothing is read. Saying "sem usuário e senha" there would
    send the tenant to retype credentials that are already right."""
    item = itens(replace(cfg, banco="", oid=""), conn)["feed"]
    assert item["ok"] is False
    assert "falta escolher a lavanderia" in item["detalhe"]


def test_a_connected_feed_names_the_shop_a_human_recognises(cfg, conn):
    """The tenant's own shop name, not the slug: `op_lavanderia_x__centro` is
    not a thing anybody outside this repo has ever seen."""
    item = itens(cfg, conn)["feed"]
    assert item["ok"] is True
    assert cfg.unidade_nome in item["detalhe"]
    assert cfg.vendpago_username in item["detalhe"]


def test_portals_set_but_no_credentials_is_named_separately(cfg, conn):
    """Not reachable at runtime — `Config.from_env` exits at startup on this —
    but the item must not report 'connected' on the strength of the checkbox
    alone if that guard is ever relaxed."""
    item = itens(replace(cfg, vendpago_password=""), conn)["feed"]
    assert item["ok"] is False
    assert "sem usuário e senha" in item["detalhe"]


def test_the_feed_comes_before_the_certificate(cfg, conn):
    """The order is what the page tells a tenant to do next, so it is asserted
    rather than left to a tuple nobody re-reads. The feed is independent of the
    A1 and is the step that makes the deployment show anything at all."""
    ordem = pronto.ITENS_CONFIGURACAO
    assert ordem.index("feed") < ordem.index("certificado")
    assert ordem.index("certificado") < ordem.index("fiscal")   # §4: A1 first
    assert ordem[-1] == "ingest"          # a consequence, not a setting
    assert ordem[0] == "login"            # already done by the time it is read
    # Both settled during enrolment, in that order, so on a self-enrolled
    # deployment the list opens with two items already green.
    assert ordem[1] == "termo"


def test_the_next_step_is_the_first_actionable_unfinished_one(cfg, conn):
    from washfiscal.admin import termo

    itens_ = itens(replace(cfg, vendpago_username=""), conn)
    # `login` fails here and is deliberately NOT the next step: it has no page,
    # so pointing at it would park the tenant with nowhere to go. `termo` is
    # right behind it and *does* have one, so that is where the tenant is sent.
    assert itens_["login"]["ok"] is False
    assert audit_view.proximo_passo(itens_) == "termo"

    termo.registrar(cfg.data_dir, "teste")
    itens_ = itens(replace(cfg, vendpago_username=""), conn)
    assert audit_view.proximo_passo(itens_) == "feed"
    itens_["feed"]["ok"] = True
    assert audit_view.proximo_passo(itens_) == "certificado"


def test_a_password_only_tenant_is_not_parked_on_an_unreachable_step(cfg, conn):
    """The defect this guards: `login` is `ok: false` for a password-only
    deployment — legitimate in homologação — and is set outside the panel. As
    the first item in the order it would have become a permanent next step with
    no link, hiding the sales feed behind it for exactly the tenants told it
    was fine to defer the authenticator."""
    itens_ = itens(cfg, conn)
    assert itens_["login"]["ok"] is False
    assert audit_view.proximo_passo(itens_) != "login"


def test_when_only_unreachable_items_remain_the_page_does_not_claim_completion(
        cfg, conn, monkeypatch):
    """`proximo_passo` returning None must not be read as 'nothing left'."""
    _confirmar_tudo(cfg, conn, monkeypatch)
    monkeypatch.delenv("WASHFISCAL_ADMIN_TOTP_SECRET", raising=False)
    p = pronto.checklist(cfg, conn)
    assert p["itens"]["login"]["ok"] is False
    assert audit_view.proximo_passo(p["itens"]) is None
    html_ = audit_view.render_comecar({"pronto": p})
    assert "configuração está completa" not in html_
    assert "não se resolve por esta página" in html_


def test_a_complete_configuration_has_no_next_step(cfg, conn, monkeypatch):
    _confirmar_tudo(cfg, conn, monkeypatch)
    assert audit_view.proximo_passo(pronto.checklist(cfg, conn)["itens"]) is None


def test_the_page_names_the_next_step_and_links_to_it(cfg, conn):
    """On a phone the list is below the fold, so the banner has to carry it."""
    html_ = audit_view.render_comecar(
        {"pronto": pronto.checklist(replace(cfg, vendpago_username=""), conn)})
    assert "Próximo passo" in html_
    assert "a ordem importa" in html_
    assert 'class="pill next">próximo' in html_
    assert "Resolver agora" in html_
    assert "/credenciais" in html_          # it points at the sales feed


def test_only_one_step_is_marked_next(cfg, conn):
    html_ = audit_view.render_comecar(
        {"pronto": pronto.checklist(replace(cfg, vendpago_username=""), conn)})
    assert html_.count('class="pill next"') == 1


# --- where the first login lands --------------------------------------------

def test_login_goes_to_the_checklist_while_anything_is_unconfigured(
        server_sem_banco):
    """A tenant who has just enrolled used to land on the audit view, which on
    a deployment that has never ingested is empty by construction. The first
    visit is the one where they most needed telling what to do."""
    from washfiscal.admin import auth

    from .test_admin_auth import post

    status, _, resp = post(server_sem_banco, "/entrar",
                           {"usuario": "operador", "senha": SENHA,
                            "codigo": auth.totp_now(SECRET)})
    assert status == 303
    assert resp.headers["Location"] == "/comecar"


def test_login_goes_to_the_ledger_once_the_setup_is_done(
        server_sem_banco, monkeypatch):
    """An established deployment opens the panel to read the ledger, not to be
    walked through a setup it finished months ago."""
    from .test_admin_auth import post

    from washfiscal.admin import auth

    monkeypatch.setattr(
        pronto, "checklist",
        lambda cfg, conn: {"ok": True,
                           "itens": {k: {"ok": True, "detalhe": "ok"}
                                     for k in pronto.ITENS_CONFIGURACAO
                                     + pronto.ITENS_OPERACAO}})
    status, _, resp = post(server_sem_banco, "/entrar",
                           {"usuario": "operador", "senha": SENHA,
                            "codigo": auth.totp_now(SECRET)})
    assert status == 303
    assert resp.headers["Location"] == "/"


# --- what a new tenant is asked to obtain -----------------------------------

def test_only_the_sales_feed_is_marked_necessary(cfg):
    """A new tenant met a flat list of credential fields with nothing saying
    which one has to be filled before anything at all works. Only VendPago
    does: nothing is read, declared or shown to a client without it. SERPRO is
    a paid Receita service most tenants never contract."""
    from washfiscal.admin import credenciais
    obrigatorias = [t for t, obr, *_ in credenciais.SECOES if obr]
    assert obrigatorias == ["VendPago"]

    html_ = credenciais.render(cfg, audit_view.CSS,
                               credenciais.valores_atuais(cfg))
    assert html_.count('class="selo obr">necessário') == 1
    assert html_.count('class="selo opc">opcional') == len(credenciais.SECOES) - 1


# --- the panel must not disagree with itself (pilot, 2026-08-19) ------------

def test_the_feed_item_sees_a_save_the_serving_process_missed(tmp_path, conn):
    """The contradiction this fixes: `/credenciais` said the shop was chosen
    and the checklist, on the same deployment in the same minute, said it was
    still missing.

    The admin server's `Config` is built at startup and never reloaded (the
    trap `aliquota.anterior` documents), so a save at 16:10 on a panel that
    started at 16:05 was invisible to every item that read `Config` directly.
    `_feed` was the only one that did.
    """
    from washfiscal.admin import credenciais

    congelado = replace(make_cfg(tmp_path), banco="", oid="", unidade_nome="",
                        vendpago_username="", vendpago_password="")
    assert itens(congelado, conn)["feed"]["ok"] is False

    credenciais.salvar(make_cfg(tmp_path),
                       {"vendpago_username": "dono",
                        "vendpago_password": "segredo", "banco": "op_aqua",
                        "oid": "1234",
                        "unidade_nome": "LAVANDERIA X - CENTRO"}, "teste")

    item = itens(congelado, conn)["feed"]            # same stale Config
    assert item["ok"] is True
    assert "LAVANDERIA X - CENTRO" in item["detalhe"]


def test_the_checklist_and_the_credentials_page_agree(tmp_path, conn):
    """Stated as the property rather than the mechanism: whatever the page
    reports as configured, the checklist reports as done."""
    from washfiscal.admin import credenciais

    congelado = replace(make_cfg(tmp_path), banco="", oid="", unidade_nome="",
                        vendpago_username="", vendpago_password="")
    credenciais.salvar(make_cfg(tmp_path),
                       {"vendpago_username": "u", "vendpago_password": "p",
                        "banco": "op_x", "oid": "9", "unidade_nome": "LOJA"},
                       "teste")
    pagina = credenciais.render(congelado, "",
                                credenciais.valores_atuais(congelado))
    assert "LOJA" in pagina                          # the page says it is set
    assert itens(congelado, conn)["feed"]["ok"] is True


def test_no_configuration_item_reads_a_frozen_config(tmp_path, conn,
                                                     monkeypatch):
    """The general form. Every tenant-settable item has to answer from disk,
    because the process asking has been running since before the tenant
    touched anything."""
    from washfiscal import perfil
    from washfiscal.admin import aliquota, credenciais, termo

    congelado = replace(make_cfg(tmp_path), banco="", oid="", unidade_nome="",
                        vendpago_username="", vendpago_password="",
                        aliquota_sn="0.00")
    monkeypatch.setattr(audit_view, "cert_details",
                        lambda _cfg: {"days": 300, "titular": "T",
                                      "expira": "2027-08-05"})
    monkeypatch.setenv("WASHFISCAL_ADMIN_PASSWORD_HASH", "scrypt$x$y$z")
    monkeypatch.setenv("WASHFISCAL_ADMIN_TOTP_SECRET", "A" * 32)

    vivo = make_cfg(tmp_path)
    perfil.FISCAL.gravar(tmp_path, _fiscal_valores(), "t", vivo.ambiente)
    perfil.PORTAL.gravar(tmp_path, _portal_valores(), "t", vivo.ambiente)
    aliquota.confirmar(vivo, "6,00", "t")
    termo.registrar(tmp_path, "t")
    credenciais.salvar(vivo, {"vendpago_username": "u",
                              "vendpago_password": "p", "banco": "b",
                              "oid": "1", "unidade_nome": "L"}, "t")
    db.mark_state(conn, db.INGEST_OK_KEY)
    conn.commit()

    p = pronto.checklist(congelado, conn)["itens"]
    ruins = [k for k in pronto.ITENS_CONFIGURACAO if not p[k]["ok"]]
    assert not ruins, {k: p[k]["detalhe"] for k in ruins}


def test_a_single_unit_deployment_without_an_oid_is_not_broken(cfg, conn):
    """The first deployment has run since 2026-07-13 on the banco slug alone,
    which is byte-for-byte the handshake this program made before `oid`
    existed. Requiring it turned a working produção deployment red the moment
    this item shipped there (2026-08-19)."""
    item = itens(replace(cfg, oid=""), conn)["feed"]
    assert item["ok"] is True
    assert "mais de uma lavanderia" in item["detalhe"]


def test_no_shop_at_all_is_still_a_step_not_taken(cfg, conn):
    item = itens(replace(cfg, banco="", oid=""), conn)["feed"]
    assert item["ok"] is False
    assert "falta escolher a lavanderia" in item["detalhe"]
