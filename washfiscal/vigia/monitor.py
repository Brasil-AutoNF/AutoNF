"""The dev-machine side: fetch one probe, evaluate it, notify on transitions.

Run by a systemd user timer (`deploy/monitor/`), every five minutes:

    python -m washfiscal.vigia.monitor            # one probe, quiet unless news
    python -m washfiscal.vigia.monitor --resumo   # print the daily line now

It reads the box through the `washfiscal-vigia` SSH alias, whose key is locked
on the box to one forced command (`deploy/monitor/washfiscal-vigia.sh`). That
key has no passphrase on purpose — a timer cannot type one — and it is safe to
leave unlocked because the only thing it can do is print this JSON. It must
never be the root key: `IdentitiesOnly yes` in the alias is what stops ssh
offering the agent's full-access key first and running a shell instead.

Nothing here reads `.env` or builds a `Config`: this machine is the standby
(§4.1), and the monitor needs nothing of it but a place to keep its state.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from . import avaliar

ALVO_PADRAO = "washfiscal-vigia"
TIMEOUT_S = 120
URGENCIA = {avaliar.ALERTA: "critical", avaliar.NORMALIZADO: "normal",
            avaliar.EVENTO: "normal", avaliar.AVISO: "normal",
            avaliar.DIARIO: "low"}


def pasta_estado() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "washfiscal-monitor"


def interpretar(saida: str) -> dict:
    """Split the wrapper's output: `key=value` host lines, then the JSON."""
    if "@@sonda\n" not in saida:
        return {"ok": False, "etapa": "sonda",
                "erro": "resposta sem @@sonda: " + saida.strip()[-200:]}
    cabeca, corpo = saida.split("@@sonda\n", 1)
    host: dict = {}
    for linha in cabeca.splitlines():
        if "=" in linha:
            k, v = linha.split("=", 1)
            host[k.strip()] = v.strip()
    try:
        host["uptime_s"] = float(host.get("uptime_s") or 0)
    except ValueError:
        host["uptime_s"] = 0.0
    try:
        sonda = json.loads(corpo)
    except ValueError:
        return {"ok": False, "etapa": "sonda", "host": host,
                "erro": "JSON ilegível: " + corpo.strip()[-200:]}
    if "erro" in sonda:
        return {"ok": False, "etapa": "sonda", "host": host, "erro": sonda["erro"]}
    return {"ok": True, "host": host, "sonda": sonda}


def sondar(alvo: str, cursor: str | None) -> dict:
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20",
           "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3", alvo]
    if cursor:
        # The forced command reads it from SSH_ORIGINAL_COMMAND and validates
        # it; the space would survive, but a single word leaves nothing to
        # misparse on either side.
        cmd.append(cursor.replace(" ", "T"))
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return {"ok": False, "etapa": "ssh", "erro": f"sem resposta em {TIMEOUT_S} s"}
    except OSError as exc:
        return {"ok": False, "etapa": "ssh", "erro": str(exc)}
    if r.returncode == 255:
        ultima = (r.stderr.strip().splitlines() or ["ssh falhou"])[-1]
        return {"ok": False, "etapa": "ssh", "erro": ultima}
    leitura = interpretar(r.stdout)
    if not leitura["ok"] and r.stderr.strip():
        leitura["erro"] += " | " + r.stderr.strip().splitlines()[-1]
    return leitura


def _gravar(caminho: Path, dados) -> None:
    tmp = caminho.with_suffix(caminho.suffix + ".tmp")
    tmp.write_text(json.dumps(dados, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, caminho)


def notificar(m: avaliar.Mensagem) -> None:
    """Desktop notification through dunst. Best effort: a monitor that dies
    because no notification daemon is up has stopped monitoring."""
    titulo = f"WashFiscal {m.nivel}" + (f": {m.chave}" if m.chave else "")
    # Python encodes argv with the locale's codec, and LANG=pt_BR is Latin-1,
    # which has no em dash: every run from 2026-09-29 07:10 raised here on the
    # container-restart event and never saved its state. Bytes skip that
    # codec; LC_ALL makes notify-send (GOption reads argv in the locale's
    # encoding) take them as the UTF-8 they are.
    argv = ["notify-send", "-a", "washfiscal", "-u",
            URGENCIA.get(m.nivel, "normal"), titulo, m.texto]
    try:
        subprocess.run([a.encode("utf-8") for a in argv],
                       env={**os.environ, "LC_ALL": "C.UTF-8"},
                       timeout=10, check=False, capture_output=True)
    except (OSError, subprocess.TimeoutExpired):
        pass


def rodar(alvo: str, pasta: Path, notifica: bool, resumo_ja: bool) -> int:
    pasta.mkdir(parents=True, exist_ok=True)
    arq_estado = pasta / "estado.json"
    try:
        estado = json.loads(arq_estado.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        estado = None

    leitura = sondar(alvo, (estado or {}).get("cursor"))
    agora = datetime.now().astimezone()
    if resumo_ja:
        if not leitura["ok"]:
            print(f"sem leitura: {leitura.get('erro')}", file=sys.stderr)
            return 1
        print(avaliar.resumo(leitura["sonda"], estado or avaliar.estado_inicial()))
        return 0

    novo, msgs = avaliar.avaliar(estado, leitura, agora)
    if leitura.get("ok"):
        _gravar(pasta / "ultima-sonda.json", leitura)

    # Deliver first, record after, and the notification before anything else.
    # The state marks a condition as announced, so saving it first turned any
    # failure below into an alert never shown and never retried (2026-09-25: a
    # print crash swallowed a saldo alert). The worst case now is one repeat.
    carimbo = agora.isoformat(timespec="seconds")
    with (pasta / "eventos.log").open("a", encoding="utf-8") as registro:
        for m in msgs:
            if notifica:
                notificar(m)
            linha = f"{carimbo} {m.nivel} {m.chave}: {m.texto}"
            registro.write(linha.replace("\n", "\n    ") + "\n")
            print(linha)  # → the journal of the user unit
    _gravar(arq_estado, novo)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="washfiscal-monitor")
    p.add_argument("--alvo", default=ALVO_PADRAO,
                   help=f"ssh alias of the forced-command key (default {ALVO_PADRAO})")
    p.add_argument("--estado", type=Path, default=None,
                   help="state directory (default $XDG_STATE_HOME/washfiscal-monitor)")
    p.add_argument("--sem-notificar", action="store_true",
                   help="print only; no desktop notification")
    p.add_argument("--resumo", action="store_true",
                   help="probe once and print the daily summary; state untouched")
    a = p.parse_args(argv)
    # The user unit inherits LANG=pt_BR, which Python reads as Latin-1, and
    # the alerts carry em dashes: the first real one raised on print. UTF-8 is
    # also what lets journalctl show the accented lines as text, not blobs.
    for fluxo in (sys.stdout, sys.stderr):
        if isinstance(fluxo, io.TextIOWrapper):
            fluxo.reconfigure(encoding="utf-8", errors="replace")
    return rodar(a.alvo, a.estado or pasta_estado(), not a.sem_notificar, a.resumo)


if __name__ == "__main__":
    sys.exit(main())
