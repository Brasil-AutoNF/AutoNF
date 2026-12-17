"""The Windows service around `Supervisor` (spec §6.1). Windows only.

Runs as the virtual account `NT SERVICE\\AutoNF`: no password to
manage, no rights beyond what is granted to it by SID, which is exactly the
data folders (`acl`). Not LocalSystem: a bug in a web page served from this
process must not be a bug running as the most privileged account on the PC.

Registered with `sc.exe` by absolute path (never a bare name: an elevated
command run from a writable folder would execute a planted `sc.exe` first,
the same reason `washfiscal.segredo` calls `whoami` by full path).
"""

from __future__ import annotations

import os
import subprocess
import sys

from . import locais


def _sc(*args: str, verificar: bool = True) -> subprocess.CompletedProcess:
    raiz = os.environ.get("SystemRoot") or r"C:\Windows"
    return subprocess.run([os.path.join(raiz, "System32", "sc.exe"), *args],
                          capture_output=True, text=True, check=verificar)


EXE_SERVICO = "autonf-servico.exe"


def comando_servico() -> list[str]:
    """The service's own exe when frozen (it sits next to `autonf.exe`), so
    the service and every process it starts carry the service's name."""
    from pathlib import Path
    from .supervisor import comando_autonf
    if getattr(sys, "frozen", False):
        return [str(Path(sys.executable).with_name(EXE_SERVICO))]
    return comando_autonf()


def linha_de_comando() -> str:
    partes = comando_servico() + ["servico"]
    return " ".join(f'"{p}"' if " " in p else p for p in partes)


def instalar() -> None:
    """Create (or re-point) the service and start it. Idempotent."""
    existe = _sc("query", locais.SERVICO, verificar=False).returncode == 0
    if existe:
        _sc("stop", locais.SERVICO, verificar=False)
        _sc("config", locais.SERVICO, "binPath=", linha_de_comando(),
            "start=", "auto", "obj=", locais.CONTA_SERVICO)
    else:
        _sc("create", locais.SERVICO, "binPath=", linha_de_comando(),
            "start=", "auto", "obj=", locais.CONTA_SERVICO,
            "DisplayName=", locais.SERVICO_EXIBICAO)
    _sc("description", locais.SERVICO,
        "Lê as vendas da lavanderia e emite as notas fiscais de serviço. "
        "Parar este serviço para a emissão.")
    _sc("sidtype", locais.SERVICO, "unrestricted")
    # Restart after a crash: 1 min, 1 min, then 5 min; counter reset daily.
    _sc("failure", locais.SERVICO, "reset=", "86400",
        "actions=", "restart/60000/restart/60000/restart/300000")
    _sc("start", locais.SERVICO)


def existe() -> bool:
    """Whether an AutoNF service is registered. False off Windows."""
    if os.name != "nt":
        return False
    return _sc("query", locais.SERVICO, verificar=False).returncode == 0


def remover() -> None:
    """Stop and delete the service. The data folder is never touched: in
    produção it is the fiscal record (spec §10.1)."""
    _sc("stop", locais.SERVICO, verificar=False)
    _sc("delete", locais.SERVICO, verificar=False)


def hospedar() -> int:
    """Entry point when the Service Control Manager starts us."""
    import servicemanager
    import win32event
    import win32service
    import win32serviceutil

    from .supervisor import Supervisor, configurar_log

    class ServicoAutoNF(win32serviceutil.ServiceFramework):
        _svc_name_ = locais.SERVICO
        _svc_display_name_ = locais.SERVICO_EXIBICAO

        def __init__(self, args):
            super().__init__(args)
            self.evento = win32event.CreateEvent(None, 0, 0, None)

        def SvcStop(self):
            self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING,
                                     waitHint=60_000)
            win32event.SetEvent(self.evento)

        # Turning the PC off is a shutdown, not a stop. Without this handler
        # pywin32 does not subscribe to it and Windows just kills the service,
        # leaving the decrypted key on disk until the next start.
        SvcShutdown = SvcStop

        def SvcDoRun(self):
            configurar_log()

            def parar_quando(segundos: float) -> bool:
                return win32event.WaitForSingleObject(
                    self.evento, int(segundos * 1000)) == win32event.WAIT_OBJECT_0

            Supervisor().rodar(parar_quando)

    servicemanager.Initialize()
    servicemanager.PrepareToHostSingle(ServicoAutoNF)
    servicemanager.StartServiceCtrlDispatcher()
    return 0


if __name__ == "__main__":
    sys.exit(hospedar())
