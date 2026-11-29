"""A health report he can send for support, and read first (spec §8.4).

Support without seeing: this is the only thing that leaves his PC for
support, and only if he sends it. It is built by **allowlist**: each field is
copied out of the probe on purpose, so a field the probe gains tomorrow is
absent here until somebody decides it is safe. No CNPJ, no names, no logins,
no documents, no chaves, no money amounts (counts only), no log text (log
lines can carry a customer's first name; the warning about an ambiguous
registry name does).
"""

from __future__ import annotations

import json
import platform
import sys
from datetime import datetime


def redigir(doc: dict, servico: str | None = None) -> dict:
    d = doc.get("dinheiro", {})
    s = doc.get("sinais", {})
    seq = d.get("sequencia", {})
    cert = doc.get("certificado", {})
    ali = doc.get("aliquota", {})
    sal = doc.get("saldo", {})
    log = doc.get("log", {})
    niveis: dict[str, int] = {}
    for linha in log.get("linhas", []):
        chave = f"{linha.get('fluxo')}:{linha.get('nivel')}"
        niveis[chave] = niveis.get(chave, 0) + 1
    return {
        "gerado_em": datetime.now().astimezone().isoformat(timespec="seconds"),
        "servico": servico,
        "ambiente": doc.get("ambiente"),
        "role": doc.get("role"),
        "emit_since_definido": bool(doc.get("emit_since")),
        "processos": doc.get("processos"),
        "certificado_dias": cert.get("dias"),
        "aliquota": {"stale": ali.get("stale"), "dias": ali.get("dias"),
                     "fonte": ali.get("fonte")},
        "ingest": {"idade_s": s.get("ingest", {}).get("idade_s"),
                   "stale": s.get("ingest", {}).get("stale")},
        "ancora_bloqueada": bool(s.get("ancora", {}).get("desde")),
        "danfse_render_ok": s.get("danfse_render", {}).get("ok"),
        "backlog": {"lavagens": d.get("backlog_lavagens", {}).get("n"),
                    "recargas": d.get("backlog_recargas", {}).get("n")},
        "nao_declarado_n": d.get("nao_declarado", {}).get("n"),
        "notas_por_status": {k: v.get("n") for k, v in d.get("notas", {}).items()},
        "sequencia": {"lacunas": seq.get("lacunas"),
                      "linhas": seq.get("linhas"),
                      "coerente": seq.get("reservado") == seq.get("ultimo")},
        "verificacoes": {k: d.get(k) for k in (
            "nota_com_duas_vendas", "carteira_com_nota", "marca_nula",
            "ambiente_nulo")},
        "saldo": {"abertos": sal.get("abertos"),
                  "varredura_ha_horas": sal.get("varredura_ha_horas")},
        "solicitacoes": doc.get("solicitacoes"),
        "integridade": doc.get("integridade"),
        "logs_uso": doc.get("logs_uso"),
        "log_linhas_por_nivel": niveis,
        "portal_inalcancavel": log.get("portal_inalcancavel"),
    }


def _estado_servico() -> str | None:
    if sys.platform != "win32":
        return None
    import os
    import subprocess
    from . import locais
    raiz = os.environ.get("SystemRoot") or r"C:\Windows"
    r = subprocess.run([os.path.join(raiz, "System32", "sc.exe"), "query",
                        locais.SERVICO], capture_output=True, text=True)
    for linha in r.stdout.splitlines():
        if "STATE" in linha or "ESTADO" in linha:
            return linha.split()[-1]
    return "ausente"


def main() -> int:
    import washfiscal
    from washfiscal.vigia import sonda
    from . import __version__, instalacao
    try:
        cfg = instalacao.config_washfiscal()
        doc = sonda.coletar(cfg, sonda.desde_do_argumento(None))
    except instalacao.ConfigInvalida as exc:
        print(f"A instalação não está completa: {exc}")
        return 1
    except Exception as exc:
        # Typically no database yet (the daemon creates it) or no permission:
        # this reads the service's folder and needs an administrator prompt.
        print(f"Não consegui ler o estado do sistema: {type(exc).__name__}. "
              "Rode como administrador; se o serviço acabou de ser instalado, "
              "espere ele criar o banco de dados.")
        return 1
    rel = redigir(doc, _estado_servico())
    rel["versoes"] = {"autonf": __version__,
                      "washfiscal": washfiscal.__version__,
                      "python": platform.python_version(),
                      "sistema": platform.platform()}
    print("Relatório de diagnóstico do AutoNF. Não contém CNPJ, nomes, "
          "logins, documentos nem valores. Leia antes de enviar.\n")
    print(json.dumps(rel, ensure_ascii=False, indent=2))
    return 0
