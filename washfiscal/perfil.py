"""What a tenant may set on their own panel (§4.4d).

The alíquota (§4.4c) was the first value handed to the operator, on the
argument that a number belonging to the tenant's accountant, moving on the
accountant's schedule, is one that goes stale by default when only a shell can
change it. That argument is not specific to the alíquota. A franchisee's
`cTribNac`, their NBS code, the município where the service is rendered, how
the Simples tributes are apportioned and the wording printed on every nota are
all their accountant's calls, made at onboarding and revisited afterwards — and
all of them were compiled into `.env` or, worse, into `build_dps_xml`.

This module is what those fields have in common: the definitions, the
validation, and the marker files. It imports nothing from `core` or `admin`,
because both read it and neither may import the other — the same placement
argument `parse_aliquota` is given in `config.py`. The four storage properties
carried over from §4.4c live on `Grupo` below, next to the code that keeps
them, rather than being restated here where they could drift from it.

What is deliberately **not** here: `CNPJ`, `cod_municipio` (as `cLocEmi`) and
`serie` are concatenated into the DPS id (§4.3), `AMBIENTE`/`EMIT_SINCE`/`ROLE`
are §4.9's SSH-only list, and the número is reserved only in `_emit` (§4.2). No
field below can reach any of them.

**And three enumerated codes are pinned rather than offered** — `tribISSQN`,
`tpRetISSQN` and `regEspTrib`. Their allowed values are documented
inconsistently outside the official leiaute: one source orders `tribISSQN`
2/3/4 as imunidade, exportação, não-incidência and another as exportação,
não-incidência, imunidade. That is not a difference a validator can absorb,
because a wrong-but-valid code is **authorized** by SEFIN rather than rejected —
the tenant picks "exportação de serviço" from a list and every nota carries a
classification nobody chose, with nothing failing anywhere. §8.4 puts fiscal
semantics with the operator and their accountant; until the official table is
in hand these stay at the values 500+ authorized notas have already
established. Adding them later is a row in `CAMPOS_FISCAL`.

**Two groups, two files.** The fiscal group changes what a *document declares*;
the portal group changes what a *web page says* about the company. They are
kept apart because everything downstream of them differs: the daemon restarts
for one and never reads the other, a bad value costs a wrong nota in one case
and a wrong letterhead in the other, and the log line explaining a fallback has
to name the right consequence to be worth writing. Sharing one file would have
made "the notas may not carry the values you set" the message printed when
somebody mistyped a WhatsApp number.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .config import format_phone, parse_descricao

log = logging.getLogger(__name__)

# The markers, beside ALIQUOTA_SN rather than merged into it. The alíquota's
# file is live in produção, carries its own staleness semantics and has its own
# page; folding it in here would buy tidiness at the price of migrating a file
# the emission path reads on every boot.
PERFIL_MARKER = "config-fiscal.json"
PORTAL_MARKER = "config-portal.json"
CREDENCIAIS_MARKER = "config-credenciais.json"

# 0600 on the credentials marker. It buys less than it looks like — the daemon,
# the admin server and the portal are the same uid in the same container, and
# `.env` beside it holds the same secrets — but "the same as .env" is the point:
# this file must not be the one that made them world-readable, and it rides into
# the weekly backup either way (§7).
from .segredo import MODO_SEGREDO  # noqa: E402,F401  (re-exported)

# Placeholders each description template may use. They are the emitters'
# (`emit_wash` / `emit_wallet_recharge`), and a template naming anything else
# raises KeyError *mid-emission* — which is why this is checked on the way in.
CAMPOS_DESCRICAO_SERVICO = {"product", "selection", "paid_at", "payer"}
CAMPOS_DESCRICAO_RECARGA = {"date", "payer"}


class PerfilInvalido(ValueError):
    """Refused — the message is shown to the operator verbatim."""


@dataclass(frozen=True)
class Campo:
    nome: str                 # key in the marker file and on DpsData/Config
    env: str                  # the environment variable it overrides
    rotulo: str               # what the page calls it
    ajuda: str                # one line, in the operator's language
    validar: Callable[[str, str], str]   # (valor, ambiente) -> normalizado
    opcoes: tuple[tuple[str, str], ...] = ()   # enum: (código, descrição)
    obrigatorio: bool = False
    # Never rendered back into the form, and an empty submission means "leave
    # it alone" rather than "clear it" — those two cannot both be true of one
    # blank box, so clearing a secret is a separate, explicit act
    # (`admin/credenciais.py`).
    segredo: bool = False
    # Several codes at once, comma-joined in the marker. `portals` was the
    # only user until 2026-08-19, when it left the panel: the system reads
    # every portal a laundromat has, so asking was a question with one
    # right answer. It survives as `WASHFISCAL_PORTALS`, an installer-only
    # escape hatch for a deployment that genuinely has no feed.
    multiplo: bool = False


# --- validators -------------------------------------------------------------
#
# Each raises PerfilInvalido with a sentence an operator can act on. They are
# deliberately about *shape*, not about whether the number is the right one for
# this business: no precheck can read an accountant's mind, and §4.4c already
# records that the page's job is to record a decision and timestamp it.

def _id_numerico(maximo: int, o_que: str) -> Callable[[str, str], str]:
    """Digits of any length up to `maximo`, and optional.

    Unlike `_digitos`, which pins an exact width because a CNPJ and a município
    code have one. An ERP-assigned id does not: 1234 is four digits on the only
    account measured, and nothing says the next tenant's is.
    """
    def validar(valor: str, ambiente: str) -> str:
        txt = valor.strip()
        if not txt:
            return ""
        if not txt.isdigit() or len(txt) > maximo:
            raise PerfilInvalido(
                f"{o_que} deve ser só dígitos (até {maximo}) — recebi "
                f"{valor!r}. Ele é preenchido sozinho quando você escolhe a "
                "loja; normalmente não é para digitar à mão.")
        return txt
    return validar


def _digitos(n: int, obrigatorio: bool, o_que: str) -> Callable[[str, str], str]:
    def validar(valor: str, ambiente: str) -> str:
        txt = "".join(ch for ch in valor.strip() if not ch.isspace())
        if not txt:
            if obrigatorio:
                raise PerfilInvalido(f"{o_que} não pode ficar em branco.")
            return ""
        if not txt.isdigit() or len(txt) != n:
            raise PerfilInvalido(
                f"{o_que} deve ter exatamente {n} dígitos, sem pontos nem "
                f"traços — recebi {valor!r}.")
        return txt
    return validar


def _opcao(opcoes: tuple[tuple[str, str], ...], o_que: str
           ) -> Callable[[str, str], str]:
    validos = {codigo for codigo, _ in opcoes}

    def validar(valor: str, ambiente: str) -> str:
        txt = valor.strip()
        if txt not in validos:
            raise PerfilInvalido(
                f"{o_que}: {valor!r} não é uma opção. Escolha uma de "
                + ", ".join(sorted(validos)) + ".")
        return txt
    return validar


def _texto(maximo: int, obrigatorio: bool, o_que: str
           ) -> Callable[[str, str], str]:
    """Free text for a web page: bounded, single-line, no control characters.

    Everything downstream escapes before printing, so this is not the guard
    against markup — it is the guard against a trade name with a newline in it
    silently breaking the recibo's letterhead, and against a field growing
    without limit in a file two processes read on every start.
    """
    def validar(valor: str, ambiente: str) -> str:
        txt = " ".join(valor.split())      # collapses newlines and tabs too
        if not txt:
            if obrigatorio:
                raise PerfilInvalido(f"{o_que} não pode ficar em branco.")
            return ""
        if len(txt) > maximo:
            raise PerfilInvalido(
                f"{o_que} deve ter no máximo {maximo} caracteres — o texto "
                f"enviado tem {len(txt)}.")
        return txt
    return validar


def _telefone(o_que: str) -> Callable[[str, str], str]:
    """A number `format_phone` can actually render, or nothing at all.

    Half a phone number is worse than none here: the portal drops the whole
    contact block when this is empty, but a number it cannot parse would print
    a broken link on the page LGPD art. 18 requires a channel on.
    """
    def validar(valor: str, ambiente: str) -> str:
        txt = valor.strip()
        if not txt:
            return ""
        if not format_phone(txt):
            raise PerfilInvalido(
                f"{o_que}: não consegui ler {valor!r} como um telefone "
                "brasileiro. Use DDD + número, por exemplo 27999990000.")
        return "".join(ch for ch in txt if ch.isdigit())
    return validar


def _cor(nome: str) -> Callable[[str, str], str]:
    """One of the portal's three colours (`tema.py`), or empty for the
    default. The check is the same one `Branding.from_env` runs, so the panel
    cannot store a colour the portal would then ignore."""
    from . import tema

    def validar(valor: str, ambiente: str) -> str:
        txt = valor.strip()
        if not txt:
            return ""
        try:
            return tema.VALIDADORES[nome](txt)
        except tema.CorInvalida as exc:
            raise PerfilInvalido(str(exc)) from None
    return validar


def _url(o_que: str) -> Callable[[str, str], str]:
    def validar(valor: str, ambiente: str) -> str:
        txt = valor.strip()
        if not txt:
            return ""
        if not txt.startswith(("https://", "http://")) or " " in txt:
            raise PerfilInvalido(
                f"{o_que} deve ser um endereço completo começando com "
                f"https:// — recebi {valor!r}.")
        return txt
    return validar


def _host(o_que: str) -> Callable[[str, str], str]:
    """The public hostname of this portal — a host, not a page.

    A path here would be printed on a laminated poster and encoded into a QR
    code, so the failure is expensive and silent: the operator sees a poster,
    the customer's camera reaches a 404.
    """
    def validar(valor: str, ambiente: str) -> str:
        txt = valor.strip().rstrip("/")
        if not txt:
            return ""
        host = txt.split("://", 1)[-1]
        if "/" in host or " " in host or "." not in host:
            raise PerfilInvalido(
                f"{o_que} deve ser só o endereço do portal, sem caminho — por "
                f"exemplo nfse.sualavanderia.com.br (recebi {valor!r}).")
        if txt != host and not txt.startswith("https://"):
            raise PerfilInvalido(
                f"{o_que}: use https:// ou apenas o endereço — recebi "
                f"{valor!r}.")
        return txt
    return validar


def _opaco(maximo: int, o_que: str) -> Callable[[str, str], str]:
    """A credential: we do not know its shape, only that it is one line.

    Deliberately almost no rules. A key we reject is a tenant who cannot
    configure their own deployment, and the issuer decides the format — the
    checks here are the two that are ours: it must survive a round trip through
    a JSON file and an HTTP form (so no control characters), and it must be
    bounded. Whether it is the *right* key is what `testar` is for.

    No message here quotes the value, unlike `_digitos`: these are the fields
    that end up in a log line when validation fails at read time (`aplicar`),
    and that log is capped, rotated and shipped (§7).
    """
    def validar(valor: str, ambiente: str) -> str:
        txt = valor.strip()
        if any(ch in txt for ch in "\r\n\t"):
            raise PerfilInvalido(
                f"{o_que} não pode conter quebras de linha. Cole só o valor, "
                "sem espaços em volta.")
        if len(txt) > maximo:
            raise PerfilInvalido(
                f"{o_que} deve ter no máximo {maximo} caracteres.")
        return txt
    return validar


def _lista(opcoes: tuple[tuple[str, str], ...], o_que: str
           ) -> Callable[[str, str], str]:
    """Zero or more codes, comma-joined, each one known.

    Empty is legitimate and means "this deployment has no such feed" — a
    self-hosted tenant may have no VendPago at all. It used to mean something
    worse: the ingest cycle authenticated before checking, so an empty list
    logged into the ERP portal every 30 seconds and polled nothing.
    `Runner.ingest_cycle` returns before `ensure_authenticated` now, and this
    accepts empty because that is a real configuration.
    """
    validos = {codigo for codigo, _ in opcoes}

    def validar(valor: str, ambiente: str) -> str:
        pedidos = [p.strip() for p in valor.split(",") if p.strip()]
        desconhecidos = [p for p in pedidos if p not in validos]
        if desconhecidos:
            raise PerfilInvalido(
                f"{o_que}: {', '.join(desconhecidos)} não é uma opção. "
                "Escolha entre " + ", ".join(sorted(validos)) + ".")
        # Deduplicated and ordered by the option list, so the marker does not
        # depend on the order checkboxes happened to be posted in — which is
        # what `Runner.perfil_changed` compares to decide on a restart.
        return ",".join(c for c, _ in opcoes if c in pedidos)
    return validar


def _template(campos: set[str], o_que: str) -> Callable[[str, str], str]:
    def validar(valor: str, ambiente: str) -> str:
        texto = valor.strip()
        if not texto:
            raise PerfilInvalido(f"{o_que} não pode ficar em branco: esse "
                                 "texto é impresso em todas as notas.")
        try:
            return parse_descricao(texto, campos, ambiente, o_que)
        except ValueError as exc:
            raise PerfilInvalido(str(exc)) from exc
    return validar


# The three regimes of apuração for an optante ME/EPP. Codes and wording are
# the Portal Nacional's own; the tenant's accountant picks one. Rejection E0166
# is what an absent value earns, so there is no "unset" option here.
OPCOES_REG_AP_TRIB_SN = (
    ("1", "Tributos federais e municipal (ISSQN) apurados pelo Simples Nacional"),
    ("2", "Tributos federais pelo Simples Nacional e ISSQN por fora dele"),
    ("3", "Tributos federais e municipal apurados por fora do Simples Nacional"),
)


CAMPOS_FISCAL: tuple[Campo, ...] = (
    Campo(
        nome="cod_trib_nacional",
        env="WASHFISCAL_COD_TRIB_NACIONAL",
        rotulo="Código de tributação nacional",
        ajuda="O código do serviço prestado, na tabela nacional. Seu contador "
              "informa este número; ele define como o município tributa a nota.",
        validar=_digitos(6, True, "O código de tributação nacional"),
        obrigatorio=True,
    ),
    Campo(
        nome="cod_nbs",
        env="WASHFISCAL_COD_NBS",
        rotulo="Código NBS",
        ajuda="Nomenclatura Brasileira de Serviços. Opcional — deixe em branco "
              "se o seu contador não usa.",
        validar=_digitos(9, False, "O código NBS"),
    ),
    Campo(
        nome="cod_municipio_prestacao",
        env="WASHFISCAL_COD_MUNICIPIO_PRESTACAO",
        rotulo="Município da prestação (IBGE)",
        ajuda="Onde o serviço é prestado, se for diferente do município de "
              "emissão. Em branco = o mesmo da emissão, que é o caso normal "
              "de uma lavanderia.",
        validar=_digitos(7, False, "O município da prestação"),
    ),
    Campo(
        nome="reg_ap_trib_sn",
        env="WASHFISCAL_REG_AP_TRIB_SN",
        rotulo="Regime de apuração no Simples Nacional",
        ajuda="Como seus tributos são apurados. Decisão do seu contador.",
        validar=_opcao(OPCOES_REG_AP_TRIB_SN,
                       "O regime de apuração no Simples Nacional"),
        opcoes=OPCOES_REG_AP_TRIB_SN,
        obrigatorio=True,
    ),
    Campo(
        nome="descricao_servico",
        env="WASHFISCAL_DESCRICAO_SERVICO",
        rotulo="Descrição — lavagem",
        ajuda="Texto impresso na nota de cada lavagem. A SEFIN copia este "
              "texto literalmente. Use {product}, {selection}, {paid_at} e "
              "{payer} para os dados da venda.",
        validar=_template(CAMPOS_DESCRICAO_SERVICO, "A descrição da lavagem"),
        obrigatorio=True,
    ),
    Campo(
        nome="descricao_recarga",
        env="WASHFISCAL_DESCRICAO_RECARGA",
        rotulo="Descrição — recarga",
        ajuda="Texto impresso na nota de cada recarga de carteira. Use {date} "
              "e {payer}.",
        validar=_template(CAMPOS_DESCRICAO_RECARGA, "A descrição da recarga"),
        obrigatorio=True,
    ),
)


# --- the portal group -------------------------------------------------------
#
# Nothing here is fiscal: it changes what a web page says about the company,
# never what a document declares (`Branding`, config.py). It is on the panel
# for a blunter reason than the fiscal group — left unset, every one of these
# falls back to a generic placeholder, so a franchisee who never SSHes in has a
# portal that introduces itself to their customers as nobody in particular and
# prints "Razão social não informada" on the LGPD controller line.
#
# `WASHFISCAL_LOGO_PATH` is deliberately NOT here. It is a filesystem path the
# portal opens and serves, so a form that sets it is a file-read primitive
# pointed at whatever the container can reach — the one branding value that
# stays a deployment decision.

CAMPOS_PORTAL: tuple[Campo, ...] = (
    Campo(
        nome="empresa_nome",
        env="WASHFISCAL_EMPRESA_NOME",
        rotulo="Nome fantasia",
        ajuda="Como sua lavanderia é conhecida. Aparece no portal do cliente e "
              "no recibo.",
        validar=_texto(60, True, "O nome fantasia"),
        obrigatorio=True,
    ),
    Campo(
        nome="empresa_razao",
        env="WASHFISCAL_EMPRESA_RAZAO",
        rotulo="Razão social",
        ajuda="O nome registrado da empresa. É o responsável pelos dados que "
              "aparece na página de privacidade (LGPD).",
        validar=_texto(80, True, "A razão social"),
        obrigatorio=True,
    ),
    Campo(
        nome="empresa_cidade",
        env="WASHFISCAL_EMPRESA_CIDADE",
        rotulo="Cidade/UF",
        ajuda="Por exemplo: Vitória/ES.",
        validar=_texto(40, True, "A cidade"),
        obrigatorio=True,
    ),
    Campo(
        nome="empresa_titulo",
        env="WASHFISCAL_EMPRESA_TITULO",
        rotulo="Título da aba do navegador",
        ajuda="Opcional. Em branco usa o nome fantasia — preencha quando a "
              "unidade é conhecida por algo diferente da rede.",
        validar=_texto(60, False, "O título"),
    ),
    Campo(
        nome="empresa_marca",
        env="WASHFISCAL_EMPRESA_MARCA",
        rotulo="Cabeçalho do recibo",
        ajuda="Opcional. Em branco usa o nome fantasia em maiúsculas.",
        validar=_texto(60, False, "O cabeçalho do recibo"),
    ),
    Campo(
        nome="endereco",
        env="WASHFISCAL_ENDERECO",
        rotulo="Endereço da lavanderia",
        ajuda="Impresso no recibo de atendimento. Em branco, a linha some — "
              "nada mais depende dela.",
        validar=_texto(120, False, "O endereço"),
    ),
    Campo(
        nome="whatsapp",
        env="WASHFISCAL_WHATSAPP",
        rotulo="WhatsApp de contato",
        ajuda="Só números, com DDD. Em branco, o portal deixa de oferecer "
              "qualquer link de contato e manda o cliente ao balcão.",
        validar=_telefone("O WhatsApp"),
    ),
    Campo(
        nome="avaliacao_url",
        env="WASHFISCAL_AVALIACAO_URL",
        rotulo="Link de avaliação (Google)",
        ajuda="Opcional. Em branco o botão “Avaliar no Google” não aparece.",
        validar=_url("O link de avaliação"),
    ),
    Campo(
        nome="portal_url",
        env="WASHFISCAL_PORTAL_URL",
        rotulo="Endereço público do portal",
        ajuda="O endereço que o cliente acessa — usado só para gerar o cartaz "
              "com QR code. Em branco, o cartaz não é gerado.",
        validar=_host("O endereço do portal"),
    ),
    # The portal's colours (§4.7). Data, never a stylesheet: see `tema.py`
    # for why a theme is three checked hex values and nothing more.
    Campo(
        nome="cor_primaria",
        env="WASHFISCAL_COR_PRIMARIA",
        rotulo="Cor principal (texto e botão)",
        ajuda="Opcional, no formato #rrggbb. Precisa ser escura, para o "
              "texto ser lido. Em branco usa o cinza-escuro padrão.",
        validar=_cor("cor_primaria"),
    ),
    Campo(
        nome="cor_destaque",
        env="WASHFISCAL_COR_DESTAQUE",
        rotulo="Cor de destaque (links e detalhes)",
        ajuda="Opcional, no formato #rrggbb. Em branco usa o azul padrão.",
        validar=_cor("cor_destaque"),
    ),
    Campo(
        nome="cor_fundo",
        env="WASHFISCAL_COR_FUNDO",
        rotulo="Cor de fundo da página",
        ajuda="Opcional, no formato #rrggbb. Precisa ser clara. Em branco "
              "usa o cinza-claro padrão.",
        validar=_cor("cor_fundo"),
    ),
)


# --- the credentials group ---------------------------------------------------
#
# The keys this deployment reaches other people's systems with. They are on the
# panel for the reason the rest are: onboarding a franchisee currently means
# somebody with a shell typing their VendPago password into a `.env`, which is
# both a support call and the worst possible way to move a credential between
# two people.
#
# What is NOT here, and cannot be:
#
# - `WASHFISCAL_PFX_PASSWORD` — the password this install stores its A1 under.
#   Changing it without re-encrypting the certificate does not fail: the daemon
#   keeps signing with the key it already loaded and stops being able to load it
#   on the next restart. The certificate page owns that value.
# - `WASHFISCAL_SERPRO_BASE_URL` — a URL the program authenticates against with
#   the tenant's SERPRO secret. A form that sets it is a credential-exfiltration
#   primitive, which is the same reason `LOGO_PATH` is not in the portal group.
# - The admin login itself (§4.9): a page whose own password it can change is a
#   page a stolen session takes permanently.

OPCOES_PORTAIS = (
    ("vendtef", "VendTEF (cartão)"),
    ("payblu", "PayBlu (Pix e carteira)"),
)


CAMPOS_CREDENCIAIS: tuple[Campo, ...] = (
    Campo(
        nome="vendpago_username",
        env="WASHFISCAL_VENDPAGO_USERNAME",
        rotulo="Usuário VendPago (ERP)",
        ajuda="O mesmo login que você usa no portal da VendPago.",
        validar=_texto(120, False, "O usuário VendPago"),
    ),
    Campo(
        nome="vendpago_password",
        env="WASHFISCAL_VENDPAGO_PASSWORD",
        rotulo="Senha VendPago",
        ajuda="Guardada nesta instalação para poder ler seus relatórios de "
              "venda. Nunca é mostrada de volta nesta página.",
        validar=_opaco(200, "A senha VendPago"),
        segredo=True,
    ),
    Campo(
        nome="banco",
        env="WASHFISCAL_BANCO",
        rotulo="Banco (identificador da sua operação)",
        ajuda="O código da sua operação dentro da VendPago — algo como "
              "op_sua_lavanderia. Vem do endereço do portal quando você entra.",
        validar=_texto(120, False, "O banco"),
    ),
    Campo(
        nome="unidade_nome",
        env="WASHFISCAL_UNIDADE_NOME",
        rotulo="Nome da loja na VendPago",
        ajuda="Só para exibição: é como a sua lavanderia aparece na VendPago. "
              "Preenchido junto com a loja escolhida.",
        validar=_texto(120, False, "O nome da loja"),
    ),
    Campo(
        nome="oid",
        env="WASHFISCAL_OID",
        rotulo="Código da loja na VendPago",
        ajuda="Preenchido automaticamente quando você escolhe a loja acima. "
              "Junto com o identificador, é o que diz a este sistema de qual "
              "lavanderia ler as vendas.",
        validar=_id_numerico(12, "O código da loja"),
    ),
    Campo(
        nome="serpro_key",
        env="WASHFISCAL_SERPRO_KEY",
        rotulo="Consumer Key (SERPRO Consulta CPF)",
        ajuda="Opcional e cobrado por consulta. Sem ele, toda nota sai sem "
              "tomador informado — que é o padrão e é correto.",
        validar=_opaco(200, "A chave do SERPRO"),
        segredo=True,
    ),
    Campo(
        nome="serpro_secret",
        env="WASHFISCAL_SERPRO_SECRET",
        rotulo="Consumer Secret (SERPRO)",
        ajuda="O par da chave acima.",
        validar=_opaco(200, "O segredo do SERPRO"),
        segredo=True,
    ),
)


@dataclass(frozen=True)
class Grupo:
    """One marker file and the fields it holds.

    The four properties §4.4c established for the alíquota hold for every
    group, and none is negotiable:

    - **One file in the data dir, never `.env` and never the database.** §4.9
      forbids the admin surface touching either, and `.env` is where
      `EMIT_SINCE` lives.
    - **The marker wins over the environment when present**, because it is the
      operator's most recent statement and the env var is the install-time
      default nobody may have revisited. Every value goes through the same
      `validar` the environment goes through, so no value exists that the page
      accepts and the next boot rejects.
    - **An unreadable marker falls back to the environment and says so
      loudly.** A corrupt file must not stop a process holding a perfectly good
      configuration, but the environment's values are then not what the
      operator last chose, and silence there would mean the deployment running
      on the old values while the page that changed them looked like it worked.
    - **Whoever read it at startup has to notice.** For the fiscal group that
      is `Runner.perfil_changed` restarting the daemon; for the portal group it
      is the portal reloading its `Branding`.
    """

    nome: str
    marker: str
    campos: tuple[Campo, ...]
    # Named in the log line when a value has to be ignored. Worth a field of
    # its own: "the notas may not carry what you set" and "the portal may not
    # show what you set" are the two things an operator does about it, and one
    # message covering both would be the useful half of neither.
    consequencia: str
    # Written 0600, and logged by field name only — never by value.
    sensivel: bool = False

    @property
    def por_nome(self) -> dict[str, Campo]:
        return {c.nome: c for c in self.campos}

    def validar(self, nome: str, valor: str, ambiente: str) -> str:
        """One field, normalised — or `PerfilInvalido` with a readable message.

        Split from `gravar` so a bad value is refused *before* the operator's
        authenticator code is spent (§4.4c makes the same split for the same
        reason: codes are single-use, so validating after the claim makes a
        typo cost a fresh code off the phone).
        """
        campo = self.por_nome.get(nome)
        if campo is None:
            # Not a user-facing message: reaching it means a caller invented a
            # field name, which is a bug rather than a typo in a form.
            raise PerfilInvalido(f"unknown {self.nome} field {nome!r}")
        return campo.validar(valor, ambiente)

    def validar_todos(self, valores: dict[str, str],
                      ambiente: str) -> dict[str, str]:
        """Every field at once, refusing on the first problem.

        All-or-nothing on purpose. A partial save would leave the deployment
        running on some values the operator just chose and some they did not,
        which is the one state the preview cannot show them.
        """
        return {nome: self.validar(nome, valor, ambiente)
                for nome, valor in valores.items()}

    def ler(self, data_dir: Path) -> dict[str, str]:
        """The stored values, or `{}` to use the environment throughout.

        Never raises, and never returns half a profile: a file we cannot parse
        is reported loudly and treated as absent, because a process holding a
        good environment configuration must keep running. What it must not do
        is pass silently — the environment's values are then not the ones the
        operator last confirmed.
        """
        path = data_dir / self.marker
        try:
            from . import segredo
            raw = segredo.ler_texto(path)   # plaintext, or sealed on Windows
        except FileNotFoundError:
            return {}                    # absent is the ordinary case
        except OSError:
            self._log_fallback(path)
            return {}
        try:
            data = json.loads(raw)
            campos = data["campos"]
            conhecidos = self.por_nome
            return {nome: str(campos[nome])
                    for nome in campos if nome in conhecidos}
        except Exception:
            self._log_fallback(path)
            return {}

    def _log_fallback(self, path: Path) -> None:
        log.error("Could not read %s — falling back to the environment for "
                  "every %s field. %s", path, self.nome, self.consequencia,
                  exc_info=True)

    def aplicar(self, data_dir: Path, ambiente: str) -> dict[str, str]:
        """The stored values, re-validated on the way out.

        Validation runs again at read time rather than being trusted from the
        write, because the file sits on disk between the two and what reads it
        is what the deployment runs on. A value that no longer validates is
        dropped to the environment's — individually, with a log line naming it
        — on the same reasoning as an unreadable file: one bad field must not
        cost the deployment all the others.
        """
        out: dict[str, str] = {}
        for nome, valor in self.ler(data_dir).items():
            try:
                out[nome] = self.validar(nome, valor, ambiente)
            except PerfilInvalido as exc:
                log.error("Ignoring stored %s: %s — using the environment's "
                          "value instead.", nome, exc)
        return out

    def estado(self, data_dir: Path) -> dict:
        """What is stored and when it was confirmed — for the page and
        `status`.

        **`campos` holds the values, including secrets.** On a `sensivel`
        group this is the one function that hands them back, so a caller that
        prints or serialises what it returns is a caller that publishes them:
        `Runner.perfil_health` takes the *keys* only, deliberately. Anything
        that wants "is it set" should ask for that and not for this.
        """
        path = data_dir / self.marker
        try:
            from . import segredo
            data = json.loads(segredo.ler_texto(path))
        except Exception:
            return {"campos": {}, "confirmado_em": None, "confirmado_por": None}
        campos = data.get("campos", {})
        conhecidos = self.por_nome
        return {
            "campos": {n: str(v) for n, v in campos.items() if n in conhecidos},
            "confirmado_em": data.get("confirmado_em"),
            "confirmado_por": data.get("confirmado_por"),
        }

    def gravar(self, data_dir: Path, valores: dict[str, str], quem: str,
               ambiente: str) -> dict[str, str]:
        """Validate and store. Returns the normalised values.

        Atomic replace, so no reader ever sees half a profile: this file is
        read on every start, including the restart a daemon performs seconds
        after the fiscal group changes, and a torn write would be a deployment
        that falls back to the environment with a confirmed setting silently
        discarded.
        """
        normalizado = self.validar_todos(valores, ambiente)
        payload = json.dumps(
            {
                "campos": normalizado,
                "confirmado_em": datetime.now(timezone.utc).replace(
                    microsecond=0).isoformat(),
                "confirmado_por": quem,
            },
            ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        path = data_dir / self.marker
        if self.sensivel:
            # Protected before it is filled and before the rename, so the file
            # is never briefly readable under its final name; sealed with
            # DPAPI on Windows (`segredo.py`).
            from . import segredo
            segredo.gravar_texto(path, payload, cifrar=True)
        else:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, path)
        if self.sensivel:
            # Names and whether each is now set — never values. A log line is
            # the one place a credential would end up somewhere nobody thinks
            # of it as a credential (§7 caps and ships that file).
            resumo = ", ".join(
                f"{n}={'definido' if v else 'vazio'}"
                for n, v in sorted(normalizado.items()))
        else:
            resumo = ", ".join(f"{n}={v!r}"
                               for n, v in sorted(normalizado.items()))
        log.info("Configuração (%s) confirmada por %s: %s", self.nome, quem,
                 resumo)
        return normalizado

    def stamp(self, data_dir: Path) -> tuple[int, int] | None:
        """(mtime_ns, size) of the marker, for a reader deciding whether to
        reload. `None` when there is no file — which is a state, not an error,
        and one a caller must be able to tell apart from a changed one."""
        try:
            st = (data_dir / self.marker).stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)


FISCAL = Grupo(
    nome="fiscal", marker=PERFIL_MARKER, campos=CAMPOS_FISCAL,
    consequencia="The notas may not carry the values last set on the admin "
                 "page.")

PORTAL = Grupo(
    nome="portal", marker=PORTAL_MARKER, campos=CAMPOS_PORTAL,
    consequencia="The client portal may not show the company details last set "
                 "on the admin page.")

CREDENCIAIS = Grupo(
    nome="credenciais", marker=CREDENCIAIS_MARKER, campos=CAMPOS_CREDENCIAIS,
    consequencia="Ingestion, reconciliation or CPF lookup may be using "
                 "credentials other than the ones last set on the admin page.",
    sensivel=True)

# `/configuracao` posts FISCAL and PORTAL together; CREDENCIAIS has its own page
# and is not in this tuple, because a form that carries a password must not be
# the same form somebody opens to fix a typo in their street address.
GRUPOS = (FISCAL, PORTAL)
TODOS_OS_GRUPOS = (FISCAL, PORTAL, CREDENCIAIS)
