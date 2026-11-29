""""Testar conexão" — the one place this program probes on a human's say-so.

§4.9 says the admin surface never probes, and the reason is specific: the pages
it was written about are refreshed by an operator who is *worried*, which is
exactly when an auto-probing page hammers a service hardest, and a page that
reaches SEFIN on GET can be made to reach SEFIN by anyone who can make the
operator open it.

Neither applies to a button. This module runs only from an explicit POST behind
a live session, once per click, against fixed base URLs, and returns a sentence.
Three properties keep it that way and are the whole reason it is a separate
module:

- **The URLs are constants of this program**, never anything the form can set.
  `PORTAL_BASE_URLS`, `ERP_BASE_URL` and `serpro_base_url`
  (SSH-only, deliberately not on the panel) are the only hosts reachable from
  here. Without that, "test connection" is a request forgery primitive with a
  friendly label.
- **Nothing here writes.** No marker, no database, no file. Testing a
  credential before saving it is the point: the operator finds out it is wrong
  while the old one is still working.
- **Read-only at the far end too.** VendPago logs in and reads nothing; SERPRO
  asks only for a token, never a CPF consultation, because those are billed per
  query and a test button that costs money per click is a test button nobody
  presses twice.

The rate limit is per service and deliberately coarse. It is not protecting us
from the operator; it is protecting the operator's *account* from a page with a
button on it — a VendPago login is a real authentication attempt against a
portal whose lockout policy we do not know.
"""
from __future__ import annotations

import logging
import time
import urllib.error
from dataclasses import dataclass
from datetime import date, timedelta

from ..config import Config

log = logging.getLogger(__name__)

# Per service, per process. Long enough that holding the button down is
# pointless, short enough that fixing a typo and retrying is not a wait.
INTERVALO = 20.0

SERVICOS = ("vendpago", "serpro")


@dataclass(frozen=True)
class Resultado:
    ok: bool
    mensagem: str
    # True when we could not tell — the far end was unreachable, which is not
    # the same as "your credentials are wrong" and must never be reported as
    # if it were. An operator who retypes a correct password because a page
    # told them it was wrong is the failure this flag exists to prevent.
    indeterminado: bool = False
    # The laundromats this login can reach, when the test was able to ask.
    # `/credenciais` renders them as the unit chooser: a tenant picks their
    # shop from their own ERP instead of typing a slug they have never seen.
    unidades: tuple = ()


class Espere(RuntimeError):
    """Too soon since the last test of this service."""


class _Limite:
    def __init__(self) -> None:
        self._ultimo: dict[str, float] = {}

    def checar(self, servico: str, agora: float | None = None) -> None:
        agora = time.monotonic() if agora is None else agora
        anterior = self._ultimo.get(servico)
        if anterior is not None and agora - anterior < INTERVALO:
            faltam = int(INTERVALO - (agora - anterior)) + 1
            raise Espere(f"Aguarde {faltam} segundos para testar de novo.")
        self._ultimo[servico] = agora


def testar(cfg: Config, servico: str, limite: _Limite | None = None
           ) -> Resultado:
    """Probe one service with the credentials in `cfg`. Never raises."""
    if servico not in SERVICOS:
        raise ValueError(f"unknown service {servico!r}")
    if limite is not None:
        limite.checar(servico)
    try:
        return {"vendpago": _vendpago,
                "serpro": _serpro}[servico](cfg)
    except Exception:
        # A test button must not be able to take the panel down. Whatever
        # happened, the operator's next move is the same either way.
        log.exception("Connection test for %s failed unexpectedly", servico)
        return Resultado(False, "Não consegui completar o teste. "
                                "Verifique os logs.", indeterminado=True)


def _vendpago(cfg: Config) -> Resultado:
    from ..ingest import erp
    from ..ingest.erp import AuthError, PortalUnreachable, UnidadeDesconhecida

    if not (cfg.vendpago_username and cfg.vendpago_password):
        return Resultado(False, "Preencha usuário e senha antes de testar.")
    cliente = erp.cliente(cfg)
    try:
        # The ERP half only. `login()` would need a unit, which is precisely
        # what this test exists to find out — asking the tenant to type it
        # first made the button useless on the one visit it is for.
        unidades = cliente.listar_unidades()
    except AuthError as exc:
        # The ERP answers a wrong password with a normal-looking page, so this
        # is what "wrong credentials" actually arrives as: the SSO token is not
        # on the home page we land on.
        log.info("VendPago test rejected: %s", exc)
        return Resultado(False, "Entrei no site da VendPago mas o login não "
                                "foi aceito. Confira usuário e senha.")
    except UnidadeDesconhecida as exc:
        log.warning("VendPago unit list not understood: %s", exc)
        return Resultado(False, "O login funcionou, mas não consegui ler a "
                                "lista de lojas desta conta com segurança. "
                                "Avise quem instalou o sistema antes de "
                                "seguir.", indeterminado=True)
    except PortalUnreachable as exc:
        log.info("VendPago test unreachable: %s", exc)
        return Resultado(False, "Não consegui falar com a VendPago agora. "
                                "Isso não diz nada sobre a sua senha: pode "
                                "ser a rede ou o portal deles.",
                         indeterminado=True)

    escolhida = next((u for u in unidades
                      if u.banco == cfg.banco and (not cfg.oid or u.oid == cfg.oid)),
                     None)
    if cfg.banco and escolhida is None:
        # Fails closed, and this is the guard the whole unit story is for: a
        # deployment pointed at a shop this login cannot reach would ingest
        # nothing, or worse, whatever the ERP falls back to.
        nomes = ", ".join(u.nome for u in unidades)
        return Resultado(False, "O login funcionou, mas a loja configurada "
                                "não está entre as que esta conta acessa "
                                f"({nomes}). Escolha uma das lojas abaixo.",
                         unidades=tuple(unidades))

    if escolhida is None:
        quantas = ("uma loja" if len(unidades) == 1
                   else f"{len(unidades)} lojas")
        return Resultado(True, f"Login aceito. Esta conta acessa {quantas}. "
                               "Escolha abaixo qual delas este sistema vai "
                               "declarar.", unidades=tuple(unidades))

    # A unit is settled, so the portal session is worth proving too — when
    # there is a portal to prove it against. `listar_unidades` above needs
    # none: it speaks to the ERP, which is why the button now works on a
    # deployment that has not been given a feed yet.
    if not cfg.portals:
        return Resultado(True, f"Login aceito, loja {escolhida.nome}. Esta "
                               "instalação está configurada para não ler "
                               "nenhum portal de vendas.",
                         unidades=tuple(unidades))
    try:
        cliente.login()
    except PortalUnreachable as exc:
        log.info("VendPago portal handshake unreachable: %s", exc)
        return Resultado(False, "Entrei na VendPago, mas não consegui abrir a "
                                "sessão do portal agora. Tente de novo em "
                                "alguns minutos.", indeterminado=True,
                         unidades=tuple(unidades))
    portais = ", ".join(cfg.portals)
    return Resultado(True, f"Login aceito e sessão aberta em {portais}, na "
                           f"loja {escolhida.nome}.", unidades=tuple(unidades))


def _serpro(cfg: Config) -> Resultado:
    from ..fiscal.serpro import SerproCpf

    if not (cfg.serpro_key and cfg.serpro_secret):
        return Resultado(False, "Preencha a Consumer Key e o Consumer Secret "
                                "antes de testar.")
    cliente = SerproCpf(cfg.serpro_base_url, cfg.serpro_key, cfg.serpro_secret,
                        timeout=15.0)
    # The token endpoint and nothing else. `nome()` would consult a CPF, and
    # SERPRO bills per consultation — a test button that costs money every
    # click is one nobody presses a second time, including when they should.
    if cliente._access_token() is None:
        return Resultado(False, "O SERPRO não aceitou essas credenciais. "
                                "Confira a Consumer Key e o Consumer Secret "
                                "no portal da API.")
    return Resultado(True, "Credenciais aceitas. Nenhuma consulta de CPF foi "
                           "feita — este teste não é cobrado.")
