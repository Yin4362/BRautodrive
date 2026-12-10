"""Application bootstrap for BRautodrive."""

import tkinter as tk

from .platform_win import configure_tesseract, setup_windows_environment
from .ui import BRMonitorApp


def main():
    setup_windows_environment()
    configure_tesseract()
    root = tk.Tk()
    BRMonitorApp(root)
    root.mainloop()
