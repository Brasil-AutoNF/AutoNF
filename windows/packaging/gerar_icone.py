"""Draw the program's .ico from the same function as the tray icon, so the
installer, the exe and the tray can never disagree."""
import sys
from pathlib import Path

from autonf.bandeja import icone

destino = Path(sys.argv[1] if len(sys.argv) > 1 else "autonf.ico")
icone("verde", 256).save(destino, sizes=[(16, 16), (32, 32), (48, 48),
                                         (64, 64), (128, 128), (256, 256)])
print(destino)
