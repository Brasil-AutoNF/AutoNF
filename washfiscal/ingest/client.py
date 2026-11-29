"""HTTP session + authenticated polling of the VendPago portals.

Auth handshake (all confirmed working over plain HTTP, no browser):
  1. GET  {ERP}/auth/login/index                 -> initial PHPSESSID
  2. POST {ERP}/auth/login/index (username/password/login)
  3. GET  {ERP}/                                  -> scrape the *rotating* SSO token
  4. GET  {portal}/token/{TOKEN}/link_redirect/;/banco_redirect/{banco}/oid/{oid}/client_redirect/
                                                  -> mints that portal's PHPSESSID
Then poll:
     POST {portal}/relatoriogeral/relatorioVendasGeral/format/json/dia/{YYYY-MM-DD}
     (header X-Requested-With: XMLHttpRequest) -> JSON envelope with consumos[].

Step 4's `/oid/` half is new on 2026-08-19 and optional; `_oid` explains why
both the presence and the absence matter.

The ERP also exposes its unit list, which is what onboarding picks from:
     POST {ERP}/dd-operadores-clientes/getSelecionado/format/json/
     -> operadorDefault{operador,oid,banco}, quantidade_operadores, and the
        currently selected operador/cliente.
Two siblings on that controller, `setOperador` and `setCliente`, CHANGE which
unit a login has active. Nothing in this program may ever call them: they would
reach across into the tenant's own ERP session and move it.
"""
from __future__ import annotations

import http.cookiejar
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from ..config import ERP_BASE_URL, PORTAL_BASE_URLS, Config

log = logging.getLogger("vendpago.client")

_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
)
_TOKEN_RE = re.compile(r"portal(?:vendtef|payblu)\.com\.br/token/([a-f0-9]+)/")


def _oid(cfg: Config) -> str:
    """The `/oid/{n}` segment of the unit redirect, or nothing.

    **`banco` alone does not identify a unit.** The link the ERP itself puts on
    its home page is

        /banco_redirect/op_lavanderia_x__centro/oid/1234/client_redirect/

    and this program omitted the `/oid/…` half until 2026-08-19. It worked, and
    it worked for the reason that hides the bug: the only login this had ever
    run against owns exactly one operator (`quantidade_operadores: 1`), so the
    ERP falls back to the session's active one and the fallback happens to be
    right. A franchisee with several units has no such luck — the redirect
    would land on whatever their session last had active, which is how a
    container ends up polling a different laundromat and invoicing its sales
    under this tenant's CNPJ.

    Empty is not a fallback, it is *the previous behaviour, preserved on
    purpose*: a deployment configured before this field existed keeps making
    the identical request, so adding the field cannot change what an installed
    box ingests. New tenants get it from onboarding, where it is read off the
    ERP rather than typed.
    """
    return f"/oid/{cfg.oid}" if cfg.oid else ""


@dataclass(frozen=True)
class Unidade:
    """One laundromat as the ERP names it: a human label and the pair that
    addresses it. `oid` is a string because it only ever travels in a URL and
    in a config file, and nothing here does arithmetic on it."""
    nome: str
    banco: str
    oid: str
    suspensa: bool = False


class UnidadeDesconhecida(RuntimeError):
    """The unit payload had a shape this code has not been shown.

    Deliberately fatal rather than best-effort. Guessing here means handing a
    franchisee a list that silently omits units, and the cost of picking the
    wrong one is invoicing another shop's sales under this tenant's CNPJ.
    """


def _parse_unidades(payload: dict) -> list[Unidade]:
    """The four fields we need, out of a response that carries far more.

    `quantidade_operadores` is the cross-check that makes this safe: it says how
    many units the login owns, so a parser that found fewer knows it is looking
    at a shape it does not understand and says so, instead of returning a
    plausible short list.
    """
    def _uma(d: dict) -> Unidade | None:
        banco = str(d.get("banco") or "").strip()
        oid = str(d.get("oid") or "").strip()
        nome = str(d.get("operador") or "").strip()
        if not (banco and oid):
            return None
        return Unidade(nome=nome or banco, banco=banco, oid=oid,
                       suspensa=bool(d.get("suspenso")))

    achadas: dict[tuple[str, str], Unidade] = {}
    # Any list of dicts on the envelope that looks like operators. Named keys
    # first, because that is the shape actually observed.
    candidatos: list = []
    for chave in ("operadores", "operadoresCliente", "listaOperadores"):
        valor = payload.get(chave)
        if isinstance(valor, list):
            candidatos.extend(v for v in valor if isinstance(v, dict))
    for chave in ("operadorDefault", "clienteView"):
        valor = payload.get(chave)
        if isinstance(valor, dict):
            candidatos.append(valor)
    for d in candidatos:
        u = _uma(d)
        if u is not None:
            achadas[(u.banco, u.oid)] = u

    esperadas = payload.get("quantidade_operadores")
    unidades = sorted(achadas.values(), key=lambda u: u.nome.casefold())
    if isinstance(esperadas, int) and esperadas != len(unidades):
        raise UnidadeDesconhecida(
            f"the ERP reports {esperadas} unit(s) for this login and this "
            f"parser recognised {len(unidades)}. Refusing to show a list that "
            "may be missing one: picking the wrong unit means invoicing "
            "another laundromat's sales under this CNPJ."
        )
    if not unidades:
        raise UnidadeDesconhecida(
            "no unit could be read from this login's ERP response")
    return unidades


class AuthError(RuntimeError):
    """Raised when the login handshake fails."""


class SessionExpired(RuntimeError):
    """Raised when a poll response indicates the portal session is no longer valid."""


class PortalUnreachable(RuntimeError):
    """Raised on network-level failures (DNS, connection reset, timeout).

    The session itself may still be valid — callers should retry later
    without re-running the login handshake.
    """


class VendPagoClient:
    def __init__(self, config: Config):
        self._cfg = config
        self._jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._jar)
        )
        self._opener.addheaders = [("User-Agent", _UA)]
        self._authenticated = False

    # -- low-level helpers -------------------------------------------------
    def _open(self, req: urllib.request.Request):
        return self._opener.open(req, timeout=self._cfg.http_timeout)

    def _get(self, url: str) -> bytes:
        return self._open(urllib.request.Request(url)).read()

    def _post(self, url: str, data: dict[str, str] | None = None, xhr: bool = False):
        headers = {"X-Requested-With": "XMLHttpRequest"} if xhr else {}
        body = urllib.parse.urlencode(data).encode() if data is not None else b""
        return self._open(urllib.request.Request(url, data=body, headers=headers))

    # -- auth --------------------------------------------------------------
    def _login_erp(self) -> str:
        """Steps 1-3: authenticate against the ERP and return the SSO token.

        Split out of `login` so the unit lister can reach the ERP **without**
        step 4, which is what selects a unit. At onboarding there is no unit
        chosen yet, so a lister that had to pick one first would be circular.
        """
        cfg = self._cfg
        log.info("Authenticating as %s", cfg.vendpago_username)
        try:
            self._get(f"{ERP_BASE_URL}/auth/login/index")
            self._post(
                f"{ERP_BASE_URL}/auth/login/index",
                {"username": cfg.vendpago_username, "password": cfg.vendpago_password, "login": ""},
            )
            home = self._get(f"{ERP_BASE_URL}/").decode("utf-8", "replace")
        except urllib.error.URLError as exc:
            raise PortalUnreachable(f"login request failed: {exc}") from exc

        match = _TOKEN_RE.search(home)
        if not match:
            raise AuthError(
                "could not scrape SSO token from ERP home — credentials wrong "
                "or portal layout changed"
            )
        return match.group(1)

    def listar_unidades(self) -> list[Unidade]:
        """Every laundromat this login can reach. Read-only, selects nothing.

        Onboarding shows this so a tenant picks their unit from their own ERP
        instead of typing a slug they have never seen (`docs/onboarding.md`).

        **It reads `getSelecionado` and nothing else.** The same controller
        offers `setOperador`/`setCliente`, which would move the tenant's own ERP
        session to a different unit; calling one of those from here would reach
        into somebody's account and change it, so they are never called.

        **Only four fields are taken.** That response also carries a `user`
        object holding an MD5 of the operator's VendPago password plus session
        tokens. Nothing here stores, logs or returns it, and nothing else may
        start doing so — a credential in our log is a credential in a file
        nobody thinks of as holding credentials (§7).

        A shape this does not recognise is **refused, never guessed**: the only
        login it has been observed against owns one operator, so a multi-unit
        payload is inferred rather than measured, and silently returning one
        unit to a franchisee who has four is how the wrong laundromat gets
        invoiced.
        """
        self._login_erp()
        try:
            resp = self._post(
                f"{ERP_BASE_URL}/dd-operadores-clientes/getSelecionado/format/json/",
                {}, xhr=True)
            payload = json.loads(resp.read())
        except urllib.error.URLError as exc:
            raise PortalUnreachable(f"unit list request failed: {exc}") from exc
        except (json.JSONDecodeError, ValueError) as exc:
            raise AuthError(f"unit list was not JSON: {exc}") from exc
        return _parse_unidades(payload)

    def login(self) -> None:
        """Run the full handshake, establishing a session per configured portal."""
        cfg = self._cfg
        token = self._login_erp()

        for portal in cfg.portals:
            base = PORTAL_BASE_URLS[portal]
            url = (
                f"{base}/token/{token}/link_redirect/;"
                f"/banco_redirect/{cfg.banco}{_oid(cfg)}/client_redirect/"
            )
            try:
                self._get(url)
            except urllib.error.URLError as exc:
                raise PortalUnreachable(
                    f"portal handshake failed for {portal}: {exc}"
                ) from exc
            log.info("Session established for portal '%s'", portal)

        self._authenticated = True

    def ensure_authenticated(self) -> None:
        if not self._authenticated:
            self.login()

    # -- polling -----------------------------------------------------------
    def fetch_day(self, portal: str, day: str) -> list[dict[str, Any]]:
        """Return the raw consumos[] list for one portal + one YYYY-MM-DD day.

        Raises SessionExpired if the portal no longer accepts our session.
        """
        base = PORTAL_BASE_URLS[portal]
        url = f"{base}/relatoriogeral/relatorioVendasGeral/format/json/dia/{day}"
        try:
            resp = self._post(url, xhr=True)
            ctype = resp.headers.get("content-type", "")
            body = resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 401, 403):
                raise SessionExpired(f"{portal} returned HTTP {exc.code}") from exc
            raise
        except urllib.error.URLError as exc:
            raise PortalUnreachable(f"{portal} request failed: {exc}") from exc

        if "application/json" not in ctype:
            # A logged-out session serves the HTML login shell instead of JSON.
            raise SessionExpired(f"{portal} returned non-JSON ({ctype!r})")

        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise SessionExpired(f"{portal} returned invalid JSON") from exc

        consumos = payload.get("consumos")
        return consumos if isinstance(consumos, list) else []

    def fetch_recharges(self, portal: str = "vendtef") -> list[dict[str, Any]]:
        """Return the raw recargas[] list from relatorioRecargasTotensGeral.

        TODAY only: the endpoint's /data/{date} filter is broken server-side
        (every date, both formats, GET and POST, returns an empty list — even
        for the current day; verified 2026-07-12), so the parameterless
        default view is the only working one. Continuous polling makes that
        sufficient; days missed across downtime are detected by core/saldo.py.
        """
        base = PORTAL_BASE_URLS[portal]
        url = f"{base}/relatoriogeral/relatorioRecargasTotensGeral/format/json"
        try:
            resp = self._post(url, xhr=True)
            ctype = resp.headers.get("content-type", "")
            body = resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 401, 403):
                raise SessionExpired(f"{portal} returned HTTP {exc.code}") from exc
            raise
        except urllib.error.URLError as exc:
            raise PortalUnreachable(f"{portal} request failed: {exc}") from exc

        if "application/json" not in ctype:
            raise SessionExpired(f"{portal} returned non-JSON ({ctype!r})")
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise SessionExpired(f"{portal} returned invalid JSON") from exc

        recargas = payload.get("recargas")
        return recargas if isinstance(recargas, list) else []

    def fetch_extrato(self, upid: str, portal: str = "vendtef") -> dict[str, Any]:
        """One wallet's statement: `{"usuario": {...}, "historico": [...]}`.

        The per-wallet half of §4.6c. Verified live 2026-08-15 against a credit
        the operator had just added by hand, which is what made the shape
        trustworthy rather than guessed:

            {"valor": 5000, "usuario": "Fulano De Tal",
             "descricao": "Adição manual de saldo", "venda": null,
             "total_saldo": 5000, "data": "15/08/2026 07:36:02"}

        `descricao` labels a hand-added credit literally, `venda` is null where
        a real recharge carries its sale, and `usuario` names the operator who
        did it — three independent discriminators for the one case the balance
        alone cannot settle.

        Two traps worth keeping written down. The HTML page at the same path is
        an **AJAX shell**: its table renders empty, so scraping it returns a
        header row and nothing else — only `/format/json` carries the data.

        And **`/quinze-dias/1` is load-bearing, not decoration.** Without it the
        endpoint answers for *today only* — the same shape as the recargas feed.
        Measured 2026-08-16: the bare URL returned an empty `historico` for a
        wallet whose balance plainly showed the previous day's movements, while
        `/quinze-dias/1` returned both. An earlier probe concluded the segment
        made no difference, but that probe ran on the day of the movement, when
        "today" and "the last 15 days" happen to agree. Dropping it does not
        fail loudly: `explicar` would simply find no credit and leave every
        alert older than the current day open forever.

        (`/dia/{YYYY-MM-DD}/format/json` also works and answers for one date.
        Fifteen days is used because it covers `saldo.RECOMPUTA_DIAS` in one
        request instead of one per day of the window.)

        This is called per flagged wallet, never in bulk: the registry listing
        is the cheap sweep, this is the expensive follow-up.
        """
        base = PORTAL_BASE_URLS[portal]
        url = (f"{base}/private-label/extratoUsuario/upid/{upid}"
               "/quinze-dias/1/format/json")
        try:
            resp = self._post(url, xhr=True)
            ctype = resp.headers.get("content-type", "")
            body = resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 401, 403):
                raise SessionExpired(f"{portal} returned HTTP {exc.code}") from exc
            raise
        except urllib.error.URLError as exc:
            raise PortalUnreachable(f"{portal} request failed: {exc}") from exc

        if "application/json" not in ctype:
            raise SessionExpired(f"{portal} returned non-JSON ({ctype!r})")
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise SessionExpired(f"{portal} returned invalid JSON") from exc
        return payload if isinstance(payload, dict) else {}

    def fetch_extrato_payblu(self, uplid: str, ontem: int = 1) -> dict[str, Any]:
        """One PayBlu wallet's statement. Same entry shape, different everything else.

        Mapped 2026-08-16. Three differences from `fetch_extrato` above, and
        **every one of them fails by returning an empty history with HTTP 200**
        rather than by erroring — the `/quinze-dias/1` trap again, so none of
        them may be "simplified" back:

        - **POST, not GET.** Every GET form of this path answers 200 with
          `historico: []`.
        - **`uplid`, not `upid`.** PayBlu is a separate registry with its own id
          space; a VendTEF `upid` asked here answers **HTTP 500**.
        - **`/ontem/{0|1}` — today or yesterday, and nothing else.** There is no
          `quinze-dias` on this portal. That is narrower than
          `saldo.RECOMPUTA_DIAS`, so an alert older than yesterday cannot be
          dismissed from here at all; `explicar` leaves it open, which is the
          safe direction. Longer ranges exist only behind
          `POST /private-label/extratoUsuarioDownload/uplid/{uplid}` with
          `inicio`/`fim` form fields — a file download, not wired up.

        The entries themselves are identical in shape to VendTEF's, verified
        against a credit the operator added by hand on 2026-08-16:

            {"valor": 100, "data": "16/08/2026 12:41:43",
             "usuario": "Fulano De Tal",
             "descricao": "Adição manual de saldo", "venda": null}

        `descricao` is the **same literal**, so `saldo.creditos_manuais` parses
        this with no change at all. The portal's own page script agrees on the
        discriminator: `if (ocorrencia.venda) consumo else recarga`.
        """
        base = PORTAL_BASE_URLS["payblu"]
        url = (f"{base}/private-label/extratoUsuario/uplid/{uplid}"
               f"/format/json/ontem/{int(ontem)}")
        try:
            resp = self._post(url, {}, xhr=True)
            ctype = resp.headers.get("content-type", "")
            body = resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 401, 403):
                raise SessionExpired(f"payblu returned HTTP {exc.code}") from exc
            raise
        except urllib.error.URLError as exc:
            raise PortalUnreachable(f"payblu extrato failed: {exc}") from exc
        if "application/json" not in ctype:
            raise SessionExpired(f"payblu returned non-JSON ({ctype!r})")
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise SessionExpired("payblu returned invalid JSON") from exc
        return payload if isinstance(payload, dict) else {}
