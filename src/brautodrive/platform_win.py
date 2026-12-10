"""Windows platform setup (DPI awareness, console hiding) and Tesseract discovery."""

import ctypes
import os
import subprocess
import sys

_SUBPROCESS_PATCHED = False


def setup_windows_environment():
    """Configure Windows DPI awareness, hide console window, and suppress subprocess consoles."""
    global _SUBPROCESS_PATCHED
    if sys.platform != "win32":
        return

    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

    try:
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)
        ctypes.windll.kernel32.FreeConsole()
    except Exception:
        pass

    if not _SUBPROCESS_PATCHED:
        _orig_popen = subprocess.Popen

        def _hidden_popen(*args, **kwargs):
            si = kwargs.get("startupinfo") or subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = subprocess.SW_HIDE
            kwargs["startupinfo"] = si
            kwargs["creationflags"] = kwargs.get("creationflags", 0) | subprocess.CREATE_NO_WINDOW
            return _orig_popen(*args, **kwargs)

        subprocess.Popen = _hidden_popen
        _SUBPROCESS_PATCHED = True


def find_tesseract():
    """Locate the Tesseract executable across PyInstaller bundles, project root, and system paths."""
    candidates = []
    if hasattr(sys, "_MEIPASS"):
        candidates.append(os.path.join(sys._MEIPASS, "Tesseract-OCR", "tesseract.exe"))
    if getattr(sys, "frozen", False):
        candidates.append(os.path.join(os.path.dirname(sys.executable), "Tesseract-OCR", "tesseract.exe"))
    else:
        pkg_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        candidates.append(os.path.join(pkg_root, "Tesseract-OCR", "tesseract.exe"))
        candidates.append(os.path.join(os.getcwd(), "Tesseract-OCR", "tesseract.exe"))

    candidates.append(r"C:\Program Files\Tesseract-OCR\tesseract.exe")

    for path in candidates:
        if os.path.exists(path):
            return path
    return "tesseract"


def configure_tesseract():
    """Set pytesseract's executable path using find_tesseract() and reset in-process engine."""
    try:
        import pytesseract

        pytesseract.pytesseract.tesseract_cmd = find_tesseract()
    except ImportError:
        pass
    try:
        from .ocr_engine import reset_ocr_engine

        reset_ocr_engine()
    except Exception:
        pass
