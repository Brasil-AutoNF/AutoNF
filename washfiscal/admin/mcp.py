"""Owner audit over MCP: the panel's questions, asked by an AI chat (§4.9b).

A remote MCP server (Streamable HTTP, JSON responses, stateless) so the owner
can ask an assistant — Claude, Meta's Muse, anything that speaks MCP — "is it
all declared?", "what did we declare this month?", "find the nota for this
CPF". Five tools, all read-only, all scoped to the active ambiente.

Three rules shape it, and none is optional:

1. **It reads, it never acts.** The database is opened `mode=ro` per request,
   exactly as the panel does (§4.9), and no tool reaches SEFIN, the ADN,
   VendPago or anything else. Identifying a client, cancelling, the alíquota,
   the certificate: those stay on the panel behind both factors. A chat that
   can be prompt-injected by whatever it reads must not be one that can move
   money or attach a CPF to a nota.
2. **What leaves this machine is masked here, never by the model.** The answer
   goes to a third party's AI. CPF/CNPJ keep three digits (the portal's
   `mask_documento`), names keep the first name and an initial, the chave de
   acesso keeps its last eight digits (a full chave opens the nota at the
   consulta pública, tomador and all), recharge dedup keys are never sent
   (they carry the customer's name), and SEFIN's error text is reduced to its
   codes. No DANFSe, no XML. A document the owner types into `buscar_nota` is
   matched and never echoed or logged (§4.7's rule for queried documents).
3. **No token, no ledger.** One bearer token, stored as its SHA-256 in
   `WASHFISCAL_MCP_TOKEN_SHA256` and minted by `washfiscal mcp-token`, which
   prints the line and never writes `.env`. Without it every request is 503.
   Failures go through the panel's `auth.Throttle`.

Stdlib only (§8.7): the protocol is JSON-RPC over one POST route, which does
not justify the official SDK's dependency tree on an appliance.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

from . import auth, muse
from .portal import mask_documento
from ..config import Config, aliquota_estado
from ..core import db, ledger, retomada

log = logging.getLogger("washfiscal.mcp")

TOKEN_ENV = "WASHFISCAL_MCP_TOKEN_SHA256"
TOKEN_PREFIX = "wfmcp_"
PATH = "/mcp"
# Newest first; the first is what we answer a client asking for one we do
# not know (the spec's negotiation: the client then decides whether to go on).
PROTOCOLOS = ("2025-11-25", "2025-06-18", "2025-03-26")
MAX_BODY = 64 * 1024
MAX_DIAS = 90
MAX_LINHAS = 50
SERVIDOR = {"name": "washfiscal-auditoria", "version": "1.0.0"}

INSTRUCOES = (
    "Auditoria somente leitura das NFS-e de uma lavanderia (WashFiscal). "
    "Tudo é de um único ambiente, informado em cada resposta; em homologação "
    "as notas não têm valor fiscal. Valores em reais. CPF/CNPJ, nomes e "
    "chaves de acesso vêm mascarados de propósito: não tente reconstruí-los. "
    "Para perguntar se está tudo declarado, use `pendencias` (o campo "
    "`nao_declarado` é a resposta). Nenhuma ferramenta emite, cancela ou "
    "altera nada: isso é feito no painel."
)


# --- the token ---------------------------------------------------------------

def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def novo_token() -> tuple[str, str]:
    """(token to hand to the client, line for .env). 256 bits, so a plain
    SHA-256 is enough at rest: there is no dictionary to run it against."""
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    return token, f"{TOKEN_ENV}={token_hash(token)}"


def token_configurado() -> str | None:
    valor = os.environ.get(TOKEN_ENV, "").strip().lower()
    return valor if re.fullmatch(r"[0-9a-f]{64}", valor) else None


def token_confere(header: str, esperado: str) -> bool:
    if not header.startswith("Bearer "):
        return False
    return hmac.compare_digest(token_hash(header[7:].strip()), esperado)


# --- masking -----------------------------------------------------------------

def nome_mascarado(nome: str | None) -> str | None:
    """'Maria Souza Lima' -> 'Maria L.' — enough for the owner to recognise a
    client, not enough to publish one."""
    partes = (nome or "").split()
    if not partes:
        return None
    primeiro = partes[0].capitalize() if partes[0].isupper() else partes[0]
    return primeiro if len(partes) == 1 else f"{primeiro} {partes[-1][0].upper()}."


def chave_mascarada(chave: str | None) -> str | None:
    return f"…{chave[-8:]}" if chave else None


def codigos_erro(resposta: str | None) -> list[str]:
    """SEFIN's rejection codes and nothing else: the response echoes the DPS
    id and can carry document fragments in its descriptions."""
    return sorted(set(re.findall(r"\b[EL]\d{3,4}\b", resposta or "")))


def brl(cents: int) -> str:
    sinal = "-" if cents < 0 else ""
    inteiro, frac = divmod(abs(cents), 100)
    return f"{sinal}R$ {inteiro:,}".replace(",", ".") + f",{frac:02d}"


def _dinheiro(totais: dict) -> dict:
    """§4.9: never one number. Authorized, cancelled, net, substituted."""
    return {
        "notas": totais["n"],
        "autorizadas": brl(totais["autorizadas"]),
        "canceladas": brl(totais["canceladas"]),
        "n_canceladas": totais["n_canceladas"],
        "liquidas": brl(totais["liquidas"]),
        "substituidas": brl(totais["substituidas"]),
        "n_substituidas": totais["n_substituidas"],
    }


# --- the tools -----------------------------------------------------------------

class ErroFerramenta(Exception):
    """A refusal the model should read (bad argument, no database)."""


def _cabecalho(cfg: Config) -> dict:
    out = {"ambiente": cfg.ambiente}
    if cfg.ambiente != "producao":
        out["aviso"] = "homologação: notas de teste, sem valor fiscal"
    return out


def _hoje(cfg: Config) -> date:
    return datetime.now(ZoneInfo(cfg.timezone)).date()


def _int(args: dict, nome: str, padrao: int, minimo: int, maximo: int) -> int:
    valor = args.get(nome, padrao)
    if isinstance(valor, bool) or not isinstance(valor, int):
        raise ErroFerramenta(f"`{nome}` deve ser um número inteiro")
    if not minimo <= valor <= maximo:
        raise ErroFerramenta(f"`{nome}` deve estar entre {minimo} e {maximo}")
    return valor


def resumo(conn: sqlite3.Connection, cfg: Config, args: dict) -> dict:
    dias = _int(args, "dias", 7, 1, MAX_DIAS)
    hoje = _hoje(cfg)
    inicio = (hoje - timedelta(days=dias - 1)).isoformat()
    linhas = []
    for i in range(dias):
        d = ledger.audit_day(conn, (hoje - timedelta(days=i)).isoformat())
        linhas.append({
            "dia": d["day"],
            "lavagens": {**d["washes"], "valor": brl(d["washes"]["cents"])},
            "recargas": {**d["recharges"], "valor": brl(d["recharges"]["cents"])},
        })
    for linha in linhas:
        for lado in ("lavagens", "recargas"):
            linha[lado].pop("cents")
    return {
        **_cabecalho(cfg),
        "janela": {"de": inicio, "ate": hoje.isoformat()},
        "legenda": "n = vendas que devem nota; ok = com nota autorizada; "
                   "problema = nota recusada ou sem resposta; sem_nota = "
                   "ainda não emitida",
        "dias": linhas,
        "declarado_na_janela": _dinheiro(
            ledger.declared_totals(conn, cfg.ambiente, inicio)),
        "declarado_no_mes": _dinheiro(ledger.declared_totals(
            conn, cfg.ambiente, hoje.replace(day=1).isoformat())),
    }


def pendencias(conn: sqlite3.Connection, cfg: Config, args: dict) -> dict:
    dias = _int(args, "dias", 30, 1, MAX_DIAS)
    hoje = _hoje(cfg)
    pend = []
    for i in range(dias):
        pend.extend(ledger.pendencias_dia(
            conn, (hoje - timedelta(days=i)).isoformat()))
    falhas = ledger.undeclared(conn, cfg.ambiente)
    try:
        retidas = retomada.retidas(conn, cfg)
    except sqlite3.Error:
        retidas = []
    suspeitas = ledger.suspected_duplicates(conn, cfg.ambiente)
    return {
        **_cabecalho(cfg),
        "nao_declarado": {
            "explicacao": "vendas cuja nota foi recusada ou nunca confirmada "
                          "pela SEFIN: dinheiro não declarado",
            "quantidade": len(falhas),
            "valor": brl(sum(r["amount_cents"] for r in falhas)),
            "notas": [{"numero": r["n_dps"], "status": r["status"],
                       "dia_venda": r["day"], "valor": brl(r["amount_cents"]),
                       "codigos_sefin": codigos_erro(r["erro"])}
                      for r in falhas[:MAX_LINHAS]],
        },
        "sem_nota_ou_com_problema": {
            "janela_dias": dias,
            "quantidade": len(pend),
            "valor": brl(sum(p["cents"] for p in pend)),
            # No dedup key: a recharge's carries the client's name.
            "vendas": [{"dia": p["day"], "tipo": p["kind"],
                        "valor": brl(p["cents"]), "situacao": p["status"]}
                       for p in pend[:MAX_LINHAS]],
        },
        "retidas_para_decisao": {
            "explicacao": "vendas seguradas após uma parada ou na virada do "
                          "mês; o dono decide no painel em Vendas retidas",
            "quantidade": len(retidas),
            "valor": brl(sum(r.amount_cents for r in retidas)),
        },
        "possiveis_duplicatas": {
            "explicacao": "nota de recarga com o mesmo valor de uma lavagem "
                          "no mesmo dia, sem cancelamento registrado",
            "quantidade": len(suspeitas),
        },
    }


def _limites_utc(dia: date, cfg: Config) -> tuple[str, str]:
    """A local day as the UTC `created_at` strings that bound it."""
    tz = ZoneInfo(cfg.timezone)
    ini = datetime(dia.year, dia.month, dia.day, tzinfo=tz)
    fim = ini + timedelta(days=1)
    fmt = "%Y-%m-%d %H:%M:%S"
    return (ini.astimezone(timezone.utc).strftime(fmt),
            fim.astimezone(timezone.utc).strftime(fmt))


def _centavos(valor) -> int:
    if isinstance(valor, bool):
        raise ErroFerramenta("`valor` deve ser em reais, ex.: 17,90")
    if isinstance(valor, (int, float)):
        return round(valor * 100)
    texto = str(valor).replace("R$", "").strip()
    if "," in texto:
        texto = texto.replace(".", "").replace(",", ".")
    try:
        return round(float(texto) * 100)
    except ValueError:
        raise ErroFerramenta("`valor` deve ser em reais, ex.: 17,90") from None


def buscar_nota(conn: sqlite3.Connection, cfg: Config, args: dict) -> dict:
    where = ["i.ambiente = ?"]
    params: list = [cfg.ambiente]
    criterios = []
    if args.get("documento"):
        doc = re.sub(r"\D", "", str(args["documento"]))
        if len(doc) not in (11, 14):
            raise ErroFerramenta("`documento` deve ser um CPF (11 dígitos) ou "
                                 "CNPJ (14 dígitos)")
        where.append("(i.tomador_cpf = ? OR i.tomador_cnpj = ?)")
        params += [doc, doc]
        criterios.append("documento")
    if args.get("numero") is not None:
        where.append("i.n_dps = ?")
        params.append(_int(args, "numero", 0, 1, 10**9))
        criterios.append("numero")
    if args.get("dia"):
        try:
            dia = date.fromisoformat(str(args["dia"]))
        except ValueError:
            raise ErroFerramenta("`dia` deve ser AAAA-MM-DD") from None
        ini, fim = _limites_utc(dia, cfg)
        where.append("i.created_at >= ? AND i.created_at < ?")
        params += [ini, fim]
        criterios.append("dia")
    if args.get("valor") is not None:
        where.append("i.total_cents = ?")
        params.append(_centavos(args["valor"]))
        criterios.append("valor")
    if not criterios:
        raise ErroFerramenta("informe ao menos um de: documento, numero, dia, "
                             "valor")
    rows = conn.execute(
        f"""
        SELECT i.n_dps, i.serie, i.kind, i.total_cents, i.status,
               i.chave_acesso, i.created_at, i.tomador_nome, i.tomador_cpf,
               i.tomador_cnpj, ev.tipo AS evento
          FROM invoices i
          LEFT JOIN (SELECT ambiente, chave_acesso, MIN(tipo) AS tipo
                       FROM nota_eventos GROUP BY ambiente, chave_acesso) ev
                 ON ev.ambiente = i.ambiente AND ev.chave_acesso = i.chave_acesso
         WHERE {' AND '.join(where)}
         ORDER BY i.id DESC LIMIT ?
        """, (*params, MAX_LINHAS + 1)).fetchall()
    tz = ZoneInfo(cfg.timezone)
    notas = []
    for r in rows[:MAX_LINHAS]:
        doc = r["tomador_cpf"] or r["tomador_cnpj"]
        try:
            emitida = (datetime.strptime(r["created_at"], "%Y-%m-%d %H:%M:%S")
                       .replace(tzinfo=timezone.utc).astimezone(tz)
                       .strftime("%Y-%m-%d %H:%M"))
        except (TypeError, ValueError):
            emitida = None
        notas.append({
            "numero": r["n_dps"], "serie": r["serie"],
            "tipo": {"wash": "lavagem", "recharge": "recarga"}.get(
                r["kind"], r["kind"]),
            "valor": brl(r["total_cents"]),
            "status": r["status"],
            "evento": r["evento"],
            "emitida_em": emitida,
            "tomador": ({"documento": mask_documento(doc),
                         "nome": nome_mascarado(r["tomador_nome"])}
                        if doc else "sem tomador informado"),
            "chave_final": chave_mascarada(r["chave_acesso"]),
        })
    return {**_cabecalho(cfg), "criterios": criterios,
            "encontradas": len(notas),
            "mais_resultados": len(rows) > MAX_LINHAS, "notas": notas}


def extrato(conn: sqlite3.Connection, cfg: Config, args: dict) -> dict:
    mes = str(args.get("mes") or _hoje(cfg).strftime("%Y-%m"))
    try:
        e = ledger.extrato_mes(conn, cfg.ambiente, mes, since=cfg.emit_since)
    except ValueError:
        raise ErroFerramenta("`mes` deve ser AAAA-MM") from None
    return {
        **_cabecalho(cfg),
        "mes": e["mes"],
        "nota": ("o início da emissão automática cai neste mês: vendas "
                 f"anteriores a {e['piso']} foram declaradas à mão"
                 if e["cutover_no_mes"] else None),
        "declarado": _dinheiro(e["totais"]),
        "ainda_devido": brl(e["devido_cents"]),
        "sem_nota": [{"dia": r["dia"], "tipo": r["origem"],
                      "valor": brl(r["cents"])}
                     for r in e["sem_nota"][:MAX_LINHAS]],
        "nota_falhou": [{"dia": r["dia"], "tipo": r["origem"],
                         "valor": brl(r["cents"]), "numero": r["n_dps"],
                         "status": r["status"],
                         "codigos_sefin": codigos_erro(r["erro"])}
                        for r in e["nota_falhou"][:MAX_LINHAS]],
    }


def saude(conn: sqlite3.Connection, cfg: Config, args: dict) -> dict:
    from .audit_view import cert_days_left
    _, ingest = db.state_age_seconds(conn, db.INGEST_OK_KEY)
    danfse, _ = db.state_age_seconds(conn, db.DANFSE_FAILING_KEY)
    falhas = ledger.undeclared(conn, cfg.ambiente)
    try:
        n_retidas = len(retomada.retidas(conn, cfg))
    except sqlite3.Error:
        n_retidas = 0
    aliq = aliquota_estado(cfg)
    return {
        **_cabecalho(cfg),
        "ultima_leitura_de_vendas_ha_segundos": ingest,
        "danfse_falhando_desde": danfse,
        "certificado_dias_restantes": cert_days_left(cfg),
        "aliquota": {"valor": aliq["valor"],
                     "confirmada_ha_dias": aliq["dias"],
                     "precisa_reconfirmar": aliq["stale"]},
        "emissao_automatica_desde": cfg.emit_since,
        "nao_declarado": brl(sum(r["amount_cents"] for r in falhas)),
        "retidas_para_decisao": n_retidas,
    }


_SOMENTE_LEITURA = {"readOnlyHint": True, "destructiveHint": False,
                    "idempotentHint": True, "openWorldHint": False}

FERRAMENTAS = {
    "resumo": (resumo, {
        "description": "Vendas x notas dia a dia e o total declarado "
                       "(autorizado, cancelado, líquido) na janela e no mês.",
        "inputSchema": {"type": "object", "additionalProperties": False,
                        "properties": {"dias": {
                            "type": "integer", "minimum": 1,
                            "maximum": MAX_DIAS, "default": 7,
                            "description": "quantos dias para trás"}}},
    }),
    "pendencias": (pendencias, {
        "description": "Está tudo declarado? Dinheiro não declarado, vendas "
                       "sem nota, vendas retidas para decisão do dono e "
                       "possíveis notas duplicadas.",
        "inputSchema": {"type": "object", "additionalProperties": False,
                        "properties": {"dias": {
                            "type": "integer", "minimum": 1,
                            "maximum": MAX_DIAS, "default": 30}}},
    }),
    "buscar_nota": (buscar_nota, {
        "description": "Procura notas por CPF/CNPJ do tomador, número, dia "
                       "de emissão e/ou valor. O documento do resultado vem "
                       "mascarado; o PDF nunca é enviado.",
        "inputSchema": {"type": "object", "additionalProperties": False,
                        "properties": {
                            "documento": {"type": "string",
                                          "description": "CPF ou CNPJ"},
                            "numero": {"type": "integer",
                                       "description": "número da nota (DPS)"},
                            "dia": {"type": "string", "format": "date",
                                    "description": "AAAA-MM-DD"},
                            "valor": {"type": ["string", "number"],
                                      "description": "em reais, ex.: 17,90"}}},
    }),
    "extrato": (extrato, {
        "description": "O mês fiscal: declarado (autorizado, cancelado, "
                       "líquido, substituído) e o que ainda é devido.",
        "inputSchema": {"type": "object", "additionalProperties": False,
                        "properties": {"mes": {
                            "type": "string", "pattern": r"^\d{4}-\d{2}$",
                            "description": "AAAA-MM; padrão: o mês atual"}}},
    }),
    "saude": (saude, {
        "description": "O sistema está funcionando? Última leitura de vendas, "
                       "certificado, alíquota, DANFSe e pendências em resumo.",
        "inputSchema": {"type": "object", "additionalProperties": False,
                        "properties": {}},
    }),
}


def lista_ferramentas() -> list[dict]:
    return [{"name": nome, "title": nome.replace("_", " ").capitalize(),
             **spec, "annotations": _SOMENTE_LEITURA}
            for nome, (_, spec) in FERRAMENTAS.items()]


# --- JSON-RPC --------------------------------------------------------------------

def _erro(id_, codigo: int, mensagem: str) -> dict:
    return {"jsonrpc": "2.0", "id": id_,
            "error": {"code": codigo, "message": mensagem}}


def _ok(id_, resultado: dict) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "result": resultado}


def chamar(cfg: Config, nome: str, args: dict) -> dict:
    """One tool call as an MCP result. Refusals are results with `isError`,
    so the model reads them; only a malformed request is a protocol error."""
    funcao = FERRAMENTAS[nome][0]
    caminho = cfg.data_dir / "washfiscal.db"
    try:
        if not caminho.exists():
            raise ErroFerramenta("o banco de dados ainda não existe: o "
                                 "sistema ainda não leu nenhuma venda")
        conn = sqlite3.connect(f"file:{caminho}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            dados = funcao(conn, cfg, args)
        finally:
            conn.close()
    except ErroFerramenta as e:
        return {"content": [{"type": "text", "text": str(e)}], "isError": True}
    texto = json.dumps(dados, ensure_ascii=False, separators=(",", ":"))
    return {"content": [{"type": "text", "text": texto}],
            "structuredContent": dados, "isError": False}


def despachar(cfg: Config, msg) -> dict | None:
    """One JSON-RPC message -> its response, or None for a notification."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" \
            or not isinstance(msg.get("method"), str):
        return _erro(None, -32600, "requisição JSON-RPC inválida")
    id_ = msg.get("id")
    metodo = msg["method"]
    if "id" not in msg:
        return None   # notifications/initialized, cancelled…: nothing to say
    params = msg.get("params") or {}
    if not isinstance(params, dict):
        return _erro(id_, -32602, "params deve ser um objeto")
    if metodo == "initialize":
        pedido = params.get("protocolVersion")
        versao = pedido if pedido in PROTOCOLOS else PROTOCOLOS[0]
        return _ok(id_, {"protocolVersion": versao,
                         "capabilities": {"tools": {"listChanged": False}},
                         "serverInfo": SERVIDOR, "instructions": INSTRUCOES})
    if metodo == "ping":
        return _ok(id_, {})
    if metodo == "tools/list":
        return _ok(id_, {"tools": lista_ferramentas()})
    if metodo == "tools/call":
        nome = params.get("name")
        args = params.get("arguments") or {}
        if nome not in FERRAMENTAS:
            return _erro(id_, -32602, f"ferramenta desconhecida: {nome!r}")
        if not isinstance(args, dict):
            return _erro(id_, -32602, "arguments deve ser um objeto")
        return _ok(id_, chamar(cfg, nome, args))
    return _erro(id_, -32601, f"método não suportado: {metodo}")


# --- HTTP --------------------------------------------------------------------------

class _Handler(BaseHTTPRequestHandler):
    cfg: Config
    esperado: str | None
    throttle: auth.Throttle
    server_version = "washfiscal-mcp"
    sys_version = ""

    def log_message(self, fmt, *args):   # the stdlib line carries the path only
        log.info("%s %s", self._who(), fmt % args)

    def _who(self) -> str:
        """Same key as the panel's throttle (`audit_view._who`)."""
        for header in ("Cf-Connecting-Ip", "X-Forwarded-For"):
            reported = self.headers.get(header, "").split(",")[0].strip()
            if reported:
                return reported[:64]
        return self.client_address[0] if self.client_address else "?"

    def _json(self, status: int, corpo: dict | None,
              extra: dict | None = None) -> None:
        dados = b"" if corpo is None else json.dumps(
            corpo, ensure_ascii=False).encode()
        self.send_response(status)
        if corpo is not None:
            self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(dados)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if dados:
            self.wfile.write(dados)

    def _autorizado(self) -> bool:
        oauth = muse.ligado(self.cfg.data_dir)
        if self.esperado is None and not oauth:
            self._json(503, _erro(None, -32000, "servidor MCP sem token "
                                  "configurado (washfiscal mcp-token)"))
            return False
        who = self._who()
        if self.throttle.blocked(who):
            log.warning("MCP requests from %s refused: throttle ceiling", who)
            self._json(429, _erro(None, -32000, "tentativas demais"))
            return False
        header = self.headers.get("Authorization", "")
        if self.esperado is not None and token_confere(header, self.esperado):
            return True
        if oauth and header[:7].lower() == "bearer " and muse.EstadoOAuth(
                self.cfg.data_dir).token_valido(header[7:].strip(), time.time()):
            return True
        time.sleep(self.throttle.delay(who))
        self.throttle.fail(who)
        log.warning("MCP request from %s refused: bad or missing token", who)
        desafio = 'Bearer realm="washfiscal-mcp"'
        if oauth:
            desafio = (f'Bearer resource_metadata="{self._base()}'
                       '/.well-known/oauth-protected-resource"')
        self._json(401, _erro(None, -32001, "token inválido ou ausente"),
                   {"WWW-Authenticate": desafio})
        return False

    # --- OAuth for the Muse (`admin/muse.py`); only while the connection is on

    def _base(self) -> str:
        """The public origin: the tunnel the service recorded, else the Host
        the request arrived with (always https: only a tunnel reaches here)."""
        url = muse.url_publica(self.cfg.data_dir)
        if url:
            return url
        host = re.sub(r"[^A-Za-z0-9.:-]", "", self.headers.get("Host", ""))
        return f"https://{host or 'localhost'}"

    def _ler_corpo(self) -> bytes | None:
        try:
            tamanho = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        if not 0 <= tamanho <= MAX_BODY:
            return None
        return self.rfile.read(tamanho)

    def _form(self) -> dict[str, str]:
        from urllib.parse import parse_qs
        corpo = self._ler_corpo() or b""
        try:
            campos = parse_qs(corpo.decode("utf-8"), keep_blank_values=True)
        except UnicodeDecodeError:
            return {}
        return {k: v[0] for k, v in campos.items()}

    def _erro_oauth(self, status: int, erro: str) -> None:
        self._json(status, {"error": erro})

    def _oauth_get(self, caminho: str) -> bool:
        base = self._base()
        if caminho in ("/.well-known/oauth-protected-resource",
                       "/.well-known/oauth-protected-resource/mcp"):
            self._json(200, {"resource": base + PATH,
                             "authorization_servers": [base],
                             "bearer_methods_supported": ["header"],
                             "scopes_supported": [muse.ESCOPO],
                             "resource_name": "AutoNF (auditoria das notas)"})
            return True
        if caminho in ("/.well-known/oauth-authorization-server",
                       "/.well-known/oauth-authorization-server/mcp"):
            self._json(200, {
                "issuer": base,
                "authorization_endpoint": base + "/authorize",
                "token_endpoint": base + "/token",
                "registration_endpoint": base + "/register",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none"],
                "scopes_supported": [muse.ESCOPO]})
            return True
        if caminho == "/authorize":
            from urllib.parse import parse_qs, urlsplit
            campos = {k: v[0] for k, v in parse_qs(
                urlsplit(self.path).query, keep_blank_values=True).items()}
            self._autorizar(campos, enviado=False)
            return True
        return False

    def _pagina_autorizar(self, status: int, campos: dict, erro: str = "") -> None:
        import html as _html
        ocultos = "".join(
            f'<input type="hidden" name="{_html.escape(k)}" value="{_html.escape(v)}">'
            for k, v in campos.items() if k not in ("senha", "ok"))
        aviso = f"<p style='color:#b00'>{_html.escape(erro)}</p>" if erro else ""
        corpo = ("<!doctype html><html lang=pt-BR><meta charset=utf-8>"
                 "<meta name=viewport content='width=device-width,initial-scale=1'>"
                 "<meta name=robots content=noindex><title>AutoNF</title>"
                 "<body style='font-family:system-ui,sans-serif;max-width:26em;"
                 "margin:3em auto;padding:0 1em'><h2>Conectar o AutoNF</h2>"
                 "<p>Um assistente quer ler as notas fiscais desta lavanderia "
                 "(somente leitura, dados mascarados).</p>"
                 f"{aviso}<form method=post>{ocultos}"
                 "<label>Senha de conexão (está no painel do AutoNF)<br>"
                 "<input type=password name=senha autofocus required "
                 "style='font-size:1.1em;width:100%;margin:.4em 0 1em'></label>"
                 "<button name=ok value=1 style='font-size:1.1em'>Autorizar"
                 "</button></form>").encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(corpo)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'unsafe-inline'; "
                         "form-action 'self'")
        self.end_headers()
        self.wfile.write(corpo)

    def _autorizar(self, campos: dict, *, enviado: bool) -> None:
        estado = muse.EstadoOAuth(self.cfg.data_dir)
        cid, retorno = campos.get("client_id", ""), campos.get("redirect_uri", "")
        permitidos = estado.retornos(cid)
        # An error before the return address is checked goes on the page,
        # never to an address we did not verify.
        if permitidos is None or retorno not in permitidos \
                or retorno not in muse.RETORNOS:
            self._json(400, {"error": "invalid_request"})
            return
        if campos.get("response_type") != "code" \
                or campos.get("code_challenge_method") != "S256" \
                or not campos.get("code_challenge"):
            self._json(400, {"error": "invalid_request"})
            return
        if not enviado:
            self._pagina_autorizar(200, campos)
            return
        who = self._who()
        if self.throttle.blocked(who):
            self._pagina_autorizar(429, campos, "Tentativas demais. Espere.")
            return
        time.sleep(self.throttle.delay(who))
        if not muse.senha_confere(self.cfg.data_dir, campos.get("senha", "")):
            self.throttle.fail(who)
            log.warning("MCP authorization from %s refused: wrong password", who)
            self._pagina_autorizar(401, campos, "Senha errada.")
            return
        self.throttle.clear(who)
        codigo = secrets.token_urlsafe(32)
        agora = time.time()
        with _CODIGOS_TRAVA:
            for h in [h for h, c in _CODIGOS.items() if c.vence <= agora]:
                del _CODIGOS[h]
            _CODIGOS[token_hash(codigo)] = muse.Codigo(
                cid, retorno, campos["code_challenge"], agora + muse.CODIGO_VALIDADE)
        from urllib.parse import urlencode
        destino = {"code": codigo}
        if campos.get("state"):
            destino["state"] = campos["state"]
        log.info("MCP authorization granted from %s", who)
        sep = "&" if "?" in retorno else "?"
        self.send_response(302)
        self.send_header("Location", f"{retorno}{sep}{urlencode(destino)}")
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _registrar(self) -> None:
        try:
            meta = json.loads(self._ler_corpo() or b"")
        except (ValueError, UnicodeDecodeError):
            meta = None
        if not isinstance(meta, dict):
            self._erro_oauth(400, "invalid_client_metadata")
            return
        retornos = meta.get("redirect_uris")
        if not isinstance(retornos, list) or not retornos or not all(
                isinstance(u, str) and u in muse.RETORNOS for u in retornos):
            self._erro_oauth(400, "invalid_redirect_uri")
            return
        nome = str(meta.get("client_name") or "")[:80]
        cid = muse.EstadoOAuth(self.cfg.data_dir).registrar_cliente(nome, retornos)
        log.info("MCP client registered: %s", nome)
        self._json(201, {"client_id": cid, "client_id_issued_at": int(time.time()),
                         "client_name": nome, "redirect_uris": retornos,
                         "token_endpoint_auth_method": "none",
                         "grant_types": ["authorization_code", "refresh_token"],
                         "response_types": ["code"]})

    def _token(self) -> None:
        campos = self._form()
        agora = time.time()
        estado = muse.EstadoOAuth(self.cfg.data_dir)
        tipo = campos.get("grant_type")
        if tipo == "authorization_code":
            with _CODIGOS_TRAVA:
                reg = _CODIGOS.pop(token_hash(campos.get("code", "")), None)
            if reg is None or reg.vence <= agora \
                    or (campos.get("client_id") and campos["client_id"] != reg.cliente) \
                    or (campos.get("redirect_uri") and campos["redirect_uri"] != reg.retorno) \
                    or not hmac.compare_digest(
                        muse.pkce(campos.get("code_verifier", "")), reg.desafio):
                self._erro_oauth(400, "invalid_grant")
                return
            self._json(200, estado.emitir(reg.cliente, agora))
            return
        if tipo == "refresh_token":
            cid = estado.trocar_renovacao(campos.get("refresh_token", ""), agora)
            if not cid:
                self._erro_oauth(400, "invalid_grant")
                return
            self._json(200, estado.emitir(cid, agora))
            return
        self._erro_oauth(400, "unsupported_grant_type")

    def do_GET(self) -> None:  # noqa: N802
        caminho = self.path.split("?")[0]
        if muse.ligado(self.cfg.data_dir) and self._oauth_get(caminho):
            return
        # No server-initiated stream: this server never has anything to push.
        if caminho == PATH:
            self._json(405, None, {"Allow": "POST"})
        else:
            self._json(404, None)

    do_DELETE = do_GET   # no sessions to end

    def do_POST(self) -> None:  # noqa: N802
        caminho = self.path.split("?")[0]
        if caminho in ("/register", "/authorize", "/token"):
            if not muse.ligado(self.cfg.data_dir):
                self._json(404, None)
            elif caminho == "/register":
                self._registrar()
            elif caminho == "/token":
                self._token()
            else:
                self._autorizar(self._form(), enviado=True)
            return
        if caminho != PATH:
            self._json(404, None)
            return
        if not self._autorizado():
            return
        versao = self.headers.get("Mcp-Protocol-Version")
        if versao and versao not in PROTOCOLOS:
            self._json(400, _erro(None, -32600,
                                  f"versão do protocolo não suportada: {versao}"))
            return
        try:
            tamanho = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            tamanho = -1
        if not 0 < tamanho <= MAX_BODY:
            self._json(413 if tamanho > MAX_BODY else 400,
                       _erro(None, -32600, "corpo ausente ou grande demais"))
            return
        try:
            msg = json.loads(self.rfile.read(tamanho))
        except (ValueError, UnicodeDecodeError):
            self._json(400, _erro(None, -32700, "JSON inválido"))
            return
        resposta = despachar(self.cfg, msg)
        if isinstance(msg, dict) and msg.get("method") == "tools/call":
            # The tool name only: arguments can hold a CPF (§4.7, §7 logs).
            log.info("tools/call %s from %s",
                     (msg.get("params") or {}).get("name"), self._who())
        if resposta is None:
            self._json(202, None)
        else:
            self._json(200, resposta)


# Authorization codes live a few minutes and only in this process.
_CODIGOS: dict[str, "muse.Codigo"] = {}
_CODIGOS_TRAVA = threading.Lock()


def build(cfg: Config, host: str, port: int) -> ThreadingHTTPServer:
    handler = type("Handler", (_Handler,), {
        "cfg": cfg, "esperado": token_configurado(),
        "throttle": auth.Throttle()})
    return ThreadingHTTPServer((host, port), handler)


def serve(cfg: Config, host: str, port: int) -> None:
    srv = build(cfg, host, port)
    if srv.RequestHandlerClass.esperado is None:
        log.warning("%s is not set: every MCP request answers 503. Mint one "
                    "with `washfiscal mcp-token`.", TOKEN_ENV)
    log.info("MCP auditoria em http://%s:%d%s (ambiente %s, somente leitura)",
             host, port, PATH, cfg.ambiente)
    srv.serve_forever()
