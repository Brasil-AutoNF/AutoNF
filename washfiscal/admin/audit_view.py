"""Operator audit view — the fiscal state of one ambiente, rendered live.

A SEPARATE service from the client portal (`admin/portal.py`), deliberately:

- The portal's LGPD promises (no cookies, no session state, read-only, the
  same answer for invalid and empty) are the guarantees it makes to anonymous
  *customers*. This page serves the *operator* and will grow a login. Keeping
  them in different processes means the portal cannot acquire session code by
  accident, and a slow audit query cannot block a client fetching their nota.
- It opens the database read-only and **never writes it**. §4.1's "exactly one
  daemon writes" survives the whole admin area: recording a cancellation is a
  CLI command, and the certificate upload planned on top of this writes files.

The login lives in `admin/auth.py` — password *and* TOTP, credentials read from
the .env and changeable only over SSH (§4.9). Without it this service refuses
to start at all, on any host: it runs behind a cloudflared tunnel that
terminates TLS and proxies to 127.0.0.1, so a loopback bind proves nothing
about who can reach the page. `--sem-login` waives the login and is confined to
loopback, for reading it over `ssh -L`.

Everything on the page is read from SQLite on each request. Measured on the
box: 1.4 ms for a 30-day window over a 3.09 MB database, 0.06 ms to open the
connection. What is NOT read live is anything behind a network call or a
crypto parse — the DANFSe health comes from the daemon's own stamp in
`runtime_state` (§7: one lucky reading reports health in the middle of an
outage the daemon has been logging for an hour), and the certificate expiry is
parsed once and cached on the .pfx's mtime because loading it costs 94 ms.

The one exception is the "testar conexão" button on `/credenciais`, which is a
deliberate, POST-only, rate-limited probe against fixed hosts — §4.9 states the
five conditions that keep it from becoming a probing page.
"""
from __future__ import annotations

from . import formato

import html
import logging
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import (acesso, aliquota, auth, casca, certificado, conexao,
               configuracao, credenciais, conferencia, extrato, importar,
               inicio, inscricao, interativo, muse, nota_preview, pronto,
               retidas, solicitar, termo, virada)
from .. import explicacoes, perfil
from ..config import Config, aliquota_estado
from ..core import db, ledger, retomada, solicitacoes

log = logging.getLogger("washfiscal.audit_view")

WINDOWS = (7, 30, 90)
DEFAULT_WINDOW = 30
# Bound to the checklist's, not declared twice: the card below and the `ingest`
# item on /comecar report the same row, and two constants that must agree are
# two constants that will eventually not.
STALE_INGEST_SECONDS = pronto.STALE_INGEST_SECONDS
CERT_WARN_DAYS, CERT_ALARM_DAYS = 30, 7

# Served instead of the audit view when there is no database to read. It is
# deliberately plain — no CSS, no `collect` — because everything fancier on
# this page needs the connection that just failed.
_SEM_BANCO = """<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<title>Painel: sem banco de dados</title></head><body>
<h1>O banco de dados ainda não existe</h1>
<p>O sistema ainda não leu nenhuma venda, então não há nada para mostrar
aqui. A primeira leitura acontece poucos minutos depois de o sistema ligar.</p>
<p>Se esta página continuar assim por mais de alguns minutos, avise quem
instalou o sistema.</p>
<p><a href="/comecar">Ver o que falta configurar</a></p>
</body></html>"""


def inicio_fonte() -> bytes:
    return (Path(__file__).with_name("sora.woff2")).read_bytes()


def brl(cents: int) -> str:
    return f"{cents / 100:,.2f}".replace(",", "#").replace(".", ",").replace("#", ".")


# --- data ------------------------------------------------------------------

_cert_cache: dict[str, object] = {}


def cert_details(cfg: Config) -> dict:
    """What is installed, parsed at most once per .pfx file.

    load_pfx is a PKCS#12 decrypt: 94 ms, sixty times the rest of the page.
    The answer changes once a year, so it is cached on the file's mtime —
    which also means a freshly uploaded certificate invalidates it for free.
    """
    from ..fiscal.certificate import expires_at, load_pfx
    empty = {"days": None, "titular": None, "expira": None}
    try:
        stamp = Path(cfg.pfx_path).stat().st_mtime
    except OSError:
        return empty
    if _cert_cache.get("stamp") != stamp:
        expiry, titular = None, None
        try:
            cert = load_pfx(cfg.pfx_path, cfg.pfx_password)
            expiry = expires_at(cert)
            from cryptography import x509
            from cryptography.x509.oid import NameOID
            leaf = x509.load_pem_x509_certificate(cert.cert_pem)
            for attr in leaf.subject.get_attributes_for_oid(NameOID.COMMON_NAME):
                titular = str(attr.value)
        except Exception:  # unreadable cert must not break a reporting page
            log.exception("Could not read the certificate for the audit view")
        _cert_cache.update(stamp=stamp, expiry=expiry, titular=titular)
    expiry = _cert_cache.get("expiry")
    if not isinstance(expiry, datetime):
        return empty
    return {"days": (expiry - datetime.now(timezone.utc)).days,
            "titular": _cert_cache.get("titular"),
            "expira": expiry.date().isoformat()}


def cert_days_left(cfg: Config) -> int | None:
    return cert_details(cfg)["days"]


def _sem_segundo_fator(cfg: Config) -> bool:
    """A password with no authenticator behind it — the state worth a banner.

    Reads the same source the server authenticates against (`Credentials.load`:
    the enrolment marker if a tenant made their own login, otherwise the .env),
    so a tenant who enrolled password-only through `/inscrever` sees the same
    warning as one provisioned that way over SSH. Reading only the environment
    made the banner blind to exactly the deployments the marker exists for.
    """
    creds = auth.Credentials.load(cfg.data_dir)
    return creds.configured and not creds.dois_fatores


def collect(conn: sqlite3.Connection, cfg: Config, days: int) -> dict:
    """Everything the page shows, in one pass. Pure reads."""
    today = date.today()
    yesterday = (today - timedelta(days=1)).isoformat()
    window_start = (today - timedelta(days=days - 1)).isoformat()

    rows = [ledger.audit_day(conn, (today - timedelta(days=i)).isoformat())
            for i in range(days)]

    pend: list[dict] = []
    for r in rows:
        pend.extend(ledger.pendencias_dia(conn, r["day"]))

    # Both signals are the *age* of a runtime_state row, so they are read with
    # `state_age_seconds` — which subtracts inside SQLite, on `updated_at`.
    #
    # Two traps live here, and the page fell into the first one. `last_ingest_ok`
    # is stamped with no value at all (`mark_state(conn, INGEST_OK_KEY)`), so
    # selecting the `value` column returns NULL on a perfectly healthy box and
    # the card read "última coleta: nunca", in red, permanently — a signal that
    # is wrong every day is one nobody reads on the day it is right (§7).
    # And `updated_at` is UTC (`datetime('now')`) while the logs beside it are
    # local, so comparing it against a naive `datetime.now()` would be silently
    # three hours out; doing the subtraction in SQL is immune to that.
    _, age = db.state_age_seconds(conn, db.INGEST_OK_KEY)
    danfse_since, _ = db.state_age_seconds(conn, db.DANFSE_FAILING_KEY)

    # The month for Início. Same bucketing as the extrato (`created_at`), so
    # the two pages show the same figure.
    try:
        n_retidas = len(retomada.retidas(conn, cfg))
    except sqlite3.Error:
        n_retidas = 0

    return {
        "ambiente": cfg.ambiente,
        "cnpj": cfg.cnpj,
        "mes": ledger.declared_totals(conn, cfg.ambiente,
                                      today.replace(day=1).isoformat()),
        "retidas": n_retidas,
        "days": days,
        "window_start": window_start,
        "rows": rows,
        "pendencias": pend,
        "totals": ledger.declared_totals(conn, cfg.ambiente, window_start),
        "all_time": ledger.declared_totals(conn, cfg.ambiente),
        "eventos": ledger.nota_eventos(conn, cfg.ambiente),
        "suspeitas": ledger.suspected_duplicates(conn, cfg.ambiente),
        "cert_days": cert_days_left(cfg),
        "aliquota": aliquota_estado(cfg),
        "ingest_age": age,
        "danfse_failing_since": danfse_since,
        "emit_since": cfg.emit_since,
        # "Am I correctly set up?" — a different question from the health
        # cards, and the only one a tenant three minutes into their install is
        # asking. Marker reads plus the cached cert parse; nothing probed.
        "pronto": pronto.checklist(cfg, conn),
        # Read here rather than off `pronto` so the banner does not depend on
        # how that item happens to be worded. A deployment with no login at
        # all is not "missing the second factor" — it is unreachable — so the
        # flag is false there and the checklist says the useful thing instead.
        "sem_segundo_fator": _sem_segundo_fator(cfg),
    }


# --- rendering --------------------------------------------------------------

CSS = """
*{box-sizing:border-box}
body{margin:0;background:var(--fundo);color:var(--texto);font:16px/1.55 Sora,system-ui,sans-serif}
main{max-width:1100px;margin:0 auto;padding:1.5rem 1rem 4rem}
h1{font-size:1.3rem;margin:0}
h2{font-size:1rem;margin:2rem 0 .6rem;color:var(--suave);font-weight:600;
text-transform:uppercase;letter-spacing:.06em}
a{color:var(--link)}
.amb{padding:.7rem 1rem;border-radius:.5rem;margin:1rem 0;font-weight:600}
.amb.producao{background:#e7f6ec;border:1px solid #5fb37f;color:#17663a}
.amb.homologacao{background:#fff4e0;border:1px solid #e0a040;color:#8a4b00}
.cards{display:grid;gap:.7rem;grid-template-columns:repeat(auto-fit,minmax(190px,1fr))}
.card{background:var(--cartao);border:1px solid var(--linha);border-radius:.5rem;padding:.8rem 1rem}
.card .k{color:var(--suave);font-size:.78rem;text-transform:uppercase;letter-spacing:.05em}
.card .v{font-size:1.35rem;font-weight:600;margin-top:.2rem}
.card.warn{border-color:#e0a040}.card.warn .v{color:#8a4b00}
.card.bad{border-color:#d9534f}.card.bad .v{color:#a12121}
.card.good .v{color:#17663a}
.money{background:var(--cartao);border:1px solid var(--linha);border-radius:.5rem;padding:1rem}
.money table{width:100%;border-collapse:collapse}
.money td{padding:.25rem 0}.money td:last-child{text-align:right;font-variant-numeric:tabular-nums}
.money tr.net td{border-top:1px solid var(--linha);padding-top:.5rem;font-weight:700;font-size:1.1rem}
.scroll{overflow-x:auto}
table.grid{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums;
font-size:.9rem;min-width:640px}
table.grid th{text-align:left;color:var(--suave);font-weight:600;padding:.4rem .6rem;
border-bottom:1px solid var(--linha);white-space:nowrap}
table.grid td{padding:.35rem .6rem;border-bottom:1px solid var(--linha);white-space:nowrap}
table.grid td.n{text-align:right}
.pill{display:inline-block;padding:.05rem .45rem;border-radius:1rem;font-size:.78rem}
.pill.ok{background:#e7f6ec;color:#17663a}
.pill.att{background:#fff4e0;color:#8a4b00}
.pill.no{background:var(--neutro);color:var(--suave)}
.pill.next{background:#c88a2a;color:#221c12;font-weight:700}
.range a{display:inline-block;padding:.25rem .7rem;border:1px solid var(--linha);
border-radius:.4rem;margin-right:.4rem;text-decoration:none}
.range a.on{background:var(--neutro);color:var(--texto)}
.note{color:var(--suave);font-size:.85rem;margin:.5rem 0}
.dica{color:var(--suave);font-size:.78rem;line-height:1.45;margin:.55rem 0 0}
footer{color:var(--suave);font-size:.8rem;margin-top:3rem;border-top:1px solid var(--linha);
padding-top:.8rem}
form.login{max-width:22rem;margin:15vh auto;background:var(--cartao);
border:1px solid var(--linha);border-radius:.6rem;padding:1.5rem}
form.login label{display:block;color:var(--suave);font-size:.8rem;
text-transform:uppercase;letter-spacing:.05em;margin:.9rem 0 .25rem}
form.login input{width:100%;padding:.55rem .7rem;border-radius:.4rem;
border:1px solid var(--linha);background:var(--campo);color:var(--texto);font:inherit}
form.login input[name=codigo]{font-variant-numeric:tabular-nums;
letter-spacing:.3em;text-align:center}
form.login button{width:100%;margin-top:1.2rem;padding:.6rem;border:0;
border-radius:.4rem;background:var(--texto);color:#fff;font:inherit;font-weight:600;
cursor:pointer}
.erro{background:#fdecec;border:1px solid #d9534f;color:#a12121;
border-radius:.4rem;padding:.5rem .7rem;margin-top:1rem;font-size:.88rem}
.okbox{background:#e7f6ec;border:1px solid #5fb37f;color:#17663a;
border-radius:.4rem;padding:.5rem .7rem;margin-top:1rem;font-size:.88rem}
form.login input[type=file]{padding:.4rem;background:var(--campo)}
.sair{float:right;font-size:.8rem}
.sair button{background:none;border:1px solid var(--linha);border-radius:.4rem;
color:var(--suave);font:inherit;font-size:.8rem;padding:.2rem .6rem;cursor:pointer}
ul.check{list-style:none;margin:0;padding:0}
ul.check li{background:var(--cartao);border:1px solid var(--linha);border-radius:.5rem;
padding:.7rem .9rem;margin-bottom:.5rem}
ul.check li.falta{border-color:#d9534f}
ul.check li.proximo{border-color:#c88a2a;background:#fff4e0}
ul.check .n{font-weight:600}
ul.check .d{display:block;color:var(--suave);font-size:.88rem;margin-top:.15rem}
ul.check .num{display:inline-block;min-width:1.35rem;height:1.35rem;
  line-height:1.35rem;text-align:center;border-radius:1rem;background:var(--neutro);
  color:var(--suave);font-size:.78rem;margin-right:.35rem}
ul.check li.proximo .num{background:#c88a2a;color:#221c12;font-weight:700}
ul.check .ir{display:inline-block;margin-top:.5rem;padding:.3rem .7rem;
  border-radius:.4rem;background:#c88a2a;color:#221c12;font-weight:600;
  text-decoration:none}
.aviso{background:var(--cartao);border:1px solid #e0a040;border-radius:.5rem;
padding:.7rem 1rem;margin:1rem 0}
form.login.largo{max-width:44rem;margin:4vh auto 6vh}
form.login h2{margin:1.6rem 0 .4rem;font-size:.82rem}
.passos{list-style:none;margin:.5rem 0 0;padding:0}
.passos li{border-left:2px solid var(--linha);padding:0 0 .7rem .8rem}
.passos li b{display:block;font-weight:600}
.passos li span{color:var(--suave);font-size:.85rem}
.termo{max-height:20rem;overflow-y:auto;background:var(--campo);
border:1px solid var(--linha);border-radius:.4rem;padding:.2rem 1rem 1rem;
margin:.6rem 0}
.termo h2{margin:1.4rem 0 .2rem;color:var(--suave)}
.termo h3{font-size:.92rem;margin:1.3rem 0 .3rem;color:var(--texto);
text-transform:none;letter-spacing:0}
.termo p,.termo li{font-size:.88rem;color:var(--texto)}
.termo ul{padding-left:1.1rem;margin:.4rem 0}
form.login .aceite{display:flex;gap:.6rem;align-items:flex-start;margin:1rem 0 0}
form.login .aceite input{width:auto;margin-top:.25rem;flex:0 0 auto}
form.login .aceite label{text-transform:none;letter-spacing:0;font-size:.9rem;
color:var(--texto);margin:0}
/* A phone is 360-430 CSS px. Everything here was sized for a desktop and the
   panel is the tenant's whole view of the deployment, so it is the surface
   most likely to be opened on one. Only spacing and type scale change; no
   layout is hidden, because a checklist item a tenant cannot see is a step
   they will not take. */
@media (max-width: 34rem){
main{padding:1rem .7rem 3rem}
h1{font-size:1.15rem}
h2{margin:1.4rem 0 .5rem}
.cards{grid-template-columns:repeat(auto-fit,minmax(8.5rem,1fr));gap:.5rem}
.card{padding:.6rem .7rem}
.card .v{font-size:1.15rem}
.money{padding:.8rem}
.amb{padding:.6rem .8rem}
form.login{margin:1.5rem auto;padding:1.1rem;max-width:100%}
form.login.largo{margin:1rem auto 3rem;padding:1.1rem}
ul.check li{padding:.6rem .7rem}
.sair{float:none;display:block;margin-bottom:.6rem}
footer{margin-top:2rem}
}
"""


def _card(key: str, value: str, level: str = "") -> str:
    return (f'<div class="card {level}"><div class="k">{html.escape(key)}</div>'
            f'<div class="v">{value}</div></div>')


def _health_cards(d: dict) -> str:
    out = []

    days = d["cert_days"]
    if days is None:
        out.append(_card("certificado", '<a href="/certificado">?</a>', "warn"))
    else:
        lvl = "bad" if days <= CERT_ALARM_DAYS else "warn" if days <= CERT_WARN_DAYS else "good"
        out.append(_card("certificado",
                         f'<a href="/certificado">{days} dias</a>', lvl))

    # The disclosed rate sits beside the certificate deliberately: both are
    # things that stop being right on a calendar rather than by breaking, and
    # the certificate card is the proof that a countdown in front of the
    # operator is what makes those get acted on (§7).
    ali = d.get("aliquota")
    if ali:
        out.append(_card(
            "alíquota",
            f'<a href="/aliquota">{formato.percentual(ali["valor"])}</a>',
            "warn" if ali["stale"] else "good"))

    age = d["ingest_age"]
    if age is None:
        out.append(_card("última coleta", "nunca", "bad"))
    else:
        stale = age > STALE_INGEST_SECONDS
        out.append(_card("última coleta",
                         f"{int(age // 60)} min" if age >= 60 else f"{int(age)} s",
                         "bad" if stale else "good"))

    n_pend = len(d["pendencias"])
    out.append(_card("pendências", str(n_pend), "bad" if n_pend else "good"))

    failing = d["danfse_failing_since"]
    out.append(_card("DANFSe", "falhando" if failing else "ok",
                     "bad" if failing else "good"))

    return '<div class="cards">' + "".join(out) + "</div>"


def _money(d: dict) -> str:
    t = d["totals"]
    sub = ""
    if t["substituidas"]:
        sub = (f'<tr><td>substituídas ({t["n_substituidas"]}) '
               f'<span class="note">— valor mantido na nota substituta</span></td>'
               f'<td>R$ {brl(t["substituidas"])}</td></tr>')
    return f"""<div class="money"><table>
<tr><td>autorizadas ({t['n']} notas)</td><td>R$ {brl(t['autorizadas'])}</td></tr>
<tr><td>canceladas ({t['n_canceladas']})</td><td>− R$ {brl(t['canceladas'])}</td></tr>
{sub}
<tr class="net"><td>declarado no período</td><td>R$ {brl(t['liquidas'])}</td></tr>
</table></div>"""


def _day_table(d: dict) -> str:
    body = []
    for r in d["rows"]:
        w, rc = r["washes"], r["recharges"]
        wp, rp = w["problema"] + w["sem_nota"], rc["problema"] + rc["sem_nota"]
        pre = ' <span class="pill no">pré-corte</span>' if (
            d["emit_since"] and r["day"] < d["emit_since"]) else ""
        body.append(
            f'<tr><td>{formato.data(r["day"])}{pre}</td>'
            f'<td class="n">{w["n"]}</td><td class="n">R$ {brl(w["cents"])}</td>'
            f'<td class="n">{w["ok"]}</td><td class="n">{wp or ""}</td>'
            f'<td class="n">{rc["n"]}</td><td class="n">R$ {brl(rc["cents"])}</td>'
            f'<td class="n">{rc["ok"]}</td><td class="n">{rp or ""}</td>'
            '</tr>')
    return ('<div class="scroll"><table class="grid">'
            '<tr><th></th><th colspan="4">Lavagens e secagens</th>'
            '<th colspan="4">Recargas de crédito</th></tr>'
            '<tr><th>Dia</th>'
            '<th>Vendas</th><th>Valor</th><th>Com nota</th><th>Sem nota</th>'
            '<th>Vendas</th><th>Valor</th><th>Com nota</th><th>Sem nota</th>'
            '</tr>' + "".join(body) + "</table></div>")


def _pendencias(d: dict) -> str:
    if not d["pendencias"]:
        return '<p class="note">Nenhuma. Toda venda do período tem nota emitida.</p>'
    rows = "".join(
        f'<tr><td>{formato.data(p["day"])}</td><td>{p["kind"]}</td>'
        f'<td>{html.escape(p["key"])}</td>'
        f'<td class="n">R$ {brl(p["cents"])}</td>'
        f'<td>{html.escape(p["status"])}</td></tr>' for p in d["pendencias"])
    return ('<div class="scroll"><table class="grid"><tr><th>Dia</th><th>Tipo</th>'
            '<th>Código da venda</th><th>Valor</th><th>Situação</th></tr>'
            + rows + "</table></div>")


def _eventos(d: dict) -> str:
    """The cancellations worklist — heading included, and empty when there is
    no work.

    It used to close with an instruction to run `washfiscal cancelada`. That is
    the right advice for whoever holds the shell and unreachable for everyone
    else: on a self-hosted install the operator is a laundromat owner with a
    browser, so the single paragraph under this heading was a standing
    suggestion they could not act on. An empty worklist is not a finding, and
    `_money` already carries the `canceladas (0)` line — the concept stays
    visible exactly where it is checkable, which is the §4.9 rule that declared
    money is never one number.

    What must never be hidden is `suspeitas`: that is the §4.6b tripwire
    computed over invoices, and it found all 80 duplicate notas. It renders
    whether or not any event has been recorded.
    """
    parts = []
    if d["suspeitas"]:
        rows = "".join(
            f'<tr><td>nº {s["n_dps"]}</td><td class="n">R$ {brl(s["total_cents"])}</td>'
            f'<td>{html.escape((s["created_at"] or "")[:10])}</td></tr>'
            for s in d["suspeitas"])
        parts.append(
            f'<p class="note"><b>{len(d["suspeitas"])} nota(s) de recarga com o '
            'valor exato de uma lavagem do mesmo dia e sem cancelamento '
            'registrado.</b> Pode ser duplicata — confira antes de considerar o '
            'total acima correto. Uma recarga legítima do mesmo valor aparece '
            'aqui e pode ser ignorada.</p>'
            '<div class="scroll"><table class="grid"><tr><th>nota</th>'
            f'<th>valor</th><th>emitida</th></tr>{rows}</table></div>')
    if d["eventos"]:
        rows = "".join(
            f'<tr><td>{("nº " + str(e["n_dps"])) if e["n_dps"] else "—"}</td>'
            f'<td>{html.escape(e["tipo"])}</td>'
            f'<td class="n">R$ {brl(e["total_cents"] or 0)}</td>'
            f'<td>{html.escape(e["ocorrido_em"] or "—")}</td>'
            f'<td>{html.escape(e["motivo"] or "")}</td></tr>'
            for e in d["eventos"])
        parts.append('<div class="scroll"><table class="grid"><tr><th>nota</th>'
                     '<th>evento</th><th>valor</th><th>quando</th><th>motivo</th>'
                     f'</tr>{rows}</table></div>')
    if not parts:
        return ""
    return ('<h2>Cancelamentos e substituições</h2>' + "".join(parts))


def dica_aplicativos() -> str:
    """The one place that says where the six digits come from.

    It sits under the code field on the login page and nowhere else in the
    panel: every other form asking for a code is behind a session, so whoever
    is reading it produced a code minutes ago and already knows. `admin-senha`
    prints the same names at enrolment, which is the moment the choice is
    actually made.

    Both links open in a new tab — a login form loses the typed password to a
    navigation, and someone who clicks this is by definition mid-form. They go
    to the vendors' own pages rather than to a store, because a Play Store link
    is a dead end on an iPhone. `Referrer-Policy: no-referrer` is already sent
    on every response, so the click does not tell Google or Microsoft which
    hostname this panel lives at.
    """
    links = " · ".join(
        f'<a href="{html.escape(url)}" target="_blank" rel="noopener">'
        f'{html.escape(nome)}</a>'
        for nome, url in auth.APLICATIVOS)
    return ('<p class="dica">Os seis dígitos vêm de um aplicativo autenticador '
            f'no seu celular — por exemplo {links}. Qualquer aplicativo de '
            'código de verificação serve: se você já usa um, cadastre este '
            'sistema nele.</p>')


def campos_confirmacao(cfg: Config) -> str:
    """Senha, plus the code only where an authenticator is enrolled.

    The `form.login` half of the rule `render_login` already applies to itself
    and `auth.sem_segundo_fator` states once for the whole panel. Every page
    that asks to be confirmed goes through one of the two, so a password-only
    tenant never meets a field they cannot fill.
    """
    senha = ('<label for="s">senha</label>\n'
             '<input id="s" name="senha" type="password"'
             ' autocomplete="current-password">')
    if auth.sem_segundo_fator(cfg.data_dir):
        return f'<p class="note">{html.escape(auth.nota_sem_fator())}</p>{senha}'
    return (senha + '\n<label for="c">código do aplicativo</label>\n'
            '<input id="c" name="codigo" inputmode="numeric"'
            ' autocomplete="one-time-code" maxlength="6" pattern="[0-9]*">')


def render_login(erro: str = "", dois_fatores: bool = True,
                 pedir_usuario: bool = True) -> str:
    """One error string for every failure — wrong user, wrong password, wrong
    code, replayed code, all of it. Telling the visitor *which* factor was
    right is the whole value of having two.

    **The code field appears only when a second factor is actually enrolled.**
    It used to be unconditional, which since `5c62e2b` made password-only
    homologação tenants — the whole point of that relaxation — meet a field
    asking for six digits from an authenticator nobody had given them, on the
    first screen of the product. Leaving it blank logged them in, so the field
    taught them that a security control here is decorative.

    `dois_fatores` is passed in rather than read from a module-level
    `Credentials`, so this stays a pure renderer and the caller cannot forget
    which deployment it is describing. It defaults to showing the field: a
    wrong default here should over-ask, never under-ask.

    This does not change what is *checked*. `Credentials.check` branches on
    whether a secret is enrolled and never on whether a code was sent (§4.9),
    so hiding the input cannot walk past an authenticator that exists — and if
    the two ever disagreed, the check is the half that decides.

    **The user field appears only where there is a user to choose**
    (`pedir_usuario`). On a panel only this PC reaches (`auth.painel_local`,
    AutoNF Windows) there is one login, made by the installer, and the owner
    never picked a name for it: asking for one made them guess, while
    Primeiros passos said "apenas senha" (0.1.6 test). The handler supplies
    the enrolled name there instead (`do_POST`), so the check is the same.
    """
    box = f'<div class="erro">{html.escape(erro)}</div>' if erro else ""
    if pedir_usuario:
        usuario = """<label for="u">usuário</label>
<input id="u" name="usuario" autocomplete="username" autofocus>
"""
        foco_senha = ""
    else:
        usuario = ""
        foco_senha = " autofocus"
    if dois_fatores:
        fator = f"""<label for="c">código do aplicativo</label>
<input id="c" name="codigo" inputmode="numeric" autocomplete="one-time-code"
 maxlength="6" pattern="[0-9]*">
{dica_aplicativos()}"""
    else:
        fator = ""
    return f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Painel: entrar</title><style>{CSS}</style></head><body>
<form class="login" method="post" action="/entrar">
<h1>Auditoria fiscal</h1>
<p class="note">Acesso restrito ao operador.</p>
{usuario}<label for="s">senha</label>
<input id="s" name="senha" type="password" autocomplete="current-password"{foco_senha}>
{fator}
<button type="submit">Entrar</button>
{box}
</form></body></html>"""


def render_certificado(cfg: Config, d: dict, erro: str = "",
                       ok: str = "") -> str:
    """The certificate page: always says what is installed, and offers the
    upload only while the window the operator just opened is still open."""
    dias = d["cert_days"]
    if dias is None:
        estado = '<div class="erro">Não foi possível ler o certificado instalado.</div>'
    else:
        nivel = ("bad" if dias <= CERT_ALARM_DAYS else
                 "warn" if dias <= CERT_WARN_DAYS else "good")
        estado = ('<div class="cards">'
                  + _card("validade restante", f"{dias} dias", nivel)
                  + _card("titular", html.escape(d.get("cert_titular") or "—"))
                  + _card("vence em", html.escape(d.get("cert_expira") or "—"))
                  + "</div>")

    if d["janela"]:
        minutos = max(1, d["janela"] // 60)
        acao = f"""<p class="note">A janela de envio fica aberta por mais
{minutos} min. Envie o arquivo .pfx renovado e a senha que você definiu ao
exportá-lo — ela é usada só para abrir o arquivo e não fica guardada.</p>
<form class="login" method="post" action="/certificado" enctype="multipart/form-data">
<label for="a">arquivo .pfx</label>
<input id="a" name="arquivo" type="file" accept=".pfx,.p12" required>
<label for="p">senha do arquivo</label>
<input id="p" name="senha" type="password" autocomplete="off">
<button type="submit">Instalar certificado</button>
</form>"""
    else:
        acao = f"""<p class="note">Para trocar o certificado, confirme o seu
acesso. A janela de envio abre por 15 minutos — depois disso fecha
sozinha.</p>
<form class="login" method="post" action="/certificado/janela">
{campos_confirmacao(cfg)}
<button type="submit">Abrir janela de envio</button>
</form>"""

    avisos = ""
    if erro:
        avisos += f'<div class="erro">{html.escape(erro)}</div>'
    if ok:
        avisos += f'<div class="okbox">{html.escape(ok)}</div>'
    return f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Painel: certificado</title><style>{CSS}</style></head><body><main>
<h1>Certificado A1</h1>
{avisos}
<h2>Instalado</h2>
{estado}
<h2>Substituir</h2>
{acao}
<footer>Quando o certificado vence, a emissão não piora: ela para. O mesmo
arquivo assina a nota e abre a conexão com a SEFIN. O anterior é guardado
antes da troca.</footer>
</main></body></html>"""


def render_aliquota(cfg: Config, d: dict, erro: str = "",
                    ok: str = "", tentado: str = "") -> str:
    """The disclosed-rate page (§4.4c).

    It states the current rate and how long since anyone stood behind it,
    then offers one form that does both jobs — changing the number and
    re-confirming it unchanged are the same act, because what goes stale is
    the *confirmation*, not the digits. Pre-filling the field with the live
    value is what makes "still 6%" a click rather than a retype.
    """
    stale, dias = d["stale"], d["dias"]
    if dias is None:
        idade = ("nunca confirmada nesta instalação" if d["fonte"] == "env"
                 else "confirmada em data ilegível")
    else:
        idade = f"confirmada há {dias} dia{'s' if dias != 1 else ''}"
    cards = ('<div class="cards">'
             + _card("alíquota declarada", formato.percentual(d["valor"]),
                     "warn" if stale else "good")
             + _card("origem", "confirmada aqui" if d["fonte"] == "marcador"
                     else "veio da instalação")
             + _card("confirmação", idade, "warn" if stale else "")
             + "</div>")

    aviso = ""
    if stale:
        aviso = """<div class="erro"><strong>Confirme sua alíquota.</strong>
<p>Este é o percentual que sai impresso em todas as notas como carga
tributária aproximada (Lei 12.741/2012). Ele acompanha a sua faixa do Simples
Nacional, que muda conforme o faturamento dos últimos 12 meses — e uma
alíquota desatualizada não dá erro nenhum: a nota é autorizada normalmente,
apenas declarando um número errado.</p>
<p>Confirme com seu contador. Se continuar a mesma, é só enviar de novo.</p>
</div>"""

    avisos = ""
    if erro:
        avisos += f'<div class="erro">{html.escape(erro)}</div>'
    if ok:
        avisos += f'<div class="okbox">{html.escape(ok)}</div>'
    return f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Painel: alíquota</title><style>{CSS}</style></head><body><main>
<h1>Alíquota declarada</h1>
<p class="note"><a href="/emissao">ver uma nota de exemplo</a></p>
{avisos}
{aviso}
<h2>Atual</h2>
{cards}
<h2>Confirmar ou alterar</h2>
<p class="note">Vale a partir das próximas notas — as já emitidas não mudam
(uma nota autorizada só se corrige por cancelamento ou substituição). O
sistema reinicia sozinho em alguns segundos para passar a usar o novo valor.</p>
<form class="login" method="post" action="/aliquota">
<label for="v">alíquota (%)</label>
<input id="v" name="valor" inputmode="decimal" required
 value="{html.escape(tentado or d["valor"])}">
{campos_confirmacao(cfg)}
<button type="submit">Confirmar alíquota</button>
</form>
<footer>Zero não é uma opção: uma nota com 0,00% declara o serviço como isento
de tributos. O número certo é a alíquota efetiva do seu Simples — a mesma que
seu contador usa no DAS.</footer>
</main></body></html>"""


# What each checklist item is called, and the page that fixes it. `login`,
# `cutover` and `policy` have no link on purpose: all three are set outside the
# panel (§4.9 keeps the login and `.env` off every web form), and a link that
# leads somewhere unable to change the thing is worse than none.
ITENS_ROTULOS: dict[str, tuple[str, str]] = {
    "certificado": ("Certificado A1", "/certificado"),
    "login": ("Login do operador", ""),
    "termo": ("Termo de responsabilidade", "/termo"),
    "fiscal": ("Dados fiscais da nota", "/configuracao"),
    "aliquota": ("Alíquota declarada", "/aliquota"),
    "portal": ("Identificação da empresa", "/configuracao"),
    # `feed` is the setting and `ingest` is its consequence, so they are named
    # apart. They used to be one line pointing at /credenciais, which is how a
    # tenant with no VendPago credentials was shown a database error instead of
    # the step they had not done.
    "feed": ("Conexão com o portal de vendas", "/credenciais"),
    "ingest": ("Vendas já coletadas", ""),
    "cutover": ("Ambiente e corte", ""),
    "policy": ("Emissão automática", ""),
}


def proximo_passo(itens: dict) -> str | None:
    """The first unfinished configuration step the tenant can actually act on.

    One step at a time is the whole point. Six equal red items is a list, not a
    path, and a tenant reading it has to work out for themselves that the
    certificate has to precede the fiscal import and that nothing at all
    happens until the sales feed is connected. That ordering is knowledge this
    program has and they do not.

    **Items with no page are skipped**, and that is not a detail. `login` is
    `ok: false` for a password-only deployment — a legitimate, deliberate state
    in homologação (§4.9) — and it is set outside the panel, so pointing at it
    would park every such tenant on a "next step" with nowhere to go and hide
    the feed behind it forever. Same reasoning as `ITENS_ROTULOS` giving those
    items no link: naming something the page cannot help with is worse than
    naming nothing. They stay visible as items; they are just never *the*
    instruction, and `ok` is still the conjunction, so nothing reads as ready.
    """
    for chave in pronto.ITENS_CONFIGURACAO:
        item = itens.get(chave)
        if item is None or item["ok"]:
            continue
        if not ITENS_ROTULOS.get(chave, ("", ""))[1]:
            continue
        return chave
    return None


def _check_lista(itens: dict, chaves: tuple[str, ...], defeito: bool,
                 proximo: str | None = None) -> str:
    """One section of the checklist.

    `defeito` is a parameter rather than a constant because the two sections
    fail differently and must not look alike: a missing certificate is
    something broken, and homologação is a step the tenant has simply not taken
    yet. Rendering both in red is how a correctly-configured pilot reads as
    broken (`pronto`'s docstring).

    `proximo` marks exactly one item as the one to do now. The configuration
    section is numbered because its order is real (`ITENS_CONFIGURACAO`);
    the operação section is not, because those two are a moment rather than a
    sequence and numbering them would imply the tenant works through them.
    """
    linhas = []
    for i, chave in enumerate(chaves, start=1):
        item = itens.get(chave)
        if item is None:
            continue
        rotulo, href = ITENS_ROTULOS.get(chave, (chave, ""))
        nome = html.escape(rotulo)
        if href:
            nome = f'<a href="{href}">{nome}</a>'
        classes = []
        if item["ok"]:
            pill = '<span class="pill ok">ok</span>'
        elif chave == proximo:
            pill = '<span class="pill next">próximo</span>'
            classes += ["falta", "proximo"]
        elif defeito:
            pill = '<span class="pill att">falta</span>'
            classes.append("falta")
        else:
            pill = '<span class="pill no">ainda não</span>'
        num = f'<span class="num">{i}</span>' if defeito else ""
        acao = ""
        if chave == proximo and href:
            acao = f'<a class="ir" href="{href}">Resolver agora →</a>'
        linhas.append(
            f'<li class="{" ".join(classes)}">{num}{pill} '
            f'<span class="n">{nome}</span>'
            f'<span class="d">{html.escape(item["detalhe"])}</span>{acao}</li>')
    return '<ul class="check">' + "".join(linhas) + "</ul>"


def render_comecar(d: dict) -> str:
    """The onboarding checklist (`docs/onboarding.md` §3).

    It answers "am I correctly set up?", which the audit view beside it does
    not: every block there watches a working deployment for signs it has
    stopped, and reports the healthy absence of work on one that has never run.

    The two sections are the design. Collapsing them into a single ready/not
    line is how a tenant ends up believing they declare tax when `POLICY=off`
    means nothing has ever been emitted — so the page says both halves out
    loud, and says them in the tenant's language rather than in variable names.
    """
    p = d["pronto"]
    proximo = proximo_passo(p["itens"])
    faltam = [k for k in pronto.ITENS_CONFIGURACAO if not p["itens"][k]["ok"]]
    # Verb and noun both, because the commonest state of this page — one item
    # left — reads "Faltam 1 passo" to the tenant it is written for.
    um = len(faltam) == 1
    conta = (f'{"Falta" if um else "Faltam"} {len(faltam)} '
             f'{"passo" if um else "passos"} para a configuração ficar '
             'completa.')
    if p["ok"]:
        topo = ('<div class="okbox">Tudo pronto: a configuração está completa e '
                'este ambiente está emitindo.</div>')
    elif proximo:
        rotulo, href = ITENS_ROTULOS[proximo]
        # Naming the next step in the banner as well as marking it in the list
        # is deliberate: on a phone the list is below the fold, and this is the
        # sentence a tenant reads before scrolling.
        topo = (f'<div class="aviso"><b>Próximo passo: '
                f'<a href="{href}">{html.escape(rotulo)}</a>.</b><br>{conta} '
                'Faça um de cada vez, na ordem abaixo — a ordem importa.</div>')
    elif faltam:
        # Everything the panel can fix is done, and something is still open —
        # in practice the authenticator on a password-only tenant, which is set
        # outside the panel. Saying "configuração completa" here would be the
        # page telling a tenant they had finished a step they had not.
        topo = (f'<div class="aviso">{conta} O que resta não se resolve por '
                'esta página — está na lista abaixo, e quem instalou o '
                'sistema é quem faz.</div>')
    else:
        topo = ('<div class="okbox">A configuração está completa. O que '
                'falta é entrar em operação — veja a segunda lista.</div>')
    return f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Painel: começar</title><style>{CSS}</style></head><body><main>
<h1>Começar</h1>
{topo}
<h2>Configuração</h2>
{_check_lista(p["itens"], pronto.ITENS_CONFIGURACAO, defeito=True,
              proximo=proximo)}
<h2>Entrada em operação</h2>
<p class="note">Estes dois não são defeitos: são o momento em que a lavanderia
passa a declarar de verdade. Ficam nas mãos de quem instalou o sistema:
foram definidos na instalação e nenhuma página aqui pode alterá-los.</p>
{_check_lista(p["itens"], pronto.ITENS_OPERACAO, defeito=False)}
<footer>Esta página só lê o que já está guardado — não consulta a SEFIN, o
portal de vendas nem a adquirente. Atualizá-la não custa nada a ninguém.</footer>
</main></body></html>"""


def render(d: dict, logged_in: bool = False) -> str:
    amb = d["ambiente"]
    banner = (
        '<div class="amb producao">PRODUÇÃO — notas com valor fiscal real</div>'
        if amb == "producao" else
        '<div class="amb homologacao">HOMOLOGAÇÃO — ambiente de teste. '
        'Todas as notas abaixo são <b>sem valor fiscal</b> e não declaram '
        'imposto nenhum.</div>')
    rng = " ".join(
        f'<a class="{"on" if w == d["days"] else ""}" href="?dias={w}">{w} dias</a>'
        for w in WINDOWS)
    at = d["all_time"]
    cut = ""
    if d["emit_since"]:
        cut = (f'<p class="note">Emissão automática começou em '
               f'{d["emit_since"]}. Vendas anteriores a essa data foram '
               'declaradas à mão e nunca são faturadas por este sistema.</p>')
    # Navigation (the links that used to sit here, and the "sair" button)
    # is the menu's now: every logged-in page wears it (casca.py).
    # An incomplete checklist is said once, at the top, and only when it is
    # true — the audit numbers below are still correct and still worth reading,
    # so this points at /comecar rather than replacing the page. Counted over
    # the configuration items alone: homologação and POLICY=off are ordinary
    # states of a correctly-installed tenant, and a banner that fires on them
    # would be permanent for every tenant's first weeks and therefore ignored
    # by the time it meant something.
    incompleto = ""
    p = d.get("pronto")
    if logged_in and p:
        faltam = sum(1 for k in pronto.ITENS_CONFIGURACAO
                     if not p["itens"][k]["ok"])
        if faltam:
            incompleto = (
                f'<div class="aviso">A configuração ainda tem {faltam} '
                f'{"item pendente" if faltam == 1 else "itens pendentes"}. '
                '<a href="/comecar">Ver o que falta →</a></div>')

    # The second factor, said louder than the checklist line and only to
    # someone already logged in — an anonymous visitor must never be told that
    # this deployment is a password away, which is why it is not on
    # `render_login`. Its own box, above the pending-items line: the tenant
    # will clear the other items over their first days and this one is the one
    # that stops the panel opening the day they go live.
    sem_2fa = ""
    if logged_in and d.get("sem_segundo_fator"):
        sem_2fa = (
            '<div class="erro"><strong>Ative o autenticador.</strong>'
            '<p>Este painel está protegido apenas por senha. Ele instala o '
            'certificado digital, define a alíquota que sai em todas as notas, '
            'decide o CPF que vai na nota de um cliente e o que é descontado '
            'do extrato — e responde pela internet.</p>'
            '<p>Peça a quem instalou o sistema para cadastrar o seu '
            'aplicativo autenticador. <strong>Em produção esta página não '
            'abre sem ele</strong>: a emissão das notas continua normal, mas '
            'você fica sem esta tela.</p></div>')
    return f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Painel: auditoria</title><style>{CSS}</style></head><body><main>
<h1>Detalhes técnicos</h1>
<p class="note">CNPJ {html.escape(formato.documento(d['cnpj']))} · gerado agora, direto do banco</p>
{banner}
{sem_2fa}
{incompleto}
<h2>Situação</h2>
{_health_cards(d)}
<h2>Movimento</h2>
<div class="range">{rng}</div>
{_money(d)}
{cut}
{_day_table(d)}
<h2>Pendências</h2>
{_pendencias(d)}
{_eventos(d)}
<footer>Total desde o início neste ambiente: R$ {brl(at['liquidas'])} líquidas
em {at['n']} notas ({at['n_canceladas']} canceladas).
Esta página só lê o banco — nada aqui altera nota nenhuma.</footer>
</main></body></html>"""


# --- serving ----------------------------------------------------------------

MAX_LOGIN_BODY = 4096   # a login form is ~100 bytes; anything larger is not one
# /configuracao posts fifteen fields, two of them free text up to 120 chars.
# Its own ceiling rather than a bigger shared one: the login form has no reason
# to accept four times what it needs, and an oversized body here has to be
# refused out loud (see `_do_configuracao`) instead of arriving as fifteen
# blank fields and being reported as fifteen validation errors.
MAX_CONFIG_BODY = 16384
# Pages only an AutoNF Windows panel serves (`auth.painel_local`).
PAGINAS_LOCAIS = ("/acesso", "/producao", "/muse")
POSTS_LOCAIS = ("/acesso/ligar", "/acesso/desligar", "/producao/agendar",
                "/producao/cancelar", "/muse/ligar", "/muse/desligar",
                "/muse/nova-senha", "/muse/testar")
MAX_UPLOAD_BODY = certificado.MAX_PFX_BYTES + 8192   # the .pfx plus form overhead


class _Handler(BaseHTTPRequestHandler):
    cfg: Config
    creds: auth.Credentials
    # Set only while this deployment has no login at all, and dropped the
    # moment one is enrolled. Its presence IS the enrolment mode: `None` means
    # `/inscrever` does not exist, which is the state every deployment that has
    # ever been set up is permanently in.
    inscricao: inscricao.Inscricao | None
    sessions: auth.Sessions
    throttle: auth.Throttle
    used_codes: auth.UsedCodes
    janela: certificado.Janela
    # Per-service cooldown on the 'testar conexão' button. Shared
    # by every handler, which is the point: it exists to keep a
    # page with a button on it from hammering somebody else's
    # login endpoint (conexao).
    testes: conexao._Limite
    importacoes: conexao._Limite
    server_version = "WashFiscal"
    sys_version = ""

    def log_message(self, fmt, *args):  # noqa: A003 - stdlib signature
        # `_source()`, not `address_string()`. Behind cloudflared every request
        # arrives from 127.0.0.1, so the socket address attributed the entire
        # request log to localhost: the login lines named the caller and
        # everything an authenticated session then *did* was anonymous. Same
        # header and same caveat as `_who()` below — unvalidated, so a lead
        # rather than evidence, which is still strictly more than "127.0.0.1".
        log.info("%s %s", self._source(), fmt % args)

    def _source(self) -> str:
        """`_who()`, usable from the logging path.

        `log_error` runs on a malformed request line, before `parse_request`
        has set `self.headers` — and logging a request must not raise while
        refusing it.
        """
        if getattr(self, "headers", None) is None:
            return self.client_address[0] if self.client_address else "?"
        return self._who()

    # --- authentication -----------------------------------------------------

    @property
    def _token(self) -> str | None:
        return auth.read_cookie(self.headers.get("Cookie"))

    def _user(self) -> str | None:
        """Who is logged in — or None. With no credentials configured this
        returns None and the gate below is skipped entirely: `serve` has
        already guaranteed we are bound to loopback in that case."""
        return self.sessions.touch(self._token)

    def _secure_cookie(self) -> bool:
        """Whether *this* request reached us over TLS.

        Read per request from `X-Forwarded-Proto` rather than decided once
        from the bind address, because the deployment that matters is
        cloudflared terminating TLS and proxying to 127.0.0.1: the bind is
        loopback while the page is public https. Trusting the header costs
        nothing an attacker wants — the worst a forged one does is hand its
        sender a Secure cookie their own plain-http connection then refuses to
        send back.
        """
        return (self.headers.get("X-Forwarded-Proto", "").strip().lower()
                == "https")

    def _who(self) -> str:
        """The key the throttle counts against — who cloudflared says is
        calling, not which socket the request came in on.

        Behind the tunnel every request arrives from 127.0.0.1, so counting the
        socket made the throttle a single shared bucket: forty failed logins
        from anywhere on the internet, trivial to send and to sustain, and the
        operator's own page answers 429 — including the path that renews the
        certificate. Same trust as `_secure_cookie`, and it buys the same kind
        of thing: forging this header only splits the forger's own bucket, and
        `auth.THROTTLE_GLOBAL_CEILING` is what still counts everyone together.
        """
        for header in ("Cf-Connecting-Ip", "X-Forwarded-For"):
            reported = self.headers.get(header, "").split(",")[0].strip()
            if reported:
                return reported[:64]   # bounded: it is an unvalidated header
        return self.client_address[0] if self.client_address else "?"

    # The path the menu marks as open, set only once the visitor is known to
    # be logged in (or the login is waived). None = the page goes out with the
    # colours and the ambiente strip but no menu (casca.py).
    _menu: str | None = None
    _pendentes: int = 0

    def do_GET(self) -> None:  # noqa: N802 - stdlib signature
        url = urlparse(self.path)
        self._menu = None
        if url.path == "/fonte":
            # The panel's typeface, the same file the portal serves. Public:
            # the login page uses it too, and it carries nothing.
            self._respond(200, inicio_fonte(), "font/woff2",
                          [("Cache-Control", "public, max-age=604800")])
            return
        if self.inscricao is not None:
            self._inscricao_get(url)
            return
        if self.creds.configured:
            user = self._user()
            if url.path == "/entrar":
                if user:
                    self._redirect("/")
                else:
                    self._respond(200, render_login(
                        dois_fatores=self.creds.dois_fatores,
                        pedir_usuario=not auth.painel_local()).encode(),
                        "text/html; charset=utf-8")
                return
            if not user:
                # 303 rather than 401: this is a browser page, and a login form
                # the operator can type into beats a modal they cannot style.
                self._redirect("/entrar")
                return
            self._menu = url.path
            if url.path == "/certificado":
                self._respond(200, self._cert_page().encode(),
                              "text/html; charset=utf-8")
                return
            if url.path == "/emissao":
                # Pure rendering: no database, no network, nothing reserved
                # (nota_preview's docstring). Refreshing it costs a few ms.
                self._respond(200,
                              nota_preview.render(self.cfg, CSS).encode(),
                              "text/html; charset=utf-8")
                return
            if url.path == "/aliquota":
                self._respond(200, self._aliquota_page().encode(),
                              "text/html; charset=utf-8")
                return
            if url.path == "/configuracao":
                self._respond(200, configuracao.render(
                    self.cfg, CSS,
                    configuracao.valores_atuais(self.cfg)).encode(),
                    "text/html; charset=utf-8")
                return
            if url.path == "/credenciais":
                self._respond(200, credenciais.render(
                    self.cfg, CSS,
                    credenciais.valores_atuais(self.cfg)).encode(),
                    "text/html; charset=utf-8")
                return
            if url.path == "/comecar":
                self._respond(200, self._comecar_page().encode(),
                              "text/html; charset=utf-8")
                return
            if url.path == "/termo":
                self._respond(200, termo.render_pagina(
                    CSS, self.cfg, termo.ler(self.cfg.data_dir)).encode(),
                    "text/html; charset=utf-8")
                return
            if url.path == "/retidas":
                self._respond(200, retidas.render(self.cfg).encode(),
                              "text/html; charset=utf-8")
                return
            if url.path == "/identificar":
                self._respond(200,
                              solicitar.render_identificar(self.cfg).encode(),
                              "text/html; charset=utf-8")
                return
            if url.path == "/cancelar":
                self._respond(200,
                              solicitar.render_cancelar(self.cfg).encode(),
                              "text/html; charset=utf-8")
                return
            if url.path in PAGINAS_LOCAIS and auth.painel_local():
                self._respond(200, self._pagina_local(url.path).encode(),
                              "text/html; charset=utf-8")
                return
            if url.path in ("/extrato", "/extrato.csv"):
                self._extrato(url)
                return
            if url.path in ("/conferencia", "/conferencia.csv"):
                self._conferencia(url)
                return
        if not self.creds.configured:
            self._menu = url.path      # `--sem-login`: loopback only
        if url.path == "/ajuda":
            self._respond(200, inicio.render_ajuda(
                CSS, list(explicacoes.EXPLICACOES.items())).encode(),
                "text/html; charset=utf-8")
            return
        if url.path not in ("/", "/index.html", "/saude", "/vendas",
                            "/pendencias"):
            self._respond(404, b"nao encontrado", "text/plain; charset=utf-8")
            return
        try:
            days = int(parse_qs(url.query).get("dias", [DEFAULT_WINDOW])[0])
        except ValueError:
            days = DEFAULT_WINDOW
        days = days if days in WINDOWS else DEFAULT_WINDOW

        started = time.perf_counter()
        try:
            conn = sqlite3.connect(
                f"file:{self.cfg.data_dir / 'washfiscal.db'}?mode=ro", uri=True)
        except sqlite3.Error as exc:
            # Same fresh-container case as `_comecar_page`, but `collect` reads
            # a 30-day window off half the schema and has nothing to show
            # without it. An explanation the operator can act on beats the
            # dropped connection this used to answer with.
            log.warning("audit view sem banco de dados: %s", exc)
            self._respond(503, _SEM_BANCO.encode(),
                          "text/html; charset=utf-8")
            return
        conn.row_factory = sqlite3.Row
        try:
            d = collect(conn, self.cfg, days)
        finally:
            conn.close()
        self._pendentes = d.get("retidas", 0)
        if url.path == "/saude":
            body = render(d, logged_in=self.creds.configured).encode()
        elif url.path == "/vendas":
            janelas = " ".join(
                f'<a class="{"on" if w == d["days"] else ""}" '
                f'href="?dias={w}">{w} dias</a>' for w in WINDOWS)
            body = inicio.render_vendas(
                d, CSS, _day_table(d), _pendencias(d), janelas,
                _money(d)).encode()
        elif url.path == "/pendencias":
            body = inicio.render_pendencias(d, CSS).encode()
        else:
            body = inicio.render(d, CSS, CERT_WARN_DAYS, CERT_ALARM_DAYS,
                                 STALE_INGEST_SECONDS).encode()
        log.info("audit view rendered in %.1f ms (%d dias)",
                 1000 * (time.perf_counter() - started), days)
        self._respond(200, body, "text/html; charset=utf-8")

    def _comecar_page(self) -> str:
        """The checklist, on its own connection.

        It does not go through `collect`: that reads a 30-day window this page
        shows none of, and the one thing the checklist needs from the database
        is a single `runtime_state` row. Opening `mode=ro` keeps §4.9's "no
        admin path writes washfiscal.db" true here as everywhere else.

        The connect is inside the `try` because `mode=ro` on a file that does
        not exist raises, and `checklist`'s promise never to raise would have
        been defeated one line before it applied. A fresh tenant container has
        no database until the daemon's first cycle — and `run.sh` starts
        `audit-serve` first — so the deployment this page exists to diagnose is
        exactly the one that had been answering with a dropped connection.
        """
        try:
            conn = sqlite3.connect(
                f"file:{self.cfg.data_dir / 'washfiscal.db'}?mode=ro", uri=True)
        except sqlite3.Error as exc:
            log.warning("checklist sem banco de dados: %s", exc)
            return render_comecar({"pronto": pronto.checklist(self.cfg, None)})
        conn.row_factory = sqlite3.Row
        try:
            return render_comecar({"pronto": pronto.checklist(self.cfg, conn)})
        finally:
            conn.close()

    def _cert_page(self, erro: str = "", ok: str = "") -> str:
        d = dict(cert_details(self.cfg))
        return render_certificado(
            self.cfg,
            {"cert_days": d["days"], "cert_titular": d["titular"],
             "cert_expira": d["expira"],
             "janela": self.janela.seconds_left()}, erro=erro, ok=ok)

    def _extrato(self, url) -> None:
        """The monthly statement, as a page or as the tenant's own file.

        One handler for both because they must never disagree: a CSV that
        totalled differently from the page it was downloaded from would be
        discovered by an accountant, months later, with no way to tell which
        number was wrong.

        An unparseable `mes` falls back to the current month rather than
        erroring, matching `?dias=` on the index. There is nothing to protect
        here — the value reaches SQLite as a bound parameter either way — and a
        404 on a hand-edited URL only strands the operator.
        """
        pedido = parse_qs(url.query).get("mes", [""])[0]
        try:
            ledger._mes_bounds(pedido)
            mes = pedido
        except ValueError:
            mes = extrato.mes_atual()

        conn = sqlite3.connect(
            f"file:{self.cfg.data_dir / 'washfiscal.db'}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            d = ledger.extrato_mes(conn, self.cfg.ambiente, mes,
                                   since=self.cfg.emit_since)
            meses = ledger.meses_com_movimento(conn, self.cfg.ambiente)
        finally:
            conn.close()

        if url.path == "/extrato.csv":
            nome = extrato.nome_arquivo(d, self.cfg.cnpj)
            self._respond(
                200, extrato.csv_bytes(d, self.cfg.cnpj),
                "text/csv; charset=utf-8",
                # The filename is digits, a validated YYYY-MM and a literal, so
                # it cannot carry a quote or a newline into the header.
                [("Content-Disposition", f'attachment; filename="{nome}"')])
            return
        self._respond(200, extrato.render(self.cfg, CSS, d, meses).encode(),
                      "text/html; charset=utf-8")

    def _conferencia(self, url) -> None:
        """The daily acquirer comparison, as a page or as a spreadsheet.

        One handler for both, and an unparseable `mes` falls back to the
        current month, for the reasons `_extrato` gives.

        Note what this does NOT take: `emit_since`. The statement needs that
        floor because it reports money the tenant still owes, and pre-cutover
        sales are not owed by this system. Here the question is the opposite —
        did every payment the acquirer took become a sale — and that is worth
        asking of a day before the cutover too, when the notas were issued by
        hand and nothing automatic was watching at all.
        """
        pedido = parse_qs(url.query).get("mes", [""])[0]
        try:
            inicio, fim = ledger._mes_bounds(pedido)
            mes = pedido
        except ValueError:
            mes = extrato.mes_atual()
            inicio, fim = ledger._mes_bounds(mes)

        conn = sqlite3.connect(
            f"file:{self.cfg.data_dir / 'washfiscal.db'}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            dias = ledger.conferencia_diaria(conn, self.cfg.ambiente, inicio,
                                             fim)
            meses = ledger.meses_com_movimento(conn, self.cfg.ambiente)
        finally:
            conn.close()

        if url.path == "/conferencia.csv":
            nome = conferencia.nome_arquivo(mes, self.cfg.cnpj)
            self._respond(
                200, conferencia.csv_bytes(dias, mes, self.cfg.cnpj),
                "text/csv; charset=utf-8",
                [("Content-Disposition", f'attachment; filename="{nome}"')])
            return
        self._respond(200,
                      conferencia.render(self.cfg, CSS, dias, mes,
                                         meses).encode(),
                      "text/html; charset=utf-8")

    def do_POST(self) -> None:  # noqa: N802 - stdlib signature
        path = urlparse(self.path).path
        if self.inscricao is not None:
            self._inscricao_post(path)
            return
        known = ("/entrar", "/sair", "/certificado", "/certificado/janela",
                 "/aliquota", "/configuracao", "/configuracao/previa",
                 "/configuracao/importar",
                 "/credenciais", "/credenciais/testar",
                 "/identificar", "/cancelar", "/termo", "/retidas")
        if auth.painel_local():
            known += POSTS_LOCAIS
        if not self.creds.configured or path not in known:
            self._respond(404, b"nao encontrado", "text/plain; charset=utf-8")
            return
        self._menu = path if self._user() else None
        if path.startswith("/certificado"):
            if not self._user():
                self._redirect("/entrar")
                return
            self._do_certificado(path)
            return
        if path.startswith("/configuracao"):
            if not self._user():
                self._redirect("/entrar")
                return
            if path.endswith("/previa"):
                self._do_previa()
            elif path.endswith("/importar"):
                self._do_importar()
            else:
                self._do_configuracao()
            return
        if path.startswith("/credenciais"):
            if not self._user():
                self._redirect("/entrar")
                return
            if path.endswith("/testar"):
                self._do_testar()
            else:
                self._do_credenciais()
            return
        if path == "/aliquota":
            if not self._user():
                self._redirect("/entrar")
                return
            self._do_aliquota()
            return
        if path == "/termo":
            if not self._user():
                self._redirect("/entrar")
                return
            self._do_termo()
            return
        if path in ("/identificar", "/cancelar"):
            if not self._user():
                self._redirect("/entrar")
                return
            self._do_solicitacao(path)
            return
        if path == "/retidas":
            if not self._user():
                self._redirect("/entrar")
                return
            self._do_retidas()
            return
        if path in POSTS_LOCAIS:
            if not self._user():
                self._redirect("/entrar")
                return
            self._do_local(path)
            return
        form = self._read_form()
        if path == "/sair":
            self.sessions.end(self._token)
            self._redirect("/entrar", cookie=auth.clear_cookie(self._secure_cookie()))
            return

        who = self._who()
        if self.throttle.blocked(who):
            log.warning("Login attempts from %s refused: throttle ceiling", who)
            self._respond(429, render_login(
                "Tentativas demais. Aguarde alguns minutos.",
                dois_fatores=self.creds.dois_fatores,
                pedir_usuario=not auth.painel_local()).encode(),
                "text/html; charset=utf-8")
            return
        # Sleep before answering, not after deciding: a delay applied only to
        # failures times the difference between a wrong password and a wrong
        # code, which is exactly what `check` refuses to reveal.
        time.sleep(self.throttle.delay(who))

        # A panel only this PC reaches has one login and never asks for its
        # name (`render_login`); the check still runs on every factor.
        local = auth.painel_local()
        usuario = self.creds.user if local else form.get("usuario", "")
        step = self.creds.check(usuario, form.get("senha", ""),
                                form.get("codigo", ""))
        if step is None or not self.used_codes.claim(step):
            self.throttle.fail(who)
            log.warning("Failed admin login from %s", who)
            self._respond(401, render_login(
                "Senha ou código inválido." if local
                else "Usuário, senha ou código inválido.",
                dois_fatores=self.creds.dois_fatores,
                pedir_usuario=not local).encode(),
                "text/html; charset=utf-8")
            return

        self.throttle.clear(who)
        token = self.sessions.start(self.creds.user)
        log.info("Admin login from %s as %s", who, self.creds.user)
        self._redirect(self._destino_apos_login(),
                       cookie=auth.set_cookie(token, self._secure_cookie()))

    def _destino_apos_login(self) -> str:
        """`/comecar` while the setup is unfinished, the ledger once it is not.

        A tenant who has just enrolled lands on the audit view, and on a
        deployment that has never ingested anything that page is empty by
        construction: every block on it watches a working install for signs it
        has stopped, and reports the healthy absence of work. So the first
        thing a new tenant saw was a blank ledger with a one-line note pointing
        elsewhere, on the visit where they most needed telling what to do.

        The condition is the checklist rather than "is this their first login",
        because the useful question is whether anything is still unconfigured,
        and a tenant part-way through setup gets the same help on visit four as
        on visit one. An established deployment goes straight to the ledger,
        which is what its operator opened the panel for.

        It never raises: a redirect target is not worth failing a login over,
        and `/` is the safe answer if the checklist cannot be computed.
        """
        conn = None
        try:
            # `mode=ro`, same as `_comecar_page`: §4.9's "no admin path writes
            # washfiscal.db" holds here too. A fresh tenant has no file at all,
            # which raises, and `checklist` takes `None` for exactly that.
            try:
                conn = sqlite3.connect(
                    f"file:{self.cfg.data_dir / 'washfiscal.db'}?mode=ro",
                    uri=True)
            except sqlite3.Error:
                conn = None
            p = pronto.checklist(self.cfg, conn)
        except Exception:
            log.warning("could not decide the post-login page", exc_info=True)
            return "/"
        finally:
            if conn is not None:
                conn.close()
        faltam = any(not p["itens"][k]["ok"]
                     for k in pronto.ITENS_CONFIGURACAO)
        return "/comecar" if faltam else "/"

    # --- first-run enrolment (admin/inscricao.py) ---------------------------
    #
    # Reached only while `self.inscricao` is set, i.e. only while
    # `Credentials.load` found no login at all. The mutual exclusion with a
    # session is the whole security argument (§4.9): there is no path from
    # here that can *change* a login, because this code cannot run once one
    # exists.

    def _inscricao_get(self, url) -> None:
        if url.path != "/inscrever":
            self._respond(503, inscricao.render_indisponivel(CSS).encode(),
                          "text/html; charset=utf-8")
            return
        self._respond(200, inscricao.render_inicio(CSS).encode(),
                      "text/html; charset=utf-8")

    def _inscricao_post(self, path: str) -> None:
        if path not in ("/inscrever", "/inscrever/acesso",
                        "/inscrever/concluir"):
            self._respond(404, b"nao encontrado", "text/plain; charset=utf-8")
            return
        insc = self.inscricao
        who = self._who()
        # Same throttle, same key, same ceilings as the login. An unenrolled
        # admin hostname is the one moment this deployment is worth guessing
        # at, and the bootstrap token is all that stands there.
        if self.throttle.blocked(who):
            log.warning("Enrolment attempts from %s refused: throttle ceiling",
                        who)
            self._respond(429, inscricao.render_inicio(
                CSS, "Tentativas demais. Aguarde alguns minutos.").encode(),
                "text/html; charset=utf-8")
            return
        time.sleep(self.throttle.delay(who))
        form = self._read_form()
        if path == "/inscrever":
            self._inscricao_inicio(insc, form, who)
        elif path == "/inscrever/acesso":
            self._inscricao_acesso(insc, form, who)
        else:
            self._inscricao_concluir(insc, form, who)

    def _inscricao_inicio(self, insc, form: dict, who: str) -> None:
        """The code, and nothing else. Opens the termo and the login form."""
        if not insc.token_valido(form.get("token", "")):
            self.throttle.fail(who)
            log.warning("Enrolment refused from %s: bad or expired token", who)
            self._respond(401, inscricao.render_inicio(
                CSS, "Código de inscrição inválido ou expirado.").encode(),
                "text/html; charset=utf-8")
            return
        self.throttle.clear(who)
        self._respond(200, inscricao.render_termo(
            CSS, self.cfg, form.get("token", "").strip()).encode(),
            "text/html; charset=utf-8")

    def _inscricao_acesso(self, insc, form: dict, who: str) -> None:
        """The termo and the password. Nothing is written by this step.

        The token is re-checked here rather than trusted from the hidden field:
        this is a POST like any other, and a step that accepted a password
        because the *previous* request had shown a valid code would be an
        enrolment path with no code on it.
        """
        token = form.get("token", "").strip()
        if not insc.token_valido(token):
            self.throttle.fail(who)
            log.warning("Enrolment refused from %s: bad or expired token", who)
            self._respond(401, inscricao.render_inicio(
                CSS, "Código de inscrição inválido ou expirado.").encode(),
                "text/html; charset=utf-8")
            return

        def recusar(codigo: int, msg: str) -> None:
            self._respond(codigo, inscricao.render_termo(
                CSS, self.cfg, token, msg).encode(),
                "text/html; charset=utf-8")

        # Past the token, so these are a legitimate tenant's typos and are
        # named precisely — unlike the login, where saying which factor was
        # wrong is the whole thing being protected against.
        if not form.get("aceite"):
            # Refused, not warned. The termo's only value is as a record that
            # somebody read it and said yes, and a checkbox that can be walked
            # past is not that record.
            recusar(400, "Marque que você leu e aceita o termo para continuar.")
            return
        senha = form.get("senha", "")
        if len(senha) < inscricao.SENHA_MINIMA:
            recusar(400, f"Senha curta demais (mínimo "
                         f"{inscricao.SENHA_MINIMA} caracteres).")
            return
        if senha != form.get("senha2", ""):
            recusar(400, "As senhas não conferem.")
            return
        user = (form.get("usuario", "") or "operador").strip()
        if not user or len(user) > 64:
            recusar(400, "Nome de usuário inválido.")
            return
        self.throttle.clear(who)
        proposta = insc.propor(user, auth.hash_password(senha),
                               termo.TERMO_VERSAO)
        self._respond(200, inscricao.render_segundo_fator(
            CSS, self.cfg, proposta).encode(), "text/html; charset=utf-8")

    def _inscricao_concluir(self, insc, form: dict, who: str) -> None:
        """The second factor, then the one write this module is allowed."""
        proposta = insc.pendente(form.get("continuacao", ""))
        if proposta is None:
            # The proposal is in memory, so a restart between the two steps
            # lands here. Say so rather than blaming the input.
            self._respond(400, inscricao.render_inicio(
                CSS, "A inscrição expirou. Comece de novo.").encode(),
                "text/html; charset=utf-8")
            return
        exige = auth.exige_segundo_fator(self.cfg.ambiente)
        pular = bool(form.get("pular"))
        if pular and exige:
            # Not reachable from the rendered page, which omits the button in
            # produção — so this is a hand-made request, and it is refused
            # rather than quietly honoured.
            self._respond(400, inscricao.render_segundo_fator(
                CSS, self.cfg, proposta,
                "Em produção o segundo fator é obrigatório.").encode(),
                "text/html; charset=utf-8")
            return
        if pular:
            segredo = None
        else:
            if auth.verify_totp(proposta.totp_secret,
                                form.get("codigo", "")) is None:
                self.throttle.fail(who)
                # The proposal survives: the usual reason to be here is a code
                # typed a second too late, and losing the QR would mean
                # re-enrolling the authenticator (same reasoning as the
                # certificate window staying open on a typo).
                self._respond(401, inscricao.render_segundo_fator(
                    CSS, self.cfg, proposta,
                    "Código inválido. Tente o próximo.").encode(),
                    "text/html; charset=utf-8")
                return
            segredo = proposta.totp_secret
        try:
            inscricao.gravar(self.cfg.data_dir, proposta.user,
                             proposta.password_hash, segredo)
        except FileExistsError:
            # Two enrolments raced. The other one won; this one is refused
            # rather than overwriting a login that already exists.
            log.warning("Enrolment from %s refused: a login already exists",
                        who)
            self._redirect("/entrar")
            return
        except OSError:
            log.exception("Enrolment write failed")
            self._respond(500, inscricao.render_segundo_fator(
                CSS, self.cfg, proposta,
                "Não foi possível gravar o login. Verifique os logs.").encode(),
                "text/html; charset=utf-8")
            return
        if proposta.termo_versao:
            try:
                termo.registrar(self.cfg.data_dir, proposta.user)
            except OSError:
                # The login is already written and is the thing that must not
                # be lost. An unrecorded acceptance costs one tick on the
                # checklist, which is exactly what the `termo` item is for.
                log.exception("Enrolment: could not record the termo")
        self.throttle.clear(who)
        insc.descartar()
        # Both, and in this order: the new credentials take effect for every
        # handler immediately, and dropping `inscricao` makes /inscrever stop
        # existing in the same instant. No restart, and no window in which the
        # enrolment page is still reachable on a deployment that now has a
        # login.
        _Handler.creds = auth.Credentials(proposta.user,
                                          proposta.password_hash, segredo)
        _Handler.inscricao = None
        log.info("Enrolment completed from %s as %s (segundo fator: %s)",
                 who, proposta.user, "sim" if segredo else "nao")
        self._redirect("/entrar")

    def _do_certificado(self, path: str) -> None:
        """Open the window, or install through it. Both are already behind the
        session; opening additionally re-asks for both factors."""
        who = self._who()
        if path == "/certificado/janela":
            form = self._read_form()
            # No ceiling on this path, only the delay. Reaching it takes a live
            # session, so a 429 here could only ever lock out the operator —
            # and the delay alone, against scrypt and a 12-character minimum,
            # is already a wall for whoever stole the cookie.
            time.sleep(self.throttle.delay(who))
            # The session alone must not be enough to reach a path that
            # replaces the signing certificate: a cookie can be stolen, a live
            # authenticator code cannot be, and this is the one action on the
            # page whose blast radius is every future invoice.
            step = self.creds.check(self.creds.user, form.get("senha", ""),
                                    form.get("codigo", ""))
            if step is None:
                self.throttle.fail(who)
                log.warning("Refused to open the certificate window for %s", who)
                self._respond(401, self._cert_page(
                    "Senha ou código inválido.").encode(),
                    "text/html; charset=utf-8")
                return
            if not self.used_codes.claim(step):
                # Named, unlike on the login page, and not counted as a failure:
                # getting here took the right password AND a code valid right
                # now, so this is the operator — who almost certainly just
                # spent this code logging in seconds ago. Saying "senha ou
                # código inválido" would send them to check their password
                # while the only cure is thirty seconds of waiting.
                self._respond(401, self._cert_page(
                    "Esse código já foi usado — provavelmente para entrar "
                    "agora há pouco. Espere o aplicativo trocar de código "
                    "(até 30 segundos) e tente de novo.").encode(),
                    "text/html; charset=utf-8")
                return
            self.throttle.clear(who)
            self.janela.open()
            self._redirect("/certificado")
            return

        # The upload itself.
        if not self.janela.is_open():
            self._respond(403, self._cert_page(
                "A janela de envio fechou. Abra outra para enviar o arquivo."
            ).encode(), "text/html; charset=utf-8")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if not 0 < length <= MAX_UPLOAD_BODY:
            self._respond(413, self._cert_page(
                "Arquivo grande demais para ser um certificado A1."
            ).encode(), "text/html; charset=utf-8")
            return
        fields = certificado.parse_multipart(
            self.rfile.read(length), self.headers.get("Content-Type", ""))
        try:
            info = certificado.install(
                self.cfg, fields.get("arquivo", b""),
                fields.get("senha", b"").decode("utf-8", "replace"))
        except certificado.CertificadoInvalido as exc:
            # The window stays open: the operator is mid-task and the usual
            # reason to be here is a typo in the export password.
            log.warning("Certificate upload rejected: %s", exc)
            self._respond(400, self._cert_page(str(exc)).encode(),
                          "text/html; charset=utf-8")
            return
        except Exception:
            log.exception("Certificate install failed")
            self._respond(500, self._cert_page(
                "Falha ao instalar o certificado. Nada foi trocado; "
                "verifique os logs.").encode(), "text/html; charset=utf-8")
            return
        # One use, one window. Leaving it open would keep a write path alive
        # for a quarter of an hour after the job it existed for is done.
        self.janela.close()
        self._respond(200, self._cert_page(ok=(
            f"Certificado instalado: {info.titular}, válido até "
            f"{info.expires.date().isoformat()} ({info.days_left} dias). "
            "O daemon reinicia sozinho em alguns segundos para passar a "
            "assinar com ele.")).encode(), "text/html; charset=utf-8")

    def _aliquota_page(self, erro: str = "", ok: str = "",
                       tentado: str = "") -> str:
        return render_aliquota(self.cfg, aliquota_estado(self.cfg),
                               erro=erro, ok=ok,
                               tentado=tentado)

    def _do_aliquota(self) -> None:
        """Record the operator's Simples alíquota (§4.4c).

        Behind the session *and* both factors, on the same reasoning as the
        certificate window: a stolen cookie must not reach the one field that
        appears on every future nota. It is a single step rather than a
        15-minute window because there is no file to go and fetch — the
        operator already knows the number when they open the page.
        """
        who = self._who()
        form = self._read_form()
        # Delay but no ceiling, exactly as on /certificado/janela: reaching
        # this path takes a live session, so a 429 could only lock out the
        # operator — here, off the page that stops their notas disclosing a
        # rate they have left behind.
        time.sleep(self.throttle.delay(who))
        step = self.creds.check(self.creds.user, form.get("senha", ""),
                                form.get("codigo", ""))
        if step is None:
            self.throttle.fail(who)
            log.warning("Refused an alíquota change for %s", who)
            self._respond(401, self._aliquota_page(
                "Senha ou código inválido.").encode(),
                "text/html; charset=utf-8")
            return
        # Validate BEFORE spending the code. A code is single-use (§4.9), so
        # rejecting a typo after claiming it would answer the retry with
        # "esse código já foi usado" and make the operator wait out the step —
        # on the page whose whole job is to be easy enough to actually use.
        bruto = form.get("valor", "")
        try:
            aliquota.validar(bruto)
        except aliquota.AliquotaInvalida as exc:
            log.warning("Alíquota refused: %s", exc)
            self._respond(400, self._aliquota_page(str(exc), tentado=bruto)
                          .encode(), "text/html; charset=utf-8")
            return
        if not self.used_codes.claim(step):
            # Named and not counted, same as the certificate window: this took
            # the right password and a live code, so it is the operator, who
            # very likely spent this code logging in a moment ago.
            self._respond(401, self._aliquota_page(
                "Esse código já foi usado — provavelmente para entrar agora há "
                "pouco. Espere o aplicativo trocar de código (até 30 segundos) "
                "e tente de novo.").encode(), "text/html; charset=utf-8")
            return
        self.throttle.clear(who)

        # From disk, not from `self.cfg`: this server's Config was built at
        # startup and never reloaded, so after the first change it holds a
        # rate nothing uses any more (see `aliquota.anterior`).
        antes = aliquota.anterior(self.cfg)
        try:
            marcador = aliquota.confirmar(self.cfg, bruto, self.creds.user)
        except Exception:
            log.exception("Could not record the alíquota")
            self._respond(500, self._aliquota_page(
                "Não foi possível gravar a alíquota. Nada foi alterado; "
                "verifique os logs.").encode(), "text/html; charset=utf-8")
            return

        if antes is None:
            msg = (f"Alíquota confirmada em {marcador.valor}%. Até agora ela "
                   "era a que veio da instalação; a partir de agora vale a "
                   "que você acabou de confirmar.")
        elif marcador.valor == antes:
            msg = (f"Alíquota confirmada em {marcador.valor}%, sem alteração. "
                   "As próximas notas seguem com esse percentual.")
        else:
            msg = (f"Alíquota alterada de {antes}% para {marcador.valor}%. "
                   "Vale para as próximas notas; o sistema reinicia sozinho em "
                   "alguns segundos para passar a usá-la.")
        # Re-read from disk rather than trusting the value we just wrote, so
        # the page shows what the next `Config.from_env` will actually load.
        self._respond(200, render_aliquota(
            self.cfg,
            aliquota_estado(self.cfg), ok=msg).encode(),
            "text/html; charset=utf-8")

    def _do_termo(self) -> None:
        """Re-accept the termo (`admin/termo.py`).

        Both factors, on `/aliquota`'s reasoning: this writes a record that a
        named person agreed to something, and a stolen cookie must not be able
        to produce one. The first acceptance does not come through here at all
        — it rides on `/inscrever`, which is the visit where the person at the
        keyboard is provably the tenant rather than whoever holds the shell.
        """
        who = self._who()
        form = self._read_form()
        time.sleep(self.throttle.delay(who))

        def pagina(erro: str = "", ok: str = "") -> bytes:
            return termo.render_pagina(CSS, self.cfg,
                                       termo.ler(self.cfg.data_dir),
                                       erro=erro, ok=ok).encode()

        step = self.creds.check(self.creds.user, form.get("senha", ""),
                                form.get("codigo", ""))
        if step is None:
            self.throttle.fail(who)
            log.warning("Refused a termo acceptance for %s", who)
            self._respond(401, pagina("Senha ou código inválido."),
                          "text/html; charset=utf-8")
            return
        # Checked before the code is spent, same as the alíquota: a code is
        # single-use, and refusing an unticked box after claiming one would
        # make the retry wait out the authenticator.
        if not form.get("aceite"):
            self._respond(400, pagina("Marque que você leu e aceita o termo."),
                          "text/html; charset=utf-8")
            return
        if not self.used_codes.claim(step):
            self._respond(401, pagina(
                "Esse código já foi usado — provavelmente para entrar agora há "
                "pouco. Espere o aplicativo trocar de código (até 30 segundos) "
                "e tente de novo."), "text/html; charset=utf-8")
            return
        self.throttle.clear(who)
        try:
            aceite = termo.registrar(self.cfg.data_dir, self.creds.user)
        except OSError:
            log.exception("Could not record the termo")
            self._respond(500, pagina(
                "Não foi possível gravar o aceite. Verifique os logs."),
                "text/html; charset=utf-8")
            return
        self._respond(200, pagina(ok=f"Aceite registrado: versão "
                                     f"{aceite.versao}, por "
                                     f"{aceite.aceito_por}."),
                      "text/html; charset=utf-8")

    # --- AutoNF Windows only (`auth.painel_local`) ---------------------------

    def _conn_ro(self):
        try:
            return sqlite3.connect(
                f"file:{self.cfg.data_dir / 'washfiscal.db'}?mode=ro", uri=True)
        except sqlite3.Error:
            return None

    def _pagina_local(self, path: str, erro: str = "", ok: str = "",
                      novo_segredo: str = "") -> str:
        confirmacao = campos_confirmacao(self.cfg)
        if path.startswith("/acesso"):
            return acesso.render(CSS, self.cfg, self.creds, confirmacao,
                                 novo_segredo=novo_segredo or auth.new_totp_secret(),
                                 erro=erro, ok=ok)
        if path.startswith("/producao"):
            conn = self._conn_ro()
            try:
                faltas = virada.pendencias(self.cfg, conn)
            finally:
                if conn is not None:
                    conn.close()
            return virada.render(CSS, self.cfg, confirmacao, faltas=faltas,
                                 erro=erro, ok=ok)
        return muse.render(CSS, self.cfg, confirmacao, erro=erro, ok=ok)

    def _do_local(self, path: str) -> None:
        """`/acesso`, `/producao` and `/muse` forms: the password (and the
        code, when one is enrolled) on every act, the same rules as every
        other confirmation on the panel (§4.9)."""
        who = self._who()
        form = self._read_form()
        html_ = "text/html; charset=utf-8"
        pagina = self._pagina_local
        if path == "/muse/testar":
            # A read of our own public address, nothing written: no password,
            # but the connection test's per-service cooldown (`conexao`).
            try:
                self.testes.checar("muse")
            except conexao.Espere as exc:
                self._respond(429, pagina(path, str(exc)).encode(), html_)
                return
            certo, texto = muse.testar(self.cfg)
            self._respond(200, (pagina(path, ok=texto) if certo
                                else pagina(path, texto)).encode(), html_)
            return
        time.sleep(self.throttle.delay(who))
        ligar_fator = path == "/acesso/ligar"
        if ligar_fator:
            if self.creds.dois_fatores:
                self._respond(400, pagina(path, "O autenticador já está ligado.").encode(), html_)
                return
            step = self.creds.check(self.creds.user, form.get("senha", ""), "")
        else:
            step = self.creds.check(self.creds.user, form.get("senha", ""),
                                    form.get("codigo", ""))
        if step is None:
            self.throttle.fail(who)
            log.warning("Refused %s for %s", path, who)
            self._respond(401, pagina(path, "Senha ou código inválido.",
                                      novo_segredo=form.get("segredo", "")).encode(), html_)
            return
        # Validation that needs no code goes before the code is spent.
        if path == "/producao/agendar" and not form.get("aceite"):
            self._respond(400, pagina(path, "Marque \"Li e entendi\".").encode(), html_)
            return
        if ligar_fator:
            novo = form.get("segredo", "")
            if not acesso.segredo_valido(novo) or auth.verify_totp(
                    novo, form.get("codigo_novo", "")) is None:
                self._respond(400, pagina(path, "O código do aplicativo não "
                                          "confere. Veja se o relógio do celular "
                                          "está certo e digite o código atual.",
                                          novo_segredo=novo).encode(), html_)
                return
        if not self.used_codes.claim(step):
            self._respond(401, pagina(path, "Esse código já foi usado. Espere o "
                                      "aplicativo trocar de código (até 30 "
                                      "segundos) e tente de novo.").encode(), html_)
            return
        self.throttle.clear(who)
        quem = self.creds.user
        try:
            if path == "/acesso/ligar":
                acesso.trocar_segundo_fator(self.cfg.data_dir, self.creds,
                                            form["segredo"])
                _Handler.creds = auth.Credentials.load(self.cfg.data_dir)
                virada.auditar(self.cfg.data_dir, "autenticador_ligado", quem)
                ok = "Autenticador ligado. Daqui em diante o painel pede o código."
            elif path == "/acesso/desligar":
                acesso.trocar_segundo_fator(self.cfg.data_dir, self.creds, None)
                _Handler.creds = auth.Credentials.load(self.cfg.data_dir)
                virada.auditar(self.cfg.data_dir, "autenticador_desligado", quem)
                ok = "Autenticador desligado. A senha basta neste computador."
            elif path == "/producao/agendar":
                conn = self._conn_ro()
                try:
                    dados = virada.agendar(self.cfg, quem, conn=conn)
                finally:
                    if conn is not None:
                        conn.close()
                quando = datetime.fromisoformat(dados["agendada_para"])
                ok = f"Produção agendada para {quando:%d/%m} 00:00."
            elif path == "/producao/cancelar":
                virada.cancelar(self.cfg, quem)
                ok = "Passagem para produção cancelada. Nada mudou."
            elif path == "/muse/ligar":
                muse.gravar_conexao(self.cfg.data_dir, ligar=True, nova=False, quem=quem)
                virada.auditar(self.cfg.data_dir, "muse_ligado", quem)
                ok = "Conexão ligada. O endereço aparece em alguns segundos."
            elif path == "/muse/desligar":
                muse.gravar_conexao(self.cfg.data_dir, ligar=False, nova=False, quem=quem)
                virada.auditar(self.cfg.data_dir, "muse_desligado", quem)
                ok = "Conexão desligada."
            elif path == "/muse/nova-senha":
                muse.gravar_conexao(self.cfg.data_dir, ligar=True, nova=True, quem=quem)
                virada.auditar(self.cfg.data_dir, "muse_nova_senha", quem)
                ok = "Senha nova gerada. Conecte o Muse de novo com ela."
            else:
                raise AssertionError(path)
        except (acesso.AcessoRecusado, virada.ViradaRecusada) as exc:
            self._respond(400, pagina(path, str(exc)).encode(), html_)
            return
        except OSError:
            log.exception("Could not apply %s", path)
            self._respond(500, pagina(path, "Não foi possível gravar. Veja os "
                                      "logs.").encode(), html_)
            return
        self._respond(200, pagina(path, ok=ok).encode(), html_)

    def _do_solicitacao(self, path: str) -> None:
        """Record an identification or a hand-made cancellation (§4.4b, §4.9).

        Behind the session *and* both factors, on the alíquota's reasoning: a
        stolen cookie must not be able to put a stranger's CPF on future notas,
        nor subtract a nota from the statement the tenant hands their
        accountant. Both write a marker; neither touches the database.
        """
        identificar = path == "/identificar"
        render = (solicitar.render_identificar if identificar
                  else solicitar.render_cancelar)
        who = self._who()
        form = self._read_form()
        # Never echoed back into the re-rendered form.
        campos = {k: v for k, v in form.items() if k not in ("senha", "codigo")}
        time.sleep(self.throttle.delay(who))
        step = self.creds.check(self.creds.user, form.get("senha", ""),
                                form.get("codigo", ""))
        if step is None:
            self.throttle.fail(who)
            log.warning("Refused a %s request for %s", path, who)
            self._respond(401, render(
                self.cfg, "Senha ou código inválido.", form=campos).encode(),
                "text/html; charset=utf-8")
            return
        # Validated before the code is spent, exactly as on /aliquota: codes are
        # single-use, and a mistyped CPF must not cost the tenant a 30-second
        # wait on a page whose whole point is being usable at the counter.
        try:
            if identificar:
                solicitacoes.normalizar_documento(form.get("documento", ""))
                solicitacoes.normalizar_nome(form.get("nome_legal", ""))
                solicitacoes.normalizar_pedido(form.get("pedido", ""))
            else:
                solicitacoes.normalizar_chave(form.get("chave", ""))
        except solicitacoes.SolicitacaoInvalida as exc:
            self._respond(400, render(self.cfg, str(exc), form=campos).encode(),
                          "text/html; charset=utf-8")
            return
        if not self.used_codes.claim(step):
            self._respond(401, render(self.cfg,
                "Esse código já foi usado — provavelmente para entrar agora há "
                "pouco. Espere o aplicativo trocar de código (até 30 segundos) "
                "e tente de novo.", form=campos).encode(),
                "text/html; charset=utf-8")
            return
        self.throttle.clear(who)

        try:
            if identificar:
                solicitacoes.registrar_identificacao(
                    self.cfg.data_dir, self.cfg.ambiente,
                    documento=form.get("documento", ""),
                    nome_legal=form.get("nome_legal", ""),
                    pedido=form.get("pedido", ""), quem=self.creds.user)
                msg = ("Identificação registrada. O sistema aplica em até um "
                       "ciclo (cerca de um minuto) e, a partir daí, as "
                       "próximas notas desse cliente saem no nome dele. As já "
                       "emitidas não mudam.")
            else:
                solicitacoes.registrar_cancelamento(
                    self.cfg.data_dir, self.cfg.ambiente,
                    chave=form.get("chave", ""),
                    tipo=form.get("evento", "cancelamento"),
                    ocorrido_em=form.get("ocorrido_em", ""),
                    motivo=form.get("motivo", ""),
                    substituta=form.get("substituta", ""),
                    quem=self.creds.user)
                msg = ("Registrado. O sistema aplica em até um ciclo e o "
                       "extrato passa a descontar essa nota.")
        except solicitacoes.SolicitacaoInvalida as exc:
            # Reachable for the fields not pre-validated above (the substituta
            # chave, the date), which cannot be checked without the tipo.
            self._respond(400, render(self.cfg, str(exc), form=campos).encode(),
                          "text/html; charset=utf-8")
            return
        except Exception:
            log.exception("Could not record a %s request", path)
            self._respond(500, render(self.cfg,
                "Não foi possível gravar a solicitação. Nada foi alterado; "
                "verifique os logs.", form=campos).encode(),
                "text/html; charset=utf-8")
            return
        self._respond(200, render(self.cfg, ok=msg).encode(),
                      "text/html; charset=utf-8")

    def _do_retidas(self) -> None:
        """§4.2d. Password and code, like `/identificar`: ticking "issued by
        hand" removes a sale from the undeclared count."""
        who = self._who()
        form = self._read_form()
        time.sleep(self.throttle.delay(who))
        step = self.creds.check(self.creds.user, form.get("senha", ""),
                                form.get("codigo", ""))
        if step is None:
            self.throttle.fail(who)
            log.warning("Refused a /retidas decision for %s", who)
            self._respond(401, retidas.render(
                self.cfg, "Senha ou código inválido.").encode(),
                "text/html; charset=utf-8")
            return
        try:
            liberar, mao = retidas.decisao(self.cfg, form)
        except (retomada.DecisaoInvalida, sqlite3.Error) as exc:
            self._respond(400, retidas.render(self.cfg, str(exc)).encode(),
                          "text/html; charset=utf-8")
            return
        if not self.used_codes.claim(step):
            self._respond(401, retidas.render(self.cfg,
                "Esse código já foi usado. Espere o aplicativo trocar de "
                "código (até 30 segundos) e tente de novo.").encode(),
                "text/html; charset=utf-8")
            return
        self.throttle.clear(who)
        retomada.registrar_decisao(self.cfg.data_dir, liberar=liberar,
                                   emitidas_a_mao=mao, quem=self.creds.user)
        log.info("/retidas: %d liberada(s), %d emitida(s) à mão, por %s",
                 len(liberar), len(mao), self.creds.user)
        self._respond(200, retidas.render(self.cfg, ok=(
            "Decisão registrada. O sistema aplica em até um minuto.")).encode(),
            "text/html; charset=utf-8")

    def _config_page(self, form: dict[str, str], erros=None, erro: str = "",
                     ok: str = "", previa: str = "") -> bytes:
        """Re-render the form with what the operator typed still in it.

        Never `valores_atuais` on a failure: sending back the stored values
        after a refusal silently discards the edit and shows the operator a
        page that looks like it worked. `senha` and `codigo` are not in
        `do_formulario`'s output and so are never echoed.
        """
        return configuracao.render(self.cfg, CSS,
                                   configuracao.do_formulario(form),
                                   erros=erros, erro=erro, ok=ok,
                                   previa=previa).encode()

    def _do_previa(self) -> None:
        """Show the notas these values would produce. Writes nothing.

        Behind the session only — no password, no code. It reserves no número
        (`SAMPLE_NUMERO` is 0, §4.2), opens nothing for writing and reaches
        nobody, so the only thing a second factor could buy here is an operator
        who learns to skip the preview and press save.
        """
        form = self._read_form(MAX_CONFIG_BODY)
        # Only the fiscal group can stop a preview: it is the only one that
        # decides what the nota says. A brand-new install has no company
        # details yet, and refusing to show a nota over three blank fields in
        # the portal section would block the one action that helps, on the page
        # a new tenant opens first. Those fields are still marked below — shown,
        # not enforced.
        limpos, erros = configuracao.conferir(form, self.cfg.ambiente)
        fiscais = {c.nome for c in perfil.CAMPOS_FISCAL}
        if fiscais & set(erros):
            self._respond(400, self._config_page(
                form, erros=erros,
                erro="Não dá para pré-visualizar com esses valores."),
                "text/html; charset=utf-8")
            return
        try:
            previa = nota_preview.blocos(configuracao.cfg_pendente(
                self.cfg, limpos))
        except Exception:
            # A template that formats but explodes on the sample data, say.
            # Better here than at 03:00 in `emit_wash`, which is the whole
            # point of the page — so it is reported, not swallowed.
            log.exception("Could not build the configuration preview")
            self._respond(500, self._config_page(
                form, erro="Não consegui montar a pré-visualização com esses "
                           "valores. Nada foi salvo; verifique os logs."),
                "text/html; charset=utf-8")
            return
        self._respond(200, self._config_page(form, erros=erros, previa=previa),
                      "text/html; charset=utf-8")

    def _do_importar(self) -> None:
        """Read one nota and pre-fill the form with what it says.

        **Behind the session alone, and it writes nothing** — the same standing
        as `/configuracao/previa` and the connection test. Asking for a second
        factor here would be asking the tenant to confirm a *proposal*, and the
        act that matters is the save below, which already asks for both. What
        this does is one authenticated read of one document the tenant already
        owns.

        The rate limit is `importar.INTERVALO` on `conexao`'s reasoning: this
        reaches the Receita's own infrastructure with the tenant's own A1, and
        a button that can be held down should not be able to do that.
        """
        who = self._who()
        form = self._read_form(MAX_CONFIG_BODY)
        chave = form.get("chave", "")
        # What the tenant had already typed stays typed: a failed import must
        # not cost them the fields they filled in by hand before trying it.
        valores = configuracao.do_formulario(form)

        def pagina(proposta=None, erro: str = "") -> bytes:
            return configuracao.render(self.cfg, CSS, valores,
                                       proposta=proposta, erro_importar=erro,
                                       chave=chave).encode()

        try:
            self.importacoes.checar("importar")
        except conexao.Espere as exc:
            self._respond(429, pagina(erro=str(exc)),
                          "text/html; charset=utf-8")
            return
        time.sleep(self.throttle.delay(who))
        try:
            proposta = importar.importar(self.cfg, chave)
        except importar.ImportError_ as exc:
            log.info("Import refused: %s", exc)
            self._respond(400, pagina(erro=str(exc)),
                          "text/html; charset=utf-8")
            return
        except Exception:
            log.exception("Import failed unexpectedly")
            self._respond(500, pagina(
                erro="Não consegui ler essa nota. Verifique os logs."),
                "text/html; charset=utf-8")
            return
        # The nota wins over what is on the form, because the tenant asked for
        # exactly that; it does not win over the database, because nothing is
        # written until they save.
        valores = {**valores, **proposta.campos}
        log.info("Imported %s field(s) from a nota", len(proposta.campos))
        self._respond(200, pagina(proposta=proposta),
                      "text/html; charset=utf-8")

    def _do_configuracao(self) -> None:
        """Record the tenant's fiscal profile and company details (§4.4d).

        Behind the session *and* both factors, on the alíquota's reasoning:
        these values appear on every future nota and on the page the operator's
        own customers read, and a stolen cookie must not reach them.
        """
        who = self._who()
        form = self._read_form(MAX_CONFIG_BODY)
        if not form:
            # Distinguishable from a validation failure on purpose: an
            # oversized or unparseable body arrives as fifteen empty fields,
            # and reporting that as fifteen mistakes would send the operator
            # looking for typos that are not there.
            self._respond(413, self._config_page(
                form, erro="O formulário chegou vazio ou grande demais. "
                           "Nada foi salvo."), "text/html; charset=utf-8")
            return
        # Delay but no ceiling, exactly as on /aliquota and /certificado/janela:
        # reaching this path takes a live session, so a 429 could only lock the
        # operator out of their own setup page.
        time.sleep(self.throttle.delay(who))
        step = self.creds.check(self.creds.user, form.get("senha", ""),
                                form.get("codigo", ""))
        if step is None:
            self.throttle.fail(who)
            log.warning("Refused a configuration change for %s", who)
            self._respond(401, self._config_page(
                form, erro="Senha ou código inválido."),
                "text/html; charset=utf-8")
            return
        # Validate BEFORE spending the code (§4.4c): a code is single-use, so
        # refusing a typo after claiming it answers the retry with "esse código
        # já foi usado" and makes the operator wait out the step.
        try:
            configuracao.validar(form, self.cfg.ambiente)
        except configuracao.Recusado as exc:
            log.warning("Configuration refused: %s", exc)
            self._respond(400, self._config_page(form, erros=exc.erros),
                          "text/html; charset=utf-8")
            return
        if not self.used_codes.claim(step):
            # Named and not counted, same as the certificate window: this took
            # the right password and a live code, so it is the operator, who
            # very likely spent this code logging in a moment ago.
            self._respond(401, self._config_page(
                form, erro="Esse código já foi usado — provavelmente para "
                           "entrar agora há pouco. Espere o aplicativo trocar "
                           "de código (até 30 segundos) e tente de novo."),
                "text/html; charset=utf-8")
            return
        self.throttle.clear(who)
        try:
            configuracao.salvar(self.cfg, form, self.creds.user)
        except Exception:
            log.exception("Could not record the configuration")
            self._respond(500, self._config_page(
                form, erro="Não foi possível gravar a configuração. "
                           "Verifique os logs antes de tentar de novo."),
                "text/html; charset=utf-8")
            return
        # Re-read from disk rather than trusting what we just wrote, so the
        # page shows what the next `Config.from_env` will actually load.
        self._respond(200, configuracao.render(
            self.cfg, CSS, configuracao.valores_atuais(self.cfg),
            ok="Configuração salva. Vale a partir das próximas notas; o "
               "sistema reinicia sozinho em alguns segundos para passar a "
               "usá-la.").encode(), "text/html; charset=utf-8")

    def _cred_page(self, form: dict[str, str], erros=None, erro: str = "",
                   ok: str = "", testes=None, rascunho=None) -> bytes:
        """Re-render with what was typed. Secrets are merged from storage and
        then dropped again by `credenciais.render`, which never puts a stored
        value in an input — so nothing here can echo one back."""
        valores = credenciais.do_formulario(form, self.cfg)
        return credenciais.render(self.cfg, CSS, valores, erros=erros,
                                  erro=erro, ok=ok, testes=testes,
                                  rascunho=rascunho).encode()

    def _do_testar(self) -> None:
        """Probe one service with the values in the form. Writes nothing.

        The §4.9 "never probes" rule is about pages that reach out on GET, and
        this does not: one explicit click, one service, rate-limited, against
        base URLs that are constants of this program (see `conexao`). Behind
        the session alone for the same reason as the nota preview — it changes
        nothing, and a second factor would only stop people from checking.
        """
        form = self._read_form(MAX_CONFIG_BODY)
        servico = form.get("servico", "")
        if servico not in conexao.SERVICOS:
            self._respond(400, self._cred_page(
                form, erro="Serviço desconhecido."),
                "text/html; charset=utf-8")
            return
        limpos, erros = credenciais.conferir(
            credenciais.do_formulario(form, self.cfg), self.cfg.ambiente)
        if erros:
            self._respond(400, self._cred_page(form, erros=erros),
                          "text/html; charset=utf-8")
            return
        try:
            resultado = conexao.testar(
                credenciais.cfg_pendente(self.cfg, limpos), servico,
                self.testes)
        except conexao.Espere as exc:
            self._respond(429, self._cred_page(form, erro=str(exc)),
                          "text/html; charset=utf-8")
            return
        log.info("Connection test for %s: %s", servico,
                 "ok" if resultado.ok else "failed")
        self._respond(200, self._cred_page(
            form, testes={servico: resultado},
            rascunho=credenciais.rascunho_do_form(form)),
            "text/html; charset=utf-8")

    def _do_credenciais(self) -> None:
        """Record the keys this deployment speaks to other systems with.

        Both factors, as on /configuracao and for a sharper reason: these are
        what this deployment *is* to VendPago and SERPRO, and a stolen
        cookie that can rewrite them can point ingestion at another account.
        """
        who = self._who()
        form = self._read_form(MAX_CONFIG_BODY)
        if not form:
            self._respond(413, self._cred_page(
                form, erro="O formulário chegou vazio ou grande demais. "
                           "Nada foi salvo."), "text/html; charset=utf-8")
            return
        time.sleep(self.throttle.delay(who))
        # The first save asks for nothing beyond the session
        # (`credenciais.primeira_vez`): there is no stored credential for a
        # stolen cookie to rewrite, and the confirmation was landing on the one
        # step that decides whether the install works at all. Every save after
        # it is confirmed as before.
        estreia = credenciais.primeira_vez(self.cfg)
        step = None
        if not estreia:
            step = self.creds.check(self.creds.user, form.get("senha", ""),
                                    form.get("codigo", ""))
            if step is None:
                self.throttle.fail(who)
                log.warning("Refused a credentials change for %s", who)
                self._respond(401, self._cred_page(
                    form, erro="Senha ou código inválido."),
                    "text/html; charset=utf-8")
                return
        valores = credenciais.do_formulario(form, self.cfg)
        # Before the code is claimed (§4.4c), same as everywhere else.
        _, erros = credenciais.conferir(valores, self.cfg.ambiente)
        if erros:
            log.warning("Credentials refused: %s", ", ".join(sorted(erros)))
            self._respond(400, self._cred_page(form, erros=erros),
                          "text/html; charset=utf-8")
            return
        if step is not None and not self.used_codes.claim(step):
            self._respond(401, self._cred_page(
                form, erro="Esse código já foi usado — provavelmente para "
                           "entrar agora há pouco. Espere o aplicativo trocar "
                           "de código (até 30 segundos) e tente de novo."),
                "text/html; charset=utf-8")
            return
        self.throttle.clear(who)
        try:
            _, alterados = credenciais.salvar(self.cfg, valores,
                                              self.creds.user)
        except Exception:
            # No `exception()`: the traceback of a failed write here can carry
            # the values being written.
            log.error("Could not record the credentials")
            self._respond(500, self._cred_page(
                form, erro="Não foi possível gravar as credenciais. "
                           "Verifique os logs antes de tentar de novo."),
                "text/html; charset=utf-8")
            return
        self._respond(200, credenciais.render(
            self.cfg, CSS, credenciais.valores_atuais(self.cfg),
            ok="Credenciais salvas. O sistema reinicia sozinho em alguns "
               "segundos para passar a usá-las.",
            atencao=credenciais.aviso_pos_save(alterados)).encode(),
            "text/html; charset=utf-8")

    def _read_form(self, maximo: int = MAX_LOGIN_BODY) -> dict[str, str]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return {}
        if not 0 < length <= maximo:
            return {}
        raw = self.rfile.read(length).decode("utf-8", "replace")
        pares = parse_qs(raw)
        form = {k: v[0] for k, v in pares.items() if v}
        # Checkbox groups post one `name[]` per ticked box, and the flattening
        # above would keep only the first — i.e. a tenant who ticks both
        # VendPago portals would silently get one.
        for chave, valores in pares.items():
            if chave.endswith("[]"):
                form[chave[:-2]] = ",".join(valores)
        return form

    def _redirect(self, where: str, cookie: str | None = None) -> None:
        self._respond(303, b"", "text/plain; charset=utf-8",
                      extra=[("Location", where)]
                      + ([("Set-Cookie", cookie)] if cookie else []))

    def _respond(self, code: int, body: bytes, ctype: str,
                 extra: list[tuple[str, str]] | None = None) -> None:
        if ctype.startswith("text/html") and body:
            # Every page in the one frame (casca.py): colours and the
            # ambiente strip always, the menu only behind the login.
            body = casca.vestir(body.decode("utf-8"), self.cfg,
                                getattr(self, "_menu", None),
                                getattr(self, "_pendentes", 0),
                                sair=self.creds.configured).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        # Kept in step with the portal's (`portal.py`), which is the stricter
        # of the two and the one a scanner reaches first. `object-src` is
        # redundant against `default-src 'none'` and is spelled out anyway —
        # see the note there. The other two are NOT redundant: neither
        # `base-uri` nor `frame-ancestors` falls back to `default-src`, so
        # until now an injected `<base href>` could retarget every relative URL
        # on the page, and framing was refused only by the older
        # `X-Frame-Options` below. This surface holds the session cookie that
        # can install a certificate, so it gets the same policy as the page
        # that holds nothing.
        # `script-src` names one hash and never 'unsafe-inline'
        # (`admin/interativo.py`): exactly those bytes may run, so an injected
        # script still does not. Everything else stays 'none'.
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'unsafe-inline'; "
                         "font-src 'self'; "
                         f"script-src {interativo.SCRIPT_HASH}; "
                         "form-action 'self'; object-src 'none'; "
                         "base-uri 'none'; frame-ancestors 'none'")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        for name, value in extra or []:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)


LOOPBACK = ("127.0.0.1", "::1", "localhost")


def build(cfg: Config, host: str, port: int,
          sem_login: bool = False) -> ThreadingHTTPServer:
    """Everything `serve` does except block, so the gate can be tested against
    a real socket rather than against a hand-wired copy of this wiring."""
    creds = auth.Credentials.load(cfg.data_dir)
    inscricao_ = None
    if auth.painel_local() and host not in LOOPBACK:
        # The optional authenticator (`exige_segundo_fator`) is only true of
        # a panel nobody else can reach.
        raise SystemExit(
            f"{auth.PAINEL_LOCAL_ENV}=1 cannot be combined with --host {host}: "
            "this panel may run on a password alone only on loopback.")
    if sem_login:
        if host not in LOOPBACK:
            raise SystemExit(
                f"--sem-login cannot be combined with --host {host}: that "
                "publishes the whole ledger to anyone who can reach the port.")
        # Honest about what the flag asks for: with it, configured credentials
        # are ignored rather than half-applied.
        creds = auth.Credentials(creds.user, None, None)
    elif not creds.configured:
        # Enrolment mode. This used to be a SystemExit, which was the right
        # answer while the only way to get a login was a shell on the host:
        # refusing to start is what kept an unprotected ledger off a public
        # hostname. It became the wrong answer for a fleet, because it made
        # `/inscrever` unreachable on exactly the deployment that needs it —
        # the tenant has a browser and nothing else.
        #
        # The ledger is no less protected. Nothing but `/inscrever` is served
        # in this state (see `do_GET`), so there is no page here to reach; the
        # bootstrap token gates even that, and the whole mode disappears the
        # moment a login exists.
        inscricao_ = inscricao.Inscricao()
        log.warning("%s", inscricao.aviso_inicial(inscricao_.token, port))
    _Handler.cfg = cfg
    _Handler.creds = creds
    _Handler.inscricao = inscricao_
    _Handler.sessions = auth.Sessions()
    _Handler.throttle = auth.Throttle()
    _Handler.used_codes = auth.UsedCodes()
    _Handler.janela = certificado.Janela()
    _Handler.testes = conexao._Limite()
    # Its own limiter: reading a nota is an authenticated call to the
    # Receita with the tenant's A1, and it must not share a budget with
    # the VendPago test button.
    _Handler.importacoes = conexao._Limite()
    log.info("Audit view listening on %s:%d (ambiente=%s, %s)", host, port,
             cfg.ambiente,
             f"login: {creds.user}" if creds.configured else "SEM LOGIN")
    return ThreadingHTTPServer((host, port), _Handler)


def serve(cfg: Config, host: str, port: int, sem_login: bool = False) -> None:
    """Serve the audit view. The login is required unless waived out loud.

    The page shows every sale, every pendência and the shop's declared
    revenue, and the deployment it actually runs in is a cloudflared tunnel
    proxying to 127.0.0.1 — so the bind address says nothing about who can
    reach it, and refusing to start without credentials is the only guard that
    holds. `--sem-login` waives it, and is itself confined to loopback: the
    `ssh -L` workflow this started as, now something the operator has to ask
    for rather than something a missing .env line silently produces.
    """
    build(cfg, host, port, sem_login).serve_forever()
