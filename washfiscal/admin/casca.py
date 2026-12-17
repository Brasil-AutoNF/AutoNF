"""The panel's frame: one menu, one ambiente strip, the company's colours.

Every page of the audit panel used to be its own document reached by links
inside a line of text, so the owner had no way to see where anything was. The
frame is applied to the finished HTML of each page in one place
(`_Handler._respond`), which keeps the pages themselves unchanged: what a page
says, which reads it makes and which forms it posts are exactly what they were
(plano-0.1.5 §2.2: content and rules first stay identical).

What it adds, and why each is safe:

- **The colours** are the deployment's theme (`tema.py`), the same three the
  customer portal wears (§4.7, operator 2026-12-03). They arrive as the
  `--cor-*` custom properties `Tema.cores()` builds from parsed integers, so
  nothing a company typed reaches the stylesheet as text.
- **The ambiente strip** is on every page, in fixed colours that are never the
  theme's: a brand red must not make "sem valor fiscal" look like decoration.
- **The menu** is plain links. No script: the panel's only script is the one
  pinned by hash in `interativo.py`.

The login page and `/inscrever` get the colours only: no strip and no menu.
Both are served to anyone who finds the hostname, and neither ever said which
ambiente this is or whose install it is (test_inscricao: the page names no
tenant). The menu is a map of pages the visitor cannot open yet.
"""
from __future__ import annotations

import html
import re

from ..config import Branding, Config
from . import auth

# (label, href, the paths that belong to the section, sub-pages shown when
# the section is open). The first path of a section is where its menu entry
# goes.
SECOES: tuple[tuple[str, str, tuple[str, ...], tuple[tuple[str, str], ...]], ...] = (
    ("Início", "/", ("/", "/index.html"), ()),
    ("Vendas e notas", "/vendas", ("/vendas", "/conferencia", "/saude"),
     (("Por dia", "/vendas"), ("Conferência com a maquininha", "/conferencia"),
      ("Detalhes técnicos", "/saude"))),
    ("Pendências", "/pendencias",
     ("/pendencias", "/retidas", "/identificar", "/cancelar"),
     (("Resumo", "/pendencias"), ("Vendas retidas", "/retidas"),
      ("Identificar cliente", "/identificar"),
      ("Nota cancelada à mão", "/cancelar"))),
    ("Extrato", "/extrato", ("/extrato",), ()),
    ("Configuração", "/configuracao",
     ("/configuracao", "/credenciais", "/certificado", "/aliquota",
      "/emissao", "/comecar", "/termo", "/acesso", "/producao", "/muse"),
     (("Empresa e notas", "/configuracao"), ("Credenciais", "/credenciais"),
      ("Certificado digital", "/certificado"), ("Alíquota", "/aliquota"),
      ("Como as notas saem", "/emissao"), ("Primeiros passos", "/comecar"),
      ("Termo", "/termo"), ("Acesso", "/acesso"),
      ("Passar para produção", "/producao"),
      ("Conectar ao Muse", "/muse"))),
    ("Ajuda", "/ajuda", ("/ajuda",), ()),
)


SO_LOCAIS = ("/acesso", "/producao", "/muse")


def secao_de(path: str) -> str | None:
    """The section a path belongs to. `/configuracao/previa` and the other
    POST sub-paths belong to the page they were posted from."""
    raiz = "/" + path.strip("/").split("/")[0] if path.strip("/") else "/"
    for rotulo, _href, caminhos, _sub in SECOES:
        if path in caminhos or raiz in caminhos:
            return rotulo
    return None


FAIXA = {
    "producao": ('<div class="faixa producao">PRODUÇÃO: notas com valor '
                 'fiscal real.</div>'),
}
FAIXA_TESTE = ('<div class="faixa teste">HOMOLOGAÇÃO: ambiente de teste. '
               'Nenhuma nota aqui tem valor fiscal.</div>')

CSS = """
@font-face{font-family:Sora;font-style:normal;font-weight:100 800;
src:url(/fonte) format("woff2")}
:root{--texto:var(--cor-primaria,#1f2937);--fundo:var(--cor-fundo,#f3f4f6);
--dest:var(--cor-destaque,#2563eb);--link:var(--cor-link,#1d4ed8);
--suave:var(--cor-texto-suave,#4b5563);--linha:var(--cor-borda-leve,#dbe2ea);
--neutro:var(--cor-info-fundo,#eef2f6);--cartao:#fff;--campo:#fff}
button,input,select,textarea{font:inherit;min-height:2.75rem}
input[type=checkbox],input[type=radio]{min-height:0;width:1.25rem;height:1.25rem}
.faixa{padding:.55rem 1.2rem;font-weight:600;font-size:.95rem;
border-bottom:2px solid}
.faixa.producao{background:#e7f6ec;color:#17663a;border-color:#5fb37f}
.faixa.teste{background:#fff4e0;color:#8a4b00;border-color:#e0a040}
body.casca{display:grid;grid-template-columns:15rem minmax(0,1fr);
grid-template-rows:auto 1fr;min-height:100vh}
body.casca>.faixa{grid-column:1/-1}
body.casca>main{margin:0;max-width:68rem;padding:2rem 2.4rem 4rem;width:100%}
nav.menu{background:#fff;border-right:1px solid var(--linha);padding:1.2rem .8rem}
nav.menu .marca{padding:.2rem .6rem 1.2rem;font-weight:700;line-height:1.25}
nav.menu .marca span{display:block;font-weight:400;font-size:.8rem;
color:var(--suave)}
nav.menu a{display:flex;justify-content:space-between;align-items:center;
min-height:2.75rem;padding:0 .8rem;border-radius:.6rem;color:var(--texto);
text-decoration:none;font-weight:500;margin-bottom:.15rem}
nav.menu a:hover{background:var(--fundo)}
nav.menu a.on{background:var(--fundo);box-shadow:inset 4px 0 0 var(--dest);
font-weight:700}
nav.menu .sub a{min-height:2.5rem;padding-left:1.6rem;font-size:.92rem}
nav.menu .sub a.on{box-shadow:none;text-decoration:underline;
text-underline-offset:.25rem;background:none}
nav.menu .cont{background:#8a4b00;color:#fff;border-radius:1rem;
font-size:.8rem;min-width:1.6rem;text-align:center;padding:0 .4rem}
nav.menu form{margin-top:1.4rem;border-top:1px solid var(--linha);
padding-top:.8rem}
nav.menu form button{width:100%;text-align:left;background:none;border:0;
color:var(--texto);padding:0 .8rem;cursor:pointer;font-weight:500}
/* The older pages, inside the frame (plano-0.1.5 §2.2 F). Presentation only:
   what each page says and posts is unchanged. Scoped to body.casca, so the
   login and /inscrever keep their own centred card. */
body.casca main h1{font-size:1.6rem;margin:0 0 .4rem;line-height:1.25}
body.casca main h2{font-size:1.15rem;font-weight:700;color:var(--texto);
text-transform:none;letter-spacing:0;margin:2.2rem 0 .7rem}
body.casca .note{font-size:.95rem}
body.casca .dica{font-size:.88rem}
body.casca footer{font-size:.9rem}
body.casca .card,body.casca .money,body.casca ul.check li,body.casca .aviso{
border-radius:.75rem}
body.casca .card .k{font-size:.85rem;text-transform:none;letter-spacing:0}
body.casca table.grid{font-size:.95rem}
body.casca table.grid th{font-size:.85rem}
body.casca .erro,body.casca .okbox{font-size:.95rem;border-radius:.6rem;
padding:.8rem 1rem}
body.casca form.login,body.casca form.login.largo{max-width:40rem;
margin:1rem 0 2rem;border-radius:.75rem;padding:1.4rem 1.6rem}
body.casca form.login label{font-size:.9rem;text-transform:none;
letter-spacing:0;color:var(--texto);font-weight:600}
body.casca form.login input,body.casca form.login select,
body.casca form.login textarea{border-radius:.5rem;padding:.6rem .8rem}
body.casca form.login button,body.casca button.pri{background:var(--link);
color:#fff;border-radius:.6rem;font-weight:600;min-height:2.75rem}
body.casca .range a{min-height:2.75rem;display:inline-flex;align-items:center;
border-radius:.6rem;padding:0 1rem}
@media (max-width:48rem){
body.casca{display:block}
nav.menu{border-right:0;border-bottom:1px solid var(--linha);padding:.6rem;
display:flex;flex-wrap:wrap;gap:.35rem;align-items:center}
nav.menu .marca{flex:0 0 100%;padding:.2rem .3rem .4rem}
nav.menu a{margin:0;border:1px solid var(--linha);white-space:nowrap}
nav.menu .sub{flex:0 0 100%;display:flex;flex-wrap:wrap;gap:.35rem}
nav.menu .sub a{padding-left:.8rem}
nav.menu form{margin:0;border:0;padding:0}
nav.menu form button{border:1px solid var(--linha);border-radius:.6rem}
body.casca>main{padding:1.2rem 1rem 3rem}
}
"""


_ON = ' class="on" aria-current="page"'


def menu(path: str, nome: str, pendentes: int = 0, sair: bool = True) -> str:
    ativa = secao_de(path)
    itens = []
    for rotulo, href, _caminhos, sub in SECOES:
        cont = (f' <span class="cont">{pendentes}</span>'
                if rotulo == "Pendências" and pendentes else "")
        on = ' class="on" aria-current="page"' if rotulo == ativa else ""
        itens.append(f'<a{on} href="{href}">{rotulo}{cont}</a>')
        if rotulo == ativa and sub:
            # The AutoNF-only pages are not links anywhere else: on the box
            # and the VPS they do not exist (`auth.painel_local`).
            local = auth.painel_local()
            links = "".join(
                f'<a{_ON if h == path else ""} href="{h}">{r}</a>'
                for r, h in sub if local or h not in SO_LOCAIS)
            itens.append(f'<div class="sub">{links}</div>')
    return (f'<nav class="menu" aria-label="Menu">'
            f'<div class="marca">{html.escape(nome)}<span>Painel</span></div>'
            + "".join(itens)
            + ('<form method="post" action="/sair"><button type="submit">'
               'Sair</button></form>' if sair else "")
            + "</nav>")


_AMB_REPETIDO = re.compile(
    r'<div class="amb (?:producao|homologacao)">.*?</div>\n?', re.S)


def faixa(ambiente: str) -> str:
    return FAIXA.get(ambiente, FAIXA_TESTE)


def vestir(pagina: str, cfg: Config, path: str | None,
           pendentes: int = 0, sair: bool = True) -> str:
    """The page, in the frame. `path` None = the colours alone (a page an
    anonymous visitor can reach).

    A page that is not a full document (no `</head>`) is returned untouched.
    """
    if "</head>" not in pagina:
        return pagina
    marca = Branding.from_env(cfg.cnpj, cfg.data_dir, cfg.ambiente)
    estilo = f"<style>{marca.tema.css()}{CSS}</style>"
    pagina = pagina.replace("</head>", estilo + "</head>", 1)
    if path is None:
        return pagina
    topo = faixa(cfg.ambiente)
    # The page's own ambiente box only repeats the strip once the strip is
    # there. It stays in the page itself (rendered alone, every page still
    # says its ambiente: test_audit_view, test_nota_preview); a box marked
    # `manter` says more than the strip and is kept.
    pagina = _AMB_REPETIDO.sub("", pagina)
    if "<main>" in pagina:
        pagina = pagina.replace("<body>", '<body class="casca">', 1)
        topo += menu(path, marca.nome, pendentes, sair)
    if "<main>" in pagina:
        return pagina.replace("<main>", topo + "<main>", 1)
    return pagina.replace("<body>", "<body>" + topo, 1)
