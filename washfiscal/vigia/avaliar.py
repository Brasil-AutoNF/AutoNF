"""Turn one probe into the few things worth saying (CONTRACT §7, "vigia").

Pure: a state dict and a reading in, a new state and a list of messages out.
No I/O, no clock of its own, so every rule below has a test.

The monitor speaks on **transitions only**. A condition that starts must hold
for its `limiar` consecutive probes before it becomes an ALERTA, and it says
NORMALIZADO once when it ends; in between it is silent. A signal that repeats
itself every five minutes is one nobody reads by the day it matters, which is
the §4.6b/§7 lesson this module is built around.

The thresholds are calibrated on the box's measured behaviour, not guessed:

- **inalcançável: 3 probes.** The site loses its internet for a few minutes at
  ~02:00 most nights (28 of ~105 portal-unreachable warnings, 2026-09-22).
- **nao_declarado: 4 probes.** An `unknown` settles on the next resolve pass
  (`RESOLVE_INTERVAL`, 300 s), and SEFIN read timeouts retransmit within a
  minute; only one that outlives two passes is news.
- **backlog: older than 10 min.** Emission takes 1-2 min, worst 134 s measured.
- **ingest cego: at once.** `stale` already means 15 minutes without a poll.

What it never does: decide that money is fine. Every money condition alerts on
the first reading that holds it for its threshold, and nothing here can
suppress one. Suppression exists only for *log lines* whose condition is
already watched by a structured signal (a SEFIN timeout is watched by
`nao_declarado`, a portal timeout by the ingest age), so the line adds nothing.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

ALERTA = "ALERTA"
NORMALIZADO = "NORMALIZADO"
EVENTO = "EVENTO"
AVISO = "AVISO"
DIARIO = "DIARIO"

HORA_DIARIO = 8
BACKLOG_MAX_S = 600
DANFSE_QUEBRADO_S = 600
VARREDURA_MAX_H = 30
CERT_CRITICO_DIAS = 7
CERT_AVISO_DIAS = 30
RECARGA_FALHAS_SEGUIDAS = 3
MAX_LINHAS_AVISO = 5


@dataclass(frozen=True)
class Mensagem:
    nivel: str
    chave: str
    texto: str


def _brl(cents: int) -> str:
    inteiro, centavos = divmod(abs(int(cents)), 100)
    s = f"{inteiro:,}".replace(",", ".")
    return f"{'-' if cents < 0 else ''}R$ {s},{centavos:02d}"


def estado_inicial() -> dict:
    return {"versao": 1, "condicoes": {}, "boot_id": None,
            "container_inicio": None, "reinicios": None, "rejeitadas": None,
            "processos_vistos": [], "cursor": None,
            "recarga_falhas_seguidas": 0, "diario_em": None,
            "ultima_sonda_ok": None}


# --- log lines --------------------------------------------------------------

# (substring, category). First match wins. "cobertos" are lines whose condition
# a structured signal already watches — reporting them too would say the same
# thing twice, the second time without the threshold.
_CLASSES = (
    ("SEFIN rejected DPS", "rejeicao"),
    ("Recharge poll failed", "recarga"),
    ("SEFIN transmit failed", "coberto"),        # → nao_declarado
    ("portal unreachable", "coberto"),           # → ingest age
    ("ingest failed; other phases", "coberto"),  # → ingest age
    ("A1 certificate", "coberto"),               # → certificado
    ("DANFSe BROKEN", "coberto"),                # → danfse_quebrado
    ("Registry refresh failed while trying to identify", "coberto"),  # §4.4
)


def classificar(linha: dict) -> str:
    if linha.get("fluxo") == "audit":
        return "seguranca"
    msg = linha.get("msg", "")
    for trecho, classe in _CLASSES:
        if trecho in msg:
            return classe
    return "mostrar"


# --- conditions -------------------------------------------------------------

def condicoes(host: dict, sonda: dict, estado: dict) -> dict[str, tuple[int, str]]:
    """Every condition that holds on this reading: key → (threshold, text)."""
    c: dict[str, tuple[int, str]] = {}

    if host.get("estado") != "running":
        c["container"] = (2, f"container {host.get('container') or '?'} "
                             f"não está rodando ({host.get('estado') or 'ausente'})")

    procs = sonda.get("processos", {})
    for nome in estado.get("processos_vistos", []):
        if procs.get(nome, 0) == 0:
            limiar = 2 if nome == "daemon" else 3
            c[f"processo:{nome}"] = (limiar, f"processo {nome} ausente no container"
                                     + (" — nada é lido nem emitido"
                                        if nome == "daemon" else ""))

    s = sonda.get("sinais", {})
    ing = s.get("ingest", {})
    if ing.get("stale"):
        hora = sonda.get("hora_local")
        prazo = (" — após a meia-noite as recargas de hoje não podem mais ser "
                 "lidas (o relatório só serve o dia corrente)"
                 if hora == 23 else "")
        c["ingest_cego"] = (1, f"sem leitura do portal há "
                               f"{(ing.get('idade_s') or 0) // 60} min{prazo}")
    elif ing.get("stale") is None:
        c["ingest_cego"] = (2, "nenhuma ingestão registrada (last_ingest_ok ausente)")

    d = sonda.get("dinheiro", {})
    for chave, rotulo in (("backlog_lavagens", "lavagem(ns)"),
                          ("backlog_recargas", "recarga(s)")):
        f = d.get(chave, {})
        idade = f.get("mais_antiga_ha_s")
        if f.get("n") and idade is not None and idade > BACKLOG_MAX_S:
            c[chave] = (1, f"{f['n']} {rotulo} sem nota ({_brl(f['cents'])}), "
                           f"a mais antiga há {idade // 60} min")
    ret = d.get("retidas", {})
    if ret.get("n"):
        # §4.2d: waiting on the operator, not on the emitter. Raised at once:
        # nothing clears it but a person opening the panel.
        c["retidas"] = (1, f"{ret['n']} venda(s) ({_brl(ret['cents'])}) "
                           "aguardando sua decisão no painel (Vendas retidas)")
    nd = d.get("nao_declarado", {})
    if nd.get("n"):
        numeros = ", ".join(f"nº {n['n_dps']} {n['status']}"
                            for n in nd.get("notas", [])[:5])
        c["nao_declarado"] = (4, f"{_brl(nd['cents'])} com nota não autorizada "
                                 f"({numeros})")
    seq = d.get("sequencia", {})
    if seq.get("linhas"):
        problemas = []
        if seq.get("lacunas"):
            problemas.append(f"{seq['lacunas']} lacuna(s)")
        if seq.get("distintos") != seq.get("linhas"):
            problemas.append("número repetido")
        if seq.get("reservado") != seq.get("ultimo"):
            problemas.append(f"reservado {seq.get('reservado')} ≠ "
                             f"maior nota {seq.get('ultimo')}")
        if problemas:
            c["sequencia"] = (1, f"série {seq.get('serie')}: "
                                 + ", ".join(problemas))
    for chave, texto in (
            ("nota_com_duas_vendas", "nota(s) ligada(s) a duas vendas — "
                                     "dinheiro de duas vendas numa declaração"),
            ("carteira_com_nota", "lavagem(ns) de carteira com nota — "
                                  "declarada(s) duas vezes (§2)"),
            ("marca_nula", "lavagem(ns) sem bandeira — passa(m) pelo filtro "
                           "'Private Label' (§6)"),
            ("ambiente_nulo", "venda(s) sem ambiente carimbado (§4.2c)")):
        if d.get(chave):
            c[chave] = (1, f"{d[chave]} {texto}")

    anc = s.get("ancora", {})
    if anc.get("aplicavel") and anc.get("desde"):
        c["ancora"] = (1, f"EMISSÃO BLOQUEADA pela âncora desde {anc['desde']} "
                          f"UTC: {anc.get('motivo') or 'sem motivo'}")
    df = s.get("danfse_falhando", {})
    if (df.get("idade_s") or 0) >= DANFSE_QUEBRADO_S:
        c["danfse_quebrado"] = (1, f"DANFSe falhando há {df['idade_s'] // 60} min "
                                   "(o daemon marcou)")
    dr = s.get("danfse_render", {})
    if dr.get("ok") is False:
        c["danfse_render"] = (2, f"DANFSe da nota nº {dr.get('n_dps')} não "
                                 f"renderiza: {dr.get('erro')}")

    cert = sonda.get("certificado", {})
    dias = cert.get("dias")
    if dias is None:
        c["certificado"] = (1, "não foi possível ler a validade do A1")
    elif dias <= CERT_CRITICO_DIAS:
        c["certificado"] = (1, f"A1 vence em {dias} dia(s) ({cert.get('expira')}) "
                               "— a emissão PARA quando vencer")

    sal = sonda.get("saldo", {})
    if sal.get("ok") is False:
        abertos = ", ".join(f"{k} {v}" for k, v in sal.get("abertos", {}).items() if v)
        c["saldo"] = (1, f"carteira com crédito sem explicação "
                         f"({_brl(sal.get('nao_explicado_cents', 0))}; {abertos}) "
                         "— `washfiscal saldo`")
    idade_h = sal.get("varredura_ha_horas")
    if sal.get("ultima_varredura") is None or (idade_h or 0) > VARREDURA_MAX_H:
        c["varredura"] = (1, "detector de saldo sem varredura recente "
                             f"({sal.get('ultima_varredura') or 'nunca'}) — "
                             "zero alertas não quer dizer nada")

    sol = sonda.get("solicitacoes", {})
    if sol.get("recusadas"):
        c["solicitacoes_recusadas"] = (1, f"{sol['recusadas']} pedido(s) do "
                                          "painel recusado(s) pelo daemon")
    if sol.get("pendentes"):
        c["solicitacoes_pendentes"] = (3, f"{sol['pendentes']} pedido(s) do "
                                          "painel esperando o daemon")

    if sonda.get("integridade") not in (None, "ok"):
        c["integridade"] = (1, f"PRAGMA quick_check: {sonda['integridade']}")

    if estado.get("recarga_falhas_seguidas", 0) >= RECARGA_FALHAS_SEGUIDAS or (
            estado.get("recarga_falhas_seguidas", 0) >= 1
            and sonda.get("hora_local") == 23):
        c["recarga_cega"] = (1, "a leitura de recargas falha há "
                                f"{estado['recarga_falhas_seguidas']} sondagens "
                                "seguidas — o relatório só serve o dia corrente")
    return c


# --- the transition machine -------------------------------------------------

def _transicionar(estado: dict, ativas: dict[str, tuple[int, str]],
                  agora: str, congeladas: bool = False) -> list[Mensagem]:
    """Advance every condition one probe. With `congeladas`, conditions that
    are not in `ativas` are left alone rather than cleared: an unreachable box
    tells us nothing about them either way."""
    msgs = []
    atual = estado["condicoes"]
    for chave, (limiar, texto) in ativas.items():
        c = atual.setdefault(chave, {"desde": agora, "vezes": 0,
                                     "alertado": False})
        c["vezes"] += 1
        c["texto"] = texto
        if not c["alertado"] and c["vezes"] >= limiar:
            c["alertado"] = True
            msgs.append(Mensagem(ALERTA, chave, texto))
    if not congeladas:
        for chave in [k for k in atual if k not in ativas]:
            if atual[chave]["alertado"]:
                msgs.append(Mensagem(NORMALIZADO, chave,
                                     f"{chave}: normalizado (ativo desde "
                                     f"{atual[chave]['desde']})"))
            del atual[chave]
    return msgs


def avaliar(estado: dict | None, leitura: dict, agora: datetime
            ) -> tuple[dict, list[Mensagem]]:
    """One probe. `leitura` is {"ok": False, "erro": ...} when the box could
    not be read, else {"ok": True, "host": {...}, "sonda": {...}}."""
    estado = dict(estado or estado_inicial())
    estado["condicoes"] = {k: dict(v) for k, v in estado.get("condicoes", {}).items()}
    carimbo = agora.isoformat(timespec="seconds")
    msgs: list[Mensagem] = []

    if not leitura.get("ok"):
        erro = leitura.get("erro") or "sem resposta"
        chave = "inalcancavel" if leitura.get("etapa", "ssh") == "ssh" else "sonda"
        limiar = 3 if chave == "inalcancavel" else 2
        texto = (f"box inalcançável: {erro}" if chave == "inalcancavel"
                 else f"a sonda não respondeu: {erro}")
        msgs += _transicionar(estado, {chave: (limiar, texto)}, carimbo,
                              congeladas=True)
        return estado, msgs

    host, sonda = leitura.get("host", {}), leitura.get("sonda", {})
    # Reachable again: the reachability conditions end here, and a recovery
    # after an alert says how to tell "down" from "blind" (health runbook).
    for chave in ("inalcancavel", "sonda"):
        c = estado["condicoes"].pop(chave, None)
        if c and c["alertado"]:
            msgs.append(Mensagem(NORMALIZADO, chave,
                                 f"box respondendo de novo (sem resposta desde "
                                 f"{c['desde']}); uptime "
                                 f"{int(host.get('uptime_s') or 0) // 3600} h"))

    # Events: things that happened, not states that hold.
    boot = host.get("boot_id")
    if estado.get("boot_id") and boot and boot != estado["boot_id"]:
        msgs.append(Mensagem(EVENTO, "reboot",
                             f"o box REINICIOU (uptime {int(host.get('uptime_s') or 0) // 60} "
                             "min). Queda de energia ou reboot limpo: "
                             "`journalctl --list-boots` e `journalctl -b -1 -n 25` "
                             "no host"))
    inicio = host.get("iniciado_em")
    if (estado.get("container_inicio") and inicio
            and inicio != estado["container_inicio"]):
        msgs.append(Mensagem(EVENTO, "container",
                             f"o container reiniciou ({inicio}); deploy ou queda "
                             "— veja o daemon.log"))
    rej = (sonda.get("dinheiro", {}).get("notas", {}).get("rejected", {}) or {}).get("n", 0)
    if estado.get("rejeitadas") is not None and rej > estado["rejeitadas"]:
        msgs.append(Mensagem(ALERTA, "rejeitada",
                             f"{rej - estado['rejeitadas']} nota(s) nova(s) "
                             "REJEITADA(S) — fila morta, não se cura sozinha "
                             "(§4.2); veja `washfiscal audit`"))
    estado.update(boot_id=boot or estado.get("boot_id"),
                  container_inicio=inicio or estado.get("container_inicio"),
                  rejeitadas=rej)
    vistos = set(estado.get("processos_vistos", []))
    vistos |= {n for n, q in sonda.get("processos", {}).items() if q}
    estado["processos_vistos"] = sorted(vistos)

    # Log lines past the cursor.
    log = sonda.get("log", {})
    mostrar, seguranca, recarga = [], [], False
    for linha in log.get("linhas", []):
        classe = classificar(linha)
        if classe == "mostrar":
            mostrar.append(linha)
        elif classe == "seguranca":
            seguranca.append(linha)
        elif classe == "recarga":
            recarga = True
        elif classe == "rejeicao":
            mostrar.append(linha)
    estado["recarga_falhas_seguidas"] = (
        estado.get("recarga_falhas_seguidas", 0) + 1 if recarga else 0)
    if log.get("ultimo"):
        estado["cursor"] = log["ultimo"]
    for rotulo, linhas, nivel in (("erro(s) novo(s) no log", mostrar, AVISO),
                                  ("linha(s) no registro de segurança",
                                   seguranca, AVISO)):
        if linhas:
            corpo = "\n".join(f"{l['ts'][:19]} {l['nivel']} {l['msg'][:160]}"
                              for l in linhas[:MAX_LINHAS_AVISO])
            extra = (f"\n(+{len(linhas) - MAX_LINHAS_AVISO})"
                     if len(linhas) > MAX_LINHAS_AVISO else "")
            msgs.append(Mensagem(nivel, "log", f"{len(linhas)} {rotulo}:\n"
                                 + corpo + extra))
    if log.get("truncado"):
        msgs.append(Mensagem(AVISO, "log", "mais de 200 linhas desde a última "
                                           "sondagem; leia o daemon.log"))

    msgs += _transicionar(estado, condicoes(host, sonda, estado), carimbo)
    estado["ultima_sonda_ok"] = carimbo

    hoje = agora.date().isoformat()
    if agora.hour >= HORA_DIARIO and estado.get("diario_em") != hoje:
        estado["diario_em"] = hoje
        msgs.append(Mensagem(DIARIO, "diario", resumo(sonda, estado)))
    return estado, msgs


def resumo(sonda: dict, estado: dict) -> str:
    """The once-a-day line: proof the monitor itself is alive, and the numbers
    a health check reads first."""
    d = sonda.get("dinheiro", {})
    seq = d.get("sequencia", {})
    cert = sonda.get("certificado", {})
    ali = sonda.get("aliquota", {})
    sal = sonda.get("saldo", {})
    hoje = sonda.get("hoje", {})
    lav, rec = hoje.get("lavagens", {}), hoje.get("recargas", {})
    linhas = [
        f"não declarado {_brl(d.get('nao_declarado', {}).get('cents', 0))}; "
        f"backlog {d.get('backlog_lavagens', {}).get('n', '?')} lavagem(ns) / "
        f"{d.get('backlog_recargas', {}).get('n', '?')} recarga(s)",
        f"série {seq.get('serie')}: {seq.get('primeiro')}..{seq.get('ultimo')}, "
        f"{seq.get('lacunas', '?')} lacuna(s); notas "
        + ", ".join(f"{k} {v.get('n')}" for k, v in sorted(d.get("notas", {}).items())),
        f"hoje até agora: {lav.get('n', 0)} lavagem(ns) {lav.get('ok', 0)} ok, "
        f"{rec.get('n', 0)} recarga(s) {rec.get('ok', 0)} ok",
        f"A1 vence em {cert.get('dias')} dia(s)"
        + (" — RENOVAR" if (cert.get("dias") or 0) <= CERT_AVISO_DIAS else ""),
        f"saldo: varredura há {sal.get('varredura_ha_horas')} h, "
        f"explicados {sal.get('explicados')}",
    ]
    if ali.get("stale"):
        linhas.append(f"alíquota {ali.get('valor')} sem confirmação há "
                      f"{ali.get('dias')} dia(s) — `/aliquota`")
    ativas = [k for k, v in estado.get("condicoes", {}).items() if v.get("alertado")]
    if ativas:
        linhas.append("AINDA ATIVO: " + ", ".join(sorted(ativas)))
    return "\n".join(linhas)
