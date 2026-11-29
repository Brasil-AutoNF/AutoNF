"""The daily acquirer comparison, as a page (§4.6d).

Every other page here is built from our own rows and can only ever restate what
this database already believes. This one exists to be **disagreed with**: the
number that matters is not on the page at all, it is in the acquirer's portal,
and the page's whole job is to put our column somewhere a person can hold the
two side by side.

That inverts the usual design rule. Elsewhere a clean page means healthy; here a
clean page means nothing until someone has read the other one. So the page never
claims the month is reconciled, only that our side totals to this. The two
charges that motivated it (§4.6d) were both invisible from inside — no row, no
failed nota, no wallet movement — and were found by a human reading two numbers.

Read-only, like every admin path (§4.9).
"""
from __future__ import annotations

import csv
import html
import io

from ..config import Config
from ..core import ledger
from .extrato import _brl, _virgula, mes_atual, mes_por_extenso

EXTRA_CSS = """
.conf{width:100%;border-collapse:collapse;margin:1rem 0;font-variant-numeric:tabular-nums}
.conf th,.conf td{padding:.4rem .5rem;border-bottom:1px solid #e6e6e6;text-align:right}
.conf th:first-child,.conf td:first-child{text-align:left}
.conf th{font-weight:600;font-size:.82rem;text-transform:uppercase;letter-spacing:.03em;color:#555}
.conf .adq{background:#f4f8ff;font-weight:700}
.conf tfoot td{border-top:2px solid #333;border-bottom:none;font-weight:700}
.conf .quieto{color:#888}
.conf tr.difere td{background:#fff6e5}
.alvo{background:#f4f8ff;border-left:4px solid #2a5db0;padding:.7rem .9rem;margin:1rem 0}
.mes a{margin-right:.6rem}.mes a.on{font-weight:700;text-decoration:none}
.baixar{display:inline-block;margin:.4rem 0 1rem}
"""


def _linhas(dias: list[dict]) -> str:
    if not dias:
        return ('<p class="note">Nenhum movimento neste mês.</p>')
    out = []
    for d in dias:
        # A day whose declared total does not match what came in is a different
        # problem from a day the acquirer disagrees with, and it is one we CAN
        # answer from here — so it is marked, but never as "the acquirer is
        # wrong". The page has not seen the acquirer.
        classe = "" if d["confere"] else ' class="difere"'
        carteira = (f'R$ {_brl(d["carteira_cents"])}' if d["carteira_cents"]
                    else '<span class="quieto">—</span>')
        out.append(
            f'<tr{classe}><td>{d["dia"][8:]}/{d["dia"][5:7]}</td>'
            f'<td>R$ {_brl(d["lavagens_cents"])}</td>'
            f'<td>R$ {_brl(d["recargas_cents"])}</td>'
            f'<td class="adq">R$ {_brl(d["adquirente_cents"])}</td>'
            f'<td>{carteira}</td>'
            f'<td>R$ {_brl(d["declarado_cents"])}</td></tr>')
    return f"""<table class="conf">
<thead><tr><th>dia</th><th>lavagens</th><th>recargas</th>
<th class="adq">no adquirente</th><th>carteira</th><th>declarado</th></tr></thead>
<tbody>{''.join(out)}</tbody>
<tfoot><tr><td>total</td><td></td><td></td>
<td class="adq">R$ {_brl(sum(d['adquirente_cents'] for d in dias))}</td>
<td>R$ {_brl(sum(d['carteira_cents'] for d in dias))}</td>
<td>R$ {_brl(sum(d['declarado_cents'] for d in dias))}</td></tr></tfoot>
</table>"""


def csv_bytes(dias: list[dict], mes: str, cnpj: str) -> bytes:
    """Same columns as the page, for the spreadsheet the comparison gets done
    in. Semicolons, decimal commas and a BOM, for the reason `extrato` gives.
    """
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    w.writerow(["dia", "lavagens", "recargas", "no adquirente", "carteira",
                "declarado"])
    for d in dias:
        w.writerow([d["dia"], _virgula(d["lavagens_cents"]),
                    _virgula(d["recargas_cents"]),
                    _virgula(d["adquirente_cents"]),
                    _virgula(d["carteira_cents"]),
                    _virgula(d["declarado_cents"])])
    w.writerow([])
    w.writerow(["total", "", "", _virgula(sum(d["adquirente_cents"] for d in dias)),
                _virgula(sum(d["carteira_cents"] for d in dias)),
                _virgula(sum(d["declarado_cents"] for d in dias))])
    return ("﻿" + buf.getvalue()).encode("utf-8")


def nome_arquivo(mes: str, cnpj: str) -> str:
    return f"conferencia-{''.join(c for c in cnpj if c.isdigit())}-{mes}.csv"


def render(cfg: Config, css: str, dias: list[dict], mes: str,
           meses: list[str]) -> str:
    amb = cfg.ambiente
    banner = (
        '<div class="amb producao">PRODUÇÃO — notas com valor fiscal real</div>'
        if amb == "producao" else
        '<div class="amb homologacao">HOMOLOGAÇÃO — ambiente de teste. '
        'Nada aqui declara imposto.</div>')
    opcoes = list(dict.fromkeys([mes_atual()] + meses))
    picker = " ".join(
        f'<a class="{"on" if m == mes else ""}" href="?mes={m}">'
        f'{mes_por_extenso(m)}</a>' for m in opcoes)

    return f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>WashFiscal — conferência</title><style>{css}{EXTRA_CSS}</style></head>
<body><main>
<h1>Conferência de {mes_por_extenso(mes)}</h1>
<p class="note">CNPJ {html.escape(cfg.cnpj)} · <a href="/">voltar à
auditoria</a> · <a href="/extrato?mes={mes}">extrato do mês →</a></p>
{banner}
<div class="alvo"><b>Compare a coluna “no adquirente”, dia a dia, com o total
do portal da sua adquirente.</b> É a única coluna que os dois lados enxergam.
Um dia que não bate é dinheiro que chegou à adquirente e nunca virou venda
aqui — nenhuma outra página deste sistema consegue ver isso.</div>
<div class="mes">{picker}</div>
<a class="baixar" href="/conferencia.csv?mes={mes}">baixar planilha (CSV)</a>
{_linhas(dias)}
<p class="note"><b>A coluna “carteira” não entra nessa soma.</b> É lavagem paga
com saldo, e esse dinheiro chegou à adquirente antes, como recarga — somá-la
inflaria o nosso lado contra um portal que nunca a viu.</p>
<p class="note">“Declarado” é conferência interna nossa, não do adquirente:
deve empatar com “no adquirente” num dia já emitido. Onde não empata, a nota
está pendente ou falhou, e quem responde é o <a href="/">painel</a>.</p>
<footer>Um dia que não bate é uma pergunta para uma pessoa — venda, estorno, ou
máquina que recebeu e não liberou. Esta página só lê o banco: não emite nota
nenhuma, e não vai emitir.</footer>
</main></body></html>"""
