"""`autonf <comando>`: one program, every role.

    configurar          the setup wizard in a window (spec §5); elevated
    assistente          the same wizard in the console; elevated
    servico             what the Service Control Manager starts
    servico --console   the same supervisor in the foreground (development)
    instalar-servico    register and start the service; elevated
    remover-servico     stop and delete it (the data stays); elevated
    bandeja             the tray icon (spec §6.2), started at logon
    janela [pagina]     the panel window (spec §6.3)
    diagnostico         a redacted health report to send for support (§8.4)
    wf <args>           `washfiscal` itself, in this installation's environment
    versao              versions of AutoNF and of the pinned washfiscal
"""

from __future__ import annotations

import os
import sys

# Long-running processes the service owns. Started by hand they would be a
# second writer for one business (CONTRACT §4.1: two daemons each emit an
# invoice for every sale), so `wf` refuses them unless the supervisor is the
# caller.
SO_PELO_SERVICO = {"daemon", "portal-serve", "audit-serve"}
MARCA_FILHO = "AUTONF_FILHO"


def _wf(args: list[str]) -> int:
    from . import instalacao
    comando = args[0] if args else ""
    if os.environ.get(MARCA_FILHO) != "1":
        if comando in SO_PELO_SERVICO:
            print(f"'{comando}' só roda pelo serviço do AutoNF. Um segundo "
                  "processo declararia cada venda duas vezes. Use o serviço "
                  "(services.msc) para parar ou iniciar.", file=sys.stderr)
            return 2
        instalacao.aplicar_no_processo()
    from washfiscal.__main__ import main as wf_main
    sys.argv = ["washfiscal", *args]
    return wf_main()


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    comando, resto = (argv[0], argv[1:]) if argv else ("", [])

    if comando == "wf":
        return _wf(resto)
    if comando == "assistente":
        from .assistente import Assistente
        from . import desinstalacao, servico_windows
        instalar = servico_windows.instalar if os.name == "nt" else None
        desinstalador = desinstalacao.localizar()
        a = Assistente(instalar_servico=instalar, desinstalador=desinstalador,
                       servico_existe=servico_windows.existe)
        codigo = a.rodar()
        if a.remover and desinstalador is not None:
            desinstalacao.iniciar(desinstalador)
        return codigo
    if comando == "configurar":
        from . import configurar
        return configurar.rodar()
    if comando == "servico":
        if "--console" in resto or os.name != "nt":
            import threading
            from .supervisor import Supervisor, configurar_log
            configurar_log()
            parar = threading.Event()
            try:
                Supervisor().rodar(parar.wait)
            except KeyboardInterrupt:
                parar.set()
            return 0
        from . import servico_windows
        return servico_windows.hospedar()
    if comando == "instalar-servico":
        from . import acl, servico_windows
        acl.preparar_pastas()
        servico_windows.instalar()
        return 0
    if comando == "remover-servico":
        from . import servico_windows
        servico_windows.remover()
        return 0
    if comando == "bandeja":
        from . import bandeja
        return bandeja.rodar()
    if comando == "janela":
        from . import janela
        return janela.abrir(resto[0] if resto else "comecar")
    if comando == "diagnostico":
        from . import diagnostico
        return diagnostico.main()
    if comando == "versao":
        import washfiscal
        from . import __version__
        print(f"AutoNF {__version__}; washfiscal {washfiscal.__version__}")
        return 0
    print(__doc__)
    return 0 if comando in ("", "-h", "--help", "ajuda") else 2


if __name__ == "__main__":
    sys.exit(main())
