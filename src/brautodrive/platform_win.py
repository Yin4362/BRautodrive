"""Windows platform setup (DPI awareness, console hiding), window discovery, and Tesseract discovery."""

from __future__ import annotations

import atexit
import ctypes
import os
import subprocess
import sys
from typing import Optional, Sequence

_SUBPROCESS_PATCHED = False
_TIMER_PERIOD_SET = False
_DEFAULT_WIN32_TARGETS = ("robloxplayerbeta", "roblox")
_EXCLUDED_ROBLOX_EXES = frozenset({"robloxplayerlauncher.exe", "robloxstudiobeta.exe"})


def enable_high_res_timer() -> bool:
    """Request 1 ms Windows multimedia timer resolution so short sleeps are accurate."""
    global _TIMER_PERIOD_SET
    if sys.platform != "win32" or _TIMER_PERIOD_SET:
        return _TIMER_PERIOD_SET
    try:
        winmm = ctypes.windll.winmm
        if winmm.timeBeginPeriod(1) == 0:
            _TIMER_PERIOD_SET = True
            atexit.register(disable_high_res_timer)
    except Exception:
        pass
    return _TIMER_PERIOD_SET


def disable_high_res_timer() -> None:
    """Release the 1 ms Windows timer resolution request."""
    global _TIMER_PERIOD_SET
    if sys.platform != "win32" or not _TIMER_PERIOD_SET:
        return
    try:
        ctypes.windll.winmm.timeEndPeriod(1)
    except Exception:
        pass
    _TIMER_PERIOD_SET = False


def setup_windows_environment():
    """Configure Windows DPI awareness, 1 ms timer, hide console, and suppress subprocess consoles."""
    global _SUBPROCESS_PATCHED
    if sys.platform != "win32":
        return

    enable_high_res_timer()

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


def default_win32_target_names() -> tuple[str, ...]:
    """Return lowercased target window/process names for Windows Roblox discovery."""
    env_val = os.environ.get("BRAUTODRIVE_TARGET_WINDOW", "").strip()
    if env_val:
        parts = tuple(p.strip().lower() for p in env_val.split(",") if p.strip())
        if parts:
            return parts
    return _DEFAULT_WIN32_TARGETS


def score_target_window(
    title: str,
    exe_name: str,
    targets: Sequence[str],
    *,
    is_minimized: bool = False,
    area: int = 0,
) -> Optional[tuple[int, int, int]]:
    """Score a candidate Windows top-level window for matching Roblox or custom targets.

    Returns a sortable ``(priority, not_minimized, area)`` tuple when the window
    matches, or ``None`` if it should be ignored. Avoids false positives from
    browser tabs or editors whose title merely contains ``"Roblox"``.
    """
    t_low = (title or "").strip().lower()
    e_low = (exe_name or "").strip().lower()
    e_stem = e_low[:-4] if e_low.endswith(".exe") else e_low
    norm_targets = tuple(t.strip().lower() for t in targets if t and t.strip())
    if not norm_targets:
        norm_targets = _DEFAULT_WIN32_TARGETS

    if e_low in _EXCLUDED_ROBLOX_EXES and e_low not in norm_targets and e_stem not in norm_targets:
        return None

    priority = 0
    if e_low in ("robloxplayerbeta.exe", "roblox.exe"):
        priority = 3
    elif e_low == "applicationframehost.exe" and t_low == "roblox":
        priority = 3
    elif e_stem and (e_stem in norm_targets or e_low in norm_targets):
        priority = 2
    elif t_low and t_low in norm_targets:
        priority = 2
    else:
        for tgt in norm_targets:
            tgt_stem = tgt[:-4] if tgt.endswith(".exe") else tgt
            if e_stem and tgt_stem and tgt_stem in e_stem:
                priority = 1
                break
            if tgt != "roblox" and t_low and tgt in t_low:
                priority = 1
                break

    if priority <= 0:
        return None
    return (priority, 0 if is_minimized else 1, max(0, int(area)))


def _get_win32_apis():
    """Return configured ``(user32, kernel32)`` ctypes handles with 64-bit safe signatures."""
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetClientRect.restype = wintypes.BOOL
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    user32.ClientToScreen.restype = wintypes.BOOL
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    return user32, kernel32


def _get_process_basename(kernel32, pid: int) -> str:
    if pid <= 0:
        return ""
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not hproc:
        return ""
    try:
        buf_len = wintypes.DWORD(512)
        buf = ctypes.create_unicode_buffer(buf_len.value)
        if kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(buf_len)):
            return os.path.basename(buf.value).lower()
    except Exception:
        pass
    finally:
        kernel32.CloseHandle(hproc)
    return ""


def _get_window_title(user32, hwnd: int) -> str:
    length = int(user32.GetWindowTextLengthW(hwnd))
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def is_win32_window_valid(hwnd: Optional[int], *, require_visible: bool = True) -> bool:
    """Return True when ``hwnd`` refers to an existing (and optionally visible) Win32 window."""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        user32, _ = _get_win32_apis()
        if not user32.IsWindow(hwnd):
            return False
        if require_visible and not user32.IsWindowVisible(hwnd):
            return False
        return True
    except Exception:
        return False


def is_win32_window_minimized(hwnd: Optional[int]) -> bool:
    """Return True when ``hwnd`` is currently minimized (iconic)."""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        user32, _ = _get_win32_apis()
        return bool(user32.IsIconic(hwnd))
    except Exception:
        return False


def find_target_window(
    target_names: Optional[Sequence[str]] = None,
    *,
    exclude_pid: Optional[int] = None,
) -> Optional[int]:
    """Find the best matching Roblox (or configured target) top-level HWND on Windows."""
    if sys.platform != "win32":
        return None
    from ctypes import wintypes

    targets = tuple(target_names) if target_names else default_win32_target_names()
    skip_pid = os.getpid() if exclude_pid is None else int(exclude_pid)
    user32, kernel32 = _get_win32_apis()

    best_hwnd: Optional[int] = None
    best_score: Optional[tuple[int, int, int]] = None

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _enum_cb(hwnd, _lparam):
        nonlocal best_hwnd, best_score
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if skip_pid and int(pid.value) == skip_pid:
            return True

        title = _get_window_title(user32, hwnd)
        exe_name = _get_process_basename(kernel32, int(pid.value))
        minimized = bool(user32.IsIconic(hwnd))

        rc = wintypes.RECT()
        area = 0
        if user32.GetClientRect(hwnd, ctypes.byref(rc)):
            w = max(0, int(rc.right - rc.left))
            h = max(0, int(rc.bottom - rc.top))
            area = w * h
        if area == 0 and user32.GetWindowRect(hwnd, ctypes.byref(rc)):
            w = max(0, int(rc.right - rc.left))
            h = max(0, int(rc.bottom - rc.top))
            area = w * h

        score = score_target_window(title, exe_name, targets, is_minimized=minimized, area=area)
        if score is not None and (best_score is None or score > best_score):
            best_score = score
            best_hwnd = int(hwnd)
        return True

    user32.EnumWindows(_enum_cb, 0)
    return best_hwnd


def get_window_client_rect_screen(hwnd: int) -> Optional[tuple[int, int, int, int]]:
    """Return ``(left, top, width, height)`` of ``hwnd``'s client area in screen coordinates."""
    if sys.platform != "win32" or not hwnd:
        return None
    from ctypes import wintypes

    user32, _ = _get_win32_apis()
    if not user32.IsWindow(hwnd) or user32.IsIconic(hwnd):
        return None
    rc = wintypes.RECT()
    if not user32.GetClientRect(hwnd, ctypes.byref(rc)):
        return None
    w = int(rc.right - rc.left)
    h = int(rc.bottom - rc.top)
    if w <= 0 or h <= 0:
        return None
    pt = wintypes.POINT(0, 0)
    if not user32.ClientToScreen(hwnd, ctypes.byref(pt)):
        return None
    return (int(pt.x), int(pt.y), w, h)


def get_virtual_screen_rect() -> tuple[int, int, int, int]:
    """Return ``(left, top, width, height)`` of the Windows virtual desktop."""
    if sys.platform != "win32":
        return (0, 0, 1920, 1080)
    user32, _ = _get_win32_apis()
    vx = int(user32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
    vy = int(user32.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
    vw = int(user32.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
    vh = int(user32.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN
    if vw <= 0 or vh <= 0:
        vw = int(user32.GetSystemMetrics(0)) or 1920
        vh = int(user32.GetSystemMetrics(1)) or 1080
        vx, vy = 0, 0
    return (vx, vy, vw, vh)
