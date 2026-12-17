"""`pronto` — the checklist that answers *"am I correctly set up?"*.

Nothing answered that question before this module (`docs/onboarding.md` §3).
`status` answers *"am I running well?"*, which is a different question asked by
a different person at a different moment: it watches a deployment that already
works for signs that it has stopped. A tenant three minutes into their first
install has nothing running yet, and every health block on that page reports
the healthy absence of work.

Three properties hold it, and each is there because its opposite is a way for a
laundromat to believe it is declaring tax when it is not:

- **It reads state; it never probes** (§4.9). `ingest` is the age of a
  `runtime_state` row read with `db.state_age_seconds`, `certificado` is the
  mtime-cached parse the audit view already does, and every configuration item
  is a marker file. No SEFIN and no VendPago: a page whose job is to be
  refreshed by a worried operator must not reach out when it is.
- **`cutover` and `policy` are items, not warnings.** A tenant in homologação
  with `POLICY=off` is *correctly configured* and *not yet live*, and the page
  has to say both. They are ordinary items here and `ok` is the conjunction of
  every item, so `ok: true` cannot be read as "you are set up" by anyone who is
  not also emitting. The two-way split that lets the page say the other half —
  "everything is configured, you simply have not gone live" — is
  `ITENS_CONFIGURACAO` / `ITENS_OPERACAO`, and it belongs to rendering rather
  than to this dict: a second boolean beside `ok` would be a second thing to
  read wrong.
- **One item per question.** Collapsing them costs the operator the one thing
  the checklist is for, which is knowing *which* step is missing.

Every `detalhe` is written for the tenant, not for whoever holds the shell:
this is the surface a franchisee's entire access to the deployment goes
through.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime

from .. import perfil
from ..config import Config, aliquota_estado
from ..core import db
from . import auth

# The ingest signal is stale past this, matching the audit view's own card and
# the daemon's own verdict — all three now bind to the one definition beside
# the runtime_state keys it judges, so they cannot drift into disagreeing about
# the same row. `audit_view.STALE_INGEST_SECONDS` binds to this name in turn.
STALE_INGEST_SECONDS = db.STALE_INGEST_SECONDS

# Which section each item is rendered under. The names, and the fact that
# `cutover` and `policy` are alone in the second, are the whole reason a
# correctly-configured pilot in homologação does not read as broken.
#
# **The order is the onboarding order**, and it is load-bearing rather than
# cosmetic: the page renders these as numbered steps and points at the first
# failing one, so this tuple is what a tenant is told to do next. It was
# alphabetical-ish before, which produced a flat list of six equal red items
# and no path through them.
#
# Why this order, where the reasons are not obvious:
#
# - **`feed` comes before `certificado`.** It is independent of the A1, and it
#   is the step that makes the deployment show anything at all — with no sales
#   ingested there is nothing to declare, nothing on the client portal, and
#   `ingest` below can never go green. `docs/onboarding.md` §4 put credentials
#   last, having argued the ordering for the certificate (the A1 must precede
#   `/importar`, which is an authenticated SEFIN call) and then treated that
#   whole page as an optional defence layer. That was true of the Stone half,
#   which has since been removed entirely (§4.6), and never true of the sales
#   feed that shared the page with it.
# - **`ingest` comes last** because it is a *consequence*, not a setting: it
#   goes green once `feed` is configured and the daemon has run a cycle. It is
#   kept in the list because it is the proof the rest worked.
# - **`termo` sits second**, right after the login, because that is where it is
#   normally settled: `/inscrever` records the acceptance in the same act that
#   writes the login, so on a self-enrolled deployment this item is green
#   before the tenant first sees the list. It is here for the two cases where
#   it is not — a deployment provisioned over SSH, and a tenant whose accepted
#   version has since been rewritten.
ITENS_CONFIGURACAO = ("login", "termo", "feed", "certificado", "fiscal",
                      "aliquota", "portal", "ingest")
ITENS_OPERACAO = ("cutover", "policy")


def checklist(cfg: Config, conn: sqlite3.Connection | None) -> dict:
    """Every item and whether all of them pass. Pure reads; never raises.

    Never raises is load-bearing rather than tidy: this is the page a tenant
    opens *because* something is wrong, so an item that cannot be computed has
    to render as a failed item with a readable reason, not as a 500 that hides
    the items that were fine.

    `conn` is optional for the same reason. On a container whose daemon has not
    completed a cycle there is no `washfiscal.db` to open at all, and that is
    precisely a deployment someone opens this page to diagnose — so a caller
    that could not connect passes None and still gets every other item.
    """
    itens = {
        "certificado": _certificado(cfg),
        "login": _login(cfg),
        "termo": _termo(cfg),
        "feed": _feed(cfg),
        "fiscal": _fiscal(cfg),
        "aliquota": _aliquota(cfg),
        "portal": _portal(cfg),
        "ingest": _ingest(conn),
        "cutover": _cutover(cfg),
        "policy": _policy(cfg),
    }
    return {"ok": all(i["ok"] for i in itens.values()), "itens": itens}


def _item(ok: bool, detalhe: str) -> dict:
    return {"ok": ok, "detalhe": detalhe}


# --- the items --------------------------------------------------------------

def _certificado(cfg: Config) -> dict:
    """The A1, from the audit view's mtime-cached parse.

    Imported here rather than at module scope so the dependency runs one way:
    `audit_view` imports this module to render the page. The cache is the point
    of reusing it — `load_pfx` is a 94 ms PKCS#12 decrypt (§4.9), and a second
    copy of it here would mean the checklist and the card above it could
    disagree about the same file.
    """
    from .audit_view import cert_details
    d = cert_details(cfg)
    if d["days"] is None:
        return _item(False, "nenhum certificado instalado, ou não foi possível "
                            "lê-lo — sem ele nada é assinado nem transmitido")
    if d["days"] < 0:
        return _item(False, f"vencido em {_data(d['expira'])} — a emissão está "
                            "parada")
    restam = "restante" if d["days"] == 1 else "restantes"
    return _item(True, f"válido até {_data(d['expira'])} "
                       f"({_dias(d['days'])} {restam})")


def _login(cfg: Config) -> dict:
    """Whether this deployment has an operator login, and how strong it is.

    Read through `Credentials.load`, so it reports whichever source the server
    actually authenticates against: the enrolment marker a tenant wrote through
    `/inscrever` (`admin/inscricao.py`), or the .env on a deployment
    provisioned over SSH. Reading only the environment would have shown
    *"nenhum login configurado"* on a tenant who had just made one, on the
    page whose whole job is to say what is still missing.

    Password-only is `ok: false` rather than a pass with a note, and that is
    the point of putting it here: `ok` is the conjunction, so a deployment
    without the second factor cannot read as ready and the `/comecar` banner
    stays up. It is a step not yet taken, not a defect — the wording says so,
    and says when it stops being optional, because "as soon as possible"
    with nothing behind it means never.
    """
    creds = auth.Credentials.load(cfg.data_dir)
    if not creds.configured:
        return _item(False, "nenhum login configurado — defina ao menos uma "
                            "senha para abrir o painel")
    if not creds.dois_fatores:
        if auth.painel_local():
            # AutoNF Windows: the authenticator is the tenant's choice, and a
            # panel only this PC reaches is not one password from the internet.
            return _item(True, f"{creds.user}, apenas senha (painel só neste "
                               "computador). O aplicativo autenticador é "
                               "opcional: ligue em Configuração › Acesso")
        if auth.exige_segundo_fator(cfg.ambiente):
            return _item(False, f"{creds.user}, apenas senha. Em produção "
                                "esta página não abre sem o aplicativo "
                                "autenticador; peça a quem instalou o sistema "
                                "para cadastrar o seu")
        return _item(False, f"{creds.user}, apenas senha — ative o "
                            "autenticador antes de ir para produção (o painel "
                            "recusa abrir lá sem ele)")
    return _item(True, f"{creds.user}, com autenticador")


def _termo(cfg: Config) -> dict:
    """Whether somebody accepted this deployment's termo, and which version.

    Never `ok: true` on an older version. A termo does not go stale on a
    calendar, it goes stale when it is rewritten, and carrying an old
    acceptance forward onto new words would make the marker a record of consent
    to a text its signer never read — the one thing it exists to be evidence
    of.

    Note what this item deliberately does *not* do: nothing anywhere reads it
    before emitting. A tenant who has not accepted keeps declaring tax, because
    gating the daemon on a click would be a new way for a deployment to stop
    declaring money silently.
    """
    from . import termo
    aceite = termo.ler(cfg.data_dir)
    if aceite is None:
        return _item(False, "ainda não aceito — leia o termo de "
                            "responsabilidade e confirme quem responde pelo "
                            "quê nesta instalação")
    if not aceite.atual():
        return _item(False, f"aceito na versão {aceite.versao}, mas o texto "
                            f"mudou desde então (agora é a versão "
                            f"{termo.TERMO_VERSAO}) — leia e confirme de novo")
    return _item(True, f"versão {aceite.versao}, aceito por "
                       f"{aceite.aceito_por} em "
                       f"{_data_hora(aceite.aceito_em)}")


def _fiscal(cfg: Config) -> dict:
    return _grupo(perfil.FISCAL, cfg,
                  "ainda como veio da instalação, ninguém conferiu nesta "
                  "página — suas notas saem com valores que você não revisou")


def _portal(cfg: Config) -> dict:
    return _grupo(perfil.PORTAL, cfg,
                  "ainda como veio da instalação, ninguém conferiu nesta "
                  "página — sem isso a página do cliente pode mostrar o nome "
                  "de outra empresa")


def _grupo(grupo: perfil.Grupo, cfg: Config, sem_marcador: str) -> dict:
    """One `perfil` group: stored, still valid, and complete.

    The three states are checked in that order because they fail for different
    reasons and only one of them is invisible from everywhere else. A field
    that no longer validates is dropped to the environment's value per field
    (`Grupo.aplicar`) while the panel still displays what it saved — so it is
    named first and named by its rótulo, not its key.

    No `except` here on purpose. `Grupo.estado`, `aplicar` and `ler` all catch
    bare `Exception` and fall back to the environment, so an unreadable marker
    surfaces as `fonte: env` — the "not confirmed in the panel" branch below —
    and a handler here could only ever be dead code. It was, and it made the
    page claim the tenant had never confirmed anything when in fact they had
    and the file was damaged. If that distinction is ever worth drawing, it has
    to start in `perfil`, which is the layer that knows.
    """
    estado = grupo.estado(cfg.data_dir)
    aplicado = grupo.aplicar(cfg.data_dir, cfg.ambiente)

    ignorados = sorted(set(estado["campos"]) - set(aplicado))
    if ignorados:
        rotulos = ", ".join(grupo.por_nome[n].rotulo for n in ignorados)
        return _item(False, f"salvo no painel, mas sendo ignorado por não "
                            f"validar mais: {rotulos}")
    if not estado["confirmado_em"]:
        return _item(False, sem_marcador)
    faltando = [c for c in grupo.campos
                if c.obrigatorio and not aplicado.get(c.nome)]
    if faltando:
        return _item(False, ", ".join(f"{c.rotulo.lower()} não definido"
                                      for c in faltando))
    return _item(True, f"confirmado no painel em "
                       f"{_data_hora(estado['confirmado_em'])} por "
                       f"{estado['confirmado_por']}")


def _aliquota(cfg: Config) -> dict:
    """The disclosed rate, and how long since a human stood behind it.

    Zero is called out first and in its own branch rather than folded into
    "unconfirmed", because it is the one value that is both plausible-looking
    and catastrophic: produção nº 1–18 here disclosed 0,00% and nothing about
    the deployment looked wrong (§4.4c). `parse_aliquota` refuses it on the way
    in, so reaching this branch means it arrived from somewhere that does not
    go through the panel.
    """
    e = aliquota_estado(cfg)
    valor = str(e["valor"]).replace(".", ",")
    if _e_zero(e["valor"]):
        return _item(False, f"{valor}% — uma nota com 0,00% declara o serviço "
                            "como isento de tributos")
    if e["fonte"] != "marcador":
        return _item(False, f"{valor}% como veio da instalação; ninguém "
                            "confirmou essa alíquota nesta página")
    dias = e["dias"]
    if e["stale"]:
        quando = "nunca" if dias is None else f"há {_dias(dias)}"
        return _item(False, f"{valor}% (marcador), confirmada {quando} — "
                            "reveja a faixa do Simples com o contador")
    return _item(True, f"{valor}% (marcador), confirmada há {_dias(dias)}")


def _feed(cfg: Config) -> dict:
    """Whether this deployment can read the laundromat's sales at all.

    The item that was missing until 2026-08-18, and its absence was the gap:
    a tenant whose VendPago credentials were not set had **no item saying so**.
    What they saw instead was `ingest` reporting *"o banco de dados ainda não
    existe"* — the downstream symptom of an unconfigured feed, phrased as if
    the daemon were failing to start. So the page named a consequence and never
    the cause, on the one surface whose entire job is to say which step is
    missing.

    **Read from the marker, with `Config` only as the per-field fallback.** It
    read `Config` directly until 2026-08-19, on the reasoning that `Config` is
    the merge the daemon actually ingests with — true of the daemon, and wrong
    here. The process rendering this page is the long-lived admin server, whose
    `Config` was built at startup and is never reloaded (the same trap
    `aliquota.anterior` documents). So a tenant who chose their shop at 16:10
    on a panel that started at 16:05 was told by `/credenciais` that the shop
    was set, and by this checklist, on the same deployment in the same minute,
    that it was still missing. Every other item here already reads from disk;
    this one was the exception.

    The fallback stays per field rather than whole: a marker mentions only what
    the panel has set, and everything it omits is the environment still
    supplying it, which is exactly what `Config` holds. `portals` has no
    fallback to make — it is installer-only and cannot be in the marker.

    Empty `portals` is a failure here even though it is a legitimate *runtime*
    configuration — it is how a laundromat with no feed would run by accident.
    A laundromat that ingests nothing declares nothing, so it is reported as a
    step not taken. `ok` is the conjunction, so nothing else is affected.
    """
    guardado = perfil.CREDENCIAIS.aplicar(cfg.data_dir, cfg.ambiente)

    def valor(nome: str, atual: str) -> str:
        return guardado.get(nome, atual)

    usuario = valor("vendpago_username", cfg.vendpago_username)
    senha = valor("vendpago_password", cfg.vendpago_password)
    banco = valor("banco", cfg.banco)
    oid = valor("oid", cfg.oid)
    unidade = valor("unidade_nome", cfg.unidade_nome)

    if not (usuario and senha):
        return _item(False, "sem usuário e senha da VendPago — sem isto nada "
                            "é coletado, nada aparece para o cliente e "
                            "nenhuma nota é emitida")
    if not cfg.portals:
        return _item(False, "esta instalação está configurada para não ler "
                            "nenhum portal de vendas — fale com quem instalou "
                            "o sistema")
    if not banco:
        return _item(False, "falta escolher a lavanderia: entre em "
                            "Credenciais, teste a conexão e escolha a sua "
                            "loja na lista")
    # `oid` empty is NOT a failure, and requiring it was one on the day it
    # shipped: the first deployment has run since 2026-07-13 on the banco slug
    # alone, which is byte-for-byte the handshake this program made before the
    # field existed, and the deploy that added this item turned a working
    # deployment red over a value it had never needed. It is only ambiguous on
    # a login that reaches more than one laundromat, and this page cannot know
    # that without probing — which it does not do. So it is a note on a green
    # item, and the connection test is what actually resolves it.
    detalhe = f"lendo as vendas de {unidade or banco}, como {usuario}"
    if not oid:
        detalhe += (" (identificada só pelo código da operação; se esta conta "
                    "acessa mais de uma lavanderia, teste a conexão em "
                    "Credenciais e escolha a sua na lista)")
    return _item(True, detalhe)


def _ingest(conn: sqlite3.Connection | None) -> dict:
    """How long since we could last *look* at the portals.

    The age of the row, never its `value` column: `last_ingest_ok` is stamped
    with no value at all, so reading `value` reports "nunca" on a healthy
    deployment forever (§4.9).
    """
    if conn is None:
        return _item(False, "ainda não houve nenhuma coleta — resolva os "
                            "passos acima primeiro; o banco de dados é criado "
                            "na primeira leitura dos portais")
    try:
        _, idade = db.state_age_seconds(conn, db.INGEST_OK_KEY)
    except sqlite3.Error:
        return _item(False, "não foi possível ler o estado da coleta")
    if idade is None:
        return _item(False, "nenhuma leitura registrada ainda — o sistema "
                            "ainda não leu as vendas")
    if idade > STALE_INGEST_SECONDS:
        return _item(False, f"última coleta há {_idade(idade)} — a ingestão "
                            "parou")
    return _item(True, f"última coleta há {_idade(idade)}")


def _cutover(cfg: Config) -> dict:
    """Which fiscal epoch this deployment is in (§3).

    Homologação is `ok: false` and is *not* a defect — it is the state every
    tenant spends their first weeks in, and the detalhe says what it means
    rather than what to fix. `ITENS_OPERACAO` is what keeps the page from
    rendering it as a problem.
    """
    if cfg.ambiente != "producao":
        return _item(False, "homologação — sem valor fiscal: nada aqui declara "
                            "imposto")
    if not cfg.emit_since:
        return _item(False, "produção sem WASHFISCAL_EMIT_SINCE — o corte "
                            "precisa ser definido por quem instalou o sistema")
    return _item(True, f"produção, emitindo a partir de "
                       f"{_data(cfg.emit_since)}")


def _policy(cfg: Config) -> dict:
    if cfg.policy != "per_transaction":
        return _item(False, f"{cfg.policy} — as vendas são registradas, mas "
                            "nenhuma nota é emitida")
    if cfg.ambiente != "producao":
        # §4.2c: the setting is right and still emits nothing, because the
        # ambiente decides first. "cada venda vira uma nota" here would promise
        # the tenant the one thing homologação cannot do, on a green line, next
        # to a `cutover` line saying the opposite.
        return _item(False, "por transação, mas em homologação nada é emitido "
                            "— a emissão começa na virada para produção")
    return _item(True, "por transação — cada venda vira uma nota")


# --- formatting -------------------------------------------------------------

def _e_zero(valor: str) -> bool:
    try:
        return float(str(valor).replace(",", ".")) == 0
    except ValueError:
        return False


def _data(iso: str | None) -> str:
    """`2027-08-05` as `05/08/2027`, and anything unparseable unchanged."""
    if not iso:
        return "?"
    try:
        return datetime.fromisoformat(iso[:10]).strftime("%d/%m/%Y")
    except ValueError:
        return iso


def _data_hora(iso: str | None) -> str:
    """A marker's UTC `confirmado_em`, shown as a date.

    Only the date: the markers stamp UTC while everything else the operator
    reads is local (§4.9), and a time three hours off is worse than no time on
    a line whose only job is "recently, or a year ago".
    """
    return _data(iso)


def _dias(n: int) -> str:
    """"1 dia", not "1 dias". Every count of days on this page goes through
    here: the singular was right in `_idade` and wrong in `_aliquota` and
    `_certificado`, which put both forms on one page — and this page is the
    tenant's whole view of the deployment."""
    return f"{n} dia" if n == 1 else f"{n} dias"


def _idade(segundos: int) -> str:
    if segundos < 60:
        return f"{int(segundos)} s"
    if segundos < 3600:
        return f"{int(segundos // 60)} min"
    if segundos < 86400:
        return f"{int(segundos // 3600)} h"
    return _dias(int(segundos // 86400))
