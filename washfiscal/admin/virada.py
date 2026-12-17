"""The switch to produção, scheduled from the panel (AutoNF Windows, §3, §4.9).

On the box and the VPS the cutover is an `.env` edit over SSH and stays that
way: this page exists only where `auth.painel_local()` is true, i.e. a panel
only the tenant's own PC can reach (operator 2026-12-16, amending CONTRACT §4.9
and `docs/spec.md` §10 of the Windows edition, without the UAC step).

What the page does is write a **request**, never the setting. The marker
`virada-producao.json` says "produção from `agendada_para`, emitting sales from
`emit_since`". The AutoNF service reads it when it builds the environment of
every `washfiscal` process (`autonf.instalacao.ambiente_processo`) and, once
the moment has passed, starts them in produção with `EMIT_SINCE` set — which
`role.require_cutover` demands anyway. Nothing here touches `.env`,
`washfiscal.db` or the config folder the service cannot write.

The rules, none optional:

1. **Forward only, and only from homologação.** The page refuses in produção,
   and `efetiva` never answers anything but `producao`. Going back is a
   reinstall, said on the page before the tenant confirms.
2. **Always the next local midnight, never "now".** `emit_since` is that
   day, so a sale made before the switch is never invoiced by any path
   (§3). Homologação sales are excluded twice over: by that date and by their
   `ambiente` stamp (§4.2c).
3. **Cancellable until the moment, then not.** `cancelar` refuses at or after
   `agendada_para`; the marker is moved aside, never deleted, so the history
   of who scheduled and who cancelled survives.
4. **Refused unless the install is ready**: a valid A1, the sales feed
   connected, the termo accepted, the company and alíquota set, policy
   `per_transaction`. Reasons are shown verbatim.
5. **A marker that does not parse, names another CNPJ, or whose `emit_since`
   is not its own `agendada_para` date is ignored** (and logged) rather than
   guessed at: the deployment stays in homologação, which emits nothing.
6. **Audited**: every schedule and cancellation is appended to
   `auditoria-painel.jsonl` in the data dir, besides the log.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .. import segredo

log = logging.getLogger(__name__)

MARKER = "virada-producao.json"
AUDITORIA = "auditoria-painel.jsonl"
VERSAO = 1
# What must be green on `/comecar` before the switch may be scheduled.
ITENS_EXIGIDOS = ("certificado", "termo", "feed", "fiscal", "aliquota",
                  "portal")
# What each required item is called on this page, and where it is fixed: the
# same names and pages as Primeiros passos (`audit_view.ITENS_ROTULOS`). The
# 0.1.6 test showed the raw key ("aliquota: ...") and no way on.
ROTULOS = {
    "certificado": ("Certificado A1", "/certificado"),
    "termo": ("Termo de responsabilidade", "/termo"),
    "feed": ("Conexão com o portal de vendas", "/credenciais"),
    "fiscal": ("Dados fiscais da nota", "/configuracao"),
    "aliquota": ("Alíquota declarada: confirme-a na página Alíquota",
                 "/aliquota"),
    "portal": ("Identificação da empresa", "/configuracao"),
}


class ViradaRecusada(ValueError):
    """Refused; the message is shown to the tenant verbatim."""


def auditar(data_dir, acao: str, quem: str, **dados) -> None:
    """One line in the panel's audit trail. Never a secret, never a CPF."""
    linha = json.dumps({"em": datetime.now().astimezone().isoformat(
        timespec="seconds"), "acao": acao, "quem": quem, **dados},
        ensure_ascii=False, sort_keys=True)
    caminho = Path(data_dir) / AUDITORIA
    with open(caminho, "a", encoding="utf-8") as f:
        f.write(linha + "\n")
    log.info("auditoria: %s por %s %s", acao, quem, dados or "")


def proxima_meia_noite(agora: datetime, tz: ZoneInfo) -> datetime:
    local = agora.astimezone(tz)
    return datetime.combine(local.date() + timedelta(days=1), time(0, 0),
                            tzinfo=tz)


def ler(data_dir) -> dict | None:
    """The marker as written, or None. Shape is checked by `valido`.

    Not sealed: nothing in it is secret, and the tray (another account) asks
    for the environment too. It is private like every other marker.
    """
    caminho = Path(data_dir) / MARKER
    try:
        dados = json.loads(segredo.ler_texto(caminho))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, segredo.SegredoIlegivel) as exc:
        log.error("virada: %s ilegível, ignorado: %s", caminho, exc)
        return None
    return dados if isinstance(dados, dict) else None


def valido(dados: dict | None, cnpj: str) -> datetime | None:
    """`agendada_para` if the marker is one this module wrote for this CNPJ."""
    if not dados or dados.get("versao") != VERSAO:
        return None
    try:
        quando = datetime.fromisoformat(str(dados["agendada_para"]))
        desde = date.fromisoformat(str(dados["emit_since"]))
    except (KeyError, ValueError):
        return None
    if quando.tzinfo is None or (quando.hour, quando.minute, quando.second) != (0, 0, 0):
        return None
    if desde != quando.date():
        return None
    if str(dados.get("cnpj") or "") != str(cnpj or ""):
        return None
    return quando


def efetiva(data_dir, cnpj: str, agora: datetime | None = None) -> dict | None:
    """What the service applies: `{"WASHFISCAL_AMBIENTE": "producao",
    "WASHFISCAL_EMIT_SINCE": ...}` once the scheduled moment has passed."""
    dados = ler(data_dir)
    if dados is None:
        return None
    quando = valido(dados, cnpj)
    if quando is None:
        log.error("virada: %s não confere (versão, data ou CNPJ); a "
                  "instalação continua em homologação", MARKER)
        return None
    if (agora or datetime.now().astimezone()) < quando:
        return None
    return {"WASHFISCAL_AMBIENTE": "producao",
            "WASHFISCAL_EMIT_SINCE": dados["emit_since"]}


def pendencias(cfg, conn=None) -> list[tuple[str, str]]:
    """Why the switch may not be scheduled now, each with the page that
    fixes it ("" when the panel cannot). Empty = it may."""
    from . import auth, pronto
    if not auth.painel_local():
        return [("Nesta instalação a passagem para produção é feita por quem "
                 "instalou o sistema, não pelo painel.", "")]
    if cfg.ambiente == "producao":
        return [("Esta instalação já está em produção.", "")]
    if ler(cfg.data_dir) is not None:
        return [("Já existe uma passagem para produção agendada.", "")]
    itens = pronto.checklist(cfg, conn)["itens"]
    faltas = []
    for nome in ITENS_EXIGIDOS:
        if itens.get(nome, {}).get("ok"):
            continue
        rotulo, link = ROTULOS[nome]
        faltas.append((f"{rotulo} ({itens.get(nome, {}).get('detalhe', '')})",
                       link))
    if cfg.policy != "per_transaction":
        faltas.append((f"Emissão: a política é {cfg.policy}, e só "
                       "per_transaction emite notas", ""))
    return faltas


def motivos(cfg, conn=None) -> list[str]:
    """Why the switch may not be scheduled now (empty = it may)."""
    return [texto for texto, _ in pendencias(cfg, conn)]


def agendar(cfg, quem: str, agora: datetime | None = None, conn=None) -> dict:
    """Write the request. Raises `ViradaRecusada` with every reason."""
    faltas = motivos(cfg, conn)
    if faltas:
        raise ViradaRecusada("Não dá para agendar: " + "; ".join(faltas))
    agora = agora or datetime.now().astimezone()
    quando = proxima_meia_noite(agora, ZoneInfo(cfg.timezone))
    dados = {"versao": VERSAO, "agendada_para": quando.isoformat(),
             "emit_since": quando.date().isoformat(),
             "agendada_em": agora.astimezone().isoformat(timespec="seconds"),
             "agendada_por": quem, "cnpj": cfg.cnpj}
    segredo.gravar_texto(Path(cfg.data_dir) / MARKER,
                         json.dumps(dados, ensure_ascii=False, indent=2) + "\n")
    auditar(cfg.data_dir, "producao_agendada", quem,
            agendada_para=dados["agendada_para"])
    return dados


def cancelar(cfg, quem: str, agora: datetime | None = None) -> None:
    dados = ler(cfg.data_dir)
    if dados is None:
        raise ViradaRecusada("Não há passagem para produção agendada.")
    quando = valido(dados, cfg.cnpj)
    agora = agora or datetime.now().astimezone()
    if quando is not None and agora >= quando:
        raise ViradaRecusada("A passagem para produção já aconteceu e não "
                             "pode ser desfeita pelo painel.")
    origem = Path(cfg.data_dir) / MARKER
    destino = origem.with_name(
        f"virada-producao.cancelada-{agora.strftime('%Y%m%d-%H%M%S')}.json")
    os.replace(origem, destino)
    auditar(cfg.data_dir, "producao_cancelada", quem,
            agendada_para=dados.get("agendada_para"))


def _br(quando: datetime) -> str:
    return quando.strftime("%d/%m")


def aviso(quando: datetime) -> str:
    return (f"A partir de amanhã ({_br(quando)}), às 00:00, as notas fiscais "
            "serão emitidas de verdade na SEFIN Nacional, com valor fiscal.")


def _ressalvas(amanha: datetime) -> str:
    return f"""<ul>
<li>Cada venda a partir de {amanha:%d/%m} 00:00 vira uma nota declarada à
Receita em nome da empresa. As vendas de antes disso não viram nota
automática.</li>
<li>Pare de emitir à mão as notas dessas vendas a partir de {amanha:%d/%m}, ou
elas serão declaradas duas vezes.</li>
<li>Uma alíquota ou código errado é <strong>autorizado</strong> pela SEFIN,
não recusado: confira a página "Como as notas saem" antes.</li>
<li>Com o computador desligado, nenhuma nota sai; elas são emitidas quando ele
voltar.</li>
<li>Depois da meia-noite não há volta pelo painel: voltar para homologação só
reinstalando, e isso não desfaz nada que já foi emitido.</li>
</ul>"""


def render(css: str, cfg, confirmacao: str, *,
           faltas: list[tuple[str, str]] | list[str],
           agora: datetime | None = None, erro: str = "", ok: str = "") -> str:
    import html
    agora = agora or datetime.now().astimezone()
    tz = ZoneInfo(cfg.timezone)
    avisos = ""
    if erro:
        avisos += f'<div class="erro">{html.escape(erro)}</div>'
    if ok:
        avisos += f'<div class="okbox">{html.escape(ok)}</div>'
    dados = ler(cfg.data_dir)
    quando = valido(dados, cfg.cnpj) if dados else None
    if cfg.ambiente == "producao":
        desde = f" desde {date.fromisoformat(cfg.emit_since):%d/%m/%Y}" \
            if cfg.emit_since else ""
        corpo = (f'<div class="okbox">Esta instalação está em <strong>produção'
                 f'</strong>{desde}: cada venda vira uma nota com valor fiscal.'
                 '</div><p>Voltar para homologação não é possível pelo painel: '
                 'só reinstalando o AutoNF.</p>')
    elif quando is not None:
        corpo = f"""<div class="aviso">Produção agendada para
<strong>{quando.astimezone(tz):%d/%m} 00:00</strong>. {html.escape(aviso(quando))}</div>
<form class="login" method="post" action="/producao/cancelar">
<p>Até lá dá para cancelar. Depois da meia-noite, não.</p>
{confirmacao}
<button type="submit">Cancelar a passagem para produção</button>
</form>"""
    elif faltas:
        # The warning first, then what is missing (0.1.6 test: the page used
        # to show only "Falta: aliquota: ...", so the owner never read what
        # the switch means). Still no form: `agendar` refuses anyway.
        amanha = proxima_meia_noite(agora, tz)
        linhas = []
        for f in faltas:
            texto, link = (f, "") if isinstance(f, str) else f
            t = html.escape(texto)
            linhas.append(f'<li><a href="{html.escape(link)}">{t}</a></li>'
                          if link else f"<li>{t}</li>")
        corpo = ('<div class="aviso"><strong>Depois de agendada, a partir '
                 'da meia-noite seguinte as notas fiscais serão emitidas de '
                 'verdade na SEFIN Nacional, com valor fiscal.</strong></div>'
                 + _ressalvas(amanha)
                 + '<div class="aviso">Antes de agendar, falta resolver:</div>'
                 f'<ul>{"".join(linhas)}</ul>'
                 '<p class="note"><a href="/comecar">Ver tudo o que falta '
                 'configurar</a></p>')
    else:
        amanha = proxima_meia_noite(agora, tz)
        corpo = f"""<div class="aviso"><strong>{html.escape(aviso(amanha))}</strong></div>
{_ressalvas(amanha)}
<form class="login" method="post" action="/producao/agendar">
<div class="aceite">
<input type="checkbox" id="aceite" name="aceite" value="1">
<label for="aceite">Li e entendi.</label>
</div>
{confirmacao}
<button type="submit">Agendar produção para {amanha:%d/%m} 00:00</button>
</form>"""
    return f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Painel: passar para produção</title><style>{css}</style></head><body><main>
<h1>Passar para produção</h1>
{avisos}
{corpo}
</main></body></html>"""
