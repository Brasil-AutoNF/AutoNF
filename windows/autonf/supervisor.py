"""The service's work: keep `washfiscal` running, and say how it is (spec §6.1).

It replaces `run.sh`, process for process: `daemon`, `portal-serve` and
`audit-serve`, each restarted when it exits, and the daemon held back until a
usable A1 is on disk (an unusable one is a fast crash loop otherwise, since
`Runner` loads the `.pfx` in `__init__`, CONTRACT §7). Differences from
`run.sh`, all deliberate:

- **Backoff grows** (15 s doubling to 5 min) and resets after 10 minutes up.
  `run.sh` sleeps a flat 15 s, which on a laptop that lost its network spends
  the battery restarting a process that cannot do anything.
- **Everything binds 127.0.0.1.** Nothing on this PC listens to the network;
  a customer-facing portal is published only through a tunnel he sets up
  himself (spec §7, Phase 2).
- **cloudflared only for the Muse** (operator 2026-12-16, engine CONTRACT
  §4.9c): `mcp-serve` and a quick tunnel to it run only while the owner's
  "Conectar ao Muse" is on, and the tunnel points at the MCP port, never the
  panel or the portal. Its address changes on every start; this writes it to
  `dados/muse-tunel.json` for the panel.
- **The produção switch the owner scheduled** takes effect here: once its
  midnight passes, the children are restarted with the produção environment
  (`instalacao.virada_efetiva`).
- **The panel runs only while someone is looking at it.** `audit-serve` is
  started when the window asks (`locais.arquivo_pedido_painel`, touched on open
  and every minute while open) and stopped `PAINEL_OCIOSO_APOS` after the last
  touch. On a PC that also runs a browser, a shop's till and the operator's
  e-mail, a server nobody is reading is memory taken for nothing. The daemon
  and the customer portal stay up: one emits, the other answers customers.

Emission does not depend on anyone being logged in: this runs as a Windows
service, and the tray and the window are only views of it.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import estado as estado_mod
from . import instalacao, locais

log = logging.getLogger("autonf.servico")

BACKOFF_INICIAL = 15.0
BACKOFF_MAXIMO = 300.0
ESTAVEL_APOS = 600.0
ESPERA_CERTIFICADO = 30.0
INTERVALO_ESTADO = 60.0
INTERVALO_VIRADA = 30.0
URL_TUNEL = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
GRACA_PARADA = 20.0
PAINEL_OCIOSO_APOS = 20 * 60.0


def comando_autonf() -> list[str]:
    """How to run `autonf` again: the frozen exe, or this interpreter."""
    if getattr(sys, "frozen", False):
        return [sys.executable]
    return [sys.executable, "-m", "autonf"]


@dataclass
class Filho:
    nome: str                       # the name `vigia` counts it under
    argv: list[str]
    precisa_certificado: bool = False
    sob_demanda: bool = False       # runs only while `pedido_recente` says so
    condicao: callable = None       # runs only while this says so (the Muse)
    proc: subprocess.Popen | None = None
    iniciado_em: float = 0.0
    proximo_inicio: float = 0.0
    espera: float = BACKOFF_INICIAL
    avisado_sem_certificado: bool = False


def filhos_padrao() -> list[Filho]:
    base = comando_autonf() + ["wf"]
    return [
        Filho("daemon", base + ["daemon"], precisa_certificado=True),
        Filho("portal-serve", base + ["portal-serve", "--host", "127.0.0.1",
                                     "--port", str(locais.PORTA_PORTAL)]),
        Filho("audit-serve", base + ["audit-serve", "--host", "127.0.0.1",
                                    "--port", str(locais.PORTA_PAINEL)],
              sob_demanda=True),
        Filho("mcp-serve", base + ["mcp-serve", "--host", "127.0.0.1",
                                  "--port", str(locais.PORTA_MCP)],
              condicao=muse_ligado),
        *_filho_tunel(),
    ]


def muse_ligado() -> bool:
    from washfiscal.admin import muse
    return muse.ligado(locais.pasta_dados())


def _filho_tunel() -> list[Filho]:
    """The quick tunnel to `mcp-serve`, and nothing else. What it contacts is
    on the published list (egresso.py): https://api.trycloudflare.com to get
    an address, then https://region1.v2.argotunnel.com or
    https://region2.v2.argotunnel.com to carry it."""
    exe = locais.caminho_cloudflared()
    if exe is None:
        return []
    return [Filho("cloudflared", [
        str(exe), "tunnel", "--no-autoupdate",
        "--logfile", str(locais.arquivo_log_tunel()),
        "--url", f"http://127.0.0.1:{locais.PORTA_MCP}"], condicao=muse_ligado)]


def gravar_tunel(url: str | None, erro: str = "") -> None:
    """What the Muse page shows. Written whole each time (`replace`)."""
    from washfiscal.admin import muse
    destino = locais.pasta_dados() / muse.TUNEL
    tmp = destino.with_suffix(".tmp")
    tmp.write_text(json.dumps({"url": url, "erro": erro,
                               "em": datetime.now().astimezone().isoformat()}),
                   encoding="utf-8")
    tmp.replace(destino)


def url_no_log(caminho: Path | None = None) -> str | None:
    """The quick tunnel's address, as cloudflared logs it once connected."""
    try:
        texto = (caminho or locais.arquivo_log_tunel()).read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        return None
    achados = URL_TUNEL.findall(texto)
    return achados[-1] if achados else None


def painel_pedido_recente(ocioso_apos: float = PAINEL_OCIOSO_APOS) -> bool:
    """Did the window ask for the panel recently? Wall-clock, because the
    request is a file's modification time."""
    try:
        idade = time.time() - locais.arquivo_pedido_painel().stat().st_mtime
    except OSError:
        return False
    return idade < ocioso_apos


def pasta_tmp(nome: str) -> Path:
    """One child's TEMP, so its leftovers can go without touching a sibling's."""
    return locais.pasta_dados() / "tmp" / nome


def limpar_tmp(pasta: Path) -> None:
    """Delete what a process that is gone left in its TEMP: above all the
    decrypted A1 key `load_pfx` writes for mTLS. The engine removes it with
    `atexit`, which never runs here: `terminate` on Windows is
    TerminateProcess, and a power cut asks nobody."""
    try:
        itens = list(pasta.iterdir())
    except OSError:
        return                      # never created: nothing was left
    for item in itens:
        try:
            if item.is_dir() and not item.is_symlink():
                shutil.rmtree(item)
            else:
                item.unlink()
        except OSError as exc:
            log.warning("não consegui apagar o temporário %s: %s",
                        item.name, exc)


def certificado_utilizavel(env: dict[str, str]) -> bool:
    """Can the A1 be opened with the stored password? Asked without
    `load_pfx`, which writes the decrypted key to a temporary file every call."""
    from washfiscal.fiscal.certificate import expira_no_arquivo
    try:
        return expira_no_arquivo(Path(env["WASHFISCAL_PFX_PATH"]),
                                 env["WASHFISCAL_PFX_PASSWORD"]) is not None
    except Exception:
        return False


@dataclass
class Supervisor:
    filhos: list[Filho] = field(default_factory=filhos_padrao)
    ambiente: callable = instalacao.ambiente_processo
    popen: callable = subprocess.Popen
    relogio: callable = time.monotonic
    cert_ok: callable = certificado_utilizavel
    pedido: callable = painel_pedido_recente
    _estado_vigia: dict | None = None
    _proximo_estado: float = 0.0
    _parada_verificada: bool = False
    _virada: tuple | None = None
    _proxima_virada: float = 0.0
    _url_tunel: str | None = None

    def verificar_parada(self, agora: datetime) -> None:
        """Once per start, before the tray file is first rewritten: its age
        is when the previous run stopped."""
        if self._parada_verificada:
            return
        self._parada_verificada = True
        try:
            ultimo = locais.arquivo_bandeja().stat().st_mtime
        except OSError:
            ultimo = None           # a first start, not a night off
        parada = estado_mod.registrar_parada(agora, ultimo)
        if parada:
            log.warning("serviço ficou parado de %s a %s; recargas desse "
                        "período feitas antes de %s não podem ser lidas",
                        parada["desde"], parada["ate"], parada["dia"])

    def conferir_virada(self, agora: float) -> None:
        """Restart every child once the scheduled produção takes effect, so
        none keeps running with the homologação environment."""
        if agora < self._proxima_virada:
            return
        self._proxima_virada = agora + INTERVALO_VIRADA
        try:
            atual = tuple(sorted(instalacao.virada_efetiva(
                instalacao.ler_env()).items()))
        except Exception as exc:
            log.warning("virada: %s", exc)
            return
        anterior, self._virada = self._virada, atual
        if anterior is None or anterior == atual:
            return
        log.warning("passagem para produção em vigor (%s); reiniciando os "
                    "processos", dict(atual).get("WASHFISCAL_EMIT_SINCE"))
        for f in self.filhos:
            if f.proc is not None and f.proc.poll() is None:
                self._encerrar(f)
            f.proc = None
            f.espera = BACKOFF_INICIAL
            f.proximo_inicio = 0.0

    def conferir_tunel(self) -> None:
        """Record the tunnel's address once cloudflared prints it, and clear
        it when the tunnel is down."""
        f = next((f for f in self.filhos if f.nome == "cloudflared"), None)
        if f is None:
            return
        vivo = f.proc is not None and f.proc.poll() is None
        url = url_no_log() if vivo else None
        if url != self._url_tunel:
            self._url_tunel = url
            try:
                gravar_tunel(url)
            except OSError as exc:
                log.warning("túnel do Muse: %s", exc)
            log.info("túnel do Muse: %s", url or "desligado")

    def _ativo(self, f: Filho, pedido: list) -> bool:
        if f.sob_demanda:
            if not pedido:
                pedido.append(bool(self.pedido()))
            return pedido[0]
        if f.condicao is not None:
            try:
                return bool(f.condicao())
            except Exception as exc:
                log.warning("[%s] %s", f.nome, exc)
                return False
        return True

    def passo(self) -> None:
        """One pass: (re)start whatever is down and due."""
        agora = self.relogio()
        self.conferir_virada(agora)
        env = None
        pedido: list = []
        for f in self.filhos:
            if f.sob_demanda or f.condicao is not None:
                if not self._ativo(f, pedido):
                    if f.proc is not None and f.proc.poll() is None:
                        log.info("[%s] não é mais pedido; parado", f.nome)
                        self._encerrar(f)
                    f.proc = None
                    f.espera = BACKOFF_INICIAL
                    f.proximo_inicio = 0.0
                    continue
            if f.proc is not None:
                codigo = f.proc.poll()
                if codigo is None:
                    if agora - f.iniciado_em >= ESTAVEL_APOS:
                        f.espera = BACKOFF_INICIAL
                    continue
                log.warning("[%s] saiu (código %s); reinicia em %.0f s",
                            f.nome, codigo, f.espera)
                f.proc = None
                limpar_tmp(pasta_tmp(f.nome))
                f.proximo_inicio = agora + f.espera
                f.espera = min(f.espera * 2, BACKOFF_MAXIMO)
                continue
            if agora < f.proximo_inicio:
                continue
            # The mark is what lets `autonf wf daemon` run at all (__main__):
            # by hand, a second daemon is a second writer (CONTRACT §4.1).
            env = env or {**self.ambiente(), "AUTONF_FILHO": "1"}
            if f.precisa_certificado and not self.cert_ok(env):
                if not f.avisado_sem_certificado:
                    log.error("[%s] sem certificado A1 utilizável; nenhuma nota "
                              "é lida nem emitida até ele existir", f.nome)
                    f.avisado_sem_certificado = True
                f.proximo_inicio = agora + ESPERA_CERTIFICADO
                continue
            f.avisado_sem_certificado = False
            tmp = pasta_tmp(f.nome)
            tmp.mkdir(parents=True, exist_ok=True)
            if f.nome == "cloudflared":
                # A fresh log, so the address read back is this run's.
                locais.arquivo_log_tunel().parent.mkdir(parents=True, exist_ok=True)
                locais.arquivo_log_tunel().write_text("", encoding="utf-8")
            f.proc = self.popen(f.argv, env={**env, "TEMP": str(tmp),
                                             "TMP": str(tmp)}, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                **_sem_janela())
            f.iniciado_em = agora
            log.info("[%s] iniciado (pid %s)", f.nome, f.proc.pid)
        self.conferir_tunel()

    def vivos(self) -> dict[str, int]:
        """The process counts `vigia` would read off /proc on the box.

        An on-demand child is left out: `avaliar` alerts on any process it has
        seen and then misses, and the panel stopping when the window closes
        is the design, not an outage."""
        contagem = {"daemon": 0, "portal-serve": 0, "cloudflared": 0}
        for f in self.filhos:
            if f.sob_demanda or f.condicao is not None:
                continue            # the Muse being off is a choice, too
            if f.proc is not None and f.proc.poll() is None:
                contagem[f.nome] = contagem.get(f.nome, 0) + 1
        return contagem

    def atualizar_estado(self, cfg_fn=instalacao.config_washfiscal) -> dict:
        """Probe, judge with the monitor's own rules, write the tray file."""
        from washfiscal.vigia import avaliar, sonda
        agora = datetime.now().astimezone()
        self.verificar_parada(agora)
        aviso = estado_mod.aviso_parada(agora, instalacao.DIAS_RECUPERACAO)
        avisos = [aviso] if aviso else []
        estado = self._estado_vigia or avaliar.estado_inicial()
        try:
            cfg = cfg_fn()
            desde = sonda.desde_do_argumento(estado.get("cursor"))
            doc = sonda.coletar(cfg, desde, proc=Path("/sem-proc"))
            doc["processos"] = self.vivos()
            leitura = {"ok": True, "host": {"estado": "running"}, "sonda": doc}
            estado, _ = avaliar.avaliar(estado, leitura, agora)
            self._estado_vigia = estado
            resumo = estado_mod.resumir(estado, doc, agora=agora,
                                        avisos=avisos)
        except Exception as exc:
            log.warning("estado: %s", exc)
            resumo = estado_mod.resumir(
                estado, None, erro="Iniciando: o banco de dados ainda não existe"
                if "unable to open" in str(exc) or "no such" in str(exc)
                else "Não consegui ler o estado do sistema; veja o log do "
                     "serviço", agora=agora)
        estado_mod.gravar(resumo)
        return resumo

    def rodar(self, parar_quando: callable, intervalo: float = 5.0) -> None:
        # No child is running yet, so everything in there is a leftover.
        limpar_tmp(locais.pasta_dados() / "tmp")
        if any(f.nome == "cloudflared" for f in self.filhos):
            try:
                gravar_tunel(None)  # last run's address is dead
            except OSError:
                pass
        while not parar_quando(intervalo):
            try:
                self.passo()
                if self.relogio() >= self._proximo_estado:
                    self._proximo_estado = self.relogio() + INTERVALO_ESTADO
                    self.atualizar_estado()
            except Exception:
                log.exception("passo do supervisor falhou; seguindo")
        log.info("serviço parando")
        self.parar()

    def parar(self) -> None:
        """Ask, then insist. A daemon killed mid-transmission leaves its nota
        `pending`/`unknown`, which `resolve_pending` settles on the next start
        (CONTRACT §4.2: phase 1 is committed before any network call)."""
        for f in self.filhos:
            if f.proc is not None and f.proc.poll() is None:
                f.proc.terminate()
        limite = time.monotonic() + GRACA_PARADA
        for f in self.filhos:
            if f.proc is None:
                continue
            try:
                f.proc.wait(timeout=max(0.0, limite - time.monotonic()))
            except subprocess.TimeoutExpired:
                f.proc.kill()
                f.proc.wait()
            f.proc = None
            limpar_tmp(pasta_tmp(f.nome))

    @staticmethod
    def _encerrar(f: Filho) -> None:
        f.proc.terminate()
        try:
            f.proc.wait(timeout=GRACA_PARADA)
        except subprocess.TimeoutExpired:
            f.proc.kill()
            f.proc.wait()
        limpar_tmp(pasta_tmp(f.nome))


def _sem_janela() -> dict:
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def configurar_log() -> None:
    pasta = locais.pasta_dados() / "logs"
    pasta.mkdir(parents=True, exist_ok=True)
    h = RotatingFileHandler(pasta / "servico.log", maxBytes=1_000_000,
                            backupCount=3, encoding="utf-8")
    h.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s"))
    raiz = logging.getLogger()
    raiz.addHandler(h)
    raiz.setLevel(logging.INFO)
