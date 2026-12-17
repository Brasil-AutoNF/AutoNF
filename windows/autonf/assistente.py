"""The setup wizard (spec §5): console, Portuguese, one question at a time.

**Nothing is written to the installation until the confirmation** (§5.5).
Every step before it only *reads*: the A1 is opened in memory, the Receita's
public base and SEFIN are consulted, VendPago is logged into. The few things
those reads need on disk (the A1 for SEFIN's mTLS, `washfiscal`'s Config)
live in a private temporary folder that is deleted on the way out, whether the
wizard finished or was abandoned. Abandoning it leaves no half-installed
tenant.

Every fiscal value is a **proposal he confirms**, never a fact we assert
(onboarding §5.3): what the Receita says, what his own nota says. The
alíquota is never confirmed here (CONTRACT §4.4d, importar rule 5): the
panel's alíquota page does that, and starts the 90-day clock.

The steps are methods on `Assistente`, with the console behind `Console`, so
each can be tested with scripted answers and fake ERP/SEFIN clients.
"""

from __future__ import annotations

import getpass
import html
import os
import re
import secrets
import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from . import acl, cnpj as cnpj_mod, instalacao, locais

VERMELHO = "\033[31m"
NEGRITO = "\033[1m"
NORMAL = "\033[0m"


class Abortar(Exception):
    """Stop the wizard. The message is for him, in his words."""


class JanelaFechada(Abortar):
    """The window was closed: there is nobody left to ask anything."""


class InstalacaoExistente(Abortar):
    """A configured installation is already here. Never offer to remove the
    program from this stop (plano-0.1.5 §1.4)."""


RETOMAR = ("Para terminar depois, abra Iniciar > AutoNF > "
           "Assistente de instalação.")


class Voltar(Exception):
    """He asked to go back one step (plano-0.1.5 §1.3). Raised by a console
    question; `Assistente.rodar` re-runs the step before. Nothing has been
    written by then (§5.5), so going back never has anything to undo."""


VOLTAR = "<"


# --- the console ------------------------------------------------------------

class Console:
    """Real terminal. Tests replace it with `Roteiro`.

    `pode_voltar` is set by `Assistente.rodar`: true on every step after the
    first. Typing `<` then goes back one step; typing `?` on a question that
    has an explanation prints it (`washfiscal.explicacoes`).
    """
    pode_voltar = False

    def mostrar(self, texto: str = "") -> None:
        print(texto)

    def tabela(self, linhas: list[tuple[str, str]]) -> None:
        largura = max((len(k) for k, _ in linhas), default=0)
        self.mostrar("\n".join(f"  {k.ljust(largura)}  {v}" for k, v in linhas)
                     + "\n")

    def _ler(self, prompt: str, explicacao: str = "") -> str:
        while True:
            r = input(prompt).strip()
            if r == VOLTAR and self.pode_voltar:
                raise Voltar()
            if r == "?" and explicacao:
                self.mostrar("\n" + explicacao + "\n")
                continue
            return r

    def perguntar(self, rotulo: str, padrao: str = "",
                  explicacao: str = "") -> str:
        sufixo = f" [{padrao}]" if padrao else ""
        dica = " (? explica)" if explicacao else ""
        resposta = self._ler(f"{rotulo}{dica}{sufixo}: ", explicacao)
        return resposta or padrao

    def senha(self, rotulo: str) -> str:
        return getpass.getpass(f"{rotulo}: ")

    def confirmar(self, pergunta: str, padrao: bool = False) -> bool:
        opcoes = "S/n" if padrao else "s/N"
        while True:
            r = self._ler(f"{pergunta} [{opcoes}]: ").casefold()
            if not r:
                return padrao
            if r in ("s", "sim"):
                return True
            if r in ("n", "nao", "não"):
                return False

    def escolher(self, rotulo: str, opcoes: list[str],
                 padrao: int | None = None, explicacao: str = "") -> int:
        for i, o in enumerate(opcoes, 1):
            print(f"  {i}. {o}")
        sufixo = f" [{padrao + 1}]" if padrao is not None else ""
        dica = " (? explica)" if explicacao else ""
        while True:
            r = self._ler(f"{rotulo}{dica} (1-{len(opcoes)}){sufixo}: ",
                          explicacao)
            if not r and padrao is not None:
                return padrao
            if r.isdigit() and 1 <= int(r) <= len(opcoes):
                return int(r) - 1

    def qr(self, uri: str) -> None:
        import io
        import segno
        buf = io.StringIO()
        segno.make(uri, error="m").terminal(out=buf, compact=True)
        self.mostrar(buf.getvalue())

    def arquivo(self, rotulo: str,
                tipos: tuple[str, str] = ("Certificado A1", "*.pfx *.p12")
                ) -> Path:
        """A file picker when there is a desktop, a typed path otherwise."""
        try:
            import tkinter
            from tkinter import filedialog
            raiz = tkinter.Tk()
            raiz.withdraw()
            raiz.attributes("-topmost", True)
            escolhido = filedialog.askopenfilename(
                title=rotulo,
                filetypes=[tipos, ("Todos", "*.*")])
            raiz.destroy()
            if escolhido:
                return Path(escolhido)
        except Exception:
            pass
        return Path(self.perguntar(rotulo).strip('"'))


# --- what the wizard collects -------------------------------------------------

@dataclass
class Plano:
    pfx: bytes = b""
    pfx_senha: str = ""
    titular: str = ""
    cnpj: str = ""
    validade: str = ""
    empresa: cnpj_mod.Empresa | None = None
    timezone: str = "America/Sao_Paulo"
    chave: str = ""
    nota_resumo: str = ""
    nota_serie: str = ""
    fiscal: dict[str, str] = field(default_factory=dict)
    aliquota: str = ""
    erp: str = "vendpago"
    erp_usuario: str = ""
    erp_senha: str = ""
    banco: str = ""
    oid: str = ""
    unidade_nome: str = ""
    leitura: str = ""
    serie: str = "1"
    portal: dict[str, str] = field(default_factory=dict)
    logo: bytes = b""
    termo_aceito: bool = False
    usuario: str = ""
    senha_hash: str = ""
    totp: str = ""


PASSOS = ("certificado", "empresa", "regras", "erp", "serie", "portal",
          "termo", "login")

# What the review screen offers to correct, and what each one re-asks. A new
# certificate can be another CNPJ, so the company, the rules read from its
# nota and the série chosen against that nota are all asked again.
CORRIGIVEIS = (("certificado", "certificado e empresa"),
               ("regras", "regras fiscais e alíquota"),
               ("erp", "loja VendPago"),
               ("serie", "série das notas"),
               ("portal", "página do cliente, cores e logotipo"),
               ("termo", "termo"),
               ("login", "login e autenticador"))
DEPENDENTES = {
    "certificado": ("certificado", "empresa", "regras", "serie"),
    "regras": ("regras", "serie"),
}


def _so_texto(fragmento_html: str) -> str:
    """The termo is HTML (it is a panel page); the console gets its words."""
    t = re.sub(r"<(h2|h3)>", "\n\n", fragmento_html)
    t = re.sub(r"</?(p|li|ul|ol|h2|h3)[^>]*>", "\n", t)
    t = re.sub(r"<[^>]+>", "", t)
    t = html.unescape(t)
    return re.sub(r"\n{3,}", "\n\n", t).strip()


def _amostra(t) -> str:
    """The theme as a line of coloured text, for a console that speaks VT
    sequences (Windows 10 and later): the button, a link, and text on the
    page. The real preview is the portal itself once installed."""
    from washfiscal import tema

    def fundo(h: str) -> str:
        r, g, b = tema.ler(h)
        return f"\033[48;2;{r};{g};{b}m"

    def frente(h: str) -> str:
        r, g, b = tema.ler(h)
        return f"\033[38;2;{r};{g};{b}m"
    c = t.cores()
    return (f"{fundo(c['--cor-primaria'])}{frente('#ffffff')} Consultar {NORMAL} "
            f"{fundo('#ffffff')}{frente(c['--cor-link'])} Ver nota fiscal {NORMAL} "
            f"{fundo(c['--cor-fundo'])}{frente(c['--cor-primaria'])} texto da "
            f"página {NORMAL}")


def _explicacao(nome: str) -> str:
    """The engine's text for a field's "?", or nothing if it has none."""
    try:
        from washfiscal import explicacoes
    except ImportError:          # an engine older than 2026.12.7
        return ""
    return explicacoes.texto(nome) if explicacoes.de(nome) else ""


# The values the engine really fills in (washfiscal core/emission.py): the
# payment brand, an empty selection, the ISO date, no payer when anonymous.
_AMOSTRA = {"product": "Pix", "selection": "", "paid_at": "2026-12-07",
            "payer": "", "date": "2026-12-07"}


def _exemplo(modelo: str) -> str:
    """A description template with made-up sale data, for him to see."""
    class _Vazio(dict):
        def __missing__(self, k):
            return ""
    try:
        return modelo.format_map(_Vazio(_AMOSTRA))
    except (ValueError, IndexError):
        return modelo


def _brl(cents: int) -> str:
    inteiro, c = divmod(abs(cents), 100)
    return f"R$ {inteiro:,}".replace(",", ".") + f",{c:02d}"


class Assistente:
    def __init__(self, console: Console | None = None, *,
                 consultar_cnpj=cnpj_mod.consultar, sefin=None,
                 cliente_erp=None, hoje: date | None = None,
                 instalar_servico=None, desinstalador: Path | None = None,
                 servico_existe=None):
        self.c = console or Console()
        self.p = Plano()
        self._consultar_cnpj = consultar_cnpj
        self._sefin = sefin                 # tests: a fake SEFIN client
        self._cliente_erp = cliente_erp     # tests: (cfg) -> fake ERP client
        self._hoje = hoje or date.today()
        self._instalar_servico = instalar_servico
        # Where Windows' uninstaller is (`desinstalacao.localizar`); None
        # where there is none (development, tests): removal is not offered.
        self._desinstalador = desinstalador
        self._servico_existe = servico_existe or (lambda: False)
        # Set when he chose to remove the program. The caller runs the
        # uninstaller once its window is gone (`desinstalacao.iniciar`).
        self.remover = False
        self._tmp: Path | None = None
        self._pfx_gravado: bytes = b""
        self._env_antes: dict[str, str] | None = None

    # -- staging: a washfiscal Config that lives in a temp folder -------------

    def _cfg(self, **extra: str):
        """A `washfiscal` Config over a private temporary folder.

        Built from scratch each time, from the plan so far, so a step never
        reads a value an earlier step did not establish.
        """
        from washfiscal.config import Config
        from washfiscal import segredo
        if self._tmp is None:
            # mkdtemp is 0700 on POSIX already; on Windows the folder would
            # inherit the user's TEMP ACL, so it gets the private one.
            self._tmp = Path(tempfile.mkdtemp(prefix="autonf-assistente-"))
            if os.name == "nt":
                segredo.restringir(self._tmp)
            self._env_antes = dict(os.environ)
        pfx = self._tmp / "a1.pfx"
        if self.p.pfx and self._pfx_gravado != self.p.pfx:
            # Compared with what was staged, not with the file: going back
            # to step 1 and picking another A1 must replace the staged one.
            segredo.gravar(pfx, self.p.pfx)
            self._pfx_gravado = self.p.pfx
        env = {
            "WASHFISCAL_DATA_DIR": str(self._tmp / "dados"),
            "WASHFISCAL_LOG_DIR": "",
            "WASHFISCAL_PFX_PATH": str(pfx),
            "WASHFISCAL_PFX_PASSWORD": self.p.pfx_senha or "x",
            "WASHFISCAL_CNPJ": self.p.cnpj or "00000000000000",
            "WASHFISCAL_COD_MUNICIPIO": (self.p.empresa.cod_municipio
                                         if self.p.empresa else "0000000"),
            "WASHFISCAL_COD_TRIB_NACIONAL": self.p.fiscal.get(
                "cod_trib_nacional", "141001"),
            "WASHFISCAL_AMBIENTE": "homologacao",
            "WASHFISCAL_ERP": self.p.erp,
            "WASHFISCAL_PORTALS": "vendtef,payblu",
            "WASHFISCAL_VENDPAGO_USERNAME": self.p.erp_usuario,
            "WASHFISCAL_VENDPAGO_PASSWORD": self.p.erp_senha,
            "WASHFISCAL_BANCO": self.p.banco,
            "WASHFISCAL_OID": self.p.oid,
            "WASHFISCAL_TIMEZONE": self.p.timezone,
            "WASHFISCAL_HTTP_TIMEOUT": "90",
        }
        env.update(extra)
        for k in [k for k in os.environ if k.startswith("WASHFISCAL_")]:
            del os.environ[k]
        os.environ.update(env)
        return Config.from_env(dotenv=self._tmp / "nao-existe.env")

    def _limpar(self) -> None:
        if self._env_antes is not None:
            os.environ.clear()
            os.environ.update(self._env_antes)
        if self._tmp is not None:
            shutil.rmtree(self._tmp, ignore_errors=True)
            self._tmp = None
            self._pfx_gravado = b""

    # -- the steps -------------------------------------------------------------

    def boas_vindas(self) -> None:
        self.c.mostrar(f"{NEGRITO}AutoNF: instalação{NORMAL}\n")
        self.c.mostrar(
            "Este assistente prepara o sistema que emite as notas fiscais de "
            "serviço (NFS-e) das vendas da sua lavanderia.\n\n"
            "Tenha em mãos:\n"
            "  - o certificado digital A1 da empresa, como ARQUIVO (.pfx ou .p12),"
            " e a senha dele;\n"
            "  - o usuário e a senha da VendPago;\n"
            "  - a chave de acesso (50 caracteres) de uma nota que você já emitiu "
            "pelo Emissor Nacional (nfse.gov.br);\n"
            "  - se quiser (recomendado), um aplicativo autenticador no celular "
            "(Google Authenticator, Microsoft Authenticator...).\n\n"
            "Deixe este computador LIGADO até o fim do dia, todos os dias. "
            "As recargas de carteira só podem ser lidas no próprio dia: as "
            "feitas com o computador desligado ficam sem nota e precisam ser "
            "emitidas à mão (o ícone do AutoNF avisa quando isso acontece). "
            "Lavagens de até 7 dias são recuperadas quando ele volta, mas "
            "nenhuma vira nota antes de você conferir no painel (Vendas "
            "retidas) se emitiu alguma à mão enquanto ele estava desligado. "
            "Vendas de outro mês nunca são emitidas pelo sistema: emita-as à "
            "mão com a competência certa.\n\n"
            "Nada é gravado até você confirmar no final. O sistema começa em "
            "HOMOLOGAÇÃO: ele lê as vendas e mostra as notas que emitiria, mas "
            "não emite nenhuma nota de verdade.\n")

    def certificado(self) -> None:
        from washfiscal.admin import certificado as cert_mod
        self.c.mostrar(f"{NEGRITO}1. Certificado digital{NORMAL}")
        self.c.mostrar(
            "Só funciona o certificado A1, em arquivo. Um A3 (cartão ou token) "
            "não funciona aqui: a chave dele não sai do dispositivo, e este "
            "sistema precisa dela para assinar as notas sozinho.\n"
            "Se o A1 está só instalado no Windows e você não tem o arquivo, "
            "peça à certificadora o arquivo .pfx: ela sempre o entrega.")
        while True:
            caminho = self.c.arquivo("Arquivo do certificado (.pfx/.p12)")
            try:
                bruto = caminho.read_bytes()
            except OSError as exc:
                self.c.mostrar(f"Não consegui ler {caminho}: {exc}")
                continue
            senha = self.c.senha("Senha do certificado")
            try:
                info = cert_mod.inspect(bruto, senha)
            except cert_mod.CertificadoInvalido as exc:
                self.c.mostrar(str(exc))
                continue
            if info.days_left < 0:
                raise Abortar(f"Este certificado venceu em "
                              f"{info.expires.date():%d/%m/%Y}. Renove-o com a "
                              "certificadora e rode o assistente de novo.")
            if not info.cnpj:
                raise Abortar(
                    "Este certificado não é um e-CNPJ (não encontrei o CNPJ "
                    "nele). As notas saem em nome da empresa, então o "
                    "certificado tem de ser o da empresa.")
            self.p.pfx, self.p.pfx_senha = bruto, senha
            self.p.titular, self.p.cnpj = info.titular, info.cnpj
            self.p.validade = f"{info.expires.date():%d/%m/%Y}"
            self.c.tabela([("Titular", info.titular), ("CNPJ", info.cnpj),
                           ("Válido até", f"{self.p.validade} "
                                          f"({info.days_left} dias)")])
            if info.days_left < 30:
                self.c.mostrar(f"{VERMELHO}Atenção: vence em {info.days_left} "
                               f"dias. Sem certificado válido nenhuma nota é "
                               f"emitida.{NORMAL}")
            return

    def empresa(self) -> None:
        self.c.mostrar(f"{NEGRITO}2. A empresa{NORMAL}")
        try:
            e = self._consultar_cnpj(self.p.cnpj)
        except cnpj_mod.ConsultaFalhou as exc:
            raise Abortar(
                "Não consegui consultar o CNPJ na base pública da Receita "
                f"agora ({exc}). Verifique a internet e tente de novo em "
                "alguns minutos.")
        self.c.mostrar("É isto que a base pública da Receita diz sobre o CNPJ "
                       "do certificado:")
        self.c.tabela([
            ("Razão social", e.razao_social),
            ("Nome fantasia", e.nome_fantasia or "-"),
            ("Município", f"{e.municipio}/{e.uf} (IBGE {e.cod_municipio})"),
            ("Endereço", e.endereco or "-"),
            ("Simples Nacional", {True: "optante", False: "NÃO optante",
                                  None: "não informado"}[e.simples]),
        ])
        if e.uf in cnpj_mod.FUSO_DIFERENTE:
            raise Abortar(
                f"Sua empresa fica em {e.uf}, num fuso horário diferente do de "
                "Brasília. Este sistema ainda marca a data das notas pelo "
                "horário de Brasília, e uma venda perto da meia-noite poderia "
                "cair no dia errado. Isso ainda não foi decidido para o seu "
                "estado: fale com quem lhe passou o sistema antes de instalar.")
        if e.simples is False:
            raise Abortar(
                "A Receita diz que esta empresa não é optante do Simples "
                "Nacional. As notas deste sistema são montadas para ME/EPP do "
                "Simples; para outro regime elas sairiam erradas. Fale com o "
                "seu contador e com quem lhe passou o sistema.")
        if not self.c.confirmar("Estes dados são da sua empresa?", True):
            raise Abortar("Confira o certificado escolhido: os dados acima vêm "
                          "do CNPJ que está nele.")
        self.p.empresa = e

    def regras(self) -> None:
        """Rules from a nota he issued, which also answers whether his
        município is on SEFIN Nacional at all: SEFIN Nacional can only return
        a nota for his CNPJ if his município issues through it."""
        from washfiscal import perfil
        from washfiscal.admin import importar
        from washfiscal.config import parse_aliquota
        self.c.mostrar(f"{NEGRITO}3. Regras fiscais, a partir de uma nota sua{NORMAL}")
        self.c.mostrar(
            "Cole a chave de acesso (50 caracteres) de uma nota de serviço que você "
            "já emitiu pelo Emissor Nacional para a lavanderia. O sistema lê "
            "nela o código do serviço e o regime, usando o seu certificado.\n"
            "Se o seu município não emite pelo Emissor Nacional, a consulta não "
            "encontra nada e este sistema não serve para você: melhor saber "
            "agora.")
        while True:
            chave = self.c.perguntar("Chave de acesso")
            cfg = self._cfg()
            try:
                proposta = importar.importar(cfg, chave, sefin=self._sefin)
                break
            except importar.ImportError_ as exc:
                msg = str(exc)
                if "outro CNPJ" in msg or "município" in msg:
                    raise Abortar(msg + " Nada foi gravado.")
                self.c.mostrar(msg)
                if not self.c.confirmar("Tentar outra chave?", True):
                    raise Abortar(
                        "Sem uma nota sua emitida pelo Emissor Nacional não dá "
                        "para saber as suas regras fiscais nem se o seu "
                        "município emite por ele. Nada foi gravado.")
        self.p.chave = proposta.chave
        self.p.nota_resumo = proposta.resumo()
        self.p.nota_serie = proposta.serie
        valores: dict[str, str] = {}
        for campo in perfil.FISCAL.campos:
            # Only the allowlist the import reads (importar rule 2); the
            # descrições are templates and never come from a nota.
            if campo.nome not in dict(importar.CAMPOS):
                continue
            atual = proposta.campos.get(campo.nome, "")
            if campo.opcoes:
                valores[campo.nome] = self._opcao(campo, atual,
                                                  proposta.resumo())
                continue
            self.c.mostrar(
                f"{campo.rotulo}\n\n{proposta.resumo()} diz: "
                f"{atual or '(não veio na nota)'}\n{campo.ajuda}")
            while True:
                valor = self.c.perguntar("Confirme ou corrija", atual,
                                         explicacao=_explicacao(campo.nome))
                try:
                    valores[campo.nome] = perfil.FISCAL.validar(
                        campo.nome, valor, "homologacao")
                    break
                except perfil.PerfilInvalido as exc:
                    self.c.mostrar(f"{VERMELHO}{exc}{NORMAL}")
        # The descrições are never copied from his nota (importar rule: a nota
        # carries one rendered instance, and a template copied from it would
        # freeze that date onto every future nota). The proposal is
        # washfiscal's own default wording, which he confirms or rewrites.
        padrao = self._cfg()
        for nome, sugestao in (("descricao_servico", padrao.descricao_servico),
                               ("descricao_recarga", padrao.descricao_recarga)):
            campo = perfil.FISCAL.por_nome[nome]
            self.c.mostrar(
                f"{campo.rotulo}\n\nO texto que vai na descrição de cada nota. "
                "Os campos entre chaves são preenchidos pelo sistema: "
                "{product} a forma de pagamento (Pix, cartão), {paid_at} a "
                "data da venda, {date} a data da recarga.\n\nCom o texto sugerido, uma nota sai "
                f"assim: {_exemplo(sugestao)}")
            while True:
                valor = self.c.perguntar("Confirme ou corrija", sugestao,
                                         explicacao=_explicacao(nome))
                try:
                    valores[nome] = perfil.FISCAL.validar(nome, valor,
                                                          "homologacao")
                    break
                except perfil.PerfilInvalido as exc:
                    self.c.mostrar(f"{VERMELHO}{exc}{NORMAL}")
            if valores[nome] != sugestao:
                self.c.mostrar(f"Vai sair assim: {_exemplo(valores[nome])}")
        if "cod_trib_nacional" not in valores or not valores["cod_trib_nacional"]:
            raise Abortar("Sem o código de tributação nacional nenhuma nota "
                          "pode ser montada.")
        # E0160 (2026-11-26): SEFIN rejects a DPS whose Simples situation
        # disagrees with its registry. Show any disagreement now.
        if self.p.empresa and self.p.empresa.simples is None:
            self.c.mostrar(
                f"{VERMELHO}A base pública não informou se a empresa é do "
                f"Simples Nacional. As notas deste sistema declaram ME/EPP "
                f"optante; confirme isso com o seu contador.{NORMAL}")
        self.p.fiscal = valores

        self.c.mostrar(f"Alíquota do Simples\n\n{proposta.resumo()} diz: "
                       f"{proposta.aliquota or '(não veio)'}%")
        if proposta.aliquota_zero:
            self.c.mostrar(
                f"{VERMELHO}  A sua nota diz 0,00%: isso declara o serviço como "
                f"não tributado. Não use esse valor sem falar com o seu "
                f"contador.{NORMAL}")
        sugestao = "" if proposta.aliquota_zero else proposta.aliquota
        while True:
            bruto = self.c.perguntar(
                "Alíquota atual do Simples, em % (a do seu contador)", sugestao,
                explicacao=_explicacao("aliquota_sn"))
            try:
                self.p.aliquota = parse_aliquota(bruto, "a alíquota")
                break
            except SystemExit as exc:
                self.c.mostrar(f"  {exc}")
        self.c.mostrar(
            "  Ela fica só como ponto de partida: a confirmação de verdade é na "
            "página Alíquota do painel, que vale por 90 dias.\n")

    def _opcao(self, campo, atual: str, de_onde: str) -> str:
        """A field with fixed options, asked as a list (plano-0.1.5 §1.1).

        Full sentences, never bare numbers. What his nota says is preselected
        and marked as such; with nothing on the nota nothing is preselected,
        because picking a tax option for him is not ours to do (§8.4).
        """
        if campo.nome == "reg_ap_trib_sn":
            self.c.mostrar(
                "Como o seu Simples recolhe os impostos\n\n"
                "Este sistema é só para empresas do Simples Nacional (ME/EPP), "
                "e a Receita diz que a sua é optante. As três opções abaixo "
                "são todas dentro do Simples: dizem se os tributos federais e "
                "o ISS são pagos pela guia do Simples (DAS) ou por fora dela.\n"
                "Se não souber, mantenha o que veio da sua nota e confirme com "
                "o contador.")
        else:
            self.c.mostrar(f"{campo.rotulo}\n\n{campo.ajuda}")
        codigos = [c for c, _ in campo.opcoes]
        padrao = codigos.index(atual) if atual in codigos else None
        textos = [d + (" (é o que a sua nota diz)" if i == padrao else "")
                  for i, (_c, d) in enumerate(campo.opcoes)]
        if padrao is None:
            self.c.mostrar(f"{de_onde} não informa este campo. Escolha com o "
                           "seu contador.")
        i = self.c.escolher("Escolha uma opção", textos, padrao=padrao,
                            explicacao=_explicacao(campo.nome))
        return codigos[i]

    def erp(self) -> None:
        from washfiscal.ingest import erp as erp_mod
        from washfiscal.ingest import models
        self.c.mostrar(f"{NEGRITO}4. O sistema de vendas{NORMAL}")
        escolha = self.c.escolher("Qual sistema a lavanderia usa?", ["VendPago"])
        self.p.erp = ("vendpago",)[escolha]
        while True:
            self.p.erp_usuario = self.c.perguntar("Usuário VendPago")
            self.p.erp_senha = self.c.senha("Senha VendPago")
            cfg = self._cfg()
            cliente = (self._cliente_erp or erp_mod.cliente)(cfg)
            try:
                unidades = cliente.listar_unidades()
                break
            except erp_mod.AuthError:
                self.c.mostrar("O login não foi aceito. Confira usuário e senha.")
            except erp_mod.UnidadeDesconhecida:
                raise Abortar("O login funcionou, mas não consegui ler a lista "
                              "de lojas desta conta com segurança. Nada foi "
                              "gravado; avise quem lhe passou o sistema.")
            except erp_mod.PortalUnreachable:
                self.c.mostrar("Não consegui falar com a VendPago agora. Isso "
                               "não diz nada sobre a sua senha.")
            if not self.c.confirmar("Tentar de novo?", True):
                raise Abortar("Sem acesso à VendPago o sistema não lê vendas. "
                              "Nada foi gravado.")
        if not unidades:
            raise Abortar("Esta conta da VendPago não acessa nenhuma loja.")
        # No default, ever (CONTRACT §6): a franchise-owner login reaches every
        # unit, and a guessed one declares another laundromat's sales.
        self.c.mostrar("Esta conta acessa as lojas abaixo. Escolha a lavanderia "
                       "cujas vendas este sistema vai declarar:")
        i = self.c.escolher("Loja", [u.nome for u in unidades])
        u = unidades[i]
        self.p.banco, self.p.oid, self.p.unidade_nome = u.banco, str(u.oid), u.nome

        cfg = self._cfg()
        cliente = (self._cliente_erp or erp_mod.cliente)(cfg)
        dias = [(self._hoje - timedelta(days=n)).isoformat() for n in (2, 1, 0)]
        n = cents = 0
        try:
            cliente.login()
            for portal in cfg.portals:
                for dia in dias:
                    for bruto in cliente.fetch_day(portal, dia):
                        t = models.normalize(portal, bruto, cfg.timezone)
                        if t is not None:
                            n += 1
                            cents += t.amount_cents
        except erp_mod.PortalUnreachable:
            raise Abortar("Entrei na VendPago mas não consegui ler os relatórios "
                          "de venda agora. Tente de novo em alguns minutos.")
        de, ate = date.fromisoformat(dias[0]), date.fromisoformat(dias[-1])
        if n == 0:
            self.c.mostrar(
                f"{VERMELHO}Não li nenhuma venda de {de:%d/%m} a {ate:%d/%m} "
                f"em {u.nome}.{NORMAL} Se a loja vendeu nesses dias, a loja "
                "escolhida está errada.")
            if not self.c.confirmar("Continuar mesmo assim?", False):
                raise Abortar("Nada foi gravado.")
        else:
            self.c.mostrar(f"Conectado: li {n} vendas, {_brl(cents)}, de "
                           f"{de:%d/%m} a {ate:%d/%m}, em {u.nome}.")
        self.p.leitura = f"{n} vendas, {_brl(cents)}, {de:%d/%m} a {ate:%d/%m}"

    def serie(self) -> None:
        self.c.mostrar(f"\n{NEGRITO}5. Numeração das notas{NORMAL}")
        self.c.mostrar(
            "Cada ponto que emite notas por um CNPJ precisa da sua própria "
            "série, senão os números colidem.")
        outra = self.c.confirmar(
            "Outra lavanderia (filial) do MESMO CNPJ já emite notas por este "
            "sistema?", False)
        serie = "1"
        if outra:
            while True:
                serie = self.c.perguntar("Série desta lavanderia (2 a 899)", "2",
                                         explicacao=_explicacao("serie"))
                if serie.isdigit() and 2 <= int(serie) <= 899:
                    break
        if self.p.nota_serie and self.p.nota_serie.lstrip("0") == serie:
            self.c.mostrar(
                f"{VERMELHO}A sua nota manual usou a série {self.p.nota_serie}, a "
                f"mesma que este sistema usaria.{NORMAL} Notas feitas à mão "
                "devem ficar numa série que o sistema não usa; senão ele para de "
                "emitir até alguém resolver.")
            while True:
                serie = self.c.perguntar("Escolha outra série para o sistema "
                                         "(1 a 899)",
                                         explicacao=_explicacao("serie"))
                if (serie.isdigit() and 1 <= int(serie) <= 899
                        and serie != self.p.nota_serie.lstrip("0")):
                    break
        self.p.serie = serie

    def portal(self) -> None:
        from washfiscal import perfil
        e = self.p.empresa
        self.c.mostrar(f"\n{NEGRITO}6. Como a página do cliente apresenta a "
                       f"empresa{NORMAL}")
        propostas = {
            "empresa_nome": (e.nome_fantasia or e.razao_social)[:60],
            "empresa_razao": e.razao_social[:80],
            "empresa_cidade": f"{e.municipio}/{e.uf}"[:40],
            "endereco": e.endereco[:120],
            "whatsapp": "",
        }
        valores = {}
        for nome, sugestao in propostas.items():
            campo = perfil.PORTAL.por_nome[nome]
            while True:
                v = self.c.perguntar(f"  {campo.rotulo}", sugestao)
                try:
                    valores[nome] = perfil.PORTAL.validar(nome, v, "homologacao")
                    break
                except perfil.PerfilInvalido as exc:
                    self.c.mostrar(f"  {exc}")
        valores.update(self._cores())
        self.p.portal = valores
        self.p.logo = self._logo()

    def _logo(self) -> bytes:
        """The company's logo, optional. Checked by its bytes now, copied into
        `config` only when everything else is written (`aplicar`)."""
        if not self.c.confirmar(
                "  Quer usar o logotipo da empresa na página do cliente? (Sem "
                "ele, a página mostra um desenho genérico nas cores "
                "escolhidas.)", False):
            return b""
        while True:
            caminho = self.c.arquivo("Arquivo do logotipo (PNG, JPG ou WEBP)",
                                     ("Imagem", "*.png *.jpg *.jpeg *.webp"))
            try:
                dados = Path(caminho).read_bytes()
                instalacao.extensao_logo(dados)
                return dados
            except (OSError, instalacao.LogoInvalido) as exc:
                motivo = (str(exc) if isinstance(exc, instalacao.LogoInvalido)
                          else "Não consegui ler esse arquivo.")
                self.c.mostrar(f"  {motivo}")
            if not self.c.confirmar("  Escolher outro arquivo?", True):
                return b""

    def _cores(self) -> dict[str, str]:
        """The portal's three colours, optional (engine CONTRACT §4.7).

        Asked behind one yes/no so the common answer costs a single Enter. A
        colour the engine would refuse is refused here, with the engine's own
        message, and asked again; each can be changed later on the panel.
        """
        from washfiscal import perfil, tema
        if not self.c.confirmar(
                "  Quer escolher as cores da página do cliente? (Sem escolher, "
                "ela usa cinza e azul. Dá para mudar depois no painel.)",
                False):
            return {}
        self.c.mostrar("  Cores no formato #rrggbb, como #1f2937. Enter mantém "
                       "a cor padrão.")
        cores: dict[str, str] = {}
        for nome in ("cor_primaria", "cor_destaque", "cor_fundo"):
            campo = perfil.PORTAL.por_nome[nome]
            while True:
                v = self.c.perguntar(f"  {campo.rotulo}", "")
                try:
                    cores[nome] = perfil.PORTAL.validar(nome, v, "homologacao")
                    break
                except perfil.PerfilInvalido as exc:
                    self.c.mostrar(f"  {exc}")
        t = tema.Tema.de(cores["cor_primaria"], cores["cor_destaque"],
                         cores["cor_fundo"])
        self.c.mostrar("  Amostra: " + _amostra(t))
        return cores

    def termo(self) -> None:
        from washfiscal.admin import termo as termo_mod
        self.c.mostrar(f"\n{NEGRITO}7. Termo de responsabilidade{NORMAL}")
        self.c.mostrar(
            f"{VERMELHO}Aviso: este é o termo do modelo hospedado (versão "
            f"{termo_mod.TERMO_VERSAO}). A versão para um teste instalado no "
            f"seu próprio computador ainda está sendo escrita.{NORMAL} Aceitar "
            "ou não aceitar não muda o que o sistema faz: o termo registra quem "
            "decide o quê, não liga nem desliga nada.\n")
        cfg = self._cfg()
        self.c.mostrar(_so_texto(termo_mod.texto(cfg)))
        self.p.termo_aceito = self.c.confirmar("\nVocê aceita o termo?", False)

    def login(self) -> None:
        from washfiscal.admin import auth, inscricao
        self.c.mostrar(f"\n{NEGRITO}8. Seu acesso ao painel{NORMAL}")
        # The panel on this PC asks only the password (washfiscal
        # 2026.12.17.1): the name is fixed, recorded in the audit, never typed.
        self.p.usuario = "admin"
        while True:
            s1 = self.c.senha(f"Senha (mínimo {inscricao.SENHA_MINIMA} caracteres)")
            if len(s1) < inscricao.SENHA_MINIMA:
                self.c.mostrar("Senha curta demais.")
                continue
            if self.c.senha("Repita a senha") != s1:
                self.c.mostrar("As senhas não conferem.")
                continue
            break
        self.p.senha_hash = auth.hash_password(s1)
        self.c.mostrar(
            "\nAplicativo autenticador: além da senha, o painel passa a pedir o "
            "código de 6 números do celular. É opcional, porque o painel só abre "
            "neste computador; dá para ligar ou desligar depois em "
            "Configuração > Acesso.")
        if not self.c.confirmar("Usar aplicativo autenticador (recomendado)", False):
            self.p.totp = ""
            return
        segredo_totp = auth.new_totp_secret()
        uri = auth.otpauth_uri(self.p.usuario, segredo_totp,
                               issuer="AutoNF")
        try:
            self.c.qr(uri)
        except Exception:
            pass
        self.c.mostrar(f"Leia o QR no aplicativo, ou digite a chave: "
                       f"{segredo_totp}")
        while True:
            codigo = self.c.perguntar("Código de 6 números que o aplicativo mostra")
            if auth.verify_totp(segredo_totp, codigo) is not None:
                break
            self.c.mostrar("Código não confere. Veja se o relógio do celular está "
                           "certo e digite o código atual.")
        self.p.totp = segredo_totp

    def resumo(self) -> str:
        """Every answer, each one correctable, before anything is written.

        Returns "instalar", "cancelar" or the name of the step to redo.
        """
        from washfiscal import perfil
        p, e = self.p, self.p.empresa
        self.c.mostrar(f"\n{NEGRITO}Confira antes de instalar{NORMAL}")
        regras = []
        for nome, valor in p.fiscal.items():
            campo = perfil.FISCAL.por_nome[nome]
            if campo.opcoes:
                valor = dict(campo.opcoes).get(valor, valor)
            regras.append((campo.rotulo, valor or "(em branco)"))
        self.c.tabela([
            ("Empresa", f"{e.razao_social}, CNPJ {p.cnpj}"),
            ("Município", f"{e.municipio}/{e.uf} (IBGE {e.cod_municipio})"),
            ("Certificado", f"{p.titular}, válido até {p.validade}"),
            ("Nota de referência", p.nota_resumo),
            *regras,
            ("Alíquota de partida", f"{p.aliquota}% (confirmar no painel)"),
            ("Loja VendPago", f"{p.unidade_nome} (lido: {p.leitura})"),
            ("Série das notas", p.serie),
            ("Página do cliente", p.portal.get("empresa_nome", "")),
            ("Logotipo", "o da empresa" if p.logo else "genérico"),
            ("Termo", "aceito" if p.termo_aceito else "não aceito"),
            ("Login", "só a senha, autenticador "
                      f"{'configurado' if p.totp else 'NÃO configurado'}"),
            ("Ambiente", "HOMOLOGAÇÃO (nenhuma nota de verdade é emitida)"),
        ])
        acoes = [("instalar", "Está tudo certo: instalar e começar a "
                              "homologação"),
                 *((nome, f"Corrigir: {rotulo}")
                   for nome, rotulo in CORRIGIVEIS),
                 ("cancelar", "Cancelar a instalação (nada é gravado)")]
        i = self.c.escolher("O que fazer", [t for _, t in acoes])
        return acoes[i][0]

    # -- the one step that writes ------------------------------------------------

    def valores_env(self) -> dict[str, str]:
        p = self.p
        return {
            "WASHFISCAL_AMBIENTE": "homologacao",
            "WASHFISCAL_ROLE": "production",
            # Per transaction from the start: in homologação it issues nothing
            # (`Runner.pode_emitir`, CONTRACT §4.2c) and the previews and the
            # audit read exactly as produção would.
            "WASHFISCAL_POLICY": "per_transaction",
            "WASHFISCAL_ERP": p.erp,
            "WASHFISCAL_PORTALS": "vendtef,payblu",
            "WASHFISCAL_CNPJ": p.cnpj,
            "WASHFISCAL_COD_MUNICIPIO": p.empresa.cod_municipio,
            "WASHFISCAL_SERIE_DPS": p.serie,
            "WASHFISCAL_TIMEZONE": p.timezone,
            "WASHFISCAL_HTTP_TIMEOUT": "90",
            "WASHFISCAL_ALIQUOTA_SN": p.aliquota,
            "WASHFISCAL_COD_TRIB_NACIONAL": p.fiscal["cod_trib_nacional"],
        }

    def aplicar(self) -> None:
        """Write everything, in an order where a failure leaves nothing.

        Refuses an existing installation outright: re-running over a database
        is how a sequence gets restored behind SEFIN's back (CONTRACT §4.2b),
        and the wizard is for a first install only.
        """
        from washfiscal import perfil, segredo
        from washfiscal.admin import certificado, credenciais, inscricao, termo
        if (locais.pasta_dados() / "washfiscal.db").exists() \
                or locais.arquivo_env().exists():
            raise InstalacaoExistente(
                          "Já existe uma instalação neste computador. O "
                          "assistente não instala por cima de uma instalação "
                          "existente; nada foi alterado.")
        self._limpar()
        escritos: list[Path] = []
        os.environ[segredo.CONTA_ENV] = locais.SID_SERVICO
        segredo._sid_atual = None
        try:
            acl.preparar_pastas()
            instalacao.gravar_segredos({"pfx_password": secrets.token_urlsafe(32)})
            escritos.append(locais.arquivo_segredos())
            instalacao.gravar_env(self.valores_env())
            escritos.append(locais.arquivo_env())
            cfg = instalacao.config_washfiscal()
            certificado.install(cfg, self.p.pfx, self.p.pfx_senha)
            escritos.append(locais.caminho_pfx())
            quem = self.p.usuario
            credenciais.salvar(cfg, {
                "vendpago_username": self.p.erp_usuario,
                "vendpago_password": self.p.erp_senha,
                "banco": self.p.banco, "oid": self.p.oid,
                "unidade_nome": self.p.unidade_nome,
            }, quem)
            escritos.append(cfg.data_dir / perfil.CREDENCIAIS.marker)
            perfil.FISCAL.gravar(cfg.data_dir, self.p.fiscal, quem, cfg.ambiente)
            escritos.append(cfg.data_dir / perfil.FISCAL.marker)
            perfil.PORTAL.gravar(cfg.data_dir, self.p.portal, quem, cfg.ambiente)
            escritos.append(cfg.data_dir / perfil.PORTAL.marker)
            if self.p.logo:
                escritos.append(instalacao.gravar_logo(self.p.logo))
            inscricao.gravar(cfg.data_dir, self.p.usuario, self.p.senha_hash,
                             self.p.totp or None)
            escritos.append(cfg.data_dir / "config-admin.json")
            if self.p.termo_aceito:
                termo.registrar(cfg.data_dir, quem)
                escritos.append(termo.marker_path(cfg.data_dir))
            if self._instalar_servico is not None:
                self._instalar_servico()
        except BaseException:
            for caminho in reversed(escritos):
                Path(caminho).unlink(missing_ok=True)
            raise
        finally:
            self.p.pfx_senha = self.p.erp_senha = ""

    def _passos(self) -> None:
        """The steps in order, with Voltar (plano-0.1.5 §1.3)."""
        i = 0
        while i < len(PASSOS):
            self.c.pode_voltar = i > 0
            try:
                getattr(self, PASSOS[i])()
                i += 1
            except Voltar:
                i -= 1
        self.c.pode_voltar = False

    def _corrigir(self, passo: str) -> None:
        """Redo one step and the ones that read it, then back to the review.
        Voltar here returns to the review: there is no "previous" step."""
        self.c.pode_voltar = True
        try:
            for p in DEPENDENTES.get(passo, (passo,)):
                getattr(self, p)()
        except Voltar:
            pass
        finally:
            self.c.pode_voltar = False

    def _depois_de_parar(self) -> None:
        """After a cancel or a failure: keep the program (default) or remove
        it (plano-0.1.5 §1.4).

        Never removes anything by itself, and never when an AutoNF service
        exists: a cancel button must not be able to take a working
        installation away. Removing runs Windows' own uninstaller, which asks
        again and never touches the data folder (CONTRACT §4.2b).
        """
        self.c.pode_voltar = False
        if self._desinstalador is None or self._servico_existe():
            self.c.mostrar(RETOMAR)
            return
        self.c.mostrar("O programa continua instalado neste computador, sem "
                       "nada configurado e sem nada rodando.")
        try:
            i = self.c.escolher(
                "O que fazer agora",
                ["Deixar instalado para terminar depois",
                 "Remover o AutoNF deste computador"], padrao=0)
        except (Abortar, KeyboardInterrupt, EOFError):
            i = 0
        if i == 1:
            self.remover = True
            self.c.mostrar("O desinstalador do Windows vai abrir; confirme "
                           "nele para remover o programa.")
        else:
            self.c.mostrar(RETOMAR)

    def rodar(self) -> int:
        try:
            self.boas_vindas()
            self._passos()
            while True:
                acao = self.resumo()
                if acao == "instalar":
                    break
                if acao == "cancelar":
                    raise Abortar("Instalação cancelada. Nada foi gravado.")
                self._corrigir(acao)
            self.aplicar()
        except (JanelaFechada, InstalacaoExistente) as exc:
            self.c.mostrar(f"\n{VERMELHO}{exc}{NORMAL}")
            return 1
        except Abortar as exc:
            self.c.mostrar(f"\n{VERMELHO}{exc}{NORMAL}")
            self._depois_de_parar()
            return 1
        except KeyboardInterrupt:
            self.c.mostrar(f"\nInterrompido. Nada foi gravado. {RETOMAR}")
            return 1
        finally:
            self._limpar()
        self.c.mostrar(
            f"\n{NEGRITO}Instalado.{NORMAL} O serviço está rodando em "
            "homologação. O ícone do AutoNF na bandeja (perto do relógio) "
            "mostra se está tudo bem; clique nele para abrir o painel.")
        return 0
