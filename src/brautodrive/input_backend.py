"""Cross-platform keyboard input backends (Win32 SendInput/PostMessage, evdev/uinput, xdotool, pydirectinput).

On Windows, Roblox (``RobloxPlayerBeta.exe``) ignores raw/hardware keystrokes
when unfocused. ``Win32WindowFocuser`` briefly activates the Roblox window,
delivers the entire batched key sequence via hardware scan-code ``SendInput``,
and restores focus to the previous window. An optional zero-focus-steal
``Win32PostMessageKeySender`` backend (``BRAUTODRIVE_INPUT=postmessage``) is
also provided for sending ``WM_KEYDOWN``/``WM_KEYUP`` directly to the Roblox
``HWND``.

On Linux Wayland (KDE Plasma / KWin 6), kernel uinput events are routed by the
compositor only to the currently active window. To make unfocused inputs work
reliably when Sober is in the background, ``KWinWindowFocuser`` can briefly
activate the target window via KWin's D-Bus Scripting interface, deliver the
entire key sequence in one batch, and restore focus to the previous window.
"""

from __future__ import annotations

import atexit
import ctypes
from contextlib import contextmanager
from dataclasses import dataclass
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable, Iterator, Optional
import uuid

_KWIN_DBUS_LOCK = threading.Lock()
_KWIN_SCRIPT_COUNTER = 0
_SHARED_FOCUSER_LOCK = threading.Lock()
_SHARED_KWIN_FOCUSER: Optional["KWinWindowFocuser"] = None
_SHARED_WIN32_FOCUSER: Optional["Win32WindowFocuser"] = None


def get_shared_kwin_focuser(restore_focus: bool = True) -> "KWinWindowFocuser":
    """Return a process-wide shared ``KWinWindowFocuser`` so keyboard & pointer share focus state."""
    global _SHARED_KWIN_FOCUSER
    with _SHARED_FOCUSER_LOCK:
        if _SHARED_KWIN_FOCUSER is None or _SHARED_KWIN_FOCUSER.restore_focus != bool(restore_focus):
            _SHARED_KWIN_FOCUSER = KWinWindowFocuser(restore_focus=restore_focus)
        return _SHARED_KWIN_FOCUSER


def get_shared_win32_focuser(restore_focus: bool = True) -> "Win32WindowFocuser":
    """Return a process-wide shared ``Win32WindowFocuser`` so keyboard & pointer share focus state."""
    global _SHARED_WIN32_FOCUSER
    with _SHARED_FOCUSER_LOCK:
        if _SHARED_WIN32_FOCUSER is None or _SHARED_WIN32_FOCUSER.restore_focus != bool(restore_focus):
            _SHARED_WIN32_FOCUSER = Win32WindowFocuser(restore_focus=restore_focus)
        return _SHARED_WIN32_FOCUSER


def reset_shared_focusers() -> None:
    """Clear cached shared focusers (e.g. after settings reload)."""
    global _SHARED_KWIN_FOCUSER, _SHARED_WIN32_FOCUSER
    with _SHARED_FOCUSER_LOCK:
        _SHARED_KWIN_FOCUSER = None
        _SHARED_WIN32_FOCUSER = None


@dataclass(frozen=True)
class WindowGeometry:
    """Screen-space geometry of the target game window and virtual desktop."""

    x: float
    y: float
    width: float
    height: float
    desktop_width: float
    desktop_height: float


def _default_target_window_classes() -> tuple[str, ...]:
    env_val = os.environ.get("BRAUTODRIVE_TARGET_WINDOW", "").strip()
    if env_val:
        return tuple(p.strip().lower() for p in env_val.split(",") if p.strip())
    return ("org.vinegarhq.sober", "sober", "roblox")


class KWinWindowFocuser:
    """Temporarily focus a Wayland target window via KDE KWin 6 D-Bus Scripting."""

    def __init__(
        self,
        target_classes: Optional[tuple[str, ...]] = None,
        restore_focus: bool = True,
        settle_sec: Optional[float] = None,
        restore_delay_sec: Optional[float] = None,
    ) -> None:
        self.target_classes = target_classes or _default_target_window_classes()
        self.restore_focus = restore_focus
        if settle_sec is None:
            try:
                settle_sec = max(0.02, float(os.environ.get("BRAUTODRIVE_FOCUS_SETTLE_MS", "220")) / 1000.0)
            except ValueError:
                settle_sec = 0.22
        if restore_delay_sec is None:
            try:
                restore_delay_sec = max(0.02, float(os.environ.get("BRAUTODRIVE_RESTORE_DELAY_MS", "100")) / 1000.0)
            except ValueError:
                restore_delay_sec = 0.10
        self.settle_sec = settle_sec
        self.restore_delay_sec = restore_delay_sec
        self._lock = threading.RLock()
        self._depth = 0
        self._saved_prev_id: Optional[str] = None
        self._saved_prev_desktop: Optional[str] = None
        self._switched = False
        self._available: Optional[bool] = None
        self._script_counter = 0
        self._cached_geometry: Optional[WindowGeometry] = None
        self._cached_geometry_ts: float = 0.0

    def is_available(self) -> bool:
        with self._lock:
            if self._available is not None:
                return self._available
            if sys.platform != "linux":
                self._available = False
                return False
            if not (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("XDG_SESSION_TYPE") == "wayland"):
                self._available = False
                return False
            try:
                import dbus

                with _KWIN_DBUS_LOCK:
                    bus = dbus.SessionBus()
                    obj = bus.get_object("org.kde.KWin", "/Scripting")
                    dbus.Interface(obj, "org.freedesktop.DBus.Peer").Ping()
                self._available = True
            except Exception:
                self._available = False
            return self._available

    def _run_kwin_js(self, js_code: str, wait_sec: float = 0.02) -> bool:
        """Load, execute, and unload a short-lived KWin 6 script."""
        global _KWIN_SCRIPT_COUNTER
        try:
            import dbus

            with _KWIN_DBUS_LOCK:
                bus = dbus.SessionBus()
                scripting = bus.get_object("org.kde.KWin", "/Scripting")
                iface = dbus.Interface(scripting, "org.kde.kwin.Scripting")

                _KWIN_SCRIPT_COUNTER += 1
                self._script_counter = _KWIN_SCRIPT_COUNTER
                plugin_name = f"brautodrive_focus_{os.getpid()}_{_KWIN_SCRIPT_COUNTER}_{uuid.uuid4().hex[:6]}"

                fd, path = tempfile.mkstemp(suffix=".js", prefix="br_kwin_")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        f.write(js_code)
                    sid = iface.loadScript(path, plugin_name, signature="ss")
                    if int(sid) < 0:
                        return False
                    try:
                        script_obj = bus.get_object("org.kde.KWin", f"/Scripting/Script{sid}")
                        dbus.Interface(script_obj, "org.kde.kwin.Script").run()
                        if wait_sec > 0:
                            time.sleep(wait_sec)
                    finally:
                        try:
                            iface.unloadScript(plugin_name)
                        except Exception:
                            pass
                finally:
                    try:
                        os.unlink(path)
                    except OSError:
                        pass
            return True
        except Exception:
            return False

    def _poll_journal_for_nonce(self, nonce: str, max_wait_sec: float = 0.25) -> Optional[str]:
        """Poll kwin_wayland journal briefly until the script's nonce line is flushed."""
        deadline = time.monotonic() + max_wait_sec
        while True:
            try:
                out = subprocess.run(
                    [
                        "journalctl",
                        "--user",
                        "-u",
                        "plasma-kwin_wayland.service",
                        "-n",
                        "60",
                        "--no-pager",
                        "-o",
                        "cat",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=1.0,
                )
                for line in reversed(out.stdout.splitlines()):
                    if nonce in line:
                        return line.split(nonce + ":", 1)[1].strip()
            except Exception:
                return None
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.02)

    def _focus_target_and_capture_prev(self) -> tuple[Optional[str], Optional[str]]:
        """Activate target window if not already active and return ``(prev_id, prev_desktop_id)``."""
        nonce = f"BRPREV_{os.getpid()}_{time.monotonic_ns()}"
        targets_js = json.dumps(list(self.target_classes))
        js = f"""
const targets = {targets_js};
function matchesTarget(w) {{
    if (!w) return false;
    const rc = (w.resourceClass || "").toLowerCase();
    const cap = (w.caption || "").toLowerCase();
    for (let i = 0; i < targets.length; i++) {{
        if (rc === targets[i] || rc.includes(targets[i]) || cap === targets[i]) return true;
    }}
    return false;
}}
const act = workspace.activeWindow;
if (matchesTarget(act) && !act.minimized) {{
    print("{nonce}:ALREADY_ACTIVE");
}} else {{
    const wins = workspace.windowList();
    let target = null;
    for (let i = 0; i < wins.length; i++) {{
        const w = wins[i];
        if (matchesTarget(w) && !w.skipTaskbar && w.normalWindow) {{
            target = w;
            break;
        }}
    }}
    if (!target) {{
        for (let i = 0; i < wins.length; i++) {{
            if (matchesTarget(wins[i])) {{
                target = wins[i];
                break;
            }}
        }}
    }}
    if (target) {{
        const prevId = act ? String(act.internalId) : "";
        const prevDesk = workspace.currentDesktop ? String(workspace.currentDesktop.id) : "";
        if (target.minimized) {{
            target.minimized = false;
        }}
        if (!target.onAllDesktops && target.desktops && target.desktops.length > 0) {{
            const td = target.desktops[0];
            if (td && workspace.currentDesktop !== td) {{
                workspace.currentDesktop = td;
            }}
        }}
        if (typeof workspace.raiseWindow === "function") {{
            workspace.raiseWindow(target);
        }}
        workspace.activeWindow = target;
        print("{nonce}:SWITCHED:" + prevId + "|" + prevDesk);
    }} else {{
        print("{nonce}:NOT_FOUND");
    }}
}}
"""
        t_switch = time.monotonic()
        if not self._run_kwin_js(js, wait_sec=0.015):
            return None, None

        if not self.restore_focus:
            time.sleep(self.settle_sec)
            return None, None

        payload = self._poll_journal_for_nonce(nonce, max_wait_sec=0.25)
        if payload is None:
            # Journal flush missed or unavailable: still wait settle_sec so keys do not fire prematurely
            rem = self.settle_sec - (time.monotonic() - t_switch)
            if rem > 0:
                time.sleep(rem)
            return None, None

        if payload.startswith("SWITCHED:"):
            self._switched = True
            rem = self.settle_sec - (time.monotonic() - t_switch)
            if rem > 0:
                time.sleep(rem)
            rest = payload[len("SWITCHED:") :].strip()
            if "|" in rest:
                prev_id, prev_desk = rest.split("|", 1)
                return (prev_id.strip() or None), (prev_desk.strip() or None)
            return (rest or None), None
        return None, None

    def _restore_window(self, prev_id: str, prev_desktop: Optional[str] = None) -> None:
        if not prev_id:
            return
        safe_id = json.dumps(prev_id)
        safe_desk = json.dumps(prev_desktop or "")
        js = f"""
const prevDesk = {safe_desk};
if (prevDesk && workspace.desktops) {{
    for (let i = 0; i < workspace.desktops.length; i++) {{
        if (String(workspace.desktops[i].id) === prevDesk) {{
            if (workspace.currentDesktop !== workspace.desktops[i]) {{
                workspace.currentDesktop = workspace.desktops[i];
            }}
            break;
        }}
    }}
}}
const wins = workspace.windowList();
for (let i = 0; i < wins.length; i++) {{
    if (String(wins[i].internalId) === {safe_id}) {{
        workspace.activeWindow = wins[i];
        break;
    }}
}}
"""
        if self.restore_delay_sec > 0:
            time.sleep(self.restore_delay_sec)
        self._run_kwin_js(js, wait_sec=0.01)

    @staticmethod
    def _parse_geometry_payload(raw: Optional[str]) -> Optional[WindowGeometry]:
        """Parse ``x,y,width,height,desktop_width,desktop_height`` into ``WindowGeometry``."""
        if not raw:
            return None
        parts = [p.strip() for p in raw.strip().split(",")]
        if len(parts) != 6:
            return None
        try:
            x, y, width, height, desk_w, desk_h = (float(p) for p in parts)
        except ValueError:
            return None
        if not all(math.isfinite(v) for v in (x, y, width, height, desk_w, desk_h)):
            return None
        if width <= 0 or height <= 0 or desk_w <= 0 or desk_h <= 0:
            return None
        return WindowGeometry(
            x=x,
            y=y,
            width=width,
            height=height,
            desktop_width=desk_w,
            desktop_height=desk_h,
        )

    def get_target_geometry(self, max_age_sec: float = 2.0) -> Optional[WindowGeometry]:
        """Query the target window's client geometry and virtual desktop size via KWin 6."""
        if not self.is_available():
            return None
        with self._lock:
            now = time.monotonic()
            if (
                max_age_sec > 0
                and self._cached_geometry is not None
                and (now - self._cached_geometry_ts) <= max_age_sec
            ):
                return self._cached_geometry

            nonce = f"BRGEOM_{os.getpid()}_{time.monotonic_ns()}"
            targets_js = json.dumps(list(self.target_classes))
            js = f"""
const targets = {targets_js};
function matchesTarget(w) {{
    if (!w) return false;
    const rc = (w.resourceClass || "").toLowerCase();
    const cap = (w.caption || "").toLowerCase();
    for (let i = 0; i < targets.length; i++) {{
        if (rc === targets[i] || rc.includes(targets[i]) || cap === targets[i]) return true;
    }}
    return false;
}}
let target = null;
const act = workspace.activeWindow;
if (matchesTarget(act)) {{
    target = act;
}} else {{
    const wins = workspace.windowList();
    for (let i = 0; i < wins.length; i++) {{
        const w = wins[i];
        if (matchesTarget(w) && !w.skipTaskbar && w.normalWindow) {{
            target = w;
            break;
        }}
    }}
    if (!target) {{
        for (let i = 0; i < wins.length; i++) {{
            if (matchesTarget(wins[i])) {{
                target = wins[i];
                break;
            }}
        }}
    }}
}}
if (target) {{
    let g = target.clientGeometry;
    if (!g || g.width <= 0 || g.height <= 0) {{
        g = target.frameGeometry;
    }}
    const vs = workspace.virtualScreenSize;
    if (g && vs) {{
        print("{nonce}:" + g.x + "," + g.y + "," + g.width + "," + g.height + "," + vs.width + "," + vs.height);
    }} else {{
        print("{nonce}:NO_GEOM");
    }}
}} else {{
    print("{nonce}:NOT_FOUND");
}}
"""
            if not self._run_kwin_js(js, wait_sec=0.015):
                return None
            payload = self._poll_journal_for_nonce(nonce, max_wait_sec=0.25)
            geom = self._parse_geometry_payload(payload)
            if geom is not None:
                self._cached_geometry = geom
                self._cached_geometry_ts = time.monotonic()
            return geom

    @contextmanager
    def focused(self) -> Iterator[None]:
        if not self.is_available():
            yield
            return
        # Hold self._lock ONLY around focus enter/exit transitions (never across yield)
        # so urgent AWS/EB key presses are never blocked behind a 5s power-hold thread.
        entered = False
        try:
            with self._lock:
                self._depth += 1
                entered = True
                if self._depth == 1:
                    self._switched = False
                    self._saved_prev_id, self._saved_prev_desktop = self._focus_target_and_capture_prev()
            yield
        finally:
            if entered:
                with self._lock:
                    self._depth = max(0, self._depth - 1)
                    if self._depth == 0:
                        prev_id = self._saved_prev_id
                        prev_desk = self._saved_prev_desktop
                        switched = self._switched
                        self._saved_prev_id = None
                        self._saved_prev_desktop = None
                        self._switched = False
                        if switched and self.restore_focus and prev_id:
                            self._restore_window(prev_id, prev_desk)


class Win32WindowFocuser:
    """Temporarily focus the Roblox window on Windows and restore the previous window.

    Uses ``AttachThreadInput`` + ``SetForegroundWindow`` so focus activation
    succeeds even under Windows' foreground lock timeout, and adds zero delay
    when Roblox is already the foreground window.
    """

    SW_RESTORE = 9

    def __init__(
        self,
        target_names: Optional[tuple[str, ...]] = None,
        restore_focus: bool = True,
        settle_sec: Optional[float] = None,
        restore_delay_sec: Optional[float] = None,
        user32=None,
        kernel32=None,
        window_finder=None,
    ) -> None:
        self.target_names = target_names
        self.restore_focus = bool(restore_focus)
        if settle_sec is None:
            try:
                settle_sec = max(0.01, float(os.environ.get("BRAUTODRIVE_FOCUS_SETTLE_MS", "50")) / 1000.0)
            except ValueError:
                settle_sec = 0.05
        if restore_delay_sec is None:
            try:
                restore_delay_sec = max(0.01, float(os.environ.get("BRAUTODRIVE_RESTORE_DELAY_MS", "35")) / 1000.0)
            except ValueError:
                restore_delay_sec = 0.035
        self.settle_sec = settle_sec
        self.restore_delay_sec = restore_delay_sec
        self._user32 = user32
        self._kernel32 = kernel32
        self._window_finder = window_finder
        self._lock = threading.RLock()
        self._depth = 0
        self._saved_prev_hwnd: Optional[int] = None
        self._switched = False
        self._cached_hwnd: Optional[int] = None
        self._cached_geometry: Optional[WindowGeometry] = None
        self._cached_geometry_ts: float = 0.0

    def _ensure_apis(self) -> bool:
        with self._lock:
            if self._user32 is not None and self._kernel32 is not None:
                return True
            if sys.platform != "win32":
                return False
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

            user32.IsWindow.argtypes = [wintypes.HWND]
            user32.IsWindow.restype = wintypes.BOOL
            user32.IsWindowVisible.argtypes = [wintypes.HWND]
            user32.IsWindowVisible.restype = wintypes.BOOL
            user32.IsIconic.argtypes = [wintypes.HWND]
            user32.IsIconic.restype = wintypes.BOOL
            user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.ShowWindow.restype = wintypes.BOOL
            user32.GetForegroundWindow.argtypes = []
            user32.GetForegroundWindow.restype = wintypes.HWND
            user32.SetForegroundWindow.argtypes = [wintypes.HWND]
            user32.SetForegroundWindow.restype = wintypes.BOOL
            user32.BringWindowToTop.argtypes = [wintypes.HWND]
            user32.BringWindowToTop.restype = wintypes.BOOL
            user32.SwitchToThisWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
            user32.SwitchToThisWindow.restype = None
            user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
            user32.GetWindowThreadProcessId.restype = wintypes.DWORD
            user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
            user32.AttachThreadInput.restype = wintypes.BOOL

            kernel32.GetCurrentThreadId.argtypes = []
            kernel32.GetCurrentThreadId.restype = wintypes.DWORD

            self._user32 = user32
            self._kernel32 = kernel32
            return True

    def is_available(self) -> bool:
        return self._ensure_apis()

    def find_target_hwnd(self) -> Optional[int]:
        with self._lock:
            if not self._ensure_apis():
                return None
            if self._cached_hwnd and self._user32.IsWindow(self._cached_hwnd) and self._user32.IsWindowVisible(self._cached_hwnd):
                return self._cached_hwnd
            if self._window_finder is not None:
                hwnd = self._window_finder()
            else:
                from .platform_win import find_target_window

                hwnd = find_target_window(self.target_names)
            self._cached_hwnd = int(hwnd) if hwnd else None
            return self._cached_hwnd

    def _force_foreground(self, hwnd: int) -> bool:
        if not hwnd or not self._user32.IsWindow(hwnd):
            return False
        if self._user32.IsIconic(hwnd):
            self._user32.ShowWindow(hwnd, self.SW_RESTORE)
        if int(self._user32.GetForegroundWindow() or 0) == int(hwnd):
            return True
        if self._user32.SetForegroundWindow(hwnd):
            if int(self._user32.GetForegroundWindow() or 0) == int(hwnd):
                return True

        cur_tid = int(self._kernel32.GetCurrentThreadId())
        fg_hwnd = int(self._user32.GetForegroundWindow() or 0)
        fg_tid = int(self._user32.GetWindowThreadProcessId(fg_hwnd, None)) if fg_hwnd else 0
        tgt_tid = int(self._user32.GetWindowThreadProcessId(hwnd, None))

        attached_fg = False
        attached_tgt = False
        try:
            if fg_tid and fg_tid != cur_tid:
                attached_fg = bool(self._user32.AttachThreadInput(cur_tid, fg_tid, True))
            if tgt_tid and tgt_tid != cur_tid and tgt_tid != fg_tid:
                attached_tgt = bool(self._user32.AttachThreadInput(cur_tid, tgt_tid, True))
            self._user32.BringWindowToTop(hwnd)
            self._user32.SetForegroundWindow(hwnd)
        finally:
            if attached_tgt:
                self._user32.AttachThreadInput(cur_tid, tgt_tid, False)
            if attached_fg:
                self._user32.AttachThreadInput(cur_tid, fg_tid, False)

        if int(self._user32.GetForegroundWindow() or 0) == int(hwnd):
            return True

        # Last-resort fallback when Windows foreground lock rejects SetForegroundWindow
        if hasattr(self._user32, "SwitchToThisWindow"):
            try:
                self._user32.SwitchToThisWindow(hwnd, True)
            except Exception:
                pass
        return int(self._user32.GetForegroundWindow() or 0) == int(hwnd)

    def get_target_geometry(self, max_age_sec: float = 2.0) -> Optional[WindowGeometry]:
        """Return the Roblox client area geometry in virtual desktop coordinates."""
        if not self.is_available():
            return None
        with self._lock:
            now = time.monotonic()
            if (
                max_age_sec > 0
                and self._cached_geometry is not None
                and (now - self._cached_geometry_ts) <= max_age_sec
            ):
                return self._cached_geometry

            hwnd = self.find_target_hwnd()
            if not hwnd:
                return None

            from .platform_win import get_virtual_screen_rect, get_window_client_rect_screen

            rect = get_window_client_rect_screen(hwnd)
            if rect is None:
                return None
            cx, cy, cw, ch = rect
            vx, vy, vw, vh = get_virtual_screen_rect()
            geom = WindowGeometry(
                x=float(cx - vx),
                y=float(cy - vy),
                width=float(cw),
                height=float(ch),
                desktop_width=float(vw),
                desktop_height=float(vh),
            )
            self._cached_geometry = geom
            self._cached_geometry_ts = time.monotonic()
            return geom

    @contextmanager
    def focused(self) -> Iterator[None]:
        if not self.is_available():
            yield
            return
        # Hold self._lock ONLY around focus enter/exit transitions (never across yield)
        # so urgent AWS/EB key presses are never blocked behind a 5s power-hold thread.
        entered = False
        try:
            with self._lock:
                self._depth += 1
                entered = True
                if self._depth == 1:
                    self._switched = False
                    self._saved_prev_hwnd = None
                    target_hwnd = self.find_target_hwnd()
                    if target_hwnd:
                        fg_hwnd = int(self._user32.GetForegroundWindow() or 0)
                        if fg_hwnd != target_hwnd or self._user32.IsIconic(target_hwnd):
                            self._saved_prev_hwnd = fg_hwnd if (fg_hwnd and fg_hwnd != target_hwnd) else None
                            if self._force_foreground(target_hwnd):
                                self._switched = True
                                if self.settle_sec > 0:
                                    time.sleep(self.settle_sec)
            yield
        finally:
            if entered:
                with self._lock:
                    self._depth = max(0, self._depth - 1)
                    if self._depth == 0:
                        prev_hwnd = self._saved_prev_hwnd
                        switched = self._switched
                        self._saved_prev_hwnd = None
                        self._switched = False
                        if switched and self.restore_focus and prev_hwnd and self._user32.IsWindow(prev_hwnd):
                            if self.restore_delay_sec > 0:
                                time.sleep(self.restore_delay_sec)
                            self._force_foreground(prev_hwnd)


class KeySender:
    """Base interface for sending keyboard press/release events."""

    name = "base"

    @contextmanager
    def target_window(self) -> Iterator[None]:
        """Optional batch context to ensure the target game window receives input."""
        yield

    def key_down(self, key: str) -> None:
        raise NotImplementedError

    def key_up(self, key: str) -> None:
        raise NotImplementedError

    def press_key(self, key: str, hold: float = 0.06) -> None:
        with self.target_window():
            self.key_down(key)
            try:
                if hold > 0:
                    time.sleep(hold)
            finally:
                self.key_up(key)

    def hold_key_until(
        self,
        key: str,
        should_release: Callable[[], bool],
        *,
        min_hold: float = 0.25,
        max_hold: float = 5.0,
        poll_interval: float = 0.04,
    ) -> float:
        """Hold ``key`` down until ``should_release()`` returns True or ``max_hold`` elapses."""
        max_h = max(0.05, float(max_hold))
        min_h = max(0.0, min(float(min_hold), max_h))
        step = max(0.01, float(poll_interval))
        with self.target_window():
            t0 = time.monotonic()
            self.key_down(key)
            try:
                while True:
                    elapsed = time.monotonic() - t0
                    if elapsed >= max_h:
                        return elapsed
                    if elapsed >= min_h and should_release():
                        return elapsed
                    time.sleep(min(step, max(0.0, max_h - elapsed)))
            finally:
                self.key_up(key)

    def close(self) -> None:
        pass


class Win32SendInputKeySender(KeySender):
    """Low-latency Windows keyboard sender via native Win32 ``SendInput`` + scan codes.

    Avoids ``pydirectinput``'s default 100 ms per-call ``PAUSE`` and ``FAILSAFE`` overhead
    while sending hardware scan codes (``KEYEVENTF_SCANCODE``) compatible with DirectInput
    games such as Roblox.
    """

    name = "win32_sendinput"

    INPUT_KEYBOARD = 1
    KEYEVENTF_EXTENDEDKEY = 0x0001
    KEYEVENTF_KEYUP = 0x0002
    KEYEVENTF_SCANCODE = 0x0008
    MAPVK_VK_TO_VSC = 0

    _VK_MAP = {
        "space": 0x20,
        "enter": 0x0D,
        "return": 0x0D,
        "esc": 0x1B,
        "escape": 0x1B,
        "tab": 0x09,
        "backspace": 0x08,
        "shift": 0x10,
        "ctrl": 0x11,
        "control": 0x11,
        "alt": 0x12,
        "left": 0x25,
        "up": 0x26,
        "right": 0x27,
        "down": 0x28,
        "slash": 0xBF,
        "/": 0xBF,
        "-": 0xBD,
        "=": 0xBB,
        "[": 0xDB,
        "]": 0xDD,
        ";": 0xBA,
        "'": 0xDE,
        ",": 0xBC,
        ".": 0xBE,
        "`": 0xC0,
    }
    _EXTENDED_VKS = frozenset({0x25, 0x26, 0x27, 0x28})

    def __init__(
        self,
        user32=None,
        auto_focus: Optional[bool] = None,
        restore_focus: Optional[bool] = None,
        focuser: Optional[Win32WindowFocuser] = None,
    ) -> None:
        injected_user32 = user32 is not None
        if user32 is None:
            if sys.platform != "win32":
                raise RuntimeError("Win32SendInputKeySender is only available on Windows")
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.SendInput.argtypes = [wintypes.UINT, ctypes.c_void_p, ctypes.c_int]
            user32.SendInput.restype = wintypes.UINT
            user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
            user32.MapVirtualKeyW.restype = wintypes.UINT
        self._user32 = user32
        self._scancode_cache: dict[str, tuple[int, bool]] = {}
        self._held_keys: set[str] = set()
        self._closed = False
        self._lock = threading.Lock()
        self._setup_ctypes()
        atexit.register(self.close)
        try:
            from .platform_win import enable_high_res_timer

            enable_high_res_timer()
        except Exception:
            pass

        if auto_focus is None:
            if injected_user32 and focuser is None:
                auto_focus = False
            else:
                auto_focus = os.environ.get("BRAUTODRIVE_AUTO_FOCUS", "1").strip().lower() not in (
                    "0",
                    "false",
                    "no",
                    "off",
                )
        if restore_focus is None:
            restore_focus = os.environ.get("BRAUTODRIVE_RESTORE_FOCUS", "1").strip().lower() not in (
                "0",
                "false",
                "no",
                "off",
            )
        self.auto_focus = bool(auto_focus)
        if focuser is not None:
            self._focuser: Optional[Win32WindowFocuser] = focuser
        elif self.auto_focus:
            self._focuser = get_shared_win32_focuser(restore_focus=restore_focus)
        else:
            self._focuser = None

    @contextmanager
    def target_window(self) -> Iterator[None]:
        if self.auto_focus and self._focuser is not None:
            with self._focuser.focused():
                yield
        else:
            yield

    def _setup_ctypes(self) -> None:
        ulong_ptr = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

        class _MOUSEINPUT(ctypes.Structure):
            _fields_ = [
                ("dx", ctypes.c_long),
                ("dy", ctypes.c_long),
                ("mouseData", ctypes.c_ulong),
                ("dwFlags", ctypes.c_ulong),
                ("time", ctypes.c_ulong),
                ("dwExtraInfo", ulong_ptr),
            ]

        class _KEYBDINPUT(ctypes.Structure):
            _fields_ = [
                ("wVk", ctypes.c_ushort),
                ("wScan", ctypes.c_ushort),
                ("dwFlags", ctypes.c_ulong),
                ("time", ctypes.c_ulong),
                ("dwExtraInfo", ulong_ptr),
            ]

        class _HARDWAREINPUT(ctypes.Structure):
            _fields_ = [
                ("uMsg", ctypes.c_ulong),
                ("wParamL", ctypes.c_ushort),
                ("wParamH", ctypes.c_ushort),
            ]

        class _INPUT_UNION(ctypes.Union):
            _fields_ = [
                ("mi", _MOUSEINPUT),
                ("ki", _KEYBDINPUT),
                ("hi", _HARDWAREINPUT),
            ]

        class _INPUT(ctypes.Structure):
            _fields_ = [
                ("type", ctypes.c_ulong),
                ("ii", _INPUT_UNION),
            ]

        self._KEYBDINPUT = _KEYBDINPUT
        self._INPUT_UNION = _INPUT_UNION
        self._INPUT = _INPUT

    def _resolve_key_locked(self, key: str) -> tuple[int, bool]:
        k = key.strip().lower()
        cached = self._scancode_cache.get(k)
        if cached is not None:
            return cached
        if k in self._VK_MAP:
            vk = self._VK_MAP[k]
        elif len(k) == 1 and ("a" <= k <= "z" or "0" <= k <= "9"):
            vk = ord(k.upper())
        elif k.startswith("f") and k[1:].isdigit() and 1 <= int(k[1:]) <= 24:
            vk = 0x70 + int(k[1:]) - 1
        else:
            raise ValueError(f"Unsupported key for Win32SendInputKeySender: {key!r}")
        sc = int(self._user32.MapVirtualKeyW(vk, self.MAPVK_VK_TO_VSC))
        if sc <= 0:
            raise ValueError(f"Could not map virtual key {vk:#x} ({key!r}) to scan code")
        res = (sc, vk in self._EXTENDED_VKS)
        self._scancode_cache[k] = res
        return res

    def _send_scancode_locked(self, k: str, is_up: bool) -> None:
        sc, is_ext = self._resolve_key_locked(k)
        flags = self.KEYEVENTF_SCANCODE
        if is_ext:
            flags |= self.KEYEVENTF_EXTENDEDKEY
        if is_up:
            flags |= self.KEYEVENTF_KEYUP
        ki = self._KEYBDINPUT(wVk=0, wScan=sc, dwFlags=flags, time=0, dwExtraInfo=0)
        inp = self._INPUT(type=self.INPUT_KEYBOARD, ii=self._INPUT_UNION(ki=ki))
        self._user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))
        if is_up:
            self._held_keys.discard(k)
        else:
            self._held_keys.add(k)

    def _send_scancode(self, key: str, is_up: bool) -> None:
        k = key.strip().lower()
        with self._lock:
            if self._closed:
                return
            self._send_scancode_locked(k, is_up=is_up)

    def key_down(self, key: str) -> None:
        self._send_scancode(key, is_up=False)

    def key_up(self, key: str) -> None:
        self._send_scancode(key, is_up=True)

    def close(self) -> None:
        atexit.unregister(self.close)
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for k in list(self._held_keys):
                try:
                    self._send_scancode_locked(k, is_up=True)
                except Exception:
                    pass
            self._held_keys.clear()


class Win32PostMessageKeySender(KeySender):
    """Zero-focus-steal Windows key sender via ``PostMessageW`` directly to Roblox's HWND.

    Posts ``WM_KEYDOWN``/``WM_KEYUP`` with hardware scan-code ``lParam`` directly
    to the target window without changing foreground focus. Useful when you want
    strictly zero focus switching (note: some Roblox builds/controls that poll
    Raw Input or foreground state may require the default ``win32_sendinput``
    sender with ``Win32WindowFocuser`` instead).
    """

    name = "win32_postmessage"

    WM_ACTIVATE = 0x0006
    WA_ACTIVE = 1
    WM_KEYDOWN = 0x0100
    WM_KEYUP = 0x0101
    MAPVK_VK_TO_VSC = 0

    def __init__(
        self,
        user32=None,
        window_finder=None,
        target_names: Optional[tuple[str, ...]] = None,
        spoof_activate: bool = True,
    ) -> None:
        if user32 is None:
            if sys.platform != "win32":
                raise RuntimeError("Win32PostMessageKeySender is only available on Windows")
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.PostMessageW.restype = wintypes.BOOL
            user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
            user32.MapVirtualKeyW.restype = wintypes.UINT
            user32.IsWindow.argtypes = [wintypes.HWND]
            user32.IsWindow.restype = wintypes.BOOL
            user32.IsWindowVisible.argtypes = [wintypes.HWND]
            user32.IsWindowVisible.restype = wintypes.BOOL
        self._user32 = user32
        self._window_finder = window_finder
        self._target_names = target_names
        self.spoof_activate = bool(spoof_activate)
        self._cached_hwnd: Optional[int] = None
        self._vk_sc_cache: dict[str, tuple[int, int, bool]] = {}
        self._held_keys: set[str] = set()
        self._closed = False
        self._lock = threading.Lock()
        atexit.register(self.close)

    def _resolve_hwnd_locked(self) -> Optional[int]:
        if self._cached_hwnd and self._user32.IsWindow(self._cached_hwnd) and self._user32.IsWindowVisible(self._cached_hwnd):
            return self._cached_hwnd
        if self._window_finder is not None:
            hwnd = self._window_finder()
        else:
            from .platform_win import find_target_window

            hwnd = find_target_window(self._target_names)
        self._cached_hwnd = int(hwnd) if hwnd else None
        return self._cached_hwnd

    def _resolve_vk_sc_locked(self, key: str) -> tuple[int, int, bool]:
        k = key.strip().lower()
        cached = self._vk_sc_cache.get(k)
        if cached is not None:
            return cached
        if k in Win32SendInputKeySender._VK_MAP:
            vk = Win32SendInputKeySender._VK_MAP[k]
        elif len(k) == 1 and ("a" <= k <= "z" or "0" <= k <= "9"):
            vk = ord(k.upper())
        elif k.startswith("f") and k[1:].isdigit() and 1 <= int(k[1:]) <= 24:
            vk = 0x70 + int(k[1:]) - 1
        else:
            raise ValueError(f"Unsupported key for Win32PostMessageKeySender: {key!r}")
        sc = int(self._user32.MapVirtualKeyW(vk, self.MAPVK_VK_TO_VSC)) & 0xFF
        is_ext = vk in Win32SendInputKeySender._EXTENDED_VKS
        res = (vk, sc, is_ext)
        self._vk_sc_cache[k] = res
        return res

    @staticmethod
    def build_key_lparam(scancode: int, *, is_up: bool, is_extended: bool = False) -> int:
        lparam = 1 | ((int(scancode) & 0xFF) << 16)
        if is_extended:
            lparam |= 1 << 24
        if is_up:
            lparam |= (1 << 30) | (1 << 31)
        return lparam

    def _post_key_locked(self, k: str, is_up: bool) -> None:
        vk, sc, is_ext = self._resolve_vk_sc_locked(k)
        hwnd = self._resolve_hwnd_locked()
        if not hwnd:
            if is_up:
                self._held_keys.discard(k)
            return
        lparam = self.build_key_lparam(sc, is_up=is_up, is_extended=is_ext)
        msg = self.WM_KEYUP if is_up else self.WM_KEYDOWN
        if not is_up and self.spoof_activate:
            self._user32.PostMessageW(hwnd, self.WM_ACTIVATE, self.WA_ACTIVE, 0)
        self._user32.PostMessageW(hwnd, msg, vk, lparam)
        if is_up:
            self._held_keys.discard(k)
        else:
            self._held_keys.add(k)

    def _post_key(self, key: str, is_up: bool) -> None:
        k = key.strip().lower()
        with self._lock:
            if self._closed:
                return
            self._post_key_locked(k, is_up=is_up)

    def key_down(self, key: str) -> None:
        self._post_key(key, is_up=False)

    def key_up(self, key: str) -> None:
        self._post_key(key, is_up=True)

    def close(self) -> None:
        atexit.unregister(self.close)
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for k in list(self._held_keys):
                try:
                    self._post_key_locked(k, is_up=True)
                except Exception:
                    pass
            self._held_keys.clear()


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("InterfaceClassGuid", _GUID),
        ("Flags", ctypes.c_uint32),
        ("Reserved", ctypes.c_void_p),
    ]


class _VIGEM_CHECK_VERSION(ctypes.Structure):
    _fields_ = [
        ("Size", ctypes.c_uint32),
        ("Version", ctypes.c_uint32),
    ]


class _VIGEM_PLUGIN_TARGET(ctypes.Structure):
    _fields_ = [
        ("Size", ctypes.c_uint32),
        ("SerialNo", ctypes.c_uint32),
        ("TargetType", ctypes.c_uint32),
        ("VendorId", ctypes.c_uint16),
        ("ProductId", ctypes.c_uint16),
    ]


class _VIGEM_UNPLUG_TARGET(ctypes.Structure):
    _fields_ = [
        ("Size", ctypes.c_uint32),
        ("SerialNo", ctypes.c_uint32),
    ]


class _VIGEM_WAIT_DEVICE_READY(ctypes.Structure):
    _fields_ = [
        ("Size", ctypes.c_uint32),
        ("SerialNo", ctypes.c_uint32),
    ]


class _XUSB_REPORT(ctypes.Structure):
    _fields_ = [
        ("wButtons", ctypes.c_uint16),
        ("bLeftTrigger", ctypes.c_uint8),
        ("bRightTrigger", ctypes.c_uint8),
        ("sThumbLX", ctypes.c_int16),
        ("sThumbLY", ctypes.c_int16),
        ("sThumbRX", ctypes.c_int16),
        ("sThumbRY", ctypes.c_int16),
    ]


class _XUSB_SUBMIT_REPORT(ctypes.Structure):
    _fields_ = [
        ("Size", ctypes.c_uint32),
        ("SerialNo", ctypes.c_uint32),
        ("Report", _XUSB_REPORT),
    ]


class _XUSB_GET_USER_INDEX(ctypes.Structure):
    _fields_ = [
        ("Size", ctypes.c_uint32),
        ("SerialNo", ctypes.c_uint32),
        ("UserIndex", ctypes.c_uint32),
    ]


class ViGEmX360KeySender(KeySender):
    """Windows Xbox 360 virtual controller sender via ViGEmBus IOCTLs.

    Communicates directly with the installed Nefarius ViGEmBus kernel driver
    using Win32 SetupAPI + ``DeviceIoControl`` (identical to ``Nefarius.ViGEm.Client``
    in C#, with zero external Python/.NET dependencies).

    Maps British Railway driving keys to Xbox 360 controls matching BRMascon's
    in-game British Railway Controls configuration:
      - ``w`` -> Right Trigger / R2 (Throttle Up; Combined: Power Up / Release Brake)
      - ``s`` -> Right Shoulder / R1 (Throttle Down; Combined: Power Down / Apply Brake)
      - ``a`` -> Left Trigger / L2 (Apply Brake in two-handle)
      - ``d`` -> Left Shoulder / L1 (Release Brake in two-handle)
      - ``q`` -> B button (AWS Acknowledge)
      - ``e`` -> Right Thumb / R3 (Emergency Brake)
      - ``t`` / ``f`` -> X button (Open/Close Doors, Signal Bell, Interact)
      - ``p`` / ``left`` -> D-Pad Left (Raise/Lower Pantograph)
      - ``o`` / ``right`` -> D-Pad Right (Start/Stop Engine)
      - ``h`` / ``up`` -> D-Pad Up (Horn High)
      - ``b`` / ``down`` -> D-Pad Down (Horn Low)

    Note: Modern Roblox builds on Windows drop XInput polling when unfocused,
    so ``target_window()`` honors ``BRAUTODRIVE_AUTO_FOCUS`` / ``Win32WindowFocuser``
    just like ``Win32SendInputKeySender``. Unmapped keys (e.g. ``9``, ``z``, ``m``)
    automatically fall back to ``Win32SendInputKeySender``.
    """

    name = "vigem_x360"

    # {96E42B22-F5E9-42F8-B043-ED0F932F014F}
    _VIGEM_GUID = _GUID(
        0x96E42B22,
        0xF5E9,
        0x42F8,
        (ctypes.c_ubyte * 8)(0xB0, 0x43, 0xED, 0x0F, 0x93, 0x2F, 0x01, 0x4F),
    )
    _VIGEM_COMMON_VERSION = 0x0001
    _TARGET_XBOX360_WIRED = 0
    _XBOX360_VID = 0x045E
    _XBOX360_PID = 0x028E

    # CTL_CODE(FILE_DEVICE_BUS_EXTENDER=0x2A, func, METHOD_BUFFERED=0, access)
    # IOCTL_VIGEM_BASE = 0x801
    _IOCTL_VIGEM_PLUGIN_TARGET = 0x002AA004       # 0x801 + 0x000 = 0x801
    _IOCTL_VIGEM_UNPLUG_TARGET = 0x002AA008       # 0x801 + 0x001 = 0x802
    _IOCTL_VIGEM_CHECK_VERSION = 0x002AA00C       # 0x801 + 0x002 = 0x803
    _IOCTL_VIGEM_WAIT_DEVICE_READY = 0x002AA010   # 0x801 + 0x003 = 0x804
    _IOCTL_XUSB_SUBMIT_REPORT = 0x002AA808        # 0x801 + 0x201 = 0xA02
    _IOCTL_XUSB_GET_USER_INDEX = 0x002AE81C       # 0x801 + 0x206 = 0xA07

    _DIGCF_PRESENT = 0x00000002
    _DIGCF_DEVICEINTERFACE = 0x00000010
    _GENERIC_READ = 0x80000000
    _GENERIC_WRITE = 0x40000000
    _FILE_SHARE_READ = 0x00000001
    _FILE_SHARE_WRITE = 0x00000002
    _OPEN_EXISTING = 3
    _FILE_ATTRIBUTE_NORMAL = 0x00000080

    # XUSB_BUTTON bitmasks
    BTN_DPAD_UP = 0x0001
    BTN_DPAD_DOWN = 0x0002
    BTN_DPAD_LEFT = 0x0004
    BTN_DPAD_RIGHT = 0x0008
    BTN_RIGHT_THUMB = 0x0080
    BTN_LEFT_SHOULDER = 0x0100
    BTN_RIGHT_SHOULDER = 0x0200
    BTN_A = 0x1000
    BTN_B = 0x2000
    BTN_X = 0x4000
    BTN_Y = 0x8000

    _BUTTON_KEYMAP: dict[str, int] = {
        "s": BTN_RIGHT_SHOULDER,
        "d": BTN_LEFT_SHOULDER,
        "q": BTN_B,
        "t": BTN_X,
        "f": BTN_X,
        "e": BTN_RIGHT_THUMB,
        "p": BTN_DPAD_LEFT,
        "o": BTN_DPAD_RIGHT,
        "h": BTN_DPAD_UP,
        "b": BTN_DPAD_DOWN,
        "up": BTN_DPAD_UP,
        "down": BTN_DPAD_DOWN,
        "left": BTN_DPAD_LEFT,
        "right": BTN_DPAD_RIGHT,
    }
    _TRIGGER_KEYMAP: dict[str, str] = {
        "w": "bRightTrigger",
        "a": "bLeftTrigger",
    }

    def __init__(
        self,
        *,
        fallback_sender: Optional[KeySender] = None,
        connect: bool = True,
        init_settle_sec: float = 0.25,
        auto_focus: Optional[bool] = None,
        restore_focus: Optional[bool] = None,
        focuser: Optional[Win32WindowFocuser] = None,
    ) -> None:
        self._lock = threading.Lock()
        self._handle: Optional[int] = None
        self._serial_no: int = 0
        self._user_index: Optional[int] = None
        self._report = _XUSB_REPORT()
        self._fallback_sender = fallback_sender
        self._owns_fallback = False
        self._kernel32 = None
        self._closed = False

        if auto_focus is None:
            if not connect and focuser is None:
                auto_focus = False
            else:
                auto_focus = os.environ.get("BRAUTODRIVE_AUTO_FOCUS", "1").strip().lower() not in (
                    "0",
                    "false",
                    "no",
                    "off",
                )
        if restore_focus is None:
            restore_focus = os.environ.get("BRAUTODRIVE_RESTORE_FOCUS", "1").strip().lower() not in (
                "0",
                "false",
                "no",
                "off",
            )
        self.auto_focus = bool(auto_focus)
        if focuser is not None:
            self._focuser: Optional[Win32WindowFocuser] = focuser
        elif self.auto_focus:
            self._focuser = get_shared_win32_focuser(restore_focus=restore_focus)
        else:
            self._focuser = None

        if connect:
            if sys.platform != "win32":
                raise RuntimeError("ViGEmX360KeySender is only available on Windows")
            self._connect(init_settle_sec=init_settle_sec)
            atexit.register(self.close)

    @contextmanager
    def target_window(self) -> Iterator[None]:
        if self.auto_focus and self._focuser is not None:
            with self._focuser.focused():
                yield
        else:
            yield

    @property
    def serial_no(self) -> int:
        return self._serial_no

    @property
    def user_index(self) -> Optional[int]:
        return self._user_index

    @classmethod
    def _find_vigem_device_path(cls) -> Optional[str]:
        from ctypes import wintypes

        setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
        setupapi.SetupDiGetClassDevsW.argtypes = [
            ctypes.POINTER(_GUID),
            wintypes.LPCWSTR,
            wintypes.HWND,
            wintypes.DWORD,
        ]
        setupapi.SetupDiGetClassDevsW.restype = wintypes.HANDLE
        setupapi.SetupDiEnumDeviceInterfaces.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            ctypes.POINTER(_GUID),
            wintypes.DWORD,
            ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA),
        ]
        setupapi.SetupDiEnumDeviceInterfaces.restype = wintypes.BOOL
        setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA),
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        setupapi.SetupDiGetDeviceInterfaceDetailW.restype = wintypes.BOOL
        setupapi.SetupDiDestroyDeviceInfoList.argtypes = [wintypes.HANDLE]
        setupapi.SetupDiDestroyDeviceInfoList.restype = wintypes.BOOL

        invalid_handle = ctypes.c_void_p(-1).value
        guid = cls._VIGEM_GUID
        hdev = setupapi.SetupDiGetClassDevsW(
            ctypes.byref(guid),
            None,
            None,
            cls._DIGCF_PRESENT | cls._DIGCF_DEVICEINTERFACE,
        )
        if not hdev or hdev == invalid_handle:
            return None
        try:
            idx = 0
            while True:
                iface = _SP_DEVICE_INTERFACE_DATA()
                iface.cbSize = ctypes.sizeof(_SP_DEVICE_INTERFACE_DATA)
                if not setupapi.SetupDiEnumDeviceInterfaces(hdev, None, ctypes.byref(guid), idx, ctypes.byref(iface)):
                    break
                req_size = wintypes.DWORD(0)
                setupapi.SetupDiGetDeviceInterfaceDetailW(
                    hdev, ctypes.byref(iface), None, 0, ctypes.byref(req_size), None
                )
                if req_size.value > 4:
                    buf = ctypes.create_string_buffer(req_size.value)
                    # SP_DEVICE_INTERFACE_DETAIL_DATA_W.cbSize is 8 on 64-bit, 6 on 32-bit
                    detail_cb = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
                    ctypes.memmove(buf, ctypes.byref(ctypes.c_uint32(detail_cb)), 4)
                    if setupapi.SetupDiGetDeviceInterfaceDetailW(
                        hdev,
                        ctypes.byref(iface),
                        buf,
                        req_size.value,
                        ctypes.byref(req_size),
                        None,
                    ):
                        raw_path = buf.raw[4 : req_size.value]
                        path = raw_path.decode("utf-16-le", errors="ignore").split("\x00", 1)[0]
                        if path:
                            return path
                idx += 1
        finally:
            setupapi.SetupDiDestroyDeviceInfoList(hdev)
        return None

    def _ioctl(self, code: int, in_struct, out_struct=None) -> bool:
        from ctypes import wintypes

        if not self._handle or self._kernel32 is None:
            return False
        returned = wintypes.DWORD(0)
        in_ptr = ctypes.byref(in_struct) if in_struct is not None else None
        in_sz = ctypes.sizeof(in_struct) if in_struct is not None else 0
        out_ptr = ctypes.byref(out_struct) if out_struct is not None else None
        out_sz = ctypes.sizeof(out_struct) if out_struct is not None else 0
        return bool(
            self._kernel32.DeviceIoControl(
                self._handle,
                code,
                in_ptr,
                in_sz,
                out_ptr,
                out_sz,
                ctypes.byref(returned),
                None,
            )
        )

    def _connect(self, init_settle_sec: float = 0.25) -> None:
        from ctypes import wintypes

        dev_path = self._find_vigem_device_path()
        if not dev_path:
            raise RuntimeError("ViGEmBus driver not found (install Nefarius ViGEmBus)")

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.DeviceIoControl.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        kernel32.DeviceIoControl.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        invalid_handle = ctypes.c_void_p(-1).value
        handle = kernel32.CreateFileW(
            dev_path,
            self._GENERIC_READ | self._GENERIC_WRITE,
            self._FILE_SHARE_READ | self._FILE_SHARE_WRITE,
            None,
            self._OPEN_EXISTING,
            self._FILE_ATTRIBUTE_NORMAL,
            None,
        )
        if not handle or handle == invalid_handle:
            err = ctypes.get_last_error()
            raise RuntimeError(f"Failed to open ViGEmBus device ({dev_path}): WinError {err}")

        self._kernel32 = kernel32
        self._handle = int(handle)

        try:
            ver = _VIGEM_CHECK_VERSION(Size=ctypes.sizeof(_VIGEM_CHECK_VERSION), Version=self._VIGEM_COMMON_VERSION)
            if not self._ioctl(self._IOCTL_VIGEM_CHECK_VERSION, ver):
                raise RuntimeError("ViGEmBus driver version check failed")

            plugged_serial = 0
            for serial in range(1, 17):
                plugin = _VIGEM_PLUGIN_TARGET(
                    Size=ctypes.sizeof(_VIGEM_PLUGIN_TARGET),
                    SerialNo=serial,
                    TargetType=self._TARGET_XBOX360_WIRED,
                    VendorId=self._XBOX360_VID,
                    ProductId=self._XBOX360_PID,
                )
                if self._ioctl(self._IOCTL_VIGEM_PLUGIN_TARGET, plugin):
                    plugged_serial = serial
                    break
            if plugged_serial == 0:
                raise RuntimeError("Failed to plug in virtual Xbox 360 controller on ViGEmBus")

            self._serial_no = plugged_serial

            # Wait until Windows finishes PnP enumeration for the new XInput device
            wait_req = _VIGEM_WAIT_DEVICE_READY(
                Size=ctypes.sizeof(_VIGEM_WAIT_DEVICE_READY),
                SerialNo=self._serial_no,
            )
            self._ioctl(self._IOCTL_VIGEM_WAIT_DEVICE_READY, wait_req)

            uid_req = _XUSB_GET_USER_INDEX(
                Size=ctypes.sizeof(_XUSB_GET_USER_INDEX),
                SerialNo=self._serial_no,
                UserIndex=0,
            )
            if self._ioctl(self._IOCTL_XUSB_GET_USER_INDEX, uid_req, uid_req):
                self._user_index = int(uid_req.UserIndex)

            if init_settle_sec > 0:
                time.sleep(init_settle_sec)
            self._submit_report_locked()
        except Exception:
            self.close()
            raise

    def _submit_report_locked(self) -> bool:
        if not self._handle or not self._serial_no:
            return False
        req = _XUSB_SUBMIT_REPORT(
            Size=ctypes.sizeof(_XUSB_SUBMIT_REPORT),
            SerialNo=self._serial_no,
            Report=self._report,
        )
        return self._ioctl(self._IOCTL_XUSB_SUBMIT_REPORT, req)

    def _get_fallback(self) -> Optional[KeySender]:
        with self._lock:
            if self._fallback_sender is not None:
                return self._fallback_sender
            if sys.platform == "win32":
                try:
                    self._fallback_sender = Win32SendInputKeySender(
                        auto_focus=self.auto_focus,
                        focuser=self._focuser,
                    )
                    self._owns_fallback = True
                except Exception:
                    self._fallback_sender = NullKeySender()
                    self._owns_fallback = True
            return self._fallback_sender

    def _set_key_state(self, key: str, pressed: bool) -> bool:
        """Update virtual Xbox 360 state for ``key``. Returns True if handled by gamepad."""
        k = key.strip().lower()
        btn = self._BUTTON_KEYMAP.get(k)
        trig = self._TRIGGER_KEYMAP.get(k)
        if btn is None and trig is None:
            return False
        with self._lock:
            if btn is not None:
                if pressed:
                    self._report.wButtons |= btn
                else:
                    self._report.wButtons &= ~btn
            elif trig is not None:
                setattr(self._report, trig, 255 if pressed else 0)
            self._submit_report_locked()
        return True

    def key_down(self, key: str) -> None:
        if not self._set_key_state(key, True):
            fb = self._get_fallback()
            if fb is not None:
                fb.key_down(key)

    def key_up(self, key: str) -> None:
        if not self._set_key_state(key, False):
            fb = self._get_fallback()
            if fb is not None:
                fb.key_up(key)

    def press_key(self, key: str, hold: float = 0.06) -> None:
        k = key.strip().lower()
        if k in self._BUTTON_KEYMAP or k in self._TRIGGER_KEYMAP:
            with self.target_window():
                self.key_down(k)
                try:
                    if hold > 0:
                        time.sleep(max(hold, 0.05))
                finally:
                    self.key_up(k)
            return
        fb = self._get_fallback()
        if fb is not None:
            fb.press_key(key, hold=hold)

    def hold_key_until(
        self,
        key: str,
        should_release: Callable[[], bool],
        *,
        min_hold: float = 0.25,
        max_hold: float = 5.0,
        poll_interval: float = 0.04,
    ) -> float:
        k = key.strip().lower()
        if k in self._BUTTON_KEYMAP or k in self._TRIGGER_KEYMAP:
            return super().hold_key_until(
                k,
                should_release,
                min_hold=min_hold,
                max_hold=max_hold,
                poll_interval=poll_interval,
            )
        fb = self._get_fallback()
        if fb is not None:
            return fb.hold_key_until(
                key,
                should_release,
                min_hold=min_hold,
                max_hold=max_hold,
                poll_interval=poll_interval,
            )
        return 0.0

    def close(self) -> None:
        atexit.unregister(self.close)
        fb_to_close = None
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._handle and self._kernel32 is not None:
                try:
                    self._report = _XUSB_REPORT()
                    self._submit_report_locked()
                except Exception:
                    pass
                if self._serial_no:
                    try:
                        unplug = _VIGEM_UNPLUG_TARGET(
                            Size=ctypes.sizeof(_VIGEM_UNPLUG_TARGET),
                            SerialNo=self._serial_no,
                        )
                        self._ioctl(self._IOCTL_VIGEM_UNPLUG_TARGET, unplug)
                    except Exception:
                        pass
                try:
                    self._kernel32.CloseHandle(self._handle)
                except Exception:
                    pass
            self._handle = None
            self._serial_no = 0
            self._user_index = None
            if self._owns_fallback and self._fallback_sender is not None:
                fb_to_close = self._fallback_sender
                self._fallback_sender = None
        if fb_to_close is not None:
            try:
                fb_to_close.close()
            except Exception:
                pass


class DirectInputKeySender(KeySender):
    """Windows DirectInput key sender (fallback with PAUSE disabled)."""

    name = "pydirectinput"

    def __init__(
        self,
        auto_focus: Optional[bool] = None,
        restore_focus: Optional[bool] = None,
        focuser: Optional[Win32WindowFocuser] = None,
    ) -> None:
        import pydirectinput

        pydirectinput.PAUSE = 0.0
        pydirectinput.FAILSAFE = False
        self._pdi = pydirectinput
        self._lock = threading.Lock()
        self._held_keys: set[str] = set()
        self._closed = False
        atexit.register(self.close)
        if auto_focus is None:
            auto_focus = os.environ.get("BRAUTODRIVE_AUTO_FOCUS", "1").strip().lower() not in (
                "0",
                "false",
                "no",
                "off",
            )
        if restore_focus is None:
            restore_focus = os.environ.get("BRAUTODRIVE_RESTORE_FOCUS", "1").strip().lower() not in (
                "0",
                "false",
                "no",
                "off",
            )
        self.auto_focus = bool(auto_focus)
        self._focuser = (
            focuser
            if focuser is not None
            else (get_shared_win32_focuser(restore_focus=restore_focus) if self.auto_focus else None)
        )

    @contextmanager
    def target_window(self) -> Iterator[None]:
        if self.auto_focus and self._focuser is not None:
            with self._focuser.focused():
                yield
        else:
            yield

    def key_down(self, key: str) -> None:
        with self._lock:
            if self._closed:
                return
            self._pdi.keyDown(key)
            self._held_keys.add(key)

    def key_up(self, key: str) -> None:
        with self._lock:
            if self._closed:
                return
            self._pdi.keyUp(key)
            self._held_keys.discard(key)

    def close(self) -> None:
        atexit.unregister(self.close)
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for k in list(self._held_keys):
                try:
                    self._pdi.keyUp(k)
                except Exception:
                    pass
            self._held_keys.clear()


class EvdevKeySender(KeySender):
    """Linux kernel-level virtual keyboard via /dev/uinput (works on Wayland & Sober).

    Registers a full standard keyboard capability bitmap so udev's ``input_id``
    tags the device with ``ID_INPUT_KEYBOARD=1`` (required by libinput/KWin),
    waits briefly after creation so the compositor binds it before the first
    keystroke, and optionally uses ``KWinWindowFocuser`` so inputs reach Sober
    even when Sober is unfocused.
    """

    name = "evdev"

    def __init__(
        self,
        auto_focus: Optional[bool] = None,
        restore_focus: Optional[bool] = None,
        focuser: Optional[KWinWindowFocuser] = None,
        init_settle_sec: float = 0.6,
    ) -> None:
        from evdev import UInput, ecodes

        self._ecodes = ecodes
        self._keymap: dict[str, int] = {
            "space": ecodes.KEY_SPACE,
            "esc": ecodes.KEY_ESC,
            "escape": ecodes.KEY_ESC,
            "slash": ecodes.KEY_SLASH,
            "/": ecodes.KEY_SLASH,
            "enter": ecodes.KEY_ENTER,
            "return": ecodes.KEY_ENTER,
            "tab": ecodes.KEY_TAB,
            "backspace": ecodes.KEY_BACKSPACE,
            "shift": ecodes.KEY_LEFTSHIFT,
            "ctrl": ecodes.KEY_LEFTCTRL,
            "control": ecodes.KEY_LEFTCTRL,
            "alt": ecodes.KEY_LEFTALT,
            "up": ecodes.KEY_UP,
            "down": ecodes.KEY_DOWN,
            "left": ecodes.KEY_LEFT,
            "right": ecodes.KEY_RIGHT,
            "-": ecodes.KEY_MINUS,
            "=": ecodes.KEY_EQUAL,
            "[": ecodes.KEY_LEFTBRACE,
            "]": ecodes.KEY_RIGHTBRACE,
            ";": ecodes.KEY_SEMICOLON,
            "'": ecodes.KEY_APOSTROPHE,
            ",": ecodes.KEY_COMMA,
            ".": ecodes.KEY_DOT,
            "`": ecodes.KEY_GRAVE,
        }
        for ch in "abcdefghijklmnopqrstuvwxyz0123456789":
            code = getattr(ecodes, f"KEY_{ch.upper()}", None)
            if code is not None:
                self._keymap[ch] = code
        for fn in range(1, 25):
            code = getattr(ecodes, f"KEY_F{fn}", None)
            if code is not None:
                self._keymap[f"f{fn}"] = code
        self._lock = threading.Lock()
        self._held_codes: set[int] = set()
        # Use default UInput capabilities (full keyboard keys) so udev sets
        # ID_INPUT_KEYBOARD=1 and libinput/kwin_wayland accepts events from it.
        self._ui = UInput(name="BRautodrive Virtual Keyboard")
        atexit.register(self.close)
        if init_settle_sec > 0:
            time.sleep(init_settle_sec)

        if auto_focus is None:
            auto_focus = os.environ.get("BRAUTODRIVE_AUTO_FOCUS", "1").strip().lower() not in (
                "0",
                "false",
                "no",
                "off",
            )
        if restore_focus is None:
            restore_focus = os.environ.get("BRAUTODRIVE_RESTORE_FOCUS", "1").strip().lower() not in (
                "0",
                "false",
                "no",
                "off",
            )
        self.auto_focus = bool(auto_focus)
        self._focuser = focuser if focuser is not None else get_shared_kwin_focuser(restore_focus=restore_focus)

    @contextmanager
    def target_window(self) -> Iterator[None]:
        if self.auto_focus and self._focuser is not None:
            with self._focuser.focused():
                yield
        else:
            yield

    def _code(self, key: str) -> int:
        k = key.strip().lower()
        if k not in self._keymap:
            raise ValueError(f"Unsupported key for EvdevKeySender: {key!r}")
        return self._keymap[k]

    def key_down(self, key: str) -> None:
        code = self._code(key)
        with self._lock:
            if self._ui is None:
                return
            self._ui.write(self._ecodes.EV_KEY, code, 1)
            self._ui.syn()
            self._held_codes.add(code)

    def key_up(self, key: str) -> None:
        code = self._code(key)
        with self._lock:
            if self._ui is None:
                return
            self._ui.write(self._ecodes.EV_KEY, code, 0)
            self._ui.syn()
            self._held_codes.discard(code)

    def close(self) -> None:
        atexit.unregister(self.close)
        with self._lock:
            if self._ui is not None:
                for code in list(self._held_codes):
                    try:
                        self._ui.write(self._ecodes.EV_KEY, code, 0)
                        self._ui.syn()
                    except Exception:
                        pass
                self._held_codes.clear()
                try:
                    self._ui.close()
                except Exception:
                    pass
                self._ui = None


class XdotoolKeySender(KeySender):
    """Linux X11 / nested Xephyr / gamescope key sender via xdotool."""

    name = "xdotool"

    _KEYSYM_MAP: dict[str, str] = {
        "enter": "Return",
        "return": "Return",
        "esc": "Escape",
        "escape": "Escape",
        "space": "space",
        "tab": "Tab",
        "backspace": "BackSpace",
        "shift": "Shift_L",
        "ctrl": "Control_L",
        "control": "Control_L",
        "alt": "Alt_L",
        "up": "Up",
        "down": "Down",
        "left": "Left",
        "right": "Right",
        "/": "slash",
        "slash": "slash",
        "-": "minus",
        "=": "equal",
        "[": "bracketleft",
        "]": "bracketright",
        ";": "semicolon",
        "'": "apostrophe",
        ",": "comma",
        ".": "period",
        "`": "grave",
    }

    def __init__(
        self,
        display: Optional[str] = None,
        window_id: Optional[str] = None,
        auto_focus: Optional[bool] = None,
        restore_focus: Optional[bool] = None,
        focuser: Optional[KWinWindowFocuser] = None,
    ) -> None:
        self.display = display or os.environ.get("BRAUTODRIVE_X11_DISPLAY")
        self.window_id = window_id or os.environ.get("BRAUTODRIVE_X11_WINDOW")
        self._lock = threading.RLock()
        self._held_keys: set[str] = set()
        self._closed = False
        self._resolved_window_id: Optional[str] = None
        self._last_focus_check_ts: float = 0.0
        self._last_err_log_ts: float = 0.0
        atexit.register(self.close)

        if auto_focus is None:
            if self.display or self.window_id:
                auto_focus = False
            else:
                auto_focus = os.environ.get("BRAUTODRIVE_AUTO_FOCUS", "1").strip().lower() not in (
                    "0",
                    "false",
                    "no",
                    "off",
                )
        if restore_focus is None:
            restore_focus = os.environ.get("BRAUTODRIVE_RESTORE_FOCUS", "1").strip().lower() not in (
                "0",
                "false",
                "no",
                "off",
            )
        self.auto_focus = bool(auto_focus)
        self._x11_focus_enabled = bool(
            (self.display or self.window_id)
            and os.environ.get("BRAUTODRIVE_X11_AUTO_FOCUS", "1").strip().lower()
            not in ("0", "false", "no", "off")
        )
        try:
            min_hold_ms = float(os.environ.get("BRAUTODRIVE_X11_MIN_HOLD_MS", "70"))
        except ValueError:
            min_hold_ms = 70.0
        self._min_hold_sec = max(0.0, min_hold_ms / 1000.0)
        if focuser is not None:
            self._focuser: Optional[KWinWindowFocuser] = focuser
        elif self.auto_focus:
            self._focuser = get_shared_kwin_focuser(restore_focus=restore_focus)
        else:
            self._focuser = None

    def _build_env(self) -> dict[str, str]:
        env = os.environ.copy()
        if self.display:
            env["DISPLAY"] = self.display
        return env

    def _log_xdotool_failure(self, action: str, key: str, detail: str) -> None:
        now = time.monotonic()
        if (now - self._last_err_log_ts) < 2.0:
            return
        self._last_err_log_ts = now
        print(
            f"[brautodrive] xdotool {action} {key!r} failed on DISPLAY={self.display or os.environ.get('DISPLAY', '')}: {detail}",
            file=sys.stderr,
        )

    def _ensure_x11_focus(self) -> None:
        if not self._x11_focus_enabled:
            return
        with self._lock:
            now = time.monotonic()
            if (now - self._last_focus_check_ts) < 0.25:
                return
            env = self._build_env()
            focused_wid = ""
            try:
                res = subprocess.run(
                    ["xdotool", "getwindowfocus"],
                    env=env,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=1.0,
                )
                if isinstance(res.returncode, int) and res.returncode == 0 and isinstance(res.stdout, str):
                    focused_wid = res.stdout.strip()
            except (OSError, subprocess.SubprocessError):
                return

            target_wid = str(self.window_id).strip() if self.window_id else self._resolved_window_id
            if target_wid and focused_wid == target_wid:
                self._last_focus_check_ts = now
                return

            if not target_wid:
                for search_args in (
                    ["xdotool", "search", "--onlyvisible", "--class", "sober"],
                    ["xdotool", "search", "--onlyvisible", "--name", "^Sober$"],
                ):
                    try:
                        sres = subprocess.run(
                            search_args,
                            env=env,
                            check=False,
                            capture_output=True,
                            text=True,
                            timeout=1.0,
                        )
                        if isinstance(sres.returncode, int) and sres.returncode == 0 and isinstance(sres.stdout, str):
                            for line in sres.stdout.splitlines():
                                w = line.strip()
                                if w.isdigit():
                                    target_wid = w
                                    break
                        if target_wid:
                            self._resolved_window_id = target_wid
                            break
                    except (OSError, subprocess.SubprocessError):
                        pass

            if target_wid and focused_wid != target_wid:
                try:
                    subprocess.run(
                        ["xdotool", "windowfocus", target_wid],
                        env=env,
                        check=False,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=1.0,
                    )
                except (OSError, subprocess.SubprocessError):
                    pass
            self._last_focus_check_ts = time.monotonic()

    @contextmanager
    def target_window(self) -> Iterator[None]:
        if self.auto_focus and self._focuser is not None:
            with self._focuser.focused():
                yield
        else:
            self._ensure_x11_focus()
            yield

    @classmethod
    def _to_keysym(cls, key: str) -> str:
        k = key.strip().lower()
        if k in cls._KEYSYM_MAP:
            return cls._KEYSYM_MAP[k]
        if k.startswith("f") and k[1:].isdigit() and 1 <= int(k[1:]) <= 24:
            return f"F{k[1:]}"
        return k

    def _run(self, action: str, key: str) -> bool:
        # Use XTest (no --window) so SDL2/Sober does not discard XSendEvent inputs.
        cmd = ["xdotool", action, "--", self._to_keysym(key)]
        env = self._build_env()
        for attempt in range(2):
            try:
                res = subprocess.run(
                    cmd,
                    env=env,
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=2.0,
                )
                rc = res.returncode
                if isinstance(rc, int) and rc != 0:
                    if attempt == 0:
                        continue
                    self._log_xdotool_failure(action, key, f"exit={rc} stderr={getattr(res, 'stderr', '')!r}")
                    return False
                return True
            except (OSError, subprocess.SubprocessError) as exc:
                if attempt == 0:
                    continue
                self._log_xdotool_failure(action, key, repr(exc))
                return False
        return False

    def key_down(self, key: str) -> None:
        k = key.strip().lower()
        with self._lock:
            if self._closed:
                return
            if k in self._held_keys:
                self._run("keyup", k)
                self._held_keys.discard(k)
            if self._run("keydown", k):
                self._held_keys.add(k)

    def key_up(self, key: str) -> None:
        k = key.strip().lower()
        with self._lock:
            if self._closed:
                return
            self._run("keyup", k)
            self._held_keys.discard(k)

    def press_key(self, key: str, hold: float = 0.06) -> None:
        eff_hold = max(hold, self._min_hold_sec) if hold > 0 else 0.0
        super().press_key(key, hold=eff_hold)

    def close(self) -> None:
        atexit.unregister(self.close)
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for k in list(self._held_keys):
                try:
                    self._run("keyup", k)
                except Exception:
                    pass
            self._held_keys.clear()


class NullKeySender(KeySender):
    """Dry-run / fallback key sender when no OS input backend is available."""

    name = "null"

    def key_down(self, key: str) -> None:
        pass

    def key_up(self, key: str) -> None:
        pass


_GLOBAL_SENDER: Optional[KeySender] = None
_SENDER_LOCK = threading.Lock()


def create_key_sender(backend: Optional[str] = None) -> KeySender:
    choice = (backend or os.environ.get("BRAUTODRIVE_INPUT", "auto")).lower()
    if choice == "null":
        return NullKeySender()
    if choice == "xdotool":
        return XdotoolKeySender()
    if choice == "evdev":
        return EvdevKeySender()
    if choice in ("win32", "sendinput", "win32_sendinput"):
        return Win32SendInputKeySender()
    if choice in ("vigem", "vigem_x360", "xinput", "xbox360", "gamepad"):
        return ViGEmX360KeySender()
    if choice in ("postmessage", "win32_postmessage", "background"):
        return Win32PostMessageKeySender()
    if choice == "pydirectinput":
        return DirectInputKeySender()

    if sys.platform == "win32":
        try:
            return Win32SendInputKeySender()
        except Exception:
            try:
                return DirectInputKeySender()
            except Exception:
                return NullKeySender()

    # Linux auto: prefer evdev (/dev/uinput), fall back to xdotool if installed & display set, then null
    try:
        return EvdevKeySender()
    except Exception:
        pass
    if shutil.which("xdotool") and (os.environ.get("BRAUTODRIVE_X11_DISPLAY") or os.environ.get("DISPLAY")):
        try:
            return XdotoolKeySender()
        except Exception:
            pass
    return NullKeySender()


def get_key_sender() -> KeySender:
    global _GLOBAL_SENDER
    with _SENDER_LOCK:
        if _GLOBAL_SENDER is None:
            _GLOBAL_SENDER = create_key_sender()
        return _GLOBAL_SENDER


def close_key_sender() -> None:
    global _GLOBAL_SENDER
    with _SENDER_LOCK:
        if _GLOBAL_SENDER is not None:
            _GLOBAL_SENDER.close()
            _GLOBAL_SENDER = None
