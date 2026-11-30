"""Client-facing invoice portal.

Public, read-only lookup: the client enters their CPF/CNPJ and sees the
NFS-e emitted to that document over the last `portal_history_days` days,
each with a DANFSe PDF download. It listens on loopback only; a deployment
publishes it through a tunnel or reverse proxy of its own choosing (the Home
Assistant add-on runs its own cloudflared tunnel for this).

This is the only surface that speaks in the operating company's name, so it
is the only module carrying that identity — and it takes all of it from
`Branding` (config.py) rather than from constants, so one image serves every
client. Nothing here is fiscal: these values change what a page says, never
what a document declares.

Runs standalone (`python -m washfiscal portal-serve`), sharing the SQLite
database (WAL) with the daemon — always through a read-only connection, so
the public surface physically cannot write.

Auth is the document itself (checksum-validated) plus per-IP rate limiting;
both a malformed document and an empty result get the same generic answer,
so the portal can't be used to probe which CPFs are clients. Invoices for
unregistered clients carry no tomador and are intentionally unfindable —
the empty answer nudges those clients to register (docs: tomador rule).

The DANFSe is generated here, from the NFS-e XML SEFIN authorized and we
archived (fiscal/danfse.py, NT 008/2026) — the ADN's generation API was
suspended on 03/08/2026. PDFs cached from it before that are still served, and
the national consultation is the last resort. Only chaves present in our own
invoices table are served, by any route: no open proxy.
"""
from __future__ import annotations

import html
import logging
import os
import re
import sqlite3
import threading
import time
import urllib.parse
from collections import defaultdict, deque
from dataclasses import replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from . import cartaz
from .. import perfil
from .. import tema as tema_mod
from ..config import _PACKAGED_LOGO, Branding, Config
from ..fiscal import danfse
from ..ingest.clients import cpf_is_valid

log = logging.getLogger("washfiscal.portal")

# Per-IP sliding window: generous for a human retrying typos, useless for
# enumerating the 279M valid CPFs.
RATE_LIMIT_MAX = 30
RATE_LIMIT_WINDOW = 300.0  # seconds

_CHAVE_RE = re.compile(r"\d{50}")  # NFS-e nacional chave de acesso

# The national public consultation, and the exact URL the QR code on a printed
# DANFSe must encode (NT 008/2026 §4 — "https://www.nfse.gov.br/ConsultaPublica/
# ?tpc=1&chave=" + chave de acesso). It is where a client goes when the ADN will
# not serve the PDF, so it must stay byte-for-byte the official one: someone who
# cannot open the link has to be able to type the same chave into the same page.
CONSULTA_PUBLICA = "https://www.nfse.gov.br/ConsultaPublica/?tpc=1&chave="


def cache_put(cache_dir: Path, chave: str, pdf: bytes, max_mb: float) -> None:
    """Store a DANFSe PDF, evicting least-recently-used ones over the ceiling.

    `data/danfse/` was write-only and unbounded: every PDF a client downloaded
    (~236 KB) stayed forever. It is a *pure* cache — the ADN re-serves any
    chave — but it lives in /data, which rides into the weekly HA backup next
    to a 3 MB database, so it is exactly the growth the log ceiling exists to
    prevent (§7). At ~20 notas/day it adds ~4.7 MB/day under full uptake.

    LRU is by mtime, which `cache_hit` refreshes on every serve, because the
    file's own age says when it was *fetched*, not when a client last wanted
    it — and the notas clients re-download are the recent ones.

    Never raises: failing to cache (or to evict) must not stop us serving the
    PDF we already have in hand. Losing the cache is a slower download; losing
    the response is a client who cannot get their nota.
    """
    if max_mb <= 0:
        return
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / f"{chave}.pdf").write_bytes(pdf)
        budget = int(max_mb * 1024 * 1024)
        files = []
        total = 0
        for p in cache_dir.glob("*.pdf"):
            st = p.stat()
            files.append((st.st_mtime, st.st_size, p))
            total += st.st_size
        files.sort()  # oldest touch first
        for _, size, p in files:
            if total <= budget:
                break
            p.unlink(missing_ok=True)
            total -= size
            log.info("DANFSe cache: evicted %s (%d bytes)", p.name, size)
    except OSError:
        log.exception("DANFSe cache write/evict failed for %s; serving anyway", chave)


def cache_usage(cfg: Config) -> dict:
    """What the DANFSe cache costs on disk right now, against its ceiling —
    reported by `washfiscal status` so the bound is checkable, not assumed."""
    if cfg.danfse_cache_mb <= 0:
        return {"enabled": False}
    directory = cfg.data_dir / "danfse"
    ceiling = int(cfg.danfse_cache_mb * 1024 * 1024)
    total, files = 0, 0
    try:
        for entry in directory.glob("*.pdf"):
            files += 1
            total += entry.stat().st_size
    except OSError:
        pass  # not created yet, or unreadable — reported as zero, never fatal
    return {
        "enabled": True,
        "dir": str(directory),
        "files": files,
        "bytes": total,
        "max_bytes": ceiling,
        "pct_of_max": round(100 * total / ceiling, 1) if ceiling else 0.0,
    }


def cache_hit(cache_dir: Path, chave: str) -> bytes | None:
    """The cached PDF, marking it as just-used for the LRU above. None if absent.

    Never raises, for the same reason as `cache_put`: an unreadable cache entry
    is a re-fetch, not an error page.
    """
    path = cache_dir / f"{chave}.pdf"
    try:
        if not path.is_file():
            return None
        data = path.read_bytes()
    except OSError:
        log.exception("DANFSe cache read failed for %s; re-fetching", chave)
        return None
    try:
        path.touch()
    except OSError:
        pass  # an un-touchable file just ages out sooner; not worth failing over
    return data

# Sora variable font (latin subset), self-hosted so visitor IPs are not
# disclosed to Google Fonts (LGPD data minimization). Not client-specific, so
# unlike the logo it stays in the image.
_FONT = Path(__file__).with_name("sora.woff2")

_LOGO_TYPES = {".webp": "image/webp", ".png": "image/png",
               ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".gif": "image/gif", ".svg": "image/svg+xml"}


def cnpj_is_valid(cnpj: str) -> bool:
    """Standard CNPJ checksum (mod-11 over both verifier digits)."""
    if not re.fullmatch(r"\d{14}", cnpj) or cnpj == cnpj[0] * 14:
        return False
    weights = (6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2)
    for n in (12, 13):
        total = sum(int(d) * w for d, w in zip(cnpj[:n], weights[13 - n:]))
        digit = 11 - total % 11
        if (0 if digit >= 10 else digit) != int(cnpj[n]):
            return False
    return True


def normalize_document(raw: str) -> str | None:
    """Digits of a checksum-valid CPF or CNPJ, else None."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 11 and cpf_is_valid(digits):
        return digits
    if len(digits) == 14 and cnpj_is_valid(digits):
        return digits
    return None


class RateLimiter:
    """Sliding-window request counter per client IP (thread-safe)."""

    def __init__(self, max_requests: int = RATE_LIMIT_MAX,
                 window: float = RATE_LIMIT_WINDOW):
        self.max_requests = max_requests
        self.window = window
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()
        self._last_sweep = time.monotonic()

    def allow(self, ip: str) -> bool:
        now = time.monotonic()
        with self._lock:
            # Periodic sweep: drop IPs whose hits all expired, otherwise every
            # scanner that ever connects leaves an entry behind forever.
            if now - self._last_sweep > self.window:
                self._last_sweep = now
                for other, other_hits in list(self._hits.items()):
                    if not other_hits or now - other_hits[-1] > self.window:
                        del self._hits[other]
            hits = self._hits[ip]
            while hits and now - hits[0] > self.window:
                hits.popleft()
            if len(hits) >= self.max_requests:
                return False
            hits.append(now)
            return True


def connect_readonly(db_path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def query_invoices(conn: sqlite3.Connection, document: str, ambiente: str,
                   days: int) -> list[sqlite3.Row]:
    """The NFS-e issued *to* this document — the client is the tomador on them."""
    return conn.execute(
        "SELECT n_dps, descricao, total_cents, chave_acesso, emitted_at "
        "FROM invoices WHERE (tomador_cpf = ? OR tomador_cnpj = ?) AND ambiente = ? "
        "AND status = 'emitted' AND emitted_at >= datetime('now', ?) "
        "ORDER BY emitted_at DESC",
        (document, document, ambiente, f"-{int(days)} days"),
    ).fetchall()


def query_recibos(conn: sqlite3.Connection, document: str, ambiente: str,
                  hours: int) -> list[sqlite3.Row]:
    """Invoices this client paid for that went out **sem tomador informado**.

    They carry no document, so `query_invoices` can never find them — but we
    know who bought them (`invoices.client_id`, an ID-based binding, §4.4), and
    leaving a registered client with "nenhuma nota encontrada" punishes them for
    a gap on our side (no legal name yet, §4.4b). They get a recibo instead: not
    a fiscal document, and short-lived by design (§4.7).

    `client_id` is never set for a wallet-less row, so an unregistered payer
    still finds nothing here.
    """
    return conn.execute(
        "SELECT n_dps, descricao, total_cents, chave_acesso, emitted_at "
        "FROM invoices WHERE ambiente = ? AND status = 'emitted' "
        "AND tomador_cpf IS NULL AND tomador_cnpj IS NULL "
        "AND client_id IN (SELECT id FROM clients WHERE cpf = ? OR cnpj = ?) "
        "AND emitted_at >= datetime('now', ?) "
        "ORDER BY emitted_at DESC",
        (ambiente, document, document, f"-{int(hours)} hours"),
    ).fetchall()


def query_recibo(conn: sqlite3.Connection, chave: str,
                 ambiente: str, hours: int) -> sqlite3.Row | None:
    """One recibo by chave de acesso, with its buyer — or None.

    Keyed by the 50-digit chave, never by `invoices.id`: ids are sequential, so
    an id-keyed URL would let anyone walk /recibo/1,2,3… and harvest names and
    document endings without knowing a single CPF.

    Enforces the same conditions as the listing (anonymous, linked, inside the
    window), so an old link stops working instead of merely disappearing.
    """
    return conn.execute(
        "SELECT i.n_dps, i.descricao, i.total_cents, i.chave_acesso, i.emitted_at, "
        "c.name AS client_name, c.cpf AS client_cpf, c.cnpj AS client_cnpj "
        "FROM invoices i JOIN clients c ON c.id = i.client_id "
        "WHERE i.chave_acesso = ? AND i.ambiente = ? AND i.status = 'emitted' "
        "AND i.tomador_cpf IS NULL AND i.tomador_cnpj IS NULL "
        "AND i.emitted_at >= datetime('now', ?)",
        (chave, ambiente, f"-{int(hours)} hours"),
    ).fetchone()


# --- rendering ---------------------------------------------------------------

# Colours are the deployment's theme (`tema.py`, §4.7): `Tema.css()` defines
# the `--cor-*` properties in front of this sheet. The warning colours below
# (the not-produção banner, the "sem tomador" note, the contact box) stay
# literal on purpose, because they carry meaning no brand may restyle.
# Typeface Sora (SIL OFL 1.1, self-hosted at /font). The logo is
# per-deployment (WASHFISCAL_LOGO_PATH).
_STYLE = """
@font-face { font-family: Sora; font-style: normal; font-weight: 100 800;
       font-display: swap; src: url('/font') format('woff2'); }
:root { color-scheme: light; }
* { box-sizing: border-box; }
body { margin: 0; font-family: Sora, system-ui, -apple-system, sans-serif;
       background: var(--cor-fundo); color: var(--cor-primaria); }
main { max-width: 30rem; margin: 0 auto; padding: 1.25rem; }
header { text-align: center; padding: 1.5rem 1rem 0.5rem; }
header img { max-width: 15rem; width: 80%; height: auto; }
header p { margin: 0.55rem 0 0; color: var(--cor-texto-suave); font-size: 0.95rem; }
form { display: flex; gap: 0.5rem; margin: 1rem 0; }
input[type=text] { flex: 1; font-size: 1.1rem; padding: 0.65rem 0.8rem;
       border: 1px solid var(--cor-borda); border-radius: 0.5rem; min-width: 0;
       background: #fff; color: var(--cor-primaria); }
input[type=text]:focus { outline: 2px solid var(--cor-destaque); border-color: var(--cor-destaque); }
button { font-size: 1.05rem; padding: 0.65rem 1rem; border: 0; font-weight: 600;
       border-radius: 0.5rem; background: var(--cor-primaria); color: #fff;
       font-family: inherit; }
.card { background: #fff; border: 1px solid var(--cor-borda-leve); border-radius: 0.6rem;
       padding: 0.8rem 1rem; margin: 0.6rem 0;
       border-top: 3px solid var(--cor-destaque); }
.card .valor { float: right; font-weight: 700; color: var(--cor-primaria); }
.card .quando { color: var(--cor-texto-suave); font-size: 0.85rem; }
.card .desc { margin: 0.25rem 0; font-size: 0.95rem; overflow-wrap: anywhere; }
.card a { color: var(--cor-link); font-weight: 600; text-decoration: none; }
.card.sem-tomador { border-top-color: #edd9a3; }
.card .nota-aviso { background: #fff8e6; border-radius: 0.4rem; padding: 0.6rem 0.75rem;
       margin: 0.5rem 0; font-size: 0.85rem; color: #6b4e12; }
.card .nota-aviso a { color: #7c1d12; white-space: nowrap; }
.aviso { background: #fff8e6; border: 1px solid #edd9a3; border-radius: 0.6rem;
       padding: 0.8rem 1rem; margin: 0.8rem 0; font-size: 0.95rem; }
.info { background: var(--cor-info-fundo); border: 1px solid var(--cor-borda); border-left: 4px solid
       var(--cor-destaque); border-radius: 0.6rem; padding: 0.8rem 1rem; margin: 0.8rem 0;
       font-size: 0.95rem; color: var(--cor-primaria); }
.contato { background: #fdf1f0; border: 1px solid #ebc5c0; border-left: 4px solid
       #c0392b; border-radius: 0.6rem; padding: 0.8rem 1rem; margin: 0.8rem 0;
       font-size: 0.95rem; color: #7c1d12; }
.contato a { color: #a52a1a; font-weight: 700; text-decoration: none;
       white-space: nowrap; }
.avaliar { text-align: center; margin: 1.5rem 0 0.25rem; }
.avaliar a { display: inline-block; padding: 0.6rem 1.2rem; border-radius: 2rem;
       border: 1px solid var(--cor-borda); background: #fff; color: var(--cor-primaria);
       font-weight: 600; font-size: 0.95rem; text-decoration: none; }
footer { text-align: center; color: var(--cor-texto-suave); font-size: 0.8rem;
       padding: 1.5rem 1rem; }
footer a { color: var(--cor-texto-suave); }
.privacidade h2 { font-size: 1.15rem; }
.privacidade p { font-size: 0.92rem; color: var(--cor-primaria); }
.amb-teste { background: #fdf1f0; border: 2px solid #c0392b; border-radius: 0.6rem;
       padding: 0.8rem 1rem; margin: 0.9rem 0; font-size: 0.92rem; color: #7c1d12; }
.amb-teste strong { display: block; text-transform: uppercase; font-size: 0.95rem;
       letter-spacing: 0.03em; margin-bottom: 0.3rem; }
"""

# The client-facing half of the ambiente separation (§4.7). The portal is
# scoped to one ambiente and serves whatever that ambiente holds, so on a
# homologação deployment every card, recibo and DANFSe on it describes a
# document that does not exist at SEFIN — and until 2026-08-11 no page said
# so. The DANFSe itself was always right (fiscal/danfse.py stamps "NFS-e SEM
# VALIDADE JURÍDICA" for tpAmb=2, NT §2.4.3); the HTML around it was not, and
# the recibo — built from the invoices row, which carries no tpAmb — had
# nothing to key on at all.
#
# Nobody is exposed today (the first deployment is produção), but onboarding puts
# tenants in homologação with real transactions flowing and the QR poster
# already on the wall, which is precisely the arrangement that turns this into
# a client filing a test document with their accountant.
#
# The wording deliberately echoes the DANFSe's, so a client who clicks through
# from the card to the PDF reads the same sentence twice rather than two
# different disclaimers.
_AVISO_TESTE = (
    "<div class='amb-teste'><strong>Ambiente de teste — sem valor fiscal</strong>"
    "Os documentos exibidos aqui são de teste: não têm validade jurídica, não "
    "constam na consulta pública do nfse.gov.br e nenhum imposto foi declarado "
    "por eles.</div>"
)


def _aviso_ambiente(ambiente: str) -> str:
    """Empty in produção — everywhere else, the banner.

    Keyed on *not* produção rather than on `== "homologacao"`: `Config`
    validates the value, but if a third ambiente ever exists the safe default
    is to warn, not to fall silently through to "this is a real nota".
    """
    return "" if ambiente == "producao" else _AVISO_TESTE


def _rodape_autenticidade(ambiente: str) -> str:
    """The footer promises the client they can verify the nota at nfse.gov.br.

    In homologação that instruction is the thing that would expose the
    document as unreal — after the client had already gone looking for it.
    """
    if ambiente == "producao":
        return ("As notas ficam disponíveis aqui por tempo limitado; guarde o "
                "PDF. Autenticidade: nfse.gov.br &gt; consulta pública, pela "
                "chave de acesso.")
    return ("Ambiente de teste: os documentos exibidos aqui não são notas "
            "fiscais e não podem ser consultados no nfse.gov.br.")


def _page(body: str, b: Branding, ambiente: str) -> str:
    # `ambiente` is required rather than defaulted: a default would have to be
    # one of the two, and "producao" — the only one that renders no warning —
    # would make every future call site silently unlabelled.
    return (
        "<!doctype html><html lang='pt-BR'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        "<meta name='robots' content='noindex'>"
        f"<title>Notas fiscais — {html.escape(b.titulo)}</title>"
        f"<style>{b.tema.css()}{_STYLE}</style>"
        "</head><body><main><header>"
        f"<img src='/logo' alt='{html.escape(b.nome, quote=True)}'>"
        "<p>Consulta de notas fiscais (NFS-e) — "
        f"{html.escape(b.cidade_curta)}</p></header>"
        f"{_aviso_ambiente(ambiente)}"
        f"{body}"
        f"<footer>{_rodape_autenticidade(ambiente)}"
        "<br><a href='/privacidade'>Privacidade e proteção de dados "
        "(LGPD)</a></footer></main></body></html>"
    )


def _form(doc_value: str = "") -> str:
    return (
        "<form method='post' action='/consulta'>"
        f"<input type='text' name='doc' value='{html.escape(doc_value, quote=True)}' "
        "placeholder='CPF ou CNPJ' inputmode='numeric' autocomplete='off' required>"
        "<button type='submit'>Consultar</button></form>"
    )


def _brl(cents: int) -> str:
    whole, frac = divmod(cents, 100)
    return f"R$ {whole:,}".replace(",", ".") + f",{frac:02d}"


def primeiro_nome(name: str | None) -> str:
    """First name only — the recibo identifies its holder without publishing a
    full name to whoever types a valid CPF into the form (operator's call)."""
    token = (name or "").strip().split(" ")[0] if (name or "").strip() else ""
    if not token:
        return "Cliente"
    return token.capitalize() if (token.isupper() or token.islower()) else token


def mask_documento(documento: str) -> str:
    """CPF/CNPJ showing only the last three digits: •••.•••.••7-26."""
    if len(documento) == 11:
        body = f"•••.•••.••{documento[8]}-{documento[9:]}"
    elif len(documento) == 14:
        body = f"••.•••.•••/•••{documento[11]}-{documento[12:]}"
    else:  # not reachable: documents are checksum-validated before they get here
        body = "•" * max(0, len(documento) - 3) + documento[-3:]
    return body


def _local_stamp(emitted_at: str, tz: ZoneInfo) -> str:
    """SQLite datetime('now') strings are UTC; show local time."""
    try:
        utc = datetime.strptime(emitted_at, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return emitted_at
    return utc.replace(tzinfo=timezone.utc).astimezone(tz).strftime("%d/%m/%Y %H:%M")


def _whatsapp_link(b: Branding) -> str:
    """The WhatsApp anchor, or '' when this deployment configured no number."""
    if not b.tem_contato:
        return ""
    return (f"<a href='{html.escape(b.whatsapp_link, quote=True)}' target='_blank' "
            f"rel='noopener noreferrer'>"
            f"{html.escape(b.whatsapp_display).replace(' ', '&nbsp;')}</a>")


def _contato(b: Branding) -> str:
    if not b.tem_contato:
        return ("<div class='contato'>Ainda não encontrou sua Nota Fiscal? "
                "Fale com a gente no balcão da lavanderia.</div>")
    return ("<div class='contato'>Ainda não encontrou sua Nota Fiscal? Entre em "
            "contato conosco pelo WhatsApp " + _whatsapp_link(b) + "</div>")


def _pedir_cpf(b: Branding) -> str:
    """Told to a client whose nota went out sem tomador informado (§4.7): how
    to get their CPF on the next one. Without a WhatsApp it points at the
    counter rather than dropping the instruction — the client still needs it."""
    if not b.tem_contato:
        return ("Para seu CPF constar nas próximas notas fiscais, faça seu "
                "cadastro no portal do cartão ou fale com a gente no balcão.")
    return ("Para seu CPF constar nas próximas notas fiscais, solicite através "
            "do nosso WhatsApp " + _whatsapp_link(b) + ".")

_PRAZO_INFO = (
    "<div class='info'>As notas fiscais normalmente aparecem aqui em "
    "<strong>poucos minutos</strong>; em casos raros, podem levar até a "
    "manhã do dia seguinte.</div>"
)

def _avaliar(b: Branding) -> str:
    if not b.avaliacao_url:
        return ""
    return ("<div class='avaliar'><a href="
            f"'{html.escape(b.avaliacao_url, quote=True)}' target='_blank' "
            "rel='noopener noreferrer'>⭐ Avaliar no Google</a></div>")


def render_home(b: Branding, *, ambiente: str) -> str:
    return _page(
        "<p>Digite seu CPF ou CNPJ para ver as notas fiscais dos seus "
        "últimos pagamentos na lavanderia.</p>" + _form() + _PRAZO_INFO
        + _avaliar(b), b, ambiente
    )


def render_privacy(days: int, b: Branding, recibo_hours: int = 24, *,
                   ambiente: str) -> str:
    # Only the controller's identity and the rights channel vary per
    # deployment. Every assertion below is a promise this code keeps for ALL
    # of them (§4.7) — no cookies, no third-party assets, the queried document
    # never logged — so none of it may become configurable.
    return _page(
        "<div class='privacidade'>"
        "<h2>Privacidade e proteção de dados (LGPD)</h2>"
        f"<p><strong>Controlador:</strong> {html.escape(b.razao_social)} "
        f"({html.escape(b.nome)}) — {html.escape(b.cidade)}, "
        f"CNPJ {html.escape(b.cnpj)}.</p>"
        "<p>O CPF ou CNPJ digitado é usado somente para localizar, na hora, "
        "as notas fiscais (NFS-e) emitidas para esse documento — ele não é "
        "gravado por esta consulta nem usado para qualquer outra "
        "finalidade.</p>"
        "<p>O endereço IP de quem acessa é tratado apenas para limitar o "
        "volume de consultas (prevenção a abuso, art. 7º, IX da LGPD) e pode "
        "constar em registros técnicos temporários.</p>"
        "<p>Este site <strong>não utiliza cookies</strong> nem qualquer "
        "outra tecnologia de rastreamento (analytics, pixels ou "
        "armazenamento no navegador).</p>"
        f"<p>A consulta mostra as notas dos últimos {days} dias. Os "
        "documentos fiscais em si são conservados pelo prazo exigido pela "
        "legislação tributária.</p>"
        "<p>Quando a nota fiscal do seu pagamento é emitida <strong>sem "
        "tomador identificado</strong>, a consulta oferece um "
        "<strong>recibo de atendimento</strong> — documento não fiscal, que "
        "exibe apenas o seu primeiro nome e os três últimos dígitos do seu "
        f"documento. Ele fica disponível por {recibo_hours} horas após a "
        "emissão da nota e não é armazenado: é gerado no momento da "
        "consulta.</p>"
        "<p>Para exercer seus direitos como titular (art. 18 da LGPD) ou "
        + ("tirar dúvidas, fale com a gente pelo WhatsApp "
           + _whatsapp_link(b) + ".</p>" if b.tem_contato else
           "tirar dúvidas, fale com a gente no balcão da lavanderia.</p>")
        + "</div><p><a href='/'>&larr; Voltar à consulta</a></p>", b, ambiente
    )


def _card_nota(r: sqlite3.Row, tz: ZoneInfo) -> str:
    chave = html.escape(r["chave_acesso"] or "", quote=True)
    return (
        "<div class='card'>"
        f"<span class='valor'>{_brl(r['total_cents'])}</span>"
        f"<div class='quando'>{_local_stamp(r['emitted_at'], tz)} — "
        f"NFS-e nº {r['n_dps']}</div>"
        f"<p class='desc'>{html.escape(r['descricao'])}</p>"
        # Not "Baixar PDF": the ADN serves that PDF only intermittently now
        # (§6), and a button that fails four times in five is worse than one
        # that promises less. This is true either way — the client gets the
        # PDF when it is there and the national consultation when it is not.
        f"<a href='/danfse/{chave}'>Ver nota fiscal</a>"
        "</div>"
    )


def _card_recibo(r: sqlite3.Row, tz: ZoneInfo, b: Branding) -> str:
    """An invoice issued sem tomador informado: no CPF on it, so it is offered
    as a recibo and says so plainly — a client must never mistake it for a nota
    in their name (they would try to use it for IR or reembolso)."""
    chave = html.escape(r["chave_acesso"] or "", quote=True)
    return (
        "<div class='card sem-tomador'>"
        f"<span class='valor'>{_brl(r['total_cents'])}</span>"
        f"<div class='quando'>{_local_stamp(r['emitted_at'], tz)} — "
        f"NFS-e nº {r['n_dps']}</div>"
        f"<p class='desc'>{html.escape(r['descricao'])}</p>"
        "<p class='nota-aviso'>Nota fiscal emitida sem tomador identificado. "
        + _pedir_cpf(b) + "</p>"
        f"<a href='/recibo/{chave}'>Baixar recibo</a>"
        "</div>"
    )


def render_results(document: str | None, rows: list[sqlite3.Row],
                   days: int, tz: ZoneInfo, b: Branding, doc_typed: str = "",
                   recibos: list[sqlite3.Row] | None = None,
                   recibo_hours: int = 24, *, ambiente: str) -> str:
    recibos = recibos or []
    if document is None or not (rows or recibos):
        return _page(
            _form(doc_typed) +
            f"<div class='aviso'><strong>Nenhuma nota encontrada nos últimos "
            f"{days} dias.</strong><br>Confira se o documento foi digitado "
            "corretamente. Não achou suas notas? Elas só saem no seu CPF se "
            "você for cadastrado: faça seu cadastro no portal do cartão ou "
            "fale com a gente no balcão.</div>" + _PRAZO_INFO + _contato(b),
            b, ambiente
        )
    # One list in time order: from the client's side these are all "my last
    # visits", identified or not.
    cards = sorted(
        [(r["emitted_at"] or "", _card_nota(r, tz)) for r in rows] +
        [(r["emitted_at"] or "", _card_recibo(r, tz, b)) for r in recibos],
        key=lambda pair: pair[0], reverse=True,
    )
    if recibos:
        total = len(rows) + len(recibos)
        titulo = (f"<strong>{total} "
                  f"{'documento' if total == 1 else 'documentos'}</strong>")
        rodape = (f"<p class='quando'>Os recibos de notas sem tomador "
                  f"identificado ficam disponíveis por {recibo_hours} horas "
                  f"após a emissão.</p>")
    else:
        titulo = (f"<strong>{len(rows)} "
                  f"{'nota fiscal' if len(rows) == 1 else 'notas fiscais'}</strong>"
                  f" nos últimos {days} dias")
        rodape = ""
    return _page(
        _form(doc_typed) +
        f"<p>{titulo} para o documento final "
        f"•••{html.escape(document[-4:])}:</p>" +
        "".join(card for _, card in cards) + rodape + _PRAZO_INFO + _contato(b),
        b, ambiente
    )


# The recibo is printed/saved as PDF from the browser, so it carries its own
# sheet styling and hides the screen-only chrome when printed. Self-contained,
# like the rest of the portal: no external asset, no script, no cookie.
_RECIBO_STYLE = """
.folha { background: #fff; border: 1px solid var(--cor-borda-leve); border-radius: 0.6rem;
       padding: 1.4rem 1.5rem; margin: 1rem 0; }
.folha h1 { font-size: 1.05rem; letter-spacing: 0.08em; text-transform: uppercase;
       margin: 1.2rem 0 0.2rem; text-align: center; }
.emp { text-align: center; border-bottom: 2px solid var(--cor-primaria); padding-bottom: 0.9rem; }
.emp .marca { font-weight: 800; font-size: 1.1rem; letter-spacing: 0.04em; }
.emp .dados { color: var(--cor-texto-suave); font-size: 0.82rem; margin-top: 0.25rem;
       line-height: 1.45; }
.linhas { width: 100%; border-collapse: collapse; margin-top: 0.9rem; }
.linhas th, .linhas td { text-align: left; padding: 0.45rem 0; font-size: 0.95rem;
       border-bottom: 1px solid var(--cor-borda-leve); vertical-align: top; }
.linhas th { color: var(--cor-texto-suave); font-weight: 600; width: 8.5rem; }
.linhas .total td { font-size: 1.25rem; font-weight: 800; border-bottom: 0;
       padding-top: 0.7rem; }
.chave { font-family: ui-monospace, monospace; font-size: 0.78rem;
       overflow-wrap: anywhere; color: var(--cor-texto-suave); }
.recibo-aviso { background: #fff8e6; border: 1px solid #edd9a3; border-radius: 0.5rem;
       padding: 0.7rem 0.9rem; margin-top: 1rem; font-size: 0.9rem; }
.recibo-aviso a { color: #7c1d12; font-weight: 700; white-space: nowrap; }
.nao-fiscal { margin-top: 0.9rem; text-align: center; font-weight: 700;
       font-size: 0.88rem; color: #7c1d12; text-transform: uppercase;
       letter-spacing: 0.03em; }
.acoes { display: flex; gap: 0.6rem; margin: 1rem 0; }
.acoes a { flex: 1; text-align: center; padding: 0.65rem 1rem; border-radius: 0.5rem;
       text-decoration: none; font-weight: 600; border: 1px solid var(--cor-borda);
       background: #fff; color: var(--cor-primaria); }
.acoes a.primaria { background: var(--cor-primaria); color: #fff; border-color: var(--cor-primaria); }
@media print {
  body { background: #fff; }
  header, footer, .acoes, .card { display: none !important; }
  main { max-width: none; padding: 0; }
  .folha { border: 0; padding: 0; margin: 0; }
}
"""


def render_recibo(r: sqlite3.Row, tz: ZoneInfo, b: Branding,
                  endereco: str | None = None, hours: int = 24, *,
                  ambiente: str) -> str:
    """A recibo de atendimento — deliberately NOT a fiscal document.

    In produção the NFS-e it refers to exists and is real, it simply carries no
    tomador, so this page identifies the buyer (first name + last three digits
    of their document) for their own records while stating twice, in the
    client's words, that it does not replace the nota fiscal. The chave de
    acesso is printed so the client can verify the actual NFS-e at nfse.gov.br.

    Outside produção that second half is false, and this page is the one that
    could not notice: it is built from the `invoices` row, which carries no
    `tpAmb` — the DANFSe next to it renders from the XML and has always been
    stamped correctly. Hence the banner, and hence it sits *inside* `.folha`:
    everything outside it is hidden by the print stylesheet, and the printed
    sheet is the copy that leaves the building.
    """
    documento = r["client_cpf"] or r["client_cnpj"] or ""
    chave = r["chave_acesso"] or ""
    endereco_line = (f"{html.escape(endereco)}<br>" if endereco else "")
    return (
        "<!doctype html><html lang='pt-BR'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        "<meta name='robots' content='noindex'>"
        f"<title>Recibo — {html.escape(b.marca)}</title>"
        f"<style>{b.tema.css()}{_STYLE}{_RECIBO_STYLE}</style></head><body><main>"
        "<div class='folha'>"
        f"{_aviso_ambiente(ambiente)}"
        "<div class='emp'>"
        f"<div class='marca'>{html.escape(b.marca)}</div>"
        f"<div class='dados'>{html.escape(b.razao_social)}<br>"
        f"CNPJ {html.escape(b.cnpj)}<br>{endereco_line}"
        f"{html.escape(b.cidade)}</div>"
        "</div>"
        "<h1>Recibo de atendimento</h1>"
        "<table class='linhas'>"
        f"<tr><th>Cliente</th><td>{html.escape(primeiro_nome(r['client_name']))}</td></tr>"
        f"<tr><th>{'CNPJ' if r['client_cnpj'] else 'CPF'}</th>"
        f"<td>{mask_documento(documento)}</td></tr>"
        f"<tr><th>Data</th><td>{_local_stamp(r['emitted_at'], tz)}</td></tr>"
        f"<tr><th>Serviço</th><td>{html.escape(r['descricao'])}</td></tr>"
        f"<tr><th>NFS-e</th><td>nº {r['n_dps']}<br>"
        f"<span class='chave'>{html.escape(chave)}</span></td></tr>"
        f"<tr class='total'><th>Valor pago</th><td>{_brl(r['total_cents'])}</td></tr>"
        "</table>"
        "<div class='recibo-aviso'>Nota fiscal emitida sem tomador "
        "identificado. " + _pedir_cpf(b) + "</div>"
        "<div class='nao-fiscal'>Este recibo não substitui a nota fiscal</div>"
        "</div>"
        # No print button: the portal's CSP forbids scripts (§4.7) and a
        # javascript: URL would simply be blocked. The browser's own
        # Imprimir/Compartilhar does the job, and @media print styles the sheet.
        "<div class='acoes'><a href='/'>Voltar à consulta</a></div>"
        "<footer>Para guardar: use <strong>Imprimir</strong> ou "
        "<strong>Compartilhar &gt; Salvar em PDF</strong> no seu navegador.<br>"
        + ("A NFS-e correspondente pode ser conferida em nfse.gov.br pela "
           "chave de acesso acima. " if ambiente == "producao" else "")
        + f"Este recibo fica disponível por {hours} horas após a "
        "emissão da nota.</footer>"
        "</main></body></html>"
    )


# --- HTTP server -------------------------------------------------------------

class _Handler(BaseHTTPRequestHandler):
    # set by serve() / tests
    cfg: Config
    branding: Branding
    limiter: RateLimiter
    fetch_danfse: Callable[[str], tuple[int, bytes]]
    # The portal-group marker as it was when `branding` was last built, and the
    # environment's endereço from before any marker existed — the baseline the
    # reload below compares against. Only `serve()` establishes it: a handler
    # wired up by hand serves exactly the `branding` it was handed, because
    # without a baseline "the marker changed" has nothing to be true relative
    # to, and these are class attributes shared by every handler in the process.
    _recarrega: bool = False
    _portal_stamp: tuple[int, int] | None = None
    _endereco_env: str | None = None

    def _respond(self, status: int, body: bytes,
                 content_type: str = "text/html; charset=utf-8",
                 extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if content_type.startswith("text/html"):
            # Not sent for PDFs: a restrictive CSP can break built-in viewers.
            self.send_header("X-Frame-Options", "DENY")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; style-src 'unsafe-inline'; "
                # `data:` is for the DANFSe alone: NT 008/2026 §2.4.3 puts
                # the official NFS-e logo in its header, and that page has to
                # keep its logo when a client saves or prints it — a URL back
                # to this host would leave a broken box on every stored copy.
                # A data: image is inert; it executes nothing.
                "img-src 'self' data:; font-src 'self'; form-action 'self'; "
                # Already covered by `default-src 'none'`, which object-src
                # falls back to — spelled out because every scanner checks for
                # the literal directive and reports its absence as a finding.
                # Silencing that costs one token and stops a false positive
                # being re-investigated by whoever runs the next scan.
                "object-src 'none'; "
                "base-uri 'none'; frame-ancestors 'none'")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _html(self, status: int, page: str) -> None:
        self._respond(status, page.encode())

    def log_message(self, fmt: str, *args) -> None:  # route to logging
        log.debug("%s " + fmt, self.client_address[0], *args)

    @property
    def client_ip(self) -> str:
        # Behind cloudflared every connection comes from localhost; the real
        # visitor IP arrives in the CF-Connecting-IP header.
        return self.headers.get("CF-Connecting-IP") or self.client_address[0]

    def _rate_limited(self) -> bool:
        if self.limiter.allow(self.client_ip):
            return False
        log.warning("Rate limit hit for %s", self.client_ip)
        self._html(429, _page(
            "<div class='aviso'>Muitas consultas em pouco tempo. "
            "Aguarde alguns minutos e tente novamente.</div>", self.branding,
            self.cfg.ambiente))
        return True

    def _reler_identidade(self) -> None:
        """Pick up company details the operator changed on the admin panel.

        The daemon restarts itself when the fiscal profile moves (§4.4d) — this
        is the same obligation on the other process, and it cannot be met the
        same way: killing the portal would take the client-facing page down to
        change a phone number, and nothing supervises it back on the dev box.
        So it reloads instead, and only when the marker's (mtime, size) has
        actually moved: a stat per request against a page that already opens a
        database on most of them.

        Without this the operator sets their name, sees it accepted, and the
        portal keeps introducing their customers to the previous tenant until
        somebody remembers to restart a service — the exact silent-success
        failure the restart check exists to prevent.
        """
        cls = type(self)
        if not cls._recarrega:
            return
        stamp = perfil.PORTAL.stamp(self.cfg.data_dir)
        if stamp == cls._portal_stamp:
            return
        cls._portal_stamp = stamp
        guardado = perfil.PORTAL.aplicar(self.cfg.data_dir, self.cfg.ambiente)
        # Falls back to the environment's endereço, not to the last marker's,
        # so deleting the file by hand restores the install's own value rather
        # than freezing whatever it happened to say last.
        endereco = guardado.get("endereco", cls._endereco_env or "")
        cls.cfg = replace(self.cfg, endereco=endereco or None)
        cls.branding = Branding.from_env(cls.cfg.cnpj, cls.cfg.data_dir,
                                         cls.cfg.ambiente)
        log.info("Portal identity reloaded from the panel: %s", cls.branding.nome)

    def do_GET(self) -> None:
        self._reler_identidade()
        path = urllib.parse.urlsplit(self.path).path
        if path == "/":
            self._html(200, render_home(self.branding,
                                        ambiente=self.cfg.ambiente))
        elif path.startswith("/danfse/"):
            if not self._rate_limited():
                self._serve_danfse(path.removeprefix("/danfse/"))
        elif path.startswith("/recibo/"):
            if not self._rate_limited():
                self._serve_recibo(path.removeprefix("/recibo/"))
        elif path == "/privacidade":
            self._html(200, render_privacy(self.cfg.portal_history_days,
                                           self.branding,
                                           self.cfg.portal_recibo_hours,
                                           ambiente=self.cfg.ambiente))
        elif path == "/cartaz":
            # Served from the portal's own hostname on purpose: loading this
            # page is itself proof that the hostname in the QR resolves,
            # routes and reaches this container (cartaz.py). Public because a
            # poster on a wall is public, and it carries nothing else.
            formato = urllib.parse.parse_qs(
                urllib.parse.urlsplit(self.path).query).get("formato", [""])[0]
            self._html(200, cartaz.render(
                self.branding, formato or cartaz.FORMATO_PADRAO,
                host_visto=self.headers.get("Host", ""),
                ambiente=self.cfg.ambiente))
        elif path == "/logo":
            self._serve_logo()
        elif path == "/font":
            self._respond(200, _FONT.read_bytes(), "font/woff2",
                          {"Cache-Control": "public, max-age=604800"})
        elif path == "/healthz":
            self._respond(200, b"ok", "text/plain")
        else:
            self._html(404, _page("<div class='aviso'>Página não encontrada."
                                  "</div>" + _form(), self.branding,
                                  self.cfg.ambiente))

    # HEAD must answer like GET (minus the body, handled in _respond) so
    # link-preview bots don't see 501.
    do_HEAD = do_GET

    def _serve_logo(self) -> None:
        """The logo is the one branding asset that is a file, so on a client
        deployment it is a path someone typed. A missing or unreadable file
        must cost the alt text and nothing else — never a broken page."""
        path = self.branding.logo_path
        try:
            body = path.read_bytes()
        except OSError as exc:
            log.warning("Logo %s unavailable (%s); serving no image", path, exc)
            self._respond(404, b"", "image/webp")
            return
        if path == _PACKAGED_LOGO:
            # The placeholder wears the deployment's theme (tema.py).
            body = tema_mod.pintar_logo(body, self.branding.tema)
        self._respond(200, body,
                      _LOGO_TYPES.get(path.suffix.lower(), "application/octet-stream"),
                      {"Cache-Control": "public, max-age=86400"})

    def do_POST(self) -> None:
        # Same reload as do_GET: /consulta is the page a client actually reads
        # their notas on, so it is the last one that should still be carrying
        # the previous tenant's name.
        self._reler_identidade()
        if urllib.parse.urlsplit(self.path).path != "/consulta":
            self._html(404, _page("<div class='aviso'>Página não encontrada."
                                  "</div>" + _form(), self.branding,
                                  self.cfg.ambiente))
            return
        if self._rate_limited():
            return
        length = int(self.headers.get("Content-Length") or 0)
        fields = urllib.parse.parse_qs(
            self.rfile.read(min(length, 10_000)).decode("utf-8", "replace"))
        doc_typed = (fields.get("doc") or [""])[0][:32]
        document = normalize_document(doc_typed)
        rows: list[sqlite3.Row] = []
        recibos: list[sqlite3.Row] = []
        if document:
            conn = connect_readonly(self.cfg.db_path)
            try:
                rows = query_invoices(conn, document, self.cfg.ambiente,
                                      self.cfg.portal_history_days)
                recibos = query_recibos(conn, document, self.cfg.ambiente,
                                        self.cfg.portal_recibo_hours)
            finally:
                conn.close()
        self._html(200, render_results(
            document, rows, self.cfg.portal_history_days,
            ZoneInfo(self.cfg.timezone), self.branding, doc_typed, recibos,
            self.cfg.portal_recibo_hours, ambiente=self.cfg.ambiente))

    def _serve_recibo(self, chave: str) -> None:
        """Recibo for an invoice issued sem tomador informado (§4.7).

        An expired, unknown or malformed chave gets the same "não encontrado"
        answer — the URL must not tell an outsider which chaves exist.
        """
        row = None
        if _CHAVE_RE.fullmatch(chave):
            conn = connect_readonly(self.cfg.db_path)
            try:
                row = query_recibo(conn, chave, self.cfg.ambiente,
                                   self.cfg.portal_recibo_hours)
            finally:
                conn.close()
        if row is None:
            self._html(404, _page(
                "<div class='aviso'><strong>Recibo não encontrado.</strong><br>"
                "Os recibos ficam disponíveis por "
                f"{self.cfg.portal_recibo_hours} horas após a emissão da nota."
                "</div>" + _form() + _contato(self.branding), self.branding,
                self.cfg.ambiente))
            return
        self._html(200, render_recibo(
            row, ZoneInfo(self.cfg.timezone), self.branding, self.cfg.endereco,
            self.cfg.portal_recibo_hours, ambiente=self.cfg.ambiente))

    def _serve_danfse(self, chave: str) -> None:
        if not _CHAVE_RE.fullmatch(chave):
            self._html(404, _page("<div class='aviso'>Nota não encontrada."
                                  "</div>" + _form(), self.branding,
                                  self.cfg.ambiente))
            return
        conn = connect_readonly(self.cfg.db_path)
        try:
            row = conn.execute(
                "SELECT n_dps FROM invoices WHERE chave_acesso = ? "
                "AND ambiente = ? AND status = 'emitted'",
                (chave, self.cfg.ambiente)).fetchone()
            # Only to stamp the watermark NT 008/2026 §2.5.1–2.5.2 requires. A
            # cancelled nota is still served: it is a real document that was
            # really issued, and the client who paid for it needs to be able to
            # see that it was voided — which is exactly what the watermark says.
            evento = conn.execute(
                "SELECT tipo FROM nota_eventos WHERE chave_acesso = ? "
                "AND ambiente = ? ORDER BY id DESC LIMIT 1",
                (chave, self.cfg.ambiente)).fetchone()
        finally:
            conn.close()
        if row is None:
            self._html(404, _page("<div class='aviso'>Nota não encontrada."
                                  "</div>" + _form(), self.branding,
                                  self.cfg.ambiente))
            return
        situacao = {"cancelamento": "cancelada",
                    "substituicao": "substituída"}.get(
                        evento["tipo"] if evento else "", "")

        # Our own DANFSe first, from the XML SEFIN authorized and we archived.
        # It used to be the ADN's PDF first and this as a fallback; NT 008/2026
        # §1 suspended that API on 03/08/2026 and an hour of sampling that day
        # measured 20% availability, so "try the network, then render locally"
        # meant four clients in five waiting out a timeout for a page we could
        # have drawn immediately. The cached PDFs below are still served — they
        # are the ADN's own rendering of the same nota, and throwing away a
        # document we already have to redraw it buys nothing.
        arquivo = self.cfg.data_dir / "nfse" / f"{chave}.xml"
        if arquivo.is_file():
            try:
                pagina = danfse.render_arquivo(arquivo, situacao)
            except danfse.DanfseIndisponivel:
                log.exception("Could not render the DANFSe for %s", chave)
            except Exception:
                log.exception("Unexpected failure rendering DANFSe %s", chave)
            else:
                self._html(200, pagina)
                return

        cache_dir = self.cfg.data_dir / "danfse"
        pdf = cache_hit(cache_dir, chave)
        if pdf is None:
            try:
                status, pdf = self.fetch_danfse(chave)
            except Exception:
                log.exception("DANFSe fetch failed for %s", chave)
                status, pdf = 0, b""
            if status != 200 or not pdf.startswith(b"%PDF"):
                # Homologação answers 501 (endpoint not implemented there);
                # produção lands here whenever the ADN will not serve.
                #
                # This stopped being an error page on 2026-08-03. NT 008/2026
                # set that date for the ADN's DANFSe generation API to be
                # "sobrestada (suspensa)", and an hour of sampling that day
                # measured 20% availability (6/30, the rest HTTP 502) — so
                # "temporariamente indisponível" promised a recovery nobody
                # can promise, and a 502 per client click reported an expected
                # state as a server fault, forever. The nota itself is emitted,
                # authorized and public; only our shortcut to the PDF is gone.
                # So: answer 200 with the chave and the national consultation,
                # which is the same place the DANFSe's own QR code points.
                #
                # WARNING, not ERROR: at 20% availability this fires on most
                # client clicks, and the log is capped (§7). Whether the ADN is
                # actually broken is the daemon's streak to judge, not one
                # request's — `runtime_state.danfse_failing_since`.
                log.warning("DANFSe not served for %s (HTTP %s, %d bytes); "
                            "sent the client to the consulta pública",
                            chave, status, len(pdf))
                # Outside produção this page would send the client to look up a
                # chave the consulta pública does not have — the one route by
                # which a test deployment could still hand somebody an
                # nfse.gov.br link. The banner above already says the document
                # is a test; sending them anyway contradicts it on one screen.
                if self.cfg.ambiente == "producao":
                    corpo = (
                        "<div class='aviso'>"
                        "<strong>Sua nota fiscal está no portal nacional da "
                        "NFS-e.</strong>"
                        "<p>O download do PDF por aqui não está disponível. A "
                        "nota foi emitida normalmente — você pode vê-la e "
                        "baixá-la no portal oficial:</p>"
                        f"<p><a href='{CONSULTA_PUBLICA}{chave}' "
                        "target='_blank' rel='noopener'>Abrir minha nota no "
                        "portal nacional</a></p>"
                        "<p>Se preferir, informe esta chave de acesso em "
                        "<strong>nfse.gov.br</strong>:<br>"
                        f"<code style='overflow-wrap:anywhere'>{chave}</code>"
                        "</p></div>")
                else:
                    corpo = (
                        "<div class='aviso'>"
                        "<strong>Documento de teste indisponível.</strong>"
                        "<p>Este documento foi gerado em ambiente de teste e "
                        "não pode ser exibido nem consultado no portal "
                        "nacional.</p></div>")
                self._html(200, _page(corpo + _form(), self.branding,
                                      self.cfg.ambiente))
                return
            cache_put(cache_dir, chave, pdf, self.cfg.danfse_cache_mb)
            log.info("DANFSe cached for %s (%d bytes)", chave, len(pdf))
        self._respond(
            200, pdf, "application/pdf",
            {"Content-Disposition":
                f"inline; filename=\"nfse-{row['n_dps']}.pdf\""})


def _sefin_fetcher(cfg: Config) -> Callable[[str], tuple[int, bytes]]:
    """Lazy DANFSe client: the certificate is only loaded (and its PEM temp
    files created) on the first PDF request, not at server start.

    It talks to the **ADN**, not SefinNacional: SefinNacional answers 501 to
    /danfse in both ambientes (which is what surfaced as "bad gateway" on the
    portal until 2026-07-14), while the ADN serves the PDF over the same mTLS.
    """
    lock = threading.Lock()
    client: list = []

    def fetch(chave: str) -> tuple[int, bytes]:
        with lock:
            if not client:
                from ..fiscal.certificate import load_pfx
                from ..fiscal.client import SefinClient
                cert = load_pfx(cfg.pfx_path, cfg.pfx_password)
                client.append(SefinClient(cfg.danfse_base_url, cert))
        return client[0].get_danfse(chave)

    return fetch


def serve(cfg: Config, host: str, port: int) -> None:
    branding = Branding.from_env(cfg.cnpj, cfg.data_dir, cfg.ambiente)
    if branding.unconfigured:
        # Loud, but never fatal: this deployment would introduce itself to its
        # own clients under someone else's name, which is embarrassing and a
        # wrong LGPD controller — yet refusing to start would take the portal
        # down over a page's wording. Emission is unaffected either way.
        log.warning(
            "Portal branding is still the packaged default while emitting for "
            "CNPJ %s — fill in the company details on the admin panel "
            "(/configuracao), or set WASHFISCAL_EMPRESA_NOME / _RAZAO / "
            "_CIDADE, WASHFISCAL_WHATSAPP and WASHFISCAL_LOGO_PATH",
            cfg.cnpj)
    _Handler.cfg = cfg
    _Handler.branding = branding
    _Handler._recarrega = True
    _Handler._portal_stamp = perfil.PORTAL.stamp(cfg.data_dir)
    # The environment's own value, not cfg.endereco: `Config` may already
    # have taken that from the marker, and this is what a deleted marker
    # has to fall back to.
    _Handler._endereco_env = os.environ.get("WASHFISCAL_ENDERECO") or None
    _Handler.limiter = RateLimiter()
    _Handler.fetch_danfse = staticmethod(_sefin_fetcher(cfg))
    httpd = ThreadingHTTPServer((host, port), _Handler)
    log.info("Client portal listening on %s:%d (ambiente=%s, history=%dd, %s)",
             host, port, cfg.ambiente, cfg.portal_history_days, branding.nome)
    httpd.serve_forever()
