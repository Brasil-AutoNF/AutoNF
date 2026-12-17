"""The panel's first page, and the pages the new menu added (plano-0.1.5 §2.2).

Início answers one question, "is it all right, and do I have to do
anything?", in that order: one sentence, then each thing that needs the owner
with one button, then today's numbers and the month's money. Everything it
shows comes from `audit_view.collect`, the same pure reads the technical page
(`/saude`, the old first page) makes, so the two can never disagree.

The rules it may not break (§4.7, §4.9):

- Money is never one number: authorized, cancelled and net, each on its line.
- Outside produção nothing is emitted (§4.2c), so a sale with no nota is not a
  task there and "every sale has a nota" is never said there either.
- Read only. Every button leads to a page that already exists; none acts.
"""
from __future__ import annotations

from . import formato

import html
from datetime import datetime

from . import pronto

_DIAS = ("Segunda-feira", "Terça-feira", "Quarta-feira", "Quinta-feira",
         "Sexta-feira", "Sábado", "Domingo")
_MESES = ("janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho",
          "agosto", "setembro", "outubro", "novembro", "dezembro")

CSS = """
.ola{font-size:1.6rem;margin:0 0 .2rem}
.sub{color:var(--suave);margin:0 0 1.6rem}
.estado{display:flex;gap:1rem;align-items:center;background:#fff;
border:1px solid var(--linha);border-left:6px solid #17663a;border-radius:.8rem;
padding:1.2rem 1.4rem;margin-bottom:1.6rem}
.estado.att{border-left-color:#e0a040}
.estado.teste{border-left-color:#e0a040}
.estado .ic{width:2.8rem;height:2.8rem;border-radius:50%;display:grid;
place-items:center;font-size:1.4rem;font-weight:800;flex:0 0 auto;
background:#e7f6ec;color:#17663a}
.estado.att .ic,.estado.teste .ic{background:#fff4e0;color:#8a4b00}
.estado b{display:block;font-size:1.25rem}
.estado span{color:var(--suave)}
h2.sec{font-size:1.05rem;margin:2rem 0 .7rem;text-transform:none;
letter-spacing:0;color:var(--texto)}
.tarefa{background:#fff;border:1px solid var(--linha);border-radius:.8rem;
padding:1rem 1.2rem;margin-bottom:.7rem;display:flex;gap:1rem;
align-items:center;justify-content:space-between;flex-wrap:wrap}
.tarefa.grave{border-color:#d9534f}
.tarefa p{margin:.15rem 0 0;color:var(--suave);font-size:.95rem}
.btn{display:inline-flex;align-items:center;min-height:2.75rem;padding:0 1.3rem;
border-radius:.6rem;background:var(--texto);color:#fff;text-decoration:none;
font-weight:600;white-space:nowrap}
.btn.sec{background:#fff;color:var(--texto);border:1px solid var(--linha)}
.nada{color:var(--suave);background:#fff;border:1px dashed var(--linha);
border-radius:.8rem;padding:1rem 1.2rem}
.numeros{display:grid;grid-template-columns:repeat(auto-fit,minmax(12rem,1fr));
gap:.8rem}
.num{background:#fff;border:1px solid var(--linha);border-radius:.8rem;
padding:1rem 1.2rem;border-top:4px solid var(--dest)}
.num .k{color:var(--suave);font-size:.9rem}
.num .v{font-size:1.7rem;font-weight:700;font-variant-numeric:tabular-nums}
.num .d{color:var(--suave);font-size:.85rem}
.dinheiro{background:#fff;border:1px solid var(--linha);border-radius:.8rem;
padding:.6rem 1.2rem}
.dinheiro table{width:100%;border-collapse:collapse;
font-variant-numeric:tabular-nums}
.dinheiro td{padding:.45rem 0;border-bottom:1px solid var(--linha)}
.dinheiro tr.liq td{border:0;font-weight:700;font-size:1.1rem}
.dinheiro td.n{text-align:right}
.saude{margin-top:2rem;color:var(--suave);font-size:.95rem}
.ponto{display:inline-block;width:.6rem;height:.6rem;border-radius:50%;
background:#17663a;margin-right:.4rem}
.ponto.att{background:#e0a040}
.cartoes{display:grid;gap:.8rem;grid-template-columns:repeat(auto-fit,minmax(16rem,1fr))}
.cartoes a.cartao{display:block;background:#fff;border:1px solid var(--linha);
border-radius:.8rem;padding:1rem 1.2rem;color:var(--texto);text-decoration:none}
.cartoes a.cartao:hover{border-color:var(--dest)}
.cartoes a.cartao b{display:block;font-size:1.05rem}
.cartoes a.cartao span{color:var(--suave);font-size:.92rem}
.rascunho{background:#fff4e0;border:1px solid #e0a040;color:#8a4b00;
border-radius:.6rem;padding:.7rem 1rem;margin:0 0 1.2rem}
details.expl{background:#fff;border:1px solid var(--linha);border-radius:.8rem;
padding:.2rem 1.2rem;margin-bottom:.6rem}
details.expl summary{cursor:pointer;font-weight:600;min-height:2.75rem;
display:flex;align-items:center}
details.expl dl{margin:.2rem 0 1rem}
details.expl dt{font-weight:600;font-size:.9rem;color:var(--suave);margin-top:.6rem}
details.expl dd{margin:.1rem 0 0}
"""


def brl(cents: int) -> str:
    inteiro, c = divmod(int(cents or 0), 100)
    return f"R$ {inteiro:,}".replace(",", ".") + f",{c:02d}"


def _pagina(titulo: str, corpo: str, css_base: str) -> str:
    return f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(titulo)}</title><style>{css_base}{CSS}</style></head>
<body><main>{corpo}</main></body></html>"""


def _tarefa(titulo: str, texto: str, href: str, botao: str,
            principal: bool = False, grave: bool = False) -> str:
    return (f'<div class="tarefa{" grave" if grave else ""}"><div>'
            f'<b>{titulo}</b><p>{texto}</p></div>'
            f'<a class="btn{"" if principal else " sec"}" href="{href}">'
            f'{botao}</a></div>')


def tarefas(d: dict, cert_aviso: int, cert_alarme: int,
            ingest_velho: int) -> list[str]:
    """What needs the owner, most urgent first. Empty = nothing."""
    out: list[str] = []
    producao = d["ambiente"] == "producao"

    if d.get("sem_segundo_fator"):
        out.append(_tarefa(
            "Ative o autenticador",
            "O painel está protegido só por senha. Em produção ele não abre "
            "sem o segundo fator.", "/comecar", "Ver como", grave=True))

    age = d.get("ingest_age")
    if age is None or age > ingest_velho:
        quando = ("ainda não leu nenhuma venda" if age is None
                  else f"não lê vendas há {int(age // 60)} minutos")
        out.append(_tarefa(
            "O sistema parou de receber as vendas",
            f"O sistema {quando}. Sem isso nenhuma nota nova sai.",
            "/saude", "Ver detalhes", grave=True))

    if d.get("suspeitas"):
        n = len(d["suspeitas"])
        out.append(_tarefa(
            f"{n} nota(s) que podem estar em duplicidade",
            "Uma recarga com o valor exato de uma lavagem do mesmo dia. "
            "Confira antes de confiar no total do mês.",
            "/saude", "Conferir", grave=True))

    retidas = d.get("retidas", 0)
    if retidas:
        out.append(_tarefa(
            f"{retidas} venda(s) esperando sua conferência",
            "O sistema ficou parado ou são de outro mês. Marque as que você "
            "já emitiu à mão; o resto sai quando você confirmar.",
            "/retidas", "Conferir vendas", principal=True))

    hoje = d["rows"][0]["day"] if d.get("rows") else ""
    antigas = [p for p in d.get("pendencias", []) if p["day"] < hoje]
    if producao and antigas:
        total = sum(p["cents"] or 0 for p in antigas)
        out.append(_tarefa(
            f"{len(antigas)} venda(s) de dias anteriores sem nota",
            f"Somam {brl(total)}. Veja se foram emitidas à mão ou se algo "
            "travou.", "/vendas", "Ver vendas", grave=True))

    days = d.get("cert_days")
    if days is None:
        out.append(_tarefa(
            "Nenhum certificado digital instalado",
            "Sem ele nenhuma nota sai.", "/certificado",
            "Enviar certificado"))
    elif days <= cert_aviso:
        out.append(_tarefa(
            f"O certificado digital vence em {days} dias",
            "Sem ele nenhuma nota sai. Compre a renovação (tipo A1) e "
            "envie aqui.", "/certificado", "Enviar certificado",
            grave=days <= cert_alarme))

    ali = d.get("aliquota")
    if ali and ali.get("stale"):
        out.append(_tarefa(
            "Confirme a alíquota do Simples",
            f"A alíquota de {html.escape(formato.percentual(ali['valor']))} não é revisada "
            "há mais de 90 dias. Confira com o contador.", "/aliquota",
            "Revisar alíquota"))

    if d.get("danfse_failing_since"):
        out.append(_tarefa(
            "O PDF das notas (DANFSe) está falhando",
            "As notas continuam sendo emitidas; o cliente pode não conseguir "
            "baixar o PDF.", "/saude", "Ver detalhes"))

    p = d.get("pronto")
    if p:
        faltam = sum(1 for k in pronto.ITENS_CONFIGURACAO
                     if not p["itens"][k]["ok"])
        if faltam:
            out.append(_tarefa(
                "A configuração tem "
                + formato.plural(faltam, "item pendente", "itens pendentes"),
                "Termine a instalação para o sistema funcionar sozinho.",
                "/comecar", "Ver o que falta"))
    return out


def _saudacao(agora: datetime) -> str:
    h = agora.hour
    return "Bom dia" if 5 <= h < 12 else "Boa tarde" if h < 18 else "Boa noite"


def render(d: dict, css_base: str, cert_aviso: int, cert_alarme: int,
           ingest_velho: int, agora: datetime | None = None) -> str:
    agora = agora or datetime.now()
    producao = d["ambiente"] == "producao"
    lista = tarefas(d, cert_aviso, cert_alarme, ingest_velho)
    hoje = d["rows"][0] if d.get("rows") else None
    pend_hoje = [p for p in d.get("pendencias", [])
                 if hoje and p["day"] == hoje["day"]]

    if lista:
        n = len(lista)
        estado = (f'<div class="estado att"><div class="ic">!</div><div><b>'
                  f'{"1 coisa precisa" if n == 1 else f"{n} coisas precisam"}'
                  ' de você.</b><span>Veja abaixo, da mais urgente para a '
                  'menos.</span></div></div>')
    elif not producao:
        estado = ('<div class="estado teste"><div class="ic">i</div><div>'
                  '<b>Ambiente de teste: o sistema lê as vendas, mas não '
                  'emite nenhuma nota.</b><span>As vendas deste período são '
                  'suas para emitir à mão.</span></div></div>')
    elif pend_hoje:
        estado = (f'<div class="estado"><div class="ic">✓</div><div><b>Tudo '
                  f'certo. {len(pend_hoje)} venda(s) de hoje a caminho da '
                  'nota.</b><span>Elas saem em poucos minutos. Você não '
                  'precisa fazer nada.</span></div></div>')
    else:
        estado = ('<div class="estado"><div class="ic">✓</div><div><b>Tudo '
                  'certo. Toda venda de hoje já tem nota.</b><span>Você não '
                  'precisa fazer nada.</span></div></div>')

    precisa = ("".join(lista) if lista
               else '<div class="nada">Nada pendente.</div>')

    numeros = ""
    if hoje:
        w, r = hoje["washes"], hoje["recharges"]
        def resto(x: dict) -> str:
            falta = x["problema"] + x["sem_nota"]
            if not producao:
                return "sem nota (ambiente de teste)"
            return f'{x["ok"]} com nota' + (f", {falta} esperando" if falta
                                             else "")
        numeros = f"""<h2 class="sec">Hoje</h2><div class="numeros">
<div class="num"><div class="k">Ciclos</div><div class="v">{w["n"]}</div>
<div class="d">lavagens e secagens · {brl(w["cents"])} · {resto(w)}</div></div>
<div class="num"><div class="k">Recargas de crédito</div><div class="v">{r["n"]}</div>
<div class="d">{brl(r["cents"])} · {resto(r)}</div></div>
<div class="num"><div class="k">Notas emitidas hoje</div>
<div class="v">{w["ok"] + r["ok"]}</div><div class="d">lavagens e recargas</div></div>
</div>"""

    mes = d.get("mes")
    dinheiro = ""
    if mes is not None:
        dinheiro = f"""<h2 class="sec">{_MESES[agora.month - 1].capitalize()} até agora</h2>
<div class="dinheiro"><table>
<tr><td>Autorizadas ({mes["n"]} notas)</td><td class="n">{brl(mes["autorizadas"])}</td></tr>
<tr><td>Canceladas ({mes["n_canceladas"]})</td><td class="n">− {brl(mes["canceladas"])}</td></tr>
<tr class="liq"><td>Declarado no mês</td><td class="n">{brl(mes["liquidas"])}</td></tr>
</table></div>"""

    partes = []
    if d.get("cert_days") is not None:
        partes.append(f'certificado válido por {d["cert_days"]} dias')
    ali = d.get("aliquota")
    if ali:
        partes.append(f'alíquota {html.escape(formato.percentual(ali["valor"]))}')
    age = d.get("ingest_age")
    if age is not None:
        partes.append("última leitura de vendas há "
                      + (f"{int(age // 60)} min" if age >= 60
                         else f"{int(age)} s"))
    ponto = "att" if lista else ""
    saude = (f'<p class="saude"><span class="ponto {ponto}"></span>'
             f'{"; ".join(partes).capitalize() if partes else "Sistema"}. '
             '<a href="/saude">Detalhes técnicos</a></p>')

    data = (f"{_DIAS[agora.weekday()]}, {agora.day} de "
            f"{_MESES[agora.month - 1]}")
    corpo = f"""<h1 class="ola">{_saudacao(agora)}</h1>
<p class="sub">{data} · CNPJ {html.escape(formato.documento(d.get("cnpj", "")))}</p>
{estado}
<h2 class="sec">Precisa de você</h2>
{precisa}
{numeros}
{dinheiro}
{saude}"""
    return _pagina("Painel: início", corpo, css_base)


def render_pendencias(d: dict, css_base: str) -> str:
    retidas = d.get("retidas", 0)
    corpo = f"""<h1 class="ola">Pendências</h1>
<p class="sub">O que pode precisar de você. Cada página explica o que fazer.</p>
<div class="cartoes">
<a class="cartao" href="/retidas"><b>Vendas retidas{f" ({retidas})" if retidas else ""}</b>
<span>Vendas de quando o sistema ficou parado, ou de outro mês, esperando
sua conferência.</span></a>
<a class="cartao" href="/identificar"><b>Identificar cliente</b>
<span>O cliente pediu o CPF ou CNPJ na nota.</span></a>
<a class="cartao" href="/cancelar"><b>Nota cancelada à mão</b>
<span>Registre aqui uma nota que você cancelou no Emissor Nacional.</span></a>
<a class="cartao" href="/vendas"><b>Vendas sem nota ({len(d.get("pendencias", []))})</b>
<span>Lista dia a dia das vendas do período que ainda não têm nota.</span></a>
</div>"""
    return _pagina("Painel: pendências", corpo, css_base)


def render_vendas(d: dict, css_base: str, tabela_dias: str,
                  pendencias: str, janelas: str, dinheiro: str) -> str:
    corpo = f"""<h1 class="ola">Vendas e notas</h1>
<p class="sub">Cada dia do período: quantas vendas, quantas já têm nota.</p>
<div class="range">{janelas}</div>
{dinheiro}
<h2 class="sec">Por dia</h2>
{tabela_dias}
<h2 class="sec">Vendas sem nota no período</h2>
{pendencias}
<p class="saude"><a href="/conferencia">Conferir um dia com a maquininha →</a>
· <a href="/saude">Detalhes técnicos →</a></p>"""
    return _pagina("Painel: vendas e notas", corpo, css_base)


def render_ajuda(css_base: str, explicacoes: list[tuple[str, dict]]) -> str:
    itens = "".join(
        f'<details class="expl" id="{html.escape(chave)}"><summary>'
        f'{html.escape(e["titulo"])}</summary><dl>'
        f'<dt>O que é</dt><dd>{html.escape(e["o_que_e"])}</dd>'
        f'<dt>Onde achar o seu</dt><dd>{html.escape(e["onde_achar"])}</dd>'
        f'<dt>O comum numa lavanderia</dt><dd>{html.escape(e["comum"])}</dd>'
        f'<dt>Se estiver errado</dt><dd>{html.escape(e["se_errado"])}</dd>'
        f'</dl></details>' for chave, e in explicacoes)
    corpo = f"""<h1 class="ola">Ajuda</h1>
<p class="sub">O que cada campo fiscal quer dizer.</p>
<div class="rascunho"><b>Rascunho, a confirmar com o contador.</b> Estes
textos ainda não foram revisados pela contabilidade. Em caso de dúvida, vale
o que o seu contador disser.</div>
{itens}"""
    return _pagina("Painel: ajuda", corpo, css_base)
