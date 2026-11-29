"""PyInstaller's entry point for both executables. All logic is in autonf."""
import sys

from autonf.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
