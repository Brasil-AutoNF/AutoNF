"""Windows smoke test of the INSTALLED program (CI, after a silent install).

Builds a minimal homologação installation with **no certificate and no ERP
login**, so nothing here can reach SEFIN or VendPago: the daemon is held back
by the supervisor (no usable A1) and `PORTALS` is empty. What it proves is
exactly what the Linux suite cannot:

- the service registers under `NT SERVICE\\AutoNF` and starts;
- that account can unseal the DPAPI secret the elevated setup wrote, read the
  config it may not write, and write its own data folder (it logs there);
- the portal answers on loopback, and the panel only once the window asks;
- the service runs from its own exe, `autonf-servico.exe`;
- `cloudflared.exe` (the Muse tunnel) is installed and runs;
- the tray file is written and fresh;
- `autonf.exe wf daemon` refuses to start a second writer;
- uninstalling removes the service and leaves the data folder.

    python packaging/fumaca.py "C:\\Program Files\\AutoNF"
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from autonf import acl, instalacao, locais

PASTA = Path(sys.argv[1])
EXE = PASTA / "autonf.exe"
SC = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "sc.exe"
ICACLS = SC.with_name("icacls.exe")
falhas: list[str] = []


def checar(ok: bool, o_que: str) -> None:
    print(("OK   " if ok else "FALHA ") + o_que, flush=True)
    if not ok:
        falhas.append(o_que)


def http(url: str) -> int | None:
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except OSError:
        return None


def esperar(cond, segundos=120):
    fim = time.time() + segundos
    while time.time() < fim:
        v = cond()
        if v:
            return v
        time.sleep(3)
    return cond()


# 1. The installation the wizard would write, minus the parts that reach out.
from washfiscal import segredo  # noqa: E402
os.environ[segredo.CONTA_ENV] = locais.SID_SERVICO
acl.preparar_pastas()
instalacao.gravar_segredos({"pfx_password": secrets.token_urlsafe(24)})
instalacao.gravar_env({
    "WASHFISCAL_AMBIENTE": "homologacao", "WASHFISCAL_ROLE": "production",
    "WASHFISCAL_POLICY": "off", "WASHFISCAL_ERP": "vendpago",
    "WASHFISCAL_PORTALS": "", "WASHFISCAL_CNPJ": "11222333000181",
    "WASHFISCAL_COD_MUNICIPIO": "3205309", "WASHFISCAL_SERIE_DPS": "1",
    "WASHFISCAL_TIMEZONE": "America/Sao_Paulo",
    "WASHFISCAL_ALIQUOTA_SN": "6.00", "WASHFISCAL_COD_TRIB_NACIONAL": "141001",
})

# 2. The frozen program, as the wizard would call it.
r = subprocess.run([str(EXE), "versao"], capture_output=True, text=True)
checar(r.returncode == 0 and "washfiscal" in r.stdout, f"versao: {r.stdout.strip()}")
checar("AFFERO" in (PASTA / "LICENSE.txt").read_text(encoding="utf-8", errors="replace")
       if (PASTA / "LICENSE.txt").exists() else False, "licença AGPL instalada")
# 0.1.7: the public 0.1.6 installer shipped without it, and the Muse tunnel
# then waits forever at "Abrindo o túnel".
cloudflared = PASTA / locais.EXE_CLOUDFLARED
checar(cloudflared.exists(), "cloudflared.exe instalado (túnel do Muse)")
if cloudflared.exists():
    r = subprocess.run([str(cloudflared), "--version"], capture_output=True, text=True)
    checar(r.returncode == 0, f"cloudflared --version: {(r.stdout or r.stderr).strip()[:120]}")
r = subprocess.run([str(EXE), "wf", "daemon"], capture_output=True, text=True)
checar(r.returncode == 2, "wf daemon recusado fora do serviço")

r = subprocess.run([str(EXE), "instalar-servico"], capture_output=True, text=True)
checar(r.returncode == 0, f"instalar-servico ({r.stderr.strip()[-300:]})")
qc = subprocess.run([str(SC), "qc", locais.SERVICO], capture_output=True, text=True).stdout
checar(locais.CONTA_SERVICO.lower() in qc.lower(), "serviço roda como NT SERVICE\\AutoNF")
checar("AUTO_START" in qc, "início automático")
checar("autonf-servico.exe" in qc.lower(), "serviço roda de autonf-servico.exe")

# 3. It runs, and it can do its job with only the rights it was given.
checar(esperar(lambda: http(f"http://127.0.0.1:{locais.PORTA_PORTAL}/") == 200) is True,
       "portal responde 200 em 127.0.0.1:8392")
time.sleep(15)       # several supervisor passes: the panel must stay down
checar(http(f"http://127.0.0.1:{locais.PORTA_PAINEL}/") is None,
       "painel parado enquanto ninguém pede")
acl_pedidos = subprocess.run([str(ICACLS), str(locais.pasta_pedidos())],
                             capture_output=True, text=True).stdout
checar("Users" in acl_pedidos or "Usuários" in acl_pedidos,
       f"usuários podem pedir o painel:\n{acl_pedidos}")
from autonf import janela  # noqa: E402
checar(janela.pedir_painel(), "pedido do painel gravado")
checar(esperar(lambda: http(f"http://127.0.0.1:{locais.PORTA_PAINEL}/") is not None) is True,
       "painel responde em 127.0.0.1:8393 depois do pedido")
bandeja = locais.arquivo_bandeja()
checar(bool(esperar(bandeja.exists, 150)), "bandeja.json escrito pelo serviço")
if bandeja.exists():
    dados = json.loads(bandeja.read_text(encoding="utf-8"))
    checar(dados.get("cor") in ("verde", "amarelo", "vermelho"), f"bandeja: {dados}")
log = locais.pasta_dados() / "logs" / "servico.log"
checar(log.exists(), "o serviço escreve na pasta de dados")
if log.exists():
    texto = log.read_text(encoding="utf-8", errors="replace")
    checar("sem certificado A1" in texto, "daemon retido sem certificado")
    checar("[portal-serve] iniciado" in texto, "portal-serve iniciado pelo supervisor")
acl_dados = subprocess.run([str(ICACLS), str(locais.pasta_dados())],
                           capture_output=True, text=True).stdout
checar("Users" not in acl_dados and "Usuários" not in acl_dados
       and "(I)" not in acl_dados, f"pasta de dados sem Users e sem herança:\n{acl_dados}")

# 4. Uninstall keeps the data.
desinst = sorted(PASTA.glob("unins*.exe"))
checar(bool(desinst), "desinstalador presente")
if desinst:
    subprocess.run([str(desinst[-1]), "/VERYSILENT", "/SUPPRESSMSGBOXES",
                    "/NORESTART"], check=False)
    esperar(lambda: subprocess.run([str(SC), "query", locais.SERVICO],
                                   capture_output=True).returncode != 0, 60)
    checar(subprocess.run([str(SC), "query", locais.SERVICO],
                          capture_output=True).returncode != 0, "serviço removido")
    checar(locais.arquivo_env().exists() and locais.pasta_dados().exists(),
           "dados e configuração preservados na desinstalação")

if falhas:
    print(f"\n{len(falhas)} falha(s).")
    sys.exit(1)
print("\nFumaça OK.")
