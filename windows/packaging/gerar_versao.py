"""The Windows version resource for both executables, from autonf.__version__."""
from pathlib import Path

from autonf import __version__

partes = [int(p) for p in __version__.split(".")] + [0] * 4
v = tuple(partes[:4])
Path("versao.txt").write_text(f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={v}, prodvers={v}),
  kids=[StringFileInfo([StringTable('041604B0', [
    StringStruct('CompanyName', 'AutoNF'),
    StringStruct('FileDescription', 'AutoNF - notas fiscais de serviço'),
    StringStruct('FileVersion', '{__version__}'),
    StringStruct('ProductName', 'AutoNF'),
    StringStruct('ProductVersion', '{__version__}')])]),
    VarFileInfo([VarStruct('Translation', [0x0416, 1200])])]
)
""", encoding="utf-8")
print("versao.txt", __version__)
