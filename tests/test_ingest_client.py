"""Exception classification in VendPagoClient.fetch_day.

Network-level failures must surface as PortalUnreachable (retry later,
session kept); auth-shaped responses as SessionExpired (re-login).
"""
import io
import types
import urllib.error

import pytest

from washfiscal.ingest.client import (
    PortalUnreachable,
    SessionExpired,
    VendPagoClient,
)


def make_client() -> VendPagoClient:
    cfg = types.SimpleNamespace(http_timeout=1.0)
    return VendPagoClient(cfg)


def test_network_error_is_portal_unreachable(monkeypatch):
    client = make_client()

    def reset(req):
        raise urllib.error.URLError(ConnectionResetError(104, "Connection reset by peer"))

    monkeypatch.setattr(client, "_open", reset)
    with pytest.raises(PortalUnreachable):
        client.fetch_day("vendtef", "2026-07-09")


def test_http_403_is_session_expired(monkeypatch):
    client = make_client()

    def forbidden(req):
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO())

    monkeypatch.setattr(client, "_open", forbidden)
    with pytest.raises(SessionExpired):
        client.fetch_day("vendtef", "2026-07-09")


def test_html_login_shell_is_session_expired(monkeypatch):
    client = make_client()

    def login_shell(req):
        resp = types.SimpleNamespace(
            headers={"content-type": "text/html; charset=utf-8"},
            read=lambda: b"<html>login</html>",
        )
        return resp

    monkeypatch.setattr(client, "_open", login_shell)
    with pytest.raises(SessionExpired):
        client.fetch_day("vendtef", "2026-07-09")


# --- the unit: `banco` is only half of it -----------------------------------

def _cfg(banco="op_lava_bem", oid="", portals=("vendtef",)):
    return types.SimpleNamespace(
        http_timeout=1.0, banco=banco, oid=oid, portals=portals,
        vendpago_username="u", vendpago_password="p")


def _handshake_urls(cfg, monkeypatch) -> list[str]:
    """Every URL `login` fetches after the ERP half, which is stubbed out."""
    client = VendPagoClient(cfg)
    monkeypatch.setattr(client, "_login_erp", lambda: "deadbeef")
    vistas: list[str] = []
    monkeypatch.setattr(client, "_get", lambda url: vistas.append(url) or b"")
    client.login()
    return vistas


def test_the_oid_is_sent_when_configured(monkeypatch):
    """The link the ERP puts on its own home page carries `/oid/{n}/`, and this
    program omitted it until 2026-08-19. With several units the redirect then
    lands on whichever the session had active, which is how a container polls
    the wrong laundromat and invoices its sales under this tenant's CNPJ."""
    (url,) = _handshake_urls(_cfg(oid="1234"), monkeypatch)
    assert "/banco_redirect/op_lava_bem/oid/1234/client_redirect/" in url


def test_without_an_oid_the_request_is_byte_identical_to_the_old_one(monkeypatch):
    """The must-NOT: adding the field cannot change what an already-installed
    box ingests. An empty `oid` is the previous behaviour preserved, not a
    fallback that happens to look similar."""
    (url,) = _handshake_urls(_cfg(oid=""), monkeypatch)
    assert "/banco_redirect/op_lava_bem/client_redirect/" in url
    assert "/oid/" not in url


def test_every_portal_gets_the_same_unit(monkeypatch):
    urls = _handshake_urls(_cfg(oid="1234", portals=("vendtef", "payblu")),
                           monkeypatch)
    assert len(urls) == 2
    assert all("/banco_redirect/op_lava_bem/oid/1234/" in u for u in urls)


# --- reading the unit list --------------------------------------------------

VIVO = {
    # Exactly what the live ERP returned on 2026-08-19, minus the `user` blob.
    "clienteView": {"banco": "op_lavanderia_x__centro", "idcliente": 3,
                    "idoperador": 1234, "nivel": 3, "oid": 1234,
                    "operador": "LAVANDERIA X - CENTRO"},
    "operadorDefault": {"banco": "op_lavanderia_x__centro", "oid": 1234,
                        "operador": "LAVANDERIA X - CENTRO",
                        "suspenso": False, "weight": 200},
    "quantidade_operadores": 1,
}


def test_the_live_payload_yields_one_unit():
    from washfiscal.ingest.client import _parse_unidades
    (u,) = _parse_unidades(VIVO)
    assert (u.banco, u.oid) == ("op_lavanderia_x__centro", "1234")
    assert u.nome == "LAVANDERIA X - CENTRO"
    assert u.suspensa is False


def test_the_same_unit_twice_is_one_unit():
    """`operadorDefault` and `clienteView` describe the same operator on a
    single-unit login. The pair (banco, oid) is the identity, not the key it
    arrived under."""
    from washfiscal.ingest.client import _parse_unidades
    assert len(_parse_unidades(VIVO)) == 1


def test_a_list_of_operators_is_read():
    from washfiscal.ingest.client import _parse_unidades
    payload = {
        "operadores": [
            {"operador": "LAVA BEM CENTRO", "oid": 11, "banco": "op_centro"},
            {"operador": "LAVA BEM NORTE", "oid": 12, "banco": "op_norte",
             "suspenso": True},
        ],
        "quantidade_operadores": 2,
    }
    us = _parse_unidades(payload)
    assert [(u.banco, u.oid) for u in us] == [("op_centro", "11"),
                                              ("op_norte", "12")]
    assert us[1].suspensa is True


def test_a_count_that_disagrees_is_refused_not_guessed():
    """The must-NOT, and the reason the count is read at all. This parser has
    only ever been run against a one-operator login, so a multi-unit shape is
    inferred. Returning a plausible short list to a franchisee with four units
    is how the wrong laundromat gets invoiced."""
    from washfiscal.ingest.client import UnidadeDesconhecida, _parse_unidades
    with pytest.raises(UnidadeDesconhecida, match="Refusing"):
        _parse_unidades(dict(VIVO, quantidade_operadores=4))


def test_an_unrecognisable_payload_is_refused():
    from washfiscal.ingest.client import UnidadeDesconhecida, _parse_unidades
    with pytest.raises(UnidadeDesconhecida):
        _parse_unidades({"algo": "outra coisa"})


def test_a_unit_without_both_halves_is_not_a_unit():
    """`banco` without `oid` is exactly the state this whole change exists to
    stop being treated as sufficient."""
    from washfiscal.ingest.client import UnidadeDesconhecida, _parse_unidades
    with pytest.raises(UnidadeDesconhecida):
        _parse_unidades({"operadores": [{"operador": "X", "banco": "op_x"}],
                         "quantidade_operadores": 1})


def test_the_lister_never_touches_the_credential_blob(monkeypatch):
    """`getSelecionado` also returns an MD5 of the operator's VendPago password
    and their session tokens. Nothing may store, log or return it."""
    import json as _json
    from washfiscal.ingest.client import Unidade

    envelope = dict(VIVO, user={"senha": "77cd4f34470522a4029d49d9f117d767",
                                "chave": "225452ece38741ce95a046",
                                "nomeusuario": "dono"})
    client = VendPagoClient(_cfg())
    monkeypatch.setattr(client, "_login_erp", lambda: "deadbeef")
    monkeypatch.setattr(
        client, "_post",
        lambda url, data=None, xhr=False: io.BytesIO(
            _json.dumps(envelope).encode()))

    us = client.listar_unidades()
    assert us == [Unidade("LAVANDERIA X - CENTRO", "op_lavanderia_x__centro",
                          "1234", False)]
    # The secret is reachable in the response and appears in nothing returned.
    assert "77cd4f34470522a4029d49d9f117d767" not in repr(us)
