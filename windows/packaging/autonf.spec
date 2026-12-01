# PyInstaller build: one folder, two executables sharing it.
#
#   autonf.exe         console: the console wizard, `wf`, diagnostico
#   autonf-janela.exe  no console: the tray, the window, the setup window
#   autonf-configurar.exe  no console, asks for elevation: the setup window
#   autonf-servico.exe console: the service and the processes it starts. Its
#                      own file so Task Manager names it after itself and not
#                      after a Start-menu shortcut that points at autonf.exe
#
# onedir, never onefile: a onefile exe unpacks itself to %TEMP% on every start,
# which for a service means a new copy of the code (and of the A1-handling
# libraries) in a temp folder per restart, and antivirus heuristics dislike it.
#
# Run from the repository root: pyinstaller packaging/autonf.spec

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ocultos = (
    collect_submodules("washfiscal")     # many imports are inside functions
    + collect_submodules("autonf")
    + ["win32timezone",                  # pywin32's service framework needs it
       "pystray._win32",
       "webview.platforms.winforms", "webview.platforms.edgechromium"]
)
dados = (collect_data_files("washfiscal")  # logo, font, NFS-e logo
         + collect_data_files("autonf"))   # the setup window's page

a = Analysis(
    ["entrada.py"],
    pathex=[".."],
    hiddenimports=ocultos,
    datas=dados,
    excludes=["pytest", "tests"],
    noarchive=False,
)
pyz = PYZ(a.pure)

console = EXE(
    pyz, a.scripts, [], exclude_binaries=True,
    name="autonf", console=True, icon="autonf.ico",
    version="versao.txt",
)
janela = EXE(
    pyz, a.scripts, [], exclude_binaries=True,
    name="autonf-janela", console=False, icon="autonf.ico",
    version="versao.txt",
)
servico = EXE(
    pyz, a.scripts, [], exclude_binaries=True,
    name="autonf-servico", console=True, icon="autonf.ico",
    version="versao-servico.txt",
)
configurar = EXE(
    pyz, a.scripts, [], exclude_binaries=True,
    name="autonf-configurar", console=False, icon="autonf.ico",
    version="versao-configurar.txt", uac_admin=True,
)
COLLECT(console, janela, servico, configurar, a.binaries, a.datas, name="autonf")
