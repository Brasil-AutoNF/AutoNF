"""Unified configuration — one .env, WASHFISCAL_* namespace.

Supersedes VendPagoFetch's VENDPAGO_* and GovAPI's GOVAPI_* variables.
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import date as _date
from datetime import datetime as _datetime
from datetime import timezone as _timezone
from pathlib import Path

from .fiscal import receita as receita_mod
from .fiscal.dps import TZ as _DPS_TZ
from . import tema as tema_mod

log = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# --- VendPago portals -------------------------------------------------------
PORTAL_BASE_URLS = {
    "vendtef": "https://www.portalvendtef.com.br",
    "payblu": "https://www.portalpayblu.com.br",
}
ERP_BASE_URL = "https://www.erpvending.com.br"

# The ERPs this program can read sales from (`ingest/erp.py` maps each to its
# client). Installer-only, like WASHFISCAL_PORTALS: dedup keys are per ERP, so
# switching ERP on an installation that has issued notas is a new
# installation, never a setting (CONTRACT §4.3, §6).
ERPS_CONHECIDOS = ("vendpago",)

# --- SEFIN Nacional (NFS-e) -------------------------------------------------
SEFIN_BASE_URLS = {
    "homologacao": "https://sefin.producaorestrita.nfse.gov.br/SefinNacional",
    "producao": "https://sefin.nfse.gov.br/SefinNacional",
}
TP_AMB = {"homologacao": "2", "producao": "1"}  # tpAmb in the DPS

# The DANFSe PDF is NOT served by SefinNacional — it answers 501 there, in both
# ambientes (measured 2026-07-14; the portal's "bad gateway" page was this).
# It comes from the ADN (Ambiente de Dados Nacional), same mTLS certificate,
# GET /danfse/{chave}. A chave of the other ambiente 404s, as it should.
DANFSE_BASE_URLS = {
    "homologacao": "https://adn.producaorestrita.nfse.gov.br",
    "producao": "https://adn.nfse.gov.br",
}

def _load_dotenv(path: Path) -> None:
    """Minimal .env loader (no dependency). Existing env vars win."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if value.startswith(('"', "'")):
            value = value[1:].partition(value[0])[0]
        else:
            value = value.partition(" #")[0].partition("\t#")[0].strip()
        os.environ.setdefault(key.strip(), value)


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        raise SystemExit(f"Missing required environment variable {name}")
    return value


def _bool(name: str, default: bool) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


# The alíquota marker (§4.4c). A file in the data dir, never `.env` and never
# the database: §4.9 forbids the admin surface touching either, and `.env` is
# the file that also holds `EMIT_SINCE`. Same precedent as `DR_TAKEOVER`
# (core/role.py) — a marker survives restarts but cannot sit silently in a
# committed config.
ALIQUOTA_MARKER = "ALIQUOTA_SN"

# How long a confirmation stays fresh before `status` and the audit view ask
# again. The Simples effective rate is recomputed monthly from trailing
# 12-month revenue but only *moves* at a bracket boundary, so a monthly nag
# would be wallpaper (§7); quarterly lands about as often as it really changes.
# It lives here rather than beside the page because `core` reports on it and
# `admin` writes it, and neither may import the other.
ALIQUOTA_STALE_DAYS = 90


def parse_aliquota(raw: str, origem: str) -> str:
    """pTotTribSN — the approximate total tax burden the NFS-e must disclose
    (Lei 12.741/2012). It is NOT optional: 0,00 declares a tax-free service.

    Raises `ValueError`. This is the *only* place the rule lives, because the
    number now arrives from two directions — the environment at startup and
    the operator's own panel at runtime — and a value the panel accepts but
    `Config` refuses would be a deployment that installs a rate and then will
    not boot with it.

    **The bound is checked on the string this returns, not on the float.**
    `pTotTribSN` is sent with two decimals, so 0,004 passes `0 < pct` and then
    formats to exactly `"0.00"` — the one value that declares the service
    untaxed. Rounding before the check rather than after is the difference
    between a guard and the appearance of one: the earlier version accepted
    0,004, wrote a marker every later read then rejected, and left the
    deployment silently falling back to the environment's rate.
    """
    txt = raw.strip().replace(",", ".")
    try:
        pct = float(txt)
    except ValueError:
        raise ValueError(f"{origem} must be a percentage like 6.00, got {raw!r}")
    formatado = f"{pct:.2f}"
    if not 0 < float(formatado) <= 100:
        raise ValueError(
            f"{origem} must be a percentage in (0, 100] — {raw!r} becomes "
            f"{formatado} on the nota, which declares the service as untaxed"
        )
    return formatado


def _aliquota(name: str, default: str) -> str:
    try:
        return parse_aliquota(os.environ.get(name, default), name)
    except ValueError as exc:
        raise SystemExit(str(exc))


def read_aliquota_marker(data_dir: Path) -> tuple[str, str] | None:
    """`(valor, confirmado_em)` from the marker, or None to use the env var.

    Never raises. A marker this cannot read must not stop a daemon that has a
    perfectly good rate in its environment — but it must not pass silently
    either, because the env value is then *not* the number the operator last
    chose, and every nota would disclose the old bracket while the panel that
    set the new one looks like it worked. So: loud log, fall back, and
    `Runner.aliquota_health` reports the fallback as stale so it surfaces
    somewhere a human looks.
    """
    path = data_dir / ALIQUOTA_MARKER
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None                      # absent is the ordinary case
    except OSError:
        # Anything else is NOT ordinary and must not be silent. The realistic
        # one is a permissions split between the admin process that writes the
        # marker and the daemon that reads it — the same class of problem as
        # the certificate clobber fixed in 917df66. Unlogged, the deployment
        # would disclose the environment's rate forever with nothing saying
        # the operator's setting was being ignored.
        log.error("Could not read %s — falling back to "
                  "WASHFISCAL_ALIQUOTA_SN. The rate on every nota is now the "
                  "environment's, which may not be the one last confirmed.",
                  path, exc_info=True)
        return None
    try:
        data = json.loads(raw)
        return (parse_aliquota(str(data["valor"]), str(path)),
                str(data.get("confirmado_em", "")))
    except Exception:
        log.error("Could not read %s — falling back to WASHFISCAL_ALIQUOTA_SN. "
                  "Every nota will disclose the environment's rate, which may "
                  "not be the one last set on the admin page.", path,
                  exc_info=True)
        return None


def aliquota_estado(cfg: "Config") -> dict:
    """The disclosed rate as it stands on disk — for `status` and the panel.

    Deliberately says nothing about which rate is being *signed with* right
    now. That is a property of the daemon, and the two readers of this
    function are different processes: the admin server's `Config` is built at
    startup and never reloaded, so "what this process loaded" there is not an
    answer to any question an operator is asking. `Runner.aliquota_health`
    adds `em_uso` / `pendente_restart` because in the daemon — the process
    that actually emits — those are true.

    Never raises: an unreadable marker degrades to the environment's value,
    which `read_aliquota_marker` has already logged.
    """
    marker = read_aliquota_marker(cfg.data_dir)
    valor = marker[0] if marker else cfg.aliquota_sn
    confirmada = marker[1] if marker else None
    dias: int | None = None
    if confirmada:
        try:
            when = _datetime.fromisoformat(confirmada)
            if when.tzinfo is None:
                when = when.replace(tzinfo=_timezone.utc)
            # Clamped at zero. A future-dated marker — clock skew between the
            # writing and reading processes, or a hand-edited file — would
            # otherwise produce a negative age, which is neither None nor
            # greater than the threshold, and would therefore switch the one
            # signal this feature exists to produce quietly off.
            dias = max(0, (_datetime.now(_timezone.utc) - when).days)
        except ValueError:
            dias = None
    return {
        "valor": valor,
        "fonte": "marcador" if marker else "env",
        "confirmada_em": confirmada,
        "dias": dias,
        # Unconfirmed counts as stale on purpose. "Nobody has ever said this
        # is right" and "somebody said so four months ago" are both states
        # where the rate may belong to a bracket the business has left, and
        # one click clears either.
        "stale": dias is None or dias > ALIQUOTA_STALE_DAYS,
    }


def _pfx_password(name: str) -> str:
    """The password the A1 is stored under on this deployment — never the
    export password of any particular .pfx (§4.9).

    Empty is not "no password", it is the certificate lying unencrypted on
    disk: `certificado.install` re-encrypts every upload with this value, and
    an empty one selects `NoEncryption()`. Nothing else would look wrong —
    the daemon signs, the page installs, and the private key sits in the clear
    inside a /data that rides into the weekly backup.

    It fails closed here rather than at the upload because the upload is the
    one moment nobody is watching this variable: a tenant renewing their
    certificate a year from now is not reading .env. `_env` already catches an
    absent variable; this catches the likelier one, present and blank — which
    is exactly what `.env.example` shipped until this guard existed, so every
    deployment built from the template started in that state.
    """
    value = _env(name)
    if not value.strip():
        raise SystemExit(
            f"{name} is empty. It is the password this deployment stores its "
            "A1 certificate under, so an empty value writes the private key "
            "to disk unencrypted — silently, because everything else keeps "
            "working. Set it to any strong passphrase (it is local to this "
            "install and never has to match the .pfx you were given), then "
            "re-install the certificate with `washfiscal-cert` so the file on "
            "disk is encrypted with it."
        )
    return value


def parse_descricao(template: str, fields: set[str], ambiente: str,
                    origem: str) -> str:
    """A description template goes verbatim onto real invoices, so reject here
    what must never reach SEFIN: unknown placeholders (a KeyError mid-emission
    would wedge the daemon) and dev markers left on a produção document.

    Raises `ValueError`. This is the *only* place the rule lives, for the same
    reason `parse_aliquota` above is: the template now arrives from two
    directions — the environment at startup and the operator's own panel at
    runtime (§4.4d) — and a template the panel accepts but `Config` refuses
    would be a deployment that saves a description and then will not boot.
    """
    try:
        template.format_map({f: "" for f in fields})
    except (KeyError, IndexError, ValueError) as exc:
        raise ValueError(
            f"{origem}: bad template {template!r} ({exc}); "
            f"allowed placeholders: {', '.join('{' + f + '}' for f in sorted(fields))}"
        )
    if ambiente == "producao" and "mockup" in template.casefold():
        raise ValueError(
            f"{origem} still carries the (MOCKUP) marker — that text would be "
            "printed on real NFS-e. Remove it before running in produção."
        )
    return template


def _descricao(name: str, template: str, fields: set[str], ambiente: str) -> str:
    try:
        return parse_descricao(template, fields, ambiente, name)
    except ValueError as exc:
        raise SystemExit(str(exc))


# --- Client-facing branding (admin/portal.py) -------------------------------
# The portal is the only surface where the operating company speaks in its own
# name, so it is the only place this identity appears. Everything here is
# per-deployment: one container image serves every client, and these values
# plus a logo file are the whole difference between them.
#
# Nothing here is fiscal. The NFS-e takes its prestador identity from
# WASHFISCAL_CNPJ and the A1 certificate; changing a value below changes what a
# web page says, never what a document declares.
#
# The packaged defaults are deliberately generic placeholders that read as
# unconfigured ("Razão social não informada"): a deployment that has set
# nothing must never introduce itself under another company's name. Every real
# deployment sets these on the panel (/configuracao) or in its .env, and
# `Branding.unconfigured` says loudly when it has not.

_PADRAO_NOME = "Lavanderia"
_PADRAO_RAZAO = "Razão social não informada"
_PADRAO_CIDADE = "Cidade não informada"

_BRANDING_VARS = (
    "WASHFISCAL_EMPRESA_NOME", "WASHFISCAL_EMPRESA_TITULO",
    "WASHFISCAL_EMPRESA_MARCA", "WASHFISCAL_EMPRESA_RAZAO",
    "WASHFISCAL_EMPRESA_CIDADE", "WASHFISCAL_WHATSAPP",
    "WASHFISCAL_AVALIACAO_URL", "WASHFISCAL_LOGO_PATH",
)

# The same list as marker field names (perfil.CAMPOS_PORTAL). `portal_url` and
# `endereco` are left out for the reason `portal_url` is left out of
# _BRANDING_VARS: a tenant who has set their address but not their name is
# exactly who most needs the "still unconfigured" warning.
_BRANDING_MARKER_FIELDS = (
    "empresa_nome", "empresa_titulo", "empresa_marca", "empresa_razao",
    "empresa_cidade", "whatsapp", "avaliacao_url",
)

_PACKAGED_LOGO = Path(__file__).resolve().parent / "admin" / "logo.svg"


def format_cnpj(digits: str) -> str:
    """11222333000181 -> '11.222.333/0001-81' (display only)."""
    only = re.sub(r"\D", "", digits or "")
    if len(only) != 14:
        return digits or ""
    return f"{only[:2]}.{only[2:5]}.{only[5:8]}/{only[8:12]}-{only[12:]}"


def format_phone(digits: str) -> str:
    """5527999990000 -> '(27) 99999-0000'.

    Returns '' for anything it cannot parse: a half-formatted phone number on a
    client-facing page is worse than no number, and the caller drops the whole
    contact block when this is empty.
    """
    only = re.sub(r"\D", "", digits or "")
    if len(only) in (12, 13) and only.startswith("55"):
        only = only[2:]
    if len(only) not in (10, 11):
        return ""
    return f"({only[:2]}) {only[2:-4]}-{only[-4:]}"


@dataclass(frozen=True)
class Branding:
    nome: str            # trade name: logo alt text, LGPD controller line
    titulo: str          # browser <title>; often names the unit, not the chain
    marca: str           # recibo letterhead (the uppercase house style)
    razao_social: str    # LGPD controller line + recibo
    cidade: str          # "Vitória/ES"
    cnpj: str            # formatted from Config.cnpj — never a separate input
    whatsapp: str        # digits for wa.me; empty hides every contact link
    avaliacao_url: str   # review link; empty hides the button
    logo_path: Path
    # The public URL of THIS portal ("nfse.lavanderiax.com.br"), used only to
    # build the QR poster. It has NO default, and that is deliberate: a default
    # would point a new tenant's poster at whoever shipped the template, and
    # that poster gets laminated and glued to a wall in another city. Empty
    # means /cartaz refuses to render — a missing poster costs a support call,
    # a wrong one costs every customer who scans it. It is also kept out of
    # _BRANDING_VARS on purpose: a tenant who sets their URL but not their name
    # is exactly who most needs the "still unconfigured" warning.
    portal_url: str = ""
    # True when nothing about the company has been set, so the portal is
    # about to introduce itself with the packaged placeholders. The portal
    # warns at startup; it never refuses to start, because a wrong name on a
    # page must not stop invoices going out.
    unconfigured: bool = False
    # The portal's colours (§4.7, `tema.py`): three validated hex values,
    # never a stylesheet. Not part of `unconfigured` for the reason
    # `portal_url` is not: a tenant who picked colours but no name still
    # needs the warning.
    tema: tema_mod.Tema = tema_mod.Tema()

    @property
    def cidade_curta(self) -> str:
        """'Vitória/ES' -> 'Vitória' for the page header, which has never
        carried the UF."""
        return self.cidade.split("/")[0].strip()

    @property
    def whatsapp_display(self) -> str:
        return format_phone(self.whatsapp)

    @property
    def whatsapp_link(self) -> str:
        return f"https://wa.me/{re.sub(r'[^0-9]', '', self.whatsapp)}"

    @property
    def tem_contato(self) -> bool:
        return bool(self.whatsapp and self.whatsapp_display)

    @property
    def cartaz_url(self) -> str:
        """The absolute URL the poster's QR code encodes.

        A scheme is added when the operator omitted one: a phone camera reads
        "nfse.exemplo.com.br" as text and offers a web search, which on a wall
        poster is indistinguishable from the QR being broken.
        """
        raw = self.portal_url.strip().rstrip("/")
        if not raw:
            return ""
        return raw if "://" in raw else f"https://{raw}"

    @property
    def cartaz_host(self) -> str:
        """The hostname printed under the QR, so someone whose camera fails can
        type it. Deliberately without the scheme — that is how it is printed on
        the posters already on the wall, and how people say it out loud."""
        return self.cartaz_url.split("://", 1)[-1]

    @classmethod
    def from_env(cls, cnpj: str, data_dir: Path | None = None,
                 ambiente: str = "producao") -> "Branding":
        """This deployment's identity, panel first and environment behind it.

        `data_dir` is optional so the one caller that has a `Config` (the
        portal) reads the operator's own settings, while everything that only
        wants the packaged defaults — every test of the fallback behaviour —
        keeps asking for exactly that. The marker wins wherever it has a value,
        on §4.4c's precedence: it is the tenant's most recent statement, the
        env var is the install-time default nobody may have revisited.

        `ambiente` is passed through to the validators and matters to none of
        them: the only ambiente-dependent rule is the (MOCKUP) check on nota
        descriptions, and nothing here goes on a nota. It is a parameter rather
        than a constant so it stays true if that ever stops being the case.
        """
        stored: dict[str, str] = {}
        if data_dir is not None:
            from .perfil import PORTAL as _PORTAL
            stored = _PORTAL.aplicar(data_dir, ambiente)

        def _valor(nome: str, env: str, default: str = "") -> str:
            # Presence, not truth. An empty stored value is a decision — it is
            # how a tenant removes the WhatsApp link or the review button — and
            # falling back on it would answer "I have no contact number" by
            # publishing the packaged one, which belongs to another company.
            if nome in stored:
                return stored[nome]
            return os.environ.get(env, default).strip()

        nome_raw = _valor("empresa_nome", "WASHFISCAL_EMPRESA_NOME")
        titulo_raw = _valor("empresa_titulo", "WASHFISCAL_EMPRESA_TITULO")
        marca_raw = _valor("empresa_marca", "WASHFISCAL_EMPRESA_MARCA")
        # Never from the marker: this is a filesystem path the portal opens and
        # serves, so a form that could set it would be a file-read primitive
        # (perfil.CAMPOS_PORTAL says the same at greater length).
        logo_raw = os.environ.get("WASHFISCAL_LOGO_PATH", "").strip()
        # Setting the trade name alone is enough: the letterhead and the
        # browser title follow from it, so a client never inherits the
        # previous tenant's name in a corner nobody thought to check.
        nome = nome_raw or _PADRAO_NOME
        # The WhatsApp and the review link default to empty everywhere. They
        # act rather than merely label: the WhatsApp is the art. 18 channel a
        # customer uses to exercise their LGPD rights, and the review button
        # rates a specific shop, so a packaged value would route one
        # laundromat's customers to another. Empty routes the client to the
        # balcão and hides the button (portal.py).
        # A colour that fails its check falls back to the packaged one, alone,
        # and says so. Refusing to start over a colour would take the portal
        # down over its looks (the same call as `unconfigured` below); the
        # panel and the installer refuse bad values before they are stored,
        # so this only catches a hand-edited `.env`.
        cores: dict[str, str] = {}
        for campo, env in (("cor_primaria", "WASHFISCAL_COR_PRIMARIA"),
                           ("cor_destaque", "WASHFISCAL_COR_DESTAQUE"),
                           ("cor_fundo", "WASHFISCAL_COR_FUNDO")):
            bruto = _valor(campo, env)
            if not bruto:
                continue
            try:
                cores[campo] = tema_mod.VALIDADORES[campo](bruto)
            except tema_mod.CorInvalida as exc:
                log.warning("Ignoring %s: %s Using the default colour.",
                            env, exc)
        return cls(
            nome=nome,
            titulo=titulo_raw or nome,
            marca=marca_raw or nome.upper(),
            razao_social=_valor("empresa_razao", "WASHFISCAL_EMPRESA_RAZAO",
                                _PADRAO_RAZAO),
            cidade=_valor("empresa_cidade", "WASHFISCAL_EMPRESA_CIDADE",
                          _PADRAO_CIDADE),
            cnpj=format_cnpj(cnpj),
            whatsapp=_valor("whatsapp", "WASHFISCAL_WHATSAPP"),
            avaliacao_url=_valor("avaliacao_url", "WASHFISCAL_AVALIACAO_URL"),
            logo_path=Path(logo_raw) if logo_raw else _PACKAGED_LOGO,
            portal_url=_valor("portal_url", "WASHFISCAL_PORTAL_URL"),
            tema=tema_mod.Tema.de(cores.get("cor_primaria", ""),
                                  cores.get("cor_destaque", ""),
                                  cores.get("cor_fundo", "")),
            unconfigured=(
                not any(stored.get(n) for n in _BRANDING_MARKER_FIELDS)
                and not any(os.environ.get(v, "").strip() for v in _BRANDING_VARS)
            ),
        )


# Produção restrita's schema of 20/10/2026 is NT 009 (handover from
# NotaNaMao, 2026-11-17: an older-layout DPS drew E1235 there on 17/11).
NT009_PRODUCAO_RESTRITA_DESDE = _datetime(2026, 10, 20, tzinfo=_DPS_TZ)


def parse_leiaute_desde(raw: str) -> _datetime | None:
    """WASHFISCAL_LEIAUTE_NT009_DESDE: `YYYY-MM-DD` or `YYYY-MM-DDTHH:MM`,
    local time (the zone `dhEmi` is written in). Empty means unset.

    An unreadable value refuses to start rather than falling back. Either
    fallback emits every sale in a layout nobody chose, and one of the two is
    rejected by SEFIN wholesale.
    """
    raw = raw.strip()
    if not raw:
        return None
    try:
        quando = _datetime.fromisoformat(raw)
    except ValueError:
        raise SystemExit(
            "WASHFISCAL_LEIAUTE_NT009_DESDE must be YYYY-MM-DD or "
            f"YYYY-MM-DDTHH:MM (local time), got {raw!r}")
    if quando.tzinfo is not None:
        raise SystemExit(
            "WASHFISCAL_LEIAUTE_NT009_DESDE is local time; drop the offset "
            f"from {raw!r}")
    return quando.replace(tzinfo=_DPS_TZ)


@dataclass(frozen=True)
class Config:
    # VendPago ingestion
    vendpago_username: str
    vendpago_password: str
    banco: str
    # The numeric operator id that goes with `banco`. Together they are the
    # unit; `banco` alone is not (see `ingest/client.py`). Optional, and empty
    # means "omit it from the handshake", which is byte-for-byte the request
    # this program made before 2026-08-19 — so a deployment that predates this
    # field is unaffected until somebody sets it.
    oid: str
    # Display only: how the ERP names this shop, so the panel can say
    # "LAVANDERIA X - CENTRO" instead of `op_lavanderia_x__centro`.
    unidade_nome: str
    portals: tuple[str, ...]
    poll_interval: float
    poll_days: int
    emit_backlog: bool
    http_timeout: float
    timezone: str

    # Fiscal (SEFIN)
    ambiente: str            # 'homologacao' | 'producao'
    pfx_path: Path
    pfx_password: str
    cnpj: str
    cod_municipio: str
    serie_dps: str
    cod_trib_nacional: str
    cod_nbs: str
    aliquota_sn: str         # pTotTribSN: approximate total tax burden, in percent
    descricao_servico: str   # per-wash description template ({product}, {selection}, {paid_at}, {payer})
    descricao_recarga: str   # recharge-remainder description template ({date}, {payer})

    # Policy / behaviour
    policy: str              # 'off' | 'per_transaction'
    excluded_customers: tuple[str, ...]  # normalized names never invoiced (self-use)

    # Paths
    data_dir: Path

    # Client invoice portal (admin/portal.py)
    portal_history_days: int = 7
    # A client whose invoice went out sem tomador informado (§4.4b) can still
    # download a recibo — not a fiscal document, just proof of the service.
    # Short-lived on purpose: it is a nudge to get registered, not an archive.
    portal_recibo_hours: int = 24
    # Street address of the laundromat, printed on that recibo. Optional: the
    # line is simply omitted when unset (nothing else depends on it).
    endereco: str | None = None

    # --- the tenant-editable fiscal profile (§4.4d) -------------------------
    # Both may come from the panel's marker file instead of the environment,
    # exactly as `aliquota_sn` above does. They are here rather than beside the
    # other fiscal fields only because a dataclass cannot put a defaulted field
    # before an undefaulted one.
    #
    # Where the service is rendered (cLocPrestacao). Empty = the município of
    # emission, which is every laundromat we have. Deliberately NOT the same
    # field as `cod_municipio`: only that one is inside the DPS id (§4.3),
    # which is what makes this one editable at all.
    cod_municipio_prestacao: str = ""
    # How the Simples tributes are apportioned (regApTribSN). "1" is what a
    # laundromat wants; the accountant may say otherwise, and an absent value
    # earns rejection E0166.
    reg_ap_trib_sn: str = "1"
    # Which ERP the sales come from (`ingest/erp.py`). Defaults to the one
    # every installation so far has used, so an existing .env is unaffected.
    erp: str = "vendpago"
    # Escape hatch if the ADN moves; normally derived from the ambiente.
    danfse_base_url_override: str | None = None
    # Ceiling on the DANFSe PDF cache (data/danfse/), in MB. That directory is
    # a pure cache — every PDF is re-fetchable from the ADN — but it lives in
    # /data, which rides into the weekly HA backup next to a 3 MB database, and
    # it grows with client downloads (~236 KB each) forever. Same reasoning as
    # the log ceiling (§7): bounded and checkable beats assumed. <= 0 disables
    # caching entirely (always fetch fresh).
    danfse_cache_mb: float = 64.0

    # SERPRO Consulta CPF — the only official CPF → legal-name source
    # (fiscal/serpro.py). Without credentials no name can be fetched, and an
    # invoice that has no legal name goes out sem tomador informado (§4.4).
    serpro_key: str | None = None
    serpro_secret: str | None = None
    serpro_base_url: str = "https://gateway.apiserpro.serpro.gov.br"

    # CNPJ → razão social (fiscal/receita.py). Public data, so no contract and
    # no billing — but the free mirrors rate-limit, hence a list tried in order.
    cnpj_sources: tuple[str, ...] = receita_mod.DEFAULT_SOURCES

    # Produção cutover: sales dated STRICTLY BEFORE this YYYY-MM-DD are never
    # auto-invoiced (washes, recharge events, recon fallback alike) — the
    # homologação-period backlog is emitted manually by the operator. The
    # recon still reports them as discrepancies so nothing is forgotten.
    # None = no cutoff.
    emit_since: str | None = None

    # When produção starts requiring the NT 009 DPS layout (§6, "two
    # layouts"), as set in WASHFISCAL_LEIAUTE_NT009_DESDE: local time, a bare
    # date meaning its 00:00. None keeps the older layout. SSH-only (§4.9): a
    # wrong value rejects every sale with E1235. Read it through `nt009_desde`,
    # which also answers for homologação.
    leiaute_nt009_desde: _datetime | None = None

    # Days the FIRST wash poll after the daemon starts reaches back
    # (WASHFISCAL_POLL_DAYS_INICIO); every later poll uses `poll_days`. A PC
    # that is switched off at night catches up a weekend once at startup
    # instead of polling a week of reports every 30 s. Unset = `poll_days`,
    # so the box behaves as before. Recharges cannot be caught up this way:
    # their feed is today-only (§4.6c).
    poll_days_inicio: int = 0

    # §4.2d (core/retomada.py). Minutes without a daemon heartbeat after which
    # a start holds every earlier sale until the operator decides on the
    # panel (WASHFISCAL_RETER_APOS_PARADA_MIN; 0 = off), and whether a sale
    # from another month is never emitted by the system
    # (WASHFISCAL_RETER_VIRADA_MES). Both off by default: the box runs 24/7.
    reter_apos_parada_min: int = 0
    reter_virada_mes: bool = False

    # Machine role (CONTRACT §4.1 — exactly one daemon writes). 'production'
    # (the default, so the HA box needs nothing) may emit; 'standby' (the dev
    # machine's .env) refuses daemon/webhook/portal/emission commands unless a
    # DR takeover is declared (core/role.py). production_host is probed before
    # a takeover is allowed ("host" or "host:port", e.g. the box's Tailscale
    # address) — unset skips the probe.
    role: str = "production"
    production_host: str | None = None

    @classmethod
    def from_env(cls, dotenv: str | os.PathLike[str] | None = None) -> "Config":
        _load_dotenv(Path(dotenv) if dotenv else PROJECT_ROOT / ".env")

        ambiente = os.environ.get("WASHFISCAL_AMBIENTE", "homologacao")
        if ambiente not in SEFIN_BASE_URLS:
            raise SystemExit(
                f"WASHFISCAL_AMBIENTE must be one of {list(SEFIN_BASE_URLS)}, got {ambiente!r}"
            )

        emit_since = os.environ.get("WASHFISCAL_EMIT_SINCE") or None
        if emit_since:
            try:
                _date.fromisoformat(emit_since)
            except ValueError:
                raise SystemExit(
                    f"WASHFISCAL_EMIT_SINCE must be YYYY-MM-DD, got {emit_since!r}")

        leiaute_nt009_desde = parse_leiaute_desde(
            os.environ.get("WASHFISCAL_LEIAUTE_NT009_DESDE", ""))

        role = os.environ.get("WASHFISCAL_ROLE", "production")
        if role not in ("production", "standby"):
            raise SystemExit(
                f"WASHFISCAL_ROLE must be 'production' or 'standby', got {role!r}")

        policy = os.environ.get("WASHFISCAL_POLICY", "off")
        if policy not in ("off", "per_transaction"):
            raise SystemExit(f"WASHFISCAL_POLICY must be 'off' or 'per_transaction', got {policy!r}")

        excluded = tuple(
            n.strip().casefold()
            for n in os.environ.get("WASHFISCAL_EXCLUDED_CUSTOMERS", "").split(";")
            if n.strip()
        )

        data_dir = Path(os.environ.get("WASHFISCAL_DATA_DIR", str(PROJECT_ROOT / "data")))
        data_dir.mkdir(parents=True, exist_ok=True)

        # The marker wins over the environment when present (§4.4c). It is the
        # operator's own most recent statement of their Simples bracket, made
        # on the page; the env var is the install-time default nobody may have
        # revisited since. Both go through `parse_aliquota`, so neither can
        # hold a value the other would reject.
        # The environment value is parsed **unconditionally**, even when a
        # marker overrides it. It is the documented fallback for an unreadable
        # marker, and a fallback nobody validates is not one: a typo'd .env
        # would sit unnoticed for months and then, on the day the marker went
        # bad, refuse to boot at the moment the deployment most needed to keep
        # emitting.
        aliquota_env = _aliquota("WASHFISCAL_ALIQUOTA_SN", "6.00")
        aliquota_marker = read_aliquota_marker(data_dir)
        aliquota_sn = aliquota_marker[0] if aliquota_marker else aliquota_env

        # The rest of the tenant-editable profile (§4.4d), same precedence and
        # same reasoning as the alíquota above: the marker is the operator's
        # most recent statement, the environment is the install-time default.
        # Imported here rather than at module scope because `perfil` imports
        # `parse_descricao` from this module.
        from .perfil import CREDENCIAIS as _CREDENCIAIS
        from .perfil import FISCAL as _FISCAL
        from .perfil import PORTAL as _PORTAL
        perfil = _FISCAL.aplicar(data_dir, ambiente)
        # `endereco` is the one portal-group field that lives on `Config`
        # rather than on `Branding`: the recibo is rendered from both.
        portal_perfil = _PORTAL.aplicar(data_dir, ambiente)
        cred = _CREDENCIAIS.aplicar(data_dir, ambiente)

        def _cred(nome: str, env: str, default: str = "") -> str:
            """Presence, not truth — same rule as the portal group. An empty
            stored SERPRO key is a tenant who turned CPF lookup off, and
            falling back to the environment there would turn it back on."""
            if nome in cred:
                return cred[nome]
            return os.environ.get(env, default)

        # Empty is unset: a blank `WASHFISCAL_ERP=` line in a template must not
        # stop the daemon. A *wrong* name still refuses (below).
        erp = ((os.environ.get("WASHFISCAL_ERP") or "").strip().lower()
               or "vendpago")
        if erp not in ERPS_CONHECIDOS:
            raise SystemExit(f"Unknown WASHFISCAL_ERP {erp!r}; known: "
                             f"{', '.join(ERPS_CONHECIDOS)}")

        portals_raw = _cred("portals", "WASHFISCAL_PORTALS", "vendtef,payblu")
        portals = tuple(p.strip() for p in portals_raw.split(",") if p.strip())
        unknown = [p for p in portals if p not in PORTAL_BASE_URLS]
        if unknown:
            raise SystemExit(f"Unknown portal(s) in WASHFISCAL_PORTALS: {unknown}")

        vendpago_username = _cred("vendpago_username",
                                  "WASHFISCAL_VENDPAGO_USERNAME")
        vendpago_password = _cred("vendpago_password",
                                  "WASHFISCAL_VENDPAGO_PASSWORD")
        # Missing credentials used to be a SystemExit whenever portals were
        # listed. That was right while credentials could only arrive in the
        # .env before first boot, and it became wrong once they arrive from the
        # panel *after* it: refusing to start makes the very page that sets
        # them unreachable, which is the same shape as the bug that kept
        # `/inscrever` from ever being reachable (§4.9).
        #
        # Nothing is lost by relaxing it, because the state is *more* visible
        # than before rather than less: `feed_configurado` stops every path
        # that would touch VendPago, and `pronto`'s `feed` item names the
        # missing half in the tenant's own words on the page they are already
        # looking at. A container that will not boot says the same thing only
        # to whoever reads `docker logs`.

        def _perfil(nome: str, do_ambiente: str) -> str:
            """The stored value if there is one, else the environment's.

            The environment branch is still parsed and still raises SystemExit
            on a bad value even when the marker overrides it — it is the
            documented fallback for an unreadable file, and a fallback nobody
            validates would only be discovered broken on the day the marker
            went bad.
            """
            return perfil.get(nome, do_ambiente)

        return cls(
            vendpago_username=vendpago_username,
            vendpago_password=vendpago_password,
            # No default, deliberately (2026-11-27). This once fell back to the
            # first deployment's own banco, and a franchise-owner login reaches
            # every unit — so a tenant who never chose a shop would have read
            # another shop's sales and customers under their own CNPJ. Every
            # deployment chooses on /credenciais (or sets WASHFISCAL_BANCO),
            # and `feed_configurado` refuses until it has.
            banco=_cred("banco", "WASHFISCAL_BANCO"),
            oid=_cred("oid", "WASHFISCAL_OID", ""),
            unidade_nome=_cred("unidade_nome", "WASHFISCAL_UNIDADE_NOME", ""),
            portals=portals,
            erp=erp,
            poll_interval=float(os.environ.get("WASHFISCAL_POLL_INTERVAL", "30")),
            poll_days=int(os.environ.get("WASHFISCAL_POLL_DAYS", "2")),
            emit_backlog=_bool("WASHFISCAL_EMIT_BACKLOG", False),
            http_timeout=float(os.environ.get("WASHFISCAL_HTTP_TIMEOUT", "30")),
            timezone=os.environ.get("WASHFISCAL_TIMEZONE", "America/Sao_Paulo"),
            ambiente=ambiente,
            pfx_path=(PROJECT_ROOT / _env("WASHFISCAL_PFX_PATH")).resolve(),
            pfx_password=_pfx_password("WASHFISCAL_PFX_PASSWORD"),
            cnpj=_env("WASHFISCAL_CNPJ"),
            cod_municipio=_env("WASHFISCAL_COD_MUNICIPIO"),
            serie_dps=os.environ.get("WASHFISCAL_SERIE_DPS", "1"),
            cod_trib_nacional=_perfil(
                "cod_trib_nacional", _env("WASHFISCAL_COD_TRIB_NACIONAL")),
            cod_nbs=_perfil(
                "cod_nbs", os.environ.get("WASHFISCAL_COD_NBS", "")),
            cod_municipio_prestacao=_perfil(
                "cod_municipio_prestacao",
                os.environ.get("WASHFISCAL_COD_MUNICIPIO_PRESTACAO", "")),
            reg_ap_trib_sn=_perfil(
                "reg_ap_trib_sn",
                os.environ.get("WASHFISCAL_REG_AP_TRIB_SN", "1")),
            aliquota_sn=aliquota_sn,
            descricao_servico=_perfil("descricao_servico", _descricao(
                "WASHFISCAL_DESCRICAO_SERVICO",
                _env("WASHFISCAL_DESCRICAO_SERVICO",
                     "Servico de lavagem/secagem autonoma - {product} em {paid_at}"),
                {"product", "selection", "paid_at", "payer"}, ambiente,
            )),
            descricao_recarga=_perfil("descricao_recarga", _descricao(
                "WASHFISCAL_DESCRICAO_RECARGA",
                _env("WASHFISCAL_DESCRICAO_RECARGA",
                     "Servicos de lavagem/secagem autonoma - credito pre-pago em {date}"),
                {"date", "payer"}, ambiente,
            )),
            policy=policy,
            excluded_customers=excluded,
            data_dir=data_dir,
            serpro_key=_cred("serpro_key", "WASHFISCAL_SERPRO_KEY") or None,
            serpro_secret=_cred("serpro_secret",
                                "WASHFISCAL_SERPRO_SECRET") or None,
            serpro_base_url=os.environ.get(
                "WASHFISCAL_SERPRO_BASE_URL",
                "https://gateway.apiserpro.serpro.gov.br"),
            cnpj_sources=tuple(
                s.strip() for s in os.environ["WASHFISCAL_CNPJ_SOURCES"].split(",")
                if s.strip()
            ) if os.environ.get("WASHFISCAL_CNPJ_SOURCES") else receita_mod.DEFAULT_SOURCES,
            portal_history_days=int(
                os.environ.get("WASHFISCAL_PORTAL_HISTORY_DAYS", "7")),
            portal_recibo_hours=int(
                os.environ.get("WASHFISCAL_PORTAL_RECIBO_HORAS", "24")),
            # Presence, not truth: an empty stored endereço is the tenant
            # removing the line from the recibo, not asking for the .env's.
            endereco=((portal_perfil["endereco"] or None)
                      if "endereco" in portal_perfil
                      else (os.environ.get("WASHFISCAL_ENDERECO") or None)),
            danfse_base_url_override=(
                os.environ.get("WASHFISCAL_DANFSE_BASE_URL") or None),
            danfse_cache_mb=float(
                os.environ.get("WASHFISCAL_DANFSE_CACHE_MB", "64")),
            emit_since=emit_since,
            leiaute_nt009_desde=leiaute_nt009_desde,
            poll_days_inicio=int(os.environ.get(
                "WASHFISCAL_POLL_DAYS_INICIO", "0") or 0),
            reter_apos_parada_min=int(os.environ.get(
                "WASHFISCAL_RETER_APOS_PARADA_MIN", "0") or 0),
            reter_virada_mes=_bool("WASHFISCAL_RETER_VIRADA_MES", False),
            role=role,
            production_host=os.environ.get("WASHFISCAL_PRODUCTION_HOST") or None,
        )

    @property
    def sefin_base_url(self) -> str:
        return SEFIN_BASE_URLS[self.ambiente]

    @property
    def danfse_base_url(self) -> str:
        """Where the DANFSe PDF actually lives (the ADN, not SefinNacional)."""
        return self.danfse_base_url_override or DANFSE_BASE_URLS[self.ambiente]

    @property
    def tp_amb(self) -> str:
        return TP_AMB[self.ambiente]

    @property
    def nt009_desde(self) -> _datetime | None:
        """From when this deployment's DPS must use the NT 009 layout.

        Produção: the operator's switch date, or None (older layout) while it
        is unset. Anywhere else: produção restrita has required NT 009 since
        its XSD of 20/10/2026. Nothing is transmitted outside produção
        (§4.2c), so there this only decides what the nota preview shows.
        """
        if self.ambiente == "producao":
            return self.leiaute_nt009_desde
        return NT009_PRODUCAO_RESTRITA_DESDE

    @property
    def feed_configurado(self) -> bool:
        """Whether this deployment can actually read a sales feed.

        Both halves, because either alone is useless and one of them alone is
        also *dangerous*: portals with no credentials means `ensure_authenticated`
        runs on every cycle and fails a VendPago login from this IP on a
        schedule, against the account a produção box may depend on. Every path
        that would reach the ERP asks this, so the three cannot drift apart.

        **And a chosen unit** (2026-11-27). With credentials but no `banco`
        the redirect lands on whatever unit the ERP session has active, which
        on a login that reaches several laundromats is another laundromat's
        sales under this CNPJ (§6, "a unit is banco AND oid"). Listing the
        units does not need this — `conexao` speaks to the ERP directly — so
        the tenant can still find out which shop to choose.
        """
        return bool(self.portals and self.vendpago_username
                    and self.vendpago_password and self.banco)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "washfiscal.db"

