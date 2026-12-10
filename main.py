"""Entry point for running BRautodrive directly or building with PyInstaller."""

import os
import sys

if not getattr(sys, "frozen", False):
    _SRC_DIR d= os.path.join(os.path.dirname(os.path.abspath(__file__)), "src")
    if _SRC_DIR not in sys.path:
        sys.path.insert(0, _SRC_DIR)

from brautodrive.app import main

if __name__ == "__main__":
    main()
