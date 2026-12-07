"""The keys this deployment reaches other people's systems with (§4.4d).

Its own page rather than a section of `/configuracao`, because a form that
carries a password should not be the form somebody opens to fix a typo in their
street address — and because everything about how secrets behave here is
different from every other field on the panel.

**A secret is never rendered back.** The box is empty even when a value is
stored, with "definido" beside it. That forces a decision the other groups did
not have to make: an empty box cannot mean both "leave it alone" and "clear
it". It means *leave it alone*, and clearing is a separate checkbox — because
the common act is "change one of these six", and a rule where forgetting to
retype your VendPago password silently stops ingestion tomorrow is a rule that
will eventually be triggered by a browser autofilling nothing.

**Testing is not saving.** `conexao.testar` runs against the values in the form,
so the operator finds out a key is wrong while the old one is still working.
Saving is a separate button with the password and a fresh code, on the same
reasoning as the certificate: these are what this deployment *is* to VendPago
and to SERPRO.

What this page can never hold is in `perfil.CAMPOS_CREDENCIAIS`: the A1's
storage password (the certificate page owns it), the SERPRO base URL (a form
that sets where a secret is sent is an exfiltration primitive) and the admin
login itself.
"""
from __future__ import annotations

import html
import os
from dataclasses import replace

from .. import perfil
from ..config import Config
from . import auth, conexao, formulario, interativo

LIMPAR = "limpar_"


def valores_atuais(cfg: Config) -> dict[str, str]:
    """What is configured now — with secrets as `""`, never their values.

    The non-secret fields fall back to the environment like every other group.
    The secrets deliberately do not fall back to anything the page can display:
    `definidos()` answers "is there one" and nothing answers "what is it".
    """
    guardado = perfil.CREDENCIAIS.aplicar(cfg.data_dir, cfg.ambiente)
    valores: dict[str, str] = {}
    for campo in perfil.CAMPOS_CREDENCIAIS:
        if campo.segredo:
            valores[campo.nome] = ""
        else:
            valores[campo.nome] = guardado.get(
                campo.nome, os.environ.get(campo.env, "").strip())
    return valores


def definidos(cfg: Config) -> dict[str, bool]:
    """Which secrets have a value at all, from the marker *or* the environment.

    Both, because "definido" is a statement about the running deployment, not
    about this file: a tenant whose SERPRO key is still in the `.env` has one,
    and telling them otherwise invites them to paste a new one over a working
    install.
    """
    guardado = perfil.CREDENCIAIS.aplicar(cfg.data_dir, cfg.ambiente)
    return {
        campo.nome: bool(guardado.get(campo.nome,
                                      os.environ.get(campo.env, "").strip()))
        for campo in perfil.CAMPOS_CREDENCIAIS if campo.segredo
    }


# The three fields that only ever come from the unit chooser. They are not
# secrets, so nothing else was keeping them, and they are not inputs, so the
# browser never posts them unless the chooser is on screen.
CAMPOS_UNIDADE = ("banco", "oid", "unidade_nome")


def do_formulario(form: dict[str, str], cfg: Config) -> dict[str, str]:
    """The submitted values merged over the stored ones.

    The merge is the whole design, and it is only about secrets:

    - a secret left blank keeps whatever is stored — the operator changing one
      key must not have to retype the others;
    - a secret with `limpar_<nome>` ticked becomes empty, which is how a tenant
      turns SERPRO off;
    - anything else, secret or not, is taken as typed.

    Non-secret fields keep the ordinary rule: absent means empty, because a
    browser omits an unchecked box and that is exactly how `portals` says "no
    VendPago feed".
    """
    guardado = perfil.CREDENCIAIS.aplicar(cfg.data_dir, cfg.ambiente)
    valores: dict[str, str] = {}
    # The unit chooser posts one field holding both halves, and they are
    # written together for the reason the pair exists at all: a `banco` that
    # has drifted apart from its `oid` addresses either nothing or somebody
    # else's laundromat (§6). Nothing on this page can set one alone.
    escolhida = _unidade_escolhida(form)
    for campo in perfil.CAMPOS_CREDENCIAIS:
        if escolhida and campo.nome in escolhida:
            valores[campo.nome] = escolhida[campo.nome]
            continue
        if campo.nome in CAMPOS_UNIDADE:
            # The shop is never an input on this page — it exists only inside
            # the chooser, which is only rendered right after a test. So the
            # ordinary non-secret rule ("absent means empty") erased it on any
            # save that did not happen to include a fresh test, and did it
            # while reporting success. That is what put the pilot back on
            # "falta escolher a lavanderia" after it had already been chosen.
            valores[campo.nome] = guardado.get(
                campo.nome, os.environ.get(campo.env, ""))
            continue
        enviado = form.get(campo.nome, "")
        if campo.multiplo:
            # Checkbox groups arrive one key per box; the form parser keeps
            # only the first, so they are posted as a single joined field.
            valores[campo.nome] = enviado
        elif campo.segredo and not enviado.strip():
            if form.get(f"{LIMPAR}{campo.nome}"):
                valores[campo.nome] = ""
            else:
                valores[campo.nome] = guardado.get(
                    campo.nome, os.environ.get(campo.env, ""))
        else:
            valores[campo.nome] = enviado
    return valores


def _unidade_escolhida(form: dict[str, str]) -> dict[str, str] | None:
    """`banco|oid` off the chooser, or None if the tenant did not use it.

    Refuses a half: a value carrying only one of the two is a form that has
    been edited by hand, and honouring it would set exactly the drift this
    field exists to prevent.
    """
    bruto = (form.get("unidade") or "").strip()
    partes = bruto.split("|")
    if len(partes) < 2:
        return None
    banco, oid = partes[0].strip(), partes[1].strip()
    nome = partes[2].strip() if len(partes) > 2 else ""
    if not (banco and oid.isdigit()):
        return None
    return {"banco": banco, "oid": oid, "unidade_nome": nome or banco}


def primeira_vez(cfg: Config) -> bool:
    """True while this deployment has never saved credentials.

    The password-and-code confirmation on this page exists so that a *stolen
    session* cannot rewrite what this deployment is to VendPago. On the very
    first save there is nothing to rewrite: the fields are empty, the tenant
    typed the same password minutes ago to open the panel, and the friction
    lands squarely on the step that decides whether the install works at all.
    Operator's call, 2026-08-19.

    What is given up is narrow and worth naming: someone holding a live session
    on a brand-new deployment could point ingestion at their own VendPago
    account without knowing the password. Every save after the first still asks
    for both factors, so the window is one act on a deployment that has not yet
    read a single sale.
    """
    return not (cfg.data_dir / perfil.CREDENCIAIS.marker).exists()


def rascunho_do_form(form: dict[str, str]) -> dict[str, str]:
    """The secrets this request carried, to put straight back in the form.

    **Only for the "Testar conexão" round trip**, and the distinction it rests
    on is narrow but real: the rule this page keeps is that a *stored* secret is
    never shown back, and re-displaying what the same browser sent one moment
    ago discloses it to nobody new. Without this, testing wiped the password
    box — the test succeeded, the tenant picked their shop, saved, and
    blank-means-keep met nothing-to-keep. That is the pilot's 2026-08-19 trap
    (`_meia_credencial`), and refusing the half-save only turned a silent
    failure into a loud one; this is what stops it happening.

    Never call it from the save path. A response to a save has no reason to
    carry a secret back, and a value that has just been written is by
    definition a stored one.
    """
    return {c.nome: form.get(c.nome, "")
            for c in perfil.CAMPOS_CREDENCIAIS
            if c.segredo and form.get(c.nome, "").strip()}


def conferir(valores: dict[str, str],
             ambiente: str) -> tuple[dict[str, str], dict[str, str]]:
    limpos: dict[str, str] = {}
    erros: dict[str, str] = {}
    for campo in perfil.CAMPOS_CREDENCIAIS:
        try:
            limpos[campo.nome] = perfil.CREDENCIAIS.validar(
                campo.nome, valores.get(campo.nome, ""), ambiente)
        except perfil.PerfilInvalido as exc:
            erros[campo.nome] = str(exc)
    erros.update(_meia_credencial(limpos))
    return limpos, erros


def _meia_credencial(limpos: dict[str, str]) -> dict[str, str]:
    """Refuse a VendPago login that is only half there.

    The same rule as `_unidade_escolhida`, for the same reason: a half is not a
    weaker version of the whole, it is a deployment that can never read a sale
    while every page says it is configured.

    **This is the exact trap the pilot fell into on 2026-08-19.** Secrets are
    never echoed back into the form, and "Testar conexão" re-renders the page —
    so after a successful test the password box is empty again. The tenant then
    picked their shop and saved, and blank-means-keep met nothing-to-keep: the
    username and the unit stored, the password stored empty, and the page
    answered *"Credenciais salvas"*. The checklist was right that the feed was
    unconfigured and there was no way to tell why from the page that had just
    said it worked.

    `valores` is post-merge, so an empty here means there is genuinely nothing
    stored either — not merely that the box was left blank.
    """
    usuario = (limpos.get("vendpago_username") or "").strip()
    senha = (limpos.get("vendpago_password") or "").strip()
    if usuario and not senha:
        return {"vendpago_password":
                "Faltou a senha. Testar a conexão não guarda a senha — ela "
                "nunca é devolvida a esta página, então digite-a aqui antes "
                "de salvar."}
    if senha and not usuario:
        return {"vendpago_username":
                "Faltou o usuário. A senha sozinha não abre nada."}
    return {}


class Recusado(ValueError):
    def __init__(self, erros: dict[str, str]):
        # The message goes to the log. It names fields, never values — half of
        # these are secrets.
        super().__init__("; ".join(f"{k}: {v}" for k, v in erros.items()))
        self.erros = erros


def salvar(cfg: Config, valores: dict[str, str],
           quem: str) -> tuple[dict[str, str], set[str]]:
    """Store, and report which fields actually moved.

    The returned set is still reported because `aviso_pos_save` is the hook for
    any field whose change is only half-done by saving it. There is no such
    field today: `webhook_secret` was the one, and it went with the Pix half
    (§4.6); the rest of the Stone integration followed on 2026-08-18.
    """
    limpos, erros = conferir(valores, cfg.ambiente)
    if erros:
        raise Recusado(erros)
    antes = perfil.CREDENCIAIS.aplicar(cfg.data_dir, cfg.ambiente)
    alterados = {nome for nome, valor in limpos.items()
                 if valor != antes.get(nome, os.environ.get(
                     perfil.CREDENCIAIS.por_nome[nome].env, "").strip())}
    perfil.CREDENCIAIS.gravar(cfg.data_dir, limpos, quem, cfg.ambiente)
    return limpos, alterados


def aviso_pos_save(alterados: set[str]) -> str:
    """What saving did NOT do, when saving is only half the act.

    Nothing qualifies right now. It stays because the *shape* is the lesson:
    the webhook secret used to live here, and changing it altered what this
    deployment checked while leaving what the acquirer sent untouched, so Pix
    money quietly stopped reconciling with the panel showing the field
    correctly set, and nothing errored. A credential that is half-applied by
    being stored needs to say so here.
    """
    return ""


def cfg_pendente(cfg: Config, limpos: dict[str, str]) -> Config:
    """`cfg` as it would be with these credentials — for `conexao.testar`.

    Nothing else may use this: it is a `Config` holding values nobody has
    confirmed, and the only thing that should ever be done with one is find out
    whether it works.
    """
    portais = tuple(p for p in limpos.get("portals", "").split(",") if p)
    return replace(
        cfg,
        vendpago_username=limpos.get("vendpago_username", ""),
        vendpago_password=limpos.get("vendpago_password", ""),
        banco=limpos.get("banco", cfg.banco),
        portals=portais,
        serpro_key=limpos.get("serpro_key") or None,
        serpro_secret=limpos.get("serpro_secret") or None,
    )


# --- rendering ---------------------------------------------------------------

def _campo_html(campo: perfil.Campo, valor: str, erro: str,
                definido: bool, rascunho: str = "") -> str:
    ident = f"c_{campo.nome}"
    if campo.multiplo:
        marcados = {p for p in valor.split(",") if p}
        caixas = "".join(
            f'<label class="caixa"><input type="checkbox" '
            f'name="{campo.nome}[]" value="{html.escape(codigo)}"'
            f'{" checked" if codigo in marcados else ""}> '
            f"{html.escape(texto)}</label>"
            for codigo, texto in campo.opcoes)
        entrada = f'<div class="caixas">{caixas}</div>'
    elif campo.segredo:
        # Short on purpose. A placeholder is truncated to whatever the input is
        # wide, and on a phone the old one arrived as
        # "•••••••• (deixe em branco p…" — a sentence cut mid-word, which reads
        # as breakage rather than as instruction. What it was trying to say is
        # a full sentence in `ajuda` below, where there is room for it.
        entrada = (
            f'<input id="{ident}" name="{campo.nome}" type="password" '
            f'value="{html.escape(rascunho or "")}" '
            f'autocomplete="new-password" placeholder="'
            + ("••••••••" if definido else "não configurado")
            + '">')
        if definido:
            entrada += (
                f'<label class="caixa"><input type="checkbox" '
                f'name="{LIMPAR}{campo.nome}" value="1"> apagar este valor'
                "</label>")
    else:
        entrada = (f'<input id="{ident}" name="{campo.nome}" '
                   f'value="{html.escape(valor)}" autocomplete="off">')
    # "definido" said nothing to a tenant and, with the stylesheet missing, ran
    # into the label as one word. It is a full clause now, and `.campo .opt`
    # puts it on its own line.
    estado = ('<span class="opt">já guardada — deixe em branco para '
              'manter</span>' if campo.segredo and definido else "")
    aviso = f'<p class="erro-campo">{html.escape(erro)}</p>' if erro else ""
    return (f'<div class="campo{" ruim" if erro else ""}">'
            f'<label for="{ident}">{html.escape(campo.rotulo)}{estado}</label>'
            f'{entrada}'
            f'<p class="ajuda">{html.escape(campo.ajuda)}</p>{aviso}</div>')


# Required or not, per section. `docs/onboarding.md` §6 decided this on
# 2026-08-10, and the page never said so: a tenant setting the system up for
# the first time met equal sections and no mark for which one has to be filled
# before anything works.
#
# Only VendPago is required, and the reason is the whole of it: nothing is
# read, nothing is declared and nothing reaches the client portal without it.
# SERPRO is optional in the strongest sense, being a paid Receita service most
# tenants will never contract; without it every nota goes out sem tomador
# informado, which is this system's correct default.
SECOES = (
    ("VendPago", True,
     "Onde este sistema lê suas vendas. Sem estas credenciais nenhuma venda "
     "entra, e sem venda não há nota nem nada para o cliente ver.",
     # Username and password only. The shop is chosen from the list the test
     # button fetches, not typed: a tenant has never seen a `banco` slug, and
     # the numeric id beside it is not something anyone should be asked for.
     ("vendpago_username", "vendpago_password"),
     "vendpago"),
    ("SERPRO, consulta de CPF", False,
     "Serviço pago da Receita, contratado à parte, cobrado por consulta. É a "
     "única fonte oficial de nome a partir do CPF. Sem ela toda nota sai sem "
     "tomador informado, que é o padrão deste sistema e está correto.",
     ("serpro_key", "serpro_secret"),
     "serpro"),
)

EXTRA_CSS = formulario.CSS + """
.lojaatual{margin-top:.7rem;padding:.6rem .8rem;border:1px solid #5fb37f;
border-radius:.5rem;background:#e7f6ec}
.lojaatual .k{display:block;font-size:.72rem;text-transform:uppercase;
letter-spacing:.05em;color:var(--suave)}
.lojaatual .v{display:block;font-weight:700;font-size:1.05rem;margin:.15rem 0}
.lojaatual .note{display:block;color:var(--suave);font-size:.82rem}
.unidades{margin-top:.7rem;padding:.7rem;border:1px solid var(--linha);
border-radius:.5rem;background:var(--fundo)}
label.unidade{display:flex;align-items:center;gap:.5rem;padding:.4rem 0;
text-transform:none;letter-spacing:0;font-size:.95rem;color:var(--texto)}
label.unidade input{width:auto}
label.unidade .nome{font-weight:600}
.suspensa{color:#8a4b00;font-size:.8rem}
.selo{display:inline-block;vertical-align:middle;margin-left:.5rem;
padding:.1rem .5rem;border-radius:1rem;font-size:.7rem;font-weight:700;
text-transform:uppercase;letter-spacing:.04em}
.selo.obr{background:#fff4e0;color:#8a4b00}
.selo.opc{background:var(--neutro);color:var(--suave)}
.caixas{display:flex;gap:1rem;flex-wrap:wrap;padding:.3rem 0}
label.caixa{display:inline-flex;align-items:center;gap:.4rem;
text-transform:none;letter-spacing:0;font-size:.88rem;color:var(--texto);
margin-top:.4rem}
label.caixa input{width:auto}
.teste{margin-top:.8rem}
.teste button{background:var(--neutro);color:var(--texto);border:0;border-radius:.4rem;
padding:.45rem .9rem;font:inherit;cursor:pointer}
/* Swallows the second press WITHOUT `disabled`, which would drop the
   button's own name/value from the POST and take the chosen service with
   it (see admin/interativo.py). */
.teste.testando button{pointer-events:none;opacity:.75;cursor:progress}
/* The spinner rides on the container, not the button, so the button keeps its
   own label. `prefers-reduced-motion` gets the state without the rotation —
   the dot still appears, it simply does not spin. */
.teste.testando::after{content:"";display:inline-block;vertical-align:middle;
width:.85rem;height:.85rem;margin-left:.6rem;border-radius:50%;
border:2px solid var(--linha);border-top-color:var(--link);animation:gira .7s linear infinite}
@keyframes gira{to{transform:rotate(360deg)}}
@media (prefers-reduced-motion: reduce){
.teste.testando::after{animation:none;border-top-color:var(--link)}}
.resultado{border-radius:.4rem;padding:.5rem .7rem;margin-top:.6rem;
font-size:.88rem}
.resultado.ok{background:#e7f6ec;border:1px solid #5fb37f;color:#17663a}
.resultado.nao{background:#fdecec;border:1px solid #d9534f;color:#a12121}
.resultado.talvez{background:#fff4e0;border:1px solid #e0a040;color:#8a4b00}
"""


def _confirmacao(cfg) -> str:
    """The senha (and code) fields, with the code shown only if one exists.

    This page is why `auth.sem_segundo_fator` was written: it is the step that
    connects the sales feed, so a tenant who had just deferred the
    authenticator met a field here they could not fill on the one page that
    makes a homologação deployment do anything.
    """
    if auth.sem_segundo_fator(cfg.data_dir):
        return (f'<p class="note">{html.escape(auth.SEM_FATOR_NOTA)}</p>'
                '<div class="campo"><label for="s">senha</label>'
                '<input id="s" name="senha" type="password" '
                'autocomplete="current-password"></div>')
    return ('<div class="dupla">'
            '<div class="campo"><label for="s">senha</label>'
            '<input id="s" name="senha" type="password" '
            'autocomplete="current-password"></div>'
            '<div class="campo"><label for="c">código do aplicativo</label>'
            '<input id="c" name="codigo" inputmode="numeric" '
            'autocomplete="one-time-code" maxlength="6" pattern="[0-9]*">'
            '</div></div>')


def _loja_atual(valores: dict[str, str]) -> str:
    """The shop this deployment is already reading, stated plainly.

    Shown rather than editable. Once a laundromat has been chosen its notas go
    out under that shop's sales, and switching it on a live deployment would
    start declaring a different shop's money under this CNPJ — so the page
    reports it and points at whoever installed the system, which is the same
    place `EMIT_SINCE` and the ambiente live (§4.9).
    """
    banco = (valores.get("banco") or "").strip()
    if not banco:
        return ""
    nome = (valores.get("unidade_nome") or "").strip() or banco
    return ('<div class="lojaatual"><span class="k">loja escolhida</span>'
            f'<span class="v">{html.escape(nome)}</span>'
            '<span class="note">Não muda por esta página: as notas saem com '
            'as vendas desta loja. Para corrigir, fale com quem instalou o '
            'sistema.</span></div>')


def _escolha_unidade(resultado, banco_atual: str, oid_atual: str) -> str:
    """The unit chooser, shown only after a test that could actually ask.

    A tenant does not know what a `banco` slug is and has never seen one; they
    know the name of their own shop. Before this, the page asked them to type
    `op_lavanderia_x__centro` from memory, and the button that was supposed to
    help refused to run until they had. So the list comes from their own ERP
    and the slug becomes something they never see.

    Rendered as radios rather than a `<select>` because the value carries both
    halves and the admin CSP forbids the script that would otherwise keep two
    fields in step.
    """
    if not getattr(resultado, "unidades", ()):
        return ""
    linhas = []
    for u in resultado.unidades:
        valor = f"{u.banco}|{u.oid}|{u.nome}"
        marcada = " checked" if (u.banco == banco_atual
                                 and (not oid_atual or u.oid == oid_atual)) else ""
        aviso = (' <span class="suspensa">suspensa na VendPago</span>'
                 if u.suspensa else "")
        linhas.append(
            f'<label class="unidade"><input type="radio" name="unidade" '
            f'value="{html.escape(valor)}"{marcada}> '
            f'<span class="nome">{html.escape(u.nome)}</span>{aviso}</label>')
    return ('<div class="unidades"><p class="note">Escolha a lavanderia que '
            'este sistema vai declarar. <strong>Depois de salvar, ela não '
            'muda por esta página</strong>: as notas passam a sair no CNPJ '
            'desta loja, e trocá-la depois seria declarar as vendas de outra. '
            'Se precisar corrigir, fale com quem instalou o sistema.</p>'
            + "".join(linhas) + "</div>")


def render(cfg: Config, css: str, valores: dict[str, str],
           erros: dict[str, str] | None = None, erro: str = "", ok: str = "",
           testes: dict[str, conexao.Resultado] | None = None,
           atencao: str = "", rascunho: dict[str, str] | None = None) -> str:
    erros, testes, rascunho = erros or {}, testes or {}, rascunho or {}
    definido = definidos(cfg)
    por_nome = perfil.CREDENCIAIS.por_nome

    avisos = ""
    if erro:
        avisos += f'<div class="erro">{html.escape(erro)}</div>'
    if erros:
        avisos += ('<div class="erro">Confira os campos marcados — nada foi '
                   'salvo.</div>')
    if ok:
        avisos += f'<div class="okbox">{html.escape(ok)}</div>'
    # After the success box, not instead of it: the save really did work, and
    # what is missing is a second act somewhere else.
    if atencao:
        avisos += (f'<div class="erro"><strong>Falta um passo.</strong> '
                   f'{html.escape(atencao)}</div>')

    secoes = []
    for titulo, obrigatorio, nota, nomes, servico in SECOES:
        campos = "".join(
            _campo_html(por_nome[n], valores.get(n, ""), erros.get(n, ""),
                        definido.get(n, False), rascunho.get(n, ""))
            for n in nomes)
        resultado = testes.get(servico)
        caixa = ""
        if resultado is not None:
            classe = ("ok" if resultado.ok
                      else "talvez" if resultado.indeterminado else "nao")
            caixa = (f'<div class="resultado {classe}">'
                     f"{html.escape(resultado.mensagem)}</div>"
                     + _escolha_unidade(resultado, valores.get("banco", ""),
                                        valores.get("oid", "")))
        selo = ('<span class="selo obr">necessário</span>' if obrigatorio
                else '<span class="selo opc">opcional</span>')
        atual = (_loja_atual(valores) if servico == "vendpago" else "")
        secoes.append(
            f"<h2>{html.escape(titulo)} {selo}</h2>"
            f'<p class="note">{html.escape(nota)}</p>'
            f'<div class="bloco">{campos}{atual}'
            f'<div class="teste"><button type="submit" formnovalidate '
            f'formaction="/credenciais/testar" name="servico" '
            f'value="{servico}">Testar conexão</button>{caixa}</div>'
            "</div>")

    return f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>WashFiscal — credenciais</title>
<style>{css}{EXTRA_CSS}</style></head><body>{interativo.tag()}<main>
<h1>Credenciais</h1>
<p class="note"><a href="/">← voltar para o início</a> ·
<a href="/configuracao">configuração</a></p>
{avisos}
<p class="note">Estes são os acessos que este sistema usa para falar com outros
serviços em seu nome. Uma senha já guardada nunca é mostrada de volta: deixe o
campo em branco para mantê-la.</p>
<form method="post" action="/credenciais">
{"".join(secoes)}
<h2>Salvar</h2>
<div class="bloco">
{_confirmacao(cfg)}
<div class="acoes">
<button class="prim" type="submit">Salvar credenciais</button>
</div>
</div>
</form>
<footer>Testar não salva nada, e salvar não testa nada — de propósito. Você
descobre que uma chave está errada enquanto a antiga ainda está funcionando. O
sistema reinicia sozinho em alguns segundos depois de salvar.</footer>
</main></body></html>"""
