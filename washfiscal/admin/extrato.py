"""The monthly statement — the one page the tenant keeps for themselves.

Every other admin page answers "is this deployment healthy". This one answers
"what did I declare last month, and what do I still owe" — the question the
tenant's accountant asks, and the only one whose answer has to outlive us.

That difference sets three rules here that do not apply elsewhere:

- **It is exportable, and the export is the product.** A page can only be read
  where it is hosted; a file the tenant downloads is theirs. The CSV is written
  for the spreadsheet it will actually be opened in — semicolons, decimal
  commas, a UTF-8 BOM — because a statement that arrives as one mangled column
  is one the accountant asks the tenant to retype, and nobody retypes it twice.
- **The two halves are not symmetric, and the page says so.** SEFIN is the
  authority on what was declared: lose this database and those notas can be
  re-fetched. The undeclared half exists nowhere else — VendPago's recharge
  feed serves today only (`ingest/models.py`), so a recharge we ingested and
  did not yet invoice is, once the day turns, ours alone to remember.
- **Nothing is rounded into a single number.** §4.9's rule about declared money
  applies twice over on a page whose whole purpose is to be checked against the
  business.

Read-only, like every admin path (§4.9): it opens nothing, probes nothing, and
writes neither the database nor a file.
"""
from __future__ import annotations

from . import formato

import csv
import html
import io
from datetime import date

from ..config import Config
from ..core import ledger

# `invoices.kind` spelled for a reader. Unknown kinds print raw rather than
# guessing — the same rule the DANFSe follows for unsourced enum codes: a
# wrong-but-plausible label is worse than an unfamiliar one, because only the
# unfamiliar one gets questioned.
TIPOS = {
    "wash": "lavagem",
    "recharge": "recarga",
    "recharge_remainder": "recarga (resto)",
}

SITUACAO = {
    "cancelamento": "cancelada",
    "substituicao": "substituída",
}

# invoices.status, for the failed half. 'pending'/'unknown' are not errors the
# tenant can act on — they are "we are still asking" — and saying so stops a
# statement from reading as an accusation on a nota that heals itself.
MOTIVO = {
    "rejected": "recusada pela SEFIN",
    "pending": "envio ainda não concluído",
    "unknown": "sem resposta da SEFIN — em nova tentativa",
}

MESES = ("janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho",
         "agosto", "setembro", "outubro", "novembro", "dezembro")


def _brl(cents: int) -> str:
    return f"{cents / 100:,.2f}".replace(",", "#").replace(".", ",").replace("#", ".")


def _virgula(cents: int) -> str:
    """Money for the CSV: decimal comma, no thousands separator at all.

    The separator is what breaks the import — a space or a dot inside the
    number and the spreadsheet takes the cell as text, silently, and the
    accountant's SUM is wrong rather than absent.
    """
    return f"{cents / 100:.2f}".replace(".", ",")


def mes_por_extenso(mes: str) -> str:
    ano, _, m = mes.partition("-")
    try:
        return f"{MESES[int(m) - 1]} de {ano}"
    except (ValueError, IndexError):
        return mes


def mes_atual() -> str:
    return date.today().strftime("%Y-%m")


def _tipo(kind: str) -> str:
    return TIPOS.get(kind, kind)


def _tomador(row) -> str:
    """Who is on the nota. Blank is the norm, not a gap (§4.4): a nota goes out
    *sem tomador informado* unless the client asked to be identified, so this
    column is empty on most rows of a healthy statement."""
    doc = row["tomador_cpf"] or row["tomador_cnpj"] or ""
    return doc


# --- the export --------------------------------------------------------------

def csv_bytes(d: dict, cnpj: str) -> bytes:
    """The statement as a file the tenant owns.

    One sheet, two blocks, with the totals written as rows rather than left for
    the reader to sum — the point of the export is that it can be checked
    without this program.
    """
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    amb = "PRODUÇÃO" if d["ambiente"] == "producao" else "HOMOLOGAÇÃO (teste)"

    w.writerow(["Extrato fiscal", mes_por_extenso(d["mes"])])
    w.writerow(["CNPJ", cnpj])
    w.writerow(["Ambiente", amb])
    if d["ambiente"] != "producao":
        w.writerow(["AVISO", "Notas sem valor fiscal. Nada aqui declara "
                             "imposto."])
    if d["cutover_no_mes"]:
        w.writerow(["Início da emissão automática", d["piso"],
                    "Vendas anteriores foram declaradas à mão."])
    w.writerow([])

    t = d["totais"]
    w.writerow(["DECLARADO"])
    w.writerow(["Notas autorizadas", t["n"], _virgula(t["autorizadas"])])
    w.writerow(["Canceladas", t["n_canceladas"], _virgula(t["canceladas"])])
    w.writerow(["Substituídas", t["n_substituidas"], _virgula(t["substituidas"])])
    w.writerow(["Líquido declarado", "", _virgula(t["liquidas"])])
    w.writerow([])
    w.writerow(["Número", "Data", "Tipo", "Descrição", "Valor", "Situação",
                "Tomador", "Chave de acesso"])
    for r in d["declaradas"]:
        w.writerow([r["n_dps"], r["dia"], _tipo(r["kind"]), r["descricao"],
                    _virgula(r["total_cents"]),
                    SITUACAO.get(r["evento"] or "", "válida"),
                    _tomador(r), r["chave_acesso"] or ""])

    w.writerow([])
    w.writerow(["NÃO DECLARADO", "", _virgula(d["devido_cents"])])
    if d["sem_nota"] or d["nota_falhou"]:
        w.writerow(["Data", "Origem", "Valor", "Situação", "Referência"])
        for r in d["sem_nota"]:
            w.writerow([r["dia"], r["origem"], _virgula(r["cents"]),
                        "sem nota", r["referencia"]])
        for r in d["nota_falhou"]:
            w.writerow([r["dia"], r["origem"], _virgula(r["cents"]),
                        MOTIVO.get(r["status"], r["status"]),
                        f"nº {r['n_dps']}"])
    else:
        w.writerow(["Nenhuma venda deste mês está sem nota autorizada."])

    # The BOM is what makes Excel read this as UTF-8 instead of Latin-1, which
    # is the difference between "lavagem" and "lavagem" with a mangled ç in
    # every description on the sheet.
    return ("﻿" + buf.getvalue()).encode("utf-8")


def nome_arquivo(d: dict, cnpj: str) -> str:
    so_digitos = "".join(c for c in cnpj if c.isdigit())
    return f"extrato-{so_digitos}-{d['mes']}.csv"


# --- the page ----------------------------------------------------------------

EXTRA_CSS = """
.mes{display:flex;flex-wrap:wrap;gap:.4rem;margin:.6rem 0 1rem}
.mes a{padding:.25rem .6rem;border:1px solid var(--linha);border-radius:999px;
  color:var(--suave);text-decoration:none;font-size:.85rem}
.mes a.on{background:var(--texto);color:#fff;border-color:var(--texto)}
.somas{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));
  gap:.6rem;margin:.6rem 0 1rem}
.soma{background:var(--cartao);border:1px solid var(--linha);border-radius:8px;padding:.7rem}
.soma b{display:block;font-size:1.15rem;margin-top:.2rem}
.soma.liq b{color:#17663a}
.soma.dev b{color:#a14a10}
.baixar{display:inline-block;margin:.2rem 0 1rem;padding:.45rem .8rem;
  background:var(--texto);border:1px solid var(--texto);border-radius:6px;
  color:#fff;text-decoration:none}
table.ext{width:100%;border-collapse:collapse;font-size:.88rem}
table.ext th,table.ext td{padding:.35rem .5rem;border-bottom:1px solid var(--linha);
  text-align:left}
table.ext td.n{text-align:right;font-variant-numeric:tabular-nums}
table.ext tr.void td{color:var(--suave);text-decoration:line-through}
.vazio{color:#17663a;background:#e7f6ec;border:1px solid #5fb37f;
  border-radius:8px;padding:.7rem}
"""


def _linha_declarada(r) -> str:
    ev = SITUACAO.get(r["evento"] or "", "")
    classe = ' class="void"' if r["evento"] == "cancelamento" else ""
    return (f"<tr{classe}><td class='n'>{r['n_dps']}</td><td>{formato.data(r['dia'])}</td>"
            f"<td>{html.escape(_tipo(r['kind']))}</td>"
            f"<td class='n'>{_brl(r['total_cents'])}</td>"
            f"<td>{html.escape(ev)}</td>"
            f"<td>{html.escape(_tomador(r))}</td></tr>")


def _declaradas(d: dict) -> str:
    if not d["declaradas"]:
        return ("<p class='note'>Nenhuma nota foi emitida neste mês.</p>")
    linhas = "".join(_linha_declarada(r) for r in d["declaradas"])
    return (
        "<table class='ext'><thead><tr><th>nº</th><th>data</th><th>tipo</th>"
        "<th>valor</th><th>situação</th><th>tomador</th></tr></thead>"
        f"<tbody>{linhas}</tbody></table>")


def _nao_declaradas(d: dict) -> str:
    if not d["sem_nota"] and not d["nota_falhou"]:
        return ("<p class='vazio'>Todo o dinheiro deste mês tem nota "
                "autorizada.</p>")
    linhas = "".join(
        f"<tr><td>{formato.data(r['dia'])}</td><td>{html.escape(r['origem'])}</td>"
        f"<td class='n'>{_brl(r['cents'])}</td><td>sem nota</td>"
        f"<td>{html.escape(str(r['referencia']))}</td></tr>"
        for r in d["sem_nota"])
    linhas += "".join(
        f"<tr><td>{formato.data(r['dia'])}</td><td>{html.escape(r['origem'])}</td>"
        f"<td class='n'>{_brl(r['cents'])}</td>"
        f"<td>{html.escape(MOTIVO.get(r['status'], r['status']))}</td>"
        f"<td>nº {r['n_dps']}</td></tr>"
        for r in d["nota_falhou"])
    return (
        "<table class='ext'><thead><tr><th>data</th><th>origem</th>"
        "<th>valor</th><th>situação</th><th>referência</th></tr></thead>"
        f"<tbody>{linhas}</tbody></table>")


def render(cfg: Config, css: str, d: dict, meses: list[str]) -> str:
    amb = d["ambiente"]
    banner = (
        '<div class="amb producao">PRODUÇÃO — notas com valor fiscal real</div>'
        if amb == "producao" else
        '<div class="amb homologacao">HOMOLOGAÇÃO — ambiente de teste. '
        'Todas as notas abaixo são <b>sem valor fiscal</b> e não declaram '
        'imposto nenhum.</div>')

    # Always offer the current month, even with nothing in it: "this month has
    # no movement yet" is an answer the tenant came for, and a picker that
    # silently omits it looks like the page is broken.
    opcoes = list(dict.fromkeys([mes_atual()] + meses))
    picker = " ".join(
        f'<a class="{"on" if m == d["mes"] else ""}" href="?mes={m}">'
        f'{mes_por_extenso(m)}</a>' for m in opcoes)

    t = d["totais"]
    somas = (
        f"<div class='somas'>"
        f"<div class='soma'>autorizadas ({t['n']})<b>R$ {_brl(t['autorizadas'])}</b></div>"
        f"<div class='soma'>canceladas ({t['n_canceladas']})<b>R$ {_brl(t['canceladas'])}</b></div>"
        f"<div class='soma'>substituídas ({t['n_substituidas']})<b>R$ {_brl(t['substituidas'])}</b></div>"
        f"<div class='soma liq'>líquido declarado<b>R$ {_brl(t['liquidas'])}</b></div>"
        f"<div class='soma dev'>não declarado<b>R$ {_brl(d['devido_cents'])}</b></div>"
        f"</div>")

    corte = ""
    if d["cutover_no_mes"]:
        corte = (f"<p class='note'>A emissão automática começou em "
                 f"{d['piso']}. As vendas deste mês anteriores a essa data "
                 "foram declaradas à mão e não entram na conta acima.</p>")

    return f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Painel: extrato</title><style>{css}{EXTRA_CSS}</style></head>
<body><main>
<h1>Extrato de {mes_por_extenso(d['mes'])}</h1>
<p class="note">CNPJ {html.escape(formato.documento(cfg.cnpj))}</p>
{banner}
<div class="mes">{picker}</div>
{somas}
<a class="baixar" href="/extrato.csv?mes={d['mes']}">baixar planilha (CSV)</a>
{corte}
<h2>Declarado</h2>
{_declaradas(d)}
<h2>Não declarado</h2>
<p class="note">Dinheiro que entrou neste mês e ainda não tem nota autorizada
pela SEFIN. Esta é a parte que só existe aqui: a lista de notas emitidas pode
ser reconstruída a partir da SEFIN, esta não.</p>
{_nao_declaradas(d)}
<footer>Notas agrupadas pela competência (a data da própria nota); dinheiro não
declarado agrupado pelo dia da venda. Esta página só lê o banco — nada aqui
altera nota nenhuma.</footer>
</main></body></html>"""
