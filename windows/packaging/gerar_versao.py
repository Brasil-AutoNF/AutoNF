"""The Windows version resource for both executables, from autonf.__version__."""
from pathlib import Path

from autonf import __version__

partes = [int(p) for p in __version__.split(".")] + [0] * 4
v = tuple(partes[:4])


def recurso(descricao: str) -> str:
    return f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={v}, prodvers={v}),
  kids=[StringFileInfo([StringTable('041604B0', [
    StringStruct('CompanyName', 'AutoNF'),
    StringStruct('FileDescription', '{descricao}'),
    StringStruct('FileVersion', '{__version__}'),
    StringStruct('ProductName', 'AutoNF'),
    StringStruct('ProductVersion', '{__version__}')])]),
    VarFileInfo([VarStruct('Translation', [0x0416, 1200])])]
)
"""


# Task Manager names a process after its FileDescription, unless a Start-menu
# shortcut points at the same exe, in which case it takes the shortcut's name.
# The service has an exe of its own with no shortcut, so it reads as the
# service and not as whatever shortcut shares its file.
Path("versao.txt").write_text(recurso("AutoNF - notas fiscais de serviço"),
                              encoding="utf-8")
Path("versao-servico.txt").write_text(
    recurso("AutoNF - serviço (emissão das notas)"), encoding="utf-8")
Path("versao-configurar.txt").write_text(
    recurso("AutoNF - assistente de instalação"), encoding="utf-8")
print("versao.txt, versao-servico.txt, versao-configurar.txt", __version__)
