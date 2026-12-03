"""`/retidas`: the sales held for the operator (§4.2d, core/retomada.py).

Two kinds, two different questions:

- **After a stop.** "While the system was off, did you issue any of these by
  hand?" Each one ticked is recorded as issued by hand and never minted; the
  button then lets the system emit the rest.
- **From another month.** The system will not emit these at all: a nota
  issued now carries this month's competência (§4.2). The page says to issue
  them at the Emissor Nacional with the sale's competência and tick them here.

Like `/identificar`, the page writes a marker and never the database (§4.9),
and asks for the password and the code: a stolen session must not be able to
make sales disappear from the undeclared count.
"""
from __future__ import annotations

import html
import sqlite3
from datetime import datetime

from ..config import Config
from ..core import retomada
from .solicitar import _avisos, _credenciais, _page


def _brl(cents: int) -> str:
    inteiro, c = divmod(int(cents), 100)
    return f"R$ {inteiro:,}".replace(",", ".") + f",{c:02d}"


def _hora(paid_at: str | None) -> str:
    try:
        return f"{datetime.fromisoformat(paid_at):%d/%m %H:%M}"
    except (TypeError, ValueError):
        return "?"


def _local(utc: str | None, cfg: Config) -> str | None:
    if not utc:
        return None
    from datetime import timezone
    from zoneinfo import ZoneInfo
    d = datetime.strptime(utc, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return f"{d.astimezone(ZoneInfo(cfg.timezone)):%d/%m %H:%M}"


def ler(cfg: Config) -> tuple[list[retomada.Retida], list[sqlite3.Row]]:
    conn = sqlite3.connect(f"file:{cfg.data_dir / 'washfiscal.db'}?mode=ro",
                           uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return retomada.retidas(conn, cfg), retomada.retomadas_abertas(conn)
    finally:
        conn.close()


def valor(r: retomada.Retida) -> str:
    """An opaque id: dedup keys may hold commas, and the panel's form parser
    joins a ticked group with them."""
    import hashlib
    return hashlib.sha256(f"{r.tabela}|{r.dedup_key}".encode()).hexdigest()[:20]


def _linhas(itens: list[retomada.Retida], rotulo: str) -> str:
    corpo = "".join(
        f'<tr><td><input type="checkbox" name="mao[]" value="'
        f'{html.escape(valor(r))}" id="m{i}"></td>'
        f'<td><label for="m{i}">{html.escape(_hora(r.paid_at))}</label></td>'
        f'<td>{html.escape(r.descricao)}</td>'
        f'<td class="num">{_brl(r.amount_cents)}</td></tr>'
        for i, r in enumerate(itens))
    return (f'<table><thead><tr><th>{html.escape(rotulo)}</th><th>venda</th>'
            f'<th>o quê</th><th class="num">valor</th></tr></thead>'
            f'<tbody>{corpo}</tbody></table>')


def render(cfg: Config, erro: str = "", ok: str = "") -> str:
    try:
        itens, abertas = ler(cfg)
    except sqlite3.Error:
        itens, abertas = [], []
    parada = [r for r in itens if r.motivo == retomada.APOS_PARADA]
    virada = [r for r in itens if r.motivo == retomada.VIRADA_MES]
    recusadas = retomada.recusadas(cfg.data_dir, 5)
    aguardando = retomada.pendentes(cfg.data_dir)

    blocos = ""
    if aguardando:
        blocos += ('<p class="note"><strong>Decisão enviada.</strong> O sistema '
                   'aplica em até um ciclo (cerca de um minuto).</p>')
    for d in recusadas[:3]:
        blocos += (f'<div class="erro">Uma decisão não foi aplicada: '
                   f'{html.escape(d.get("resultado", ""))}</div>')
    if not itens:
        # Keyed on "not produção", as the portal's banner is (§4.7): only
        # produção emits (§4.2c), so only there is an empty list good news.
        if cfg.ambiente == "producao":
            blocos += ('<p class="okbox">Nenhuma venda retida. Tudo o que o '
                       'sistema leu está sendo emitido normalmente.</p>')
        else:
            blocos += ('<p class="note">Nenhuma venda retida. Este sistema está '
                       'em teste: ele lê e registra as vendas, mas não emite '
                       'nenhuma nota, então nada fica retido aqui. As vendas '
                       'deste período são suas para emitir à mão.</p>')
    ids = "".join(f'<input type="hidden" name="retomada[]" value="{r["id"]}">'
                  for r in abertas)
    if parada:
        desde = _local(abertas[0]["parada_desde"], cfg) if abertas else None
        blocos += f"""
<h2>Depois que o sistema ficou parado</h2>
<p>O sistema ficou parado{f" desde {html.escape(desde)}" if desde else ""}
e voltou a funcionar. Estas vendas aconteceram antes da volta e ainda não têm
nota. <strong>Marque as que você já emitiu à mão</strong> no Emissor Nacional
enquanto ele estava parado: essas nunca serão emitidas pelo sistema. As que
ficarem sem marca serão emitidas quando você confirmar.</p>
{_linhas(parada, "já emiti à mão")}"""
    if virada:
        blocos += f"""
<h2>Vendas de outro mês</h2>
<div class="erro">O sistema <strong>não emite</strong> estas vendas: uma nota
emitida agora sairia com a competência deste mês, e a venda é de outro.
Emita cada uma à mão no Emissor Nacional, com a competência do mês da venda,
e depois marque aqui.</div>
{_linhas(virada, "já emiti à mão")}"""
    form = ""
    if itens:
        botoes = ""
        if parada:
            botoes += ('<button type="submit" name="acao" value="liberar">'
                       'Confirmar: emitir as não marcadas</button>')
        if virada:
            botoes += ('<button type="submit" name="acao" value="mao">'
                       'Só registrar as marcadas como emitidas à mão</button>')
        form = (f'<form class="login" method="post" action="/retidas">{ids}'
                f'{blocos}<h2>Confirme que é você</h2>{_credenciais(cfg)}'
                f'{botoes}</form>')
    else:
        form = blocos
    return _page("vendas retidas", f"""
<h1>Vendas retidas</h1>
<p class="note"><a href="/">← voltar para a auditoria</a></p>
{_avisos(erro, ok)}
{form}
<footer>Marcar uma venda como emitida à mão tira essa venda da conta do que
falta declarar. Só marque o que você realmente emitiu.</footer>""")


def decisao(cfg: Config, form: dict[str, str]) -> tuple[list[int],
                                                       list[tuple[str, str]]]:
    """The checked boxes, refused unless each is a sale currently held: the
    form cannot name an arbitrary sale."""
    itens, abertas = ler(cfg)
    validos = {valor(r): r for r in itens}
    mao = []
    for v in [x for x in form.get("mao", "").split(",") if x]:
        if v not in validos:
            raise retomada.DecisaoInvalida(
                "Uma das vendas marcadas não está mais retida. Recarregue a "
                "página e confira de novo.")
        mao.append((validos[v].tabela, validos[v].dedup_key))
    acao = form.get("acao", "")
    liberar = []
    if acao == "liberar":
        abertos = {r["id"] for r in abertas}
        pedidos = [x for x in form.get("retomada", "").split(",") if x.isdigit()]
        liberar = [int(i) for i in pedidos if int(i) in abertos]
        if not liberar:
            raise retomada.DecisaoInvalida("Não há parada aberta para confirmar.")
    elif acao != "mao":
        raise retomada.DecisaoInvalida("Ação desconhecida.")
    elif not mao:
        raise retomada.DecisaoInvalida("Marque ao menos uma venda.")
    return liberar, mao
