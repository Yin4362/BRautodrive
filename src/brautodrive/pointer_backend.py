"""Cross-platform pointer input backends (evdev/uinput, xdotool, Win32, null).

Provides frame-coordinate-to-desktop-coordinate mapping and pointer actions
(move, click, scroll) for clicking UI elements in the target game window.
"""

from __future__ import annotations

import atexit
from contextlib import contextmanager
import ctypes
import os
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterator, Optional

from brautodrive.input_backend import (
    KWinWindowFocuser,
    Win32WindowFocuser,
    WindowGeometry,
    get_shared_kwin_focuser,
    get_shared_win32_focuser,
)


def _clamp(val: float, lo: float, hi: float) -> float:
    if val < lo:
        return lo
    if val > hi:
        return hi
    return val


def map_frame_to_desktop(
    frame_x: float,
    frame_y: float,
    frame_size: tuple[int, int],
    geom: WindowGeometry,
) -> tuple[float, float]:
    """Map captured frame pixel coordinates to virtual desktop pixel coordinates."""
    fw, fh = frame_size
    u = _clamp(float(frame_x) / float(fw), 0.0, 1.0) if fw > 0 else 0.0
    v = _clamp(float(frame_y) / float(fh), 0.0, 1.0) if fh > 0 else 0.0

    dx = geom.x + u * geom.width
    dy = geom.y + v * geom.height

    if geom.desktop_width > 0:
        dx = _clamp(dx, 0.0, geom.desktop_width)
    if geom.desktop_height > 0:
        dy = _clamp(dy, 0.0, geom.desktop_height)
    return dx, dy


def map_desktop_to_abs(
    desk_x: float,
    desk_y: float,
    desk_w: float,
    desk_h: float,
    max_abs: int = 65535,
) -> tuple[int, int]:
    """Map virtual desktop pixel coordinates to absolute uinput axis coordinates."""
    if max_abs <= 0 or desk_w <= 0 or desk_h <= 0:
        return 0, 0
    nx = _clamp(float(desk_x) / float(desk_w), 0.0, 1.0)
    ny = _clamp(float(desk_y) / float(desk_h), 0.0, 1.0)
    ax = int(_clamp(round(nx * max_abs), 0, max_abs))
    ay = int(_clamp(round(ny * max_abs), 0, max_abs))
    return ax, ay


def map_frame_to_x11(
    frame_x: float,
    frame_y: float,
    frame_size: tuple[int, int],
    target_size: Optional[tuple[int, int]],
) -> tuple[int, int]:
    """Map captured frame pixel coordinates to nested X11 display/window coordinates.

    When a Wayland compositor (e.g. KWin) captures a decorated rootful Xwayland
    window via PipeWire, ``frame_size`` includes the server-side titlebar (and
    any thin window borders) while the X11 display (``target_size``) starts
    below the titlebar. Subtracting the titlebar/border inset keeps clicks
    aligned instead of landing too low by the titlebar height.
    """
    fw, fh = int(frame_size[0]), int(frame_size[1])
    if target_size is None or target_size[0] <= 0 or target_size[1] <= 0 or fw <= 0 or fh <= 0:
        x = _clamp(float(frame_x), 0.0, float(fw)) if fw > 0 else max(0.0, float(frame_x))
        y = _clamp(float(frame_y), 0.0, float(fh)) if fh > 0 else max(0.0, float(frame_y))
        return int(round(x)), int(round(y))

    tw, th = int(target_size[0]), int(target_size[1])
    if fw == tw and fh == th:
        x = _clamp(float(frame_x), 0.0, float(tw - 1))
        y = _clamp(float(frame_y), 0.0, float(th - 1))
        return int(round(x)), int(round(y))

    dx_excess = fw - tw
    dy_excess = fh - th
    if 0 <= dx_excess <= 32 and 0 <= dy_excess <= 120:
        left_inset = dx_excess / 2.0
        bottom_inset = left_inset if dy_excess >= left_inset else 0.0
        top_inset = dy_excess - bottom_inset
        x = _clamp(float(frame_x) - left_inset, 0.0, float(tw - 1))
        y = _clamp(float(frame_y) - top_inset, 0.0, float(th - 1))
        return int(round(x)), int(round(y))

    x = _clamp(float(frame_x) * (float(tw) / float(fw)), 0.0, float(tw - 1))
    y = _clamp(float(frame_y) * (float(th) / float(fh)), 0.0, float(th - 1))
    return int(round(x)), int(round(y))


class PointerSender:
    """Base interface for sending pointer move, click, and scroll events."""

    name = "base"

    @contextmanager
    def target_window(self) -> Iterator[None]:
        """Optional batch context to ensure the target game window receives input."""
        yield

    def move(self, frame_x: float, frame_y: float, frame_size: tuple[int, int]) -> bool:
        raise NotImplementedError

    def click(
        self,
        frame_x: float,
        frame_y: float,
        frame_size: tuple[int, int],
        button: str = "left",
        hold: float = 0.04,
    ) -> bool:
        raise NotImplementedError

    def scroll(
        self,
        frame_x: float,
        frame_y: float,
        delta: int,
        frame_size: tuple[int, int],
        step_delay: float = 0.03,
    ) -> bool:
        raise NotImplementedError

    def close(self) -> None:
        pass


class EvdevPointerSender(PointerSender):
    """Linux kernel-level virtual pointer via /dev/uinput (works on Wayland & Sober)."""

    name = "evdev"

    def __init__(
        self,
        auto_focus: Optional[bool] = None,
        restore_focus: Optional[bool] = None,
        focuser: Optional[KWinWindowFocuser] = None,
        init_settle_sec: float = 0.6,
        max_abs: int = 65535,
    ) -> None:
        from evdev import AbsInfo, UInput, ecodes

        self._ecodes = ecodes
        self._max_abs = int(max_abs)
        self._button_map = {
            "left": ecodes.BTN_LEFT,
            "right": ecodes.BTN_RIGHT,
            "middle": ecodes.BTN_MIDDLE,
        }
        self._lock = threading.Lock()
        self._held_buttons: set[int] = set()
        capabilities = {
            ecodes.EV_KEY: [ecodes.BTN_LEFT, ecodes.BTN_RIGHT, ecodes.BTN_MIDDLE],
            ecodes.EV_ABS: [
                (ecodes.ABS_X, AbsInfo(0, 0, self._max_abs, 0, 0, 0)),
                (ecodes.ABS_Y, AbsInfo(0, 0, self._max_abs, 0, 0, 0)),
            ],
            ecodes.EV_REL: [ecodes.REL_WHEEL],
        }
        self._ui = UInput(capabilities, name="BRautodrive Virtual Pointer")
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
        self._focuser = (
            focuser if focuser is not None else get_shared_kwin_focuser(restore_focus=restore_focus)
        )

    @contextmanager
    def target_window(self) -> Iterator[None]:
        if self.auto_focus and self._focuser is not None:
            with self._focuser.focused():
                yield
        else:
            yield

    def _resolve_abs(self, frame_x: float, frame_y: float, frame_size: tuple[int, int]) -> Optional[tuple[int, int]]:
        if self._focuser is None:
            return None
        geom = self._focuser.get_target_geometry()
        if geom is None:
            return None
        dx, dy = map_frame_to_desktop(frame_x, frame_y, frame_size, geom)
        return map_desktop_to_abs(dx, dy, geom.desktop_width, geom.desktop_height, max_abs=self._max_abs)

    def _write_abs_locked(self, ax: int, ay: int) -> None:
        self._ui.write(self._ecodes.EV_ABS, self._ecodes.ABS_X, ax)
        self._ui.write(self._ecodes.EV_ABS, self._ecodes.ABS_Y, ay)
        self._ui.syn()

    def _is_closed(self) -> bool:
        with self._lock:
            return self._ui is None

    def move(self, frame_x: float, frame_y: float, frame_size: tuple[int, int]) -> bool:
        if self._is_closed():
            return False
        with self.target_window():
            coords = self._resolve_abs(frame_x, frame_y, frame_size)
            if coords is None:
                return False
            ax, ay = coords
            with self._lock:
                if self._ui is None:
                    return False
                self._write_abs_locked(ax, ay)
            return True

    def click(
        self,
        frame_x: float,
        frame_y: float,
        frame_size: tuple[int, int],
        button: str = "left",
        hold: float = 0.04,
    ) -> bool:
        btn_key = button.lower()
        if btn_key not in self._button_map:
            raise ValueError(f"Unsupported button for EvdevPointerSender: {button!r}")
        if self._is_closed():
            return False
        btn_code = self._button_map[btn_key]

        with self.target_window():
            coords = self._resolve_abs(frame_x, frame_y, frame_size)
            if coords is None:
                return False
            ax, ay = coords
            with self._lock:
                if self._ui is None:
                    return False
                self._write_abs_locked(ax, ay)
                if hold > 0:
                    time.sleep(min(0.015, hold))
                self._ui.write(self._ecodes.EV_KEY, btn_code, 1)
                self._ui.syn()
                self._held_buttons.add(btn_code)
                try:
                    if hold > 0:
                        time.sleep(hold)
                finally:
                    if self._ui is not None:
                        self._ui.write(self._ecodes.EV_KEY, btn_code, 0)
                        self._ui.syn()
                    self._held_buttons.discard(btn_code)
            return True

    def scroll(
        self,
        frame_x: float,
        frame_y: float,
        delta: int,
        frame_size: tuple[int, int],
        step_delay: float = 0.03,
    ) -> bool:
        if self._is_closed():
            return False
        with self.target_window():
            coords = self._resolve_abs(frame_x, frame_y, frame_size)
            if coords is None:
                return False
            ax, ay = coords
            steps = int(delta)
            with self._lock:
                if self._ui is None:
                    return False
                self._write_abs_locked(ax, ay)
                if steps == 0:
                    return True
                direction = 1 if steps > 0 else -1
                count = abs(steps)
                for idx in range(count):
                    self._ui.write(self._ecodes.EV_REL, self._ecodes.REL_WHEEL, direction)
                    self._ui.syn()
                    if step_delay > 0 and idx < count - 1:
                        time.sleep(step_delay)
            return True

    def close(self) -> None:
        atexit.unregister(self.close)
        with self._lock:
            if self._ui is not None:
                for btn_code in list(self._held_buttons):
                    try:
                        self._ui.write(self._ecodes.EV_KEY, btn_code, 0)
                        self._ui.syn()
                    except Exception:
                        pass
                self._held_buttons.clear()
                try:
                    self._ui.close()
                except Exception:
                    pass
                self._ui = None


class XdotoolPointerSender(PointerSender):
    """Linux X11 / nested Xephyr / gamescope pointer sender via xdotool."""

    name = "xdotool"

    _BUTTON_MAP = {
        "left": "1",
        "middle": "2",
        "right": "3",
    }

    def __init__(
        self,
        display: Optional[str] = None,
        window_id: Optional[str] = None,
        target_size_provider: Optional[Callable[[], Optional[tuple[int, int]]]] = None,
    ) -> None:
        self.display = display or os.environ.get("BRAUTODRIVE_X11_DISPLAY")
        self.window_id = window_id or os.environ.get("BRAUTODRIVE_X11_WINDOW")
        self._target_size_provider = target_size_provider
        self._cached_target_size: Optional[tuple[int, int]] = None
        self._cached_target_size_ts: float = 0.0
        self._lock = threading.Lock()
        self._held_buttons: set[str] = set()
        self._closed = False
        atexit.register(self.close)

    def _build_env(self) -> dict[str, str]:
        env = os.environ.copy()
        if self.display:
            env["DISPLAY"] = self.display
        return env

    def _run_cmd(self, args: list[str]) -> bool:
        try:
            res = subprocess.run(
                args,
                env=self._build_env(),
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
            )
            return res.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def _query_target_size_locked(self, max_age_sec: float = 2.0) -> Optional[tuple[int, int]]:
        if self._target_size_provider is not None:
            return self._target_size_provider()
        now = time.monotonic()
        if (
            max_age_sec > 0
            and self._cached_target_size is not None
            and (now - self._cached_target_size_ts) <= max_age_sec
        ):
            return self._cached_target_size

        env = self._build_env()
        size: Optional[tuple[int, int]] = None

        if self.window_id:
            try:
                res = subprocess.run(
                    ["xdotool", "getwindowgeometry", "--shell", str(self.window_id)],
                    env=env,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=1.0,
                )
                if res.returncode == 0 and isinstance(res.stdout, str):
                    vals: dict[str, int] = {}
                    for line in res.stdout.splitlines():
                        if "=" in line:
                            k, v = line.split("=", 1)
                            if k in ("WIDTH", "HEIGHT") and v.strip().isdigit():
                                vals[k] = int(v.strip())
                    if vals.get("WIDTH", 0) > 0 and vals.get("HEIGHT", 0) > 0:
                        size = (vals["WIDTH"], vals["HEIGHT"])
            except (OSError, subprocess.SubprocessError):
                pass

        if size is None:
            try:
                res = subprocess.run(
                    ["xdotool", "getdisplaygeometry"],
                    env=env,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=1.0,
                )
                if res.returncode == 0 and isinstance(res.stdout, str):
                    parts = res.stdout.strip().split()
                    if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                        w, h = int(parts[0]), int(parts[1])
                        if w > 0 and h > 0:
                            size = (w, h)
            except (OSError, subprocess.SubprocessError):
                pass

        if size is not None:
            self._cached_target_size = size
            self._cached_target_size_ts = now
        return size

    @staticmethod
    def _clamp_frame_coords(frame_x: float, frame_y: float, frame_size: tuple[int, int]) -> tuple[int, int]:
        fw, fh = frame_size
        x = _clamp(float(frame_x), 0.0, float(fw)) if fw > 0 else max(0.0, float(frame_x))
        y = _clamp(float(frame_y), 0.0, float(fh)) if fh > 0 else max(0.0, float(frame_y))
        return int(round(x)), int(round(y))

    def _move_locked(self, frame_x: float, frame_y: float, frame_size: tuple[int, int]) -> bool:
        target_size = self._query_target_size_locked()
        x, y = map_frame_to_x11(frame_x, frame_y, frame_size, target_size)
        cmd = ["xdotool", "mousemove"]
        if self.window_id:
            cmd += ["--window", str(self.window_id)]
        cmd += [str(x), str(y)]
        return self._run_cmd(cmd)

    def move(self, frame_x: float, frame_y: float, frame_size: tuple[int, int]) -> bool:
        with self._lock:
            if self._closed:
                return False
            return self._move_locked(frame_x, frame_y, frame_size)

    def click(
        self,
        frame_x: float,
        frame_y: float,
        frame_size: tuple[int, int],
        button: str = "left",
        hold: float = 0.04,
    ) -> bool:
        btn = self._BUTTON_MAP.get(button.lower())
        if btn is None:
            raise ValueError(f"Unsupported button for XdotoolPointerSender: {button!r}")
        with self._lock:
            if self._closed:
                return False
            if not self._move_locked(frame_x, frame_y, frame_size):
                return False
            if hold > 0:
                down_cmd = ["xdotool", "mousedown"]
                up_cmd = ["xdotool", "mouseup"]
                if self.window_id:
                    down_cmd += ["--window", str(self.window_id)]
                    up_cmd += ["--window", str(self.window_id)]
                down_cmd.append(btn)
                up_cmd.append(btn)
                if not self._run_cmd(down_cmd):
                    return False
                self._held_buttons.add(btn)
                try:
                    time.sleep(hold)
                finally:
                    up_ok = self._run_cmd(up_cmd)
                    self._held_buttons.discard(btn)
                return up_ok
            cmd = ["xdotool", "click"]
            if self.window_id:
                cmd += ["--window", str(self.window_id)]
            cmd.append(btn)
            return self._run_cmd(cmd)

    def scroll(
        self,
        frame_x: float,
        frame_y: float,
        delta: int,
        frame_size: tuple[int, int],
        step_delay: float = 0.03,
    ) -> bool:
        steps = int(delta)
        with self._lock:
            if self._closed:
                return False
            if not self._move_locked(frame_x, frame_y, frame_size):
                return False
            if steps == 0:
                return True
            btn = "4" if steps > 0 else "5"
            delay_ms = max(0, int(round(step_delay * 1000)))
            cmd = ["xdotool", "click"]
            if self.window_id:
                cmd += ["--window", str(self.window_id)]
            cmd += ["--repeat", str(abs(steps)), "--delay", str(delay_ms), btn]
            return self._run_cmd(cmd)

    def close(self) -> None:
        atexit.unregister(self.close)
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for btn in list(self._held_buttons):
                try:
                    up_cmd = ["xdotool", "mouseup"]
                    if self.window_id:
                        up_cmd += ["--window", str(self.window_id)]
                    up_cmd.append(btn)
                    self._run_cmd(up_cmd)
                except Exception:
                    pass
            self._held_buttons.clear()


_ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32


class _Win32MouseInput(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_int32),
        ("dy", ctypes.c_int32),
        ("mouseData", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _Win32InputUnion(ctypes.Union):
    _fields_ = [("mi", _Win32MouseInput)]


class _Win32Input(ctypes.Structure):
    _anonymous_ = ("_union",)
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("_union", _Win32InputUnion),
    ]


class Win32PointerSender(PointerSender):
    """Windows pointer sender using user32 SendInput with INPUT/MOUSEINPUT."""

    name = "win32"

    _INPUT_MOUSE = 0
    _MOUSEEVENTF_MOVE = 0x0001
    _MOUSEEVENTF_LEFTDOWN = 0x0002
    _MOUSEEVENTF_LEFTUP = 0x0004
    _MOUSEEVENTF_RIGHTDOWN = 0x0008
    _MOUSEEVENTF_RIGHTUP = 0x0010
    _MOUSEEVENTF_MIDDLEDOWN = 0x0020
    _MOUSEEVENTF_MIDDLEUP = 0x0040
    _MOUSEEVENTF_WHEEL = 0x0800
    _MOUSEEVENTF_VIRTUALDESK = 0x4000
    _MOUSEEVENTF_ABSOLUTE = 0x8000
    _WHEEL_DELTA = 120

    _BUTTON_FLAGS = {
        "left": (_MOUSEEVENTF_LEFTDOWN, _MOUSEEVENTF_LEFTUP),
        "right": (_MOUSEEVENTF_RIGHTDOWN, _MOUSEEVENTF_RIGHTUP),
        "middle": (_MOUSEEVENTF_MIDDLEDOWN, _MOUSEEVENTF_MIDDLEUP),
    }

    def __init__(
        self,
        user32: Optional[Any] = None,
        geometry_provider: Optional[Callable[[], Optional[WindowGeometry]]] = None,
        auto_focus: Optional[bool] = None,
        restore_focus: Optional[bool] = None,
        focuser: Optional[Win32WindowFocuser] = None,
    ) -> None:
        injected_user32 = user32 is not None
        if user32 is None:
            if not hasattr(ctypes, "windll"):
                raise RuntimeError("Win32PointerSender requires Windows user32")
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.GetSystemMetrics.argtypes = [ctypes.c_int]
            user32.GetSystemMetrics.restype = ctypes.c_int
            user32.SendInput.argtypes = [wintypes.UINT, ctypes.c_void_p, ctypes.c_int]
            user32.SendInput.restype = wintypes.UINT
        self._user32 = user32
        self._lock = threading.Lock()
        self._held_buttons: set[str] = set()
        self._closed = False
        atexit.register(self.close)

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
        elif not injected_user32 and (self.auto_focus or geometry_provider is None):
            self._focuser = get_shared_win32_focuser(restore_focus=restore_focus)
        else:
            self._focuser = None

        if geometry_provider is not None:
            self._geometry_provider = geometry_provider
        elif self._focuser is not None:
            self._geometry_provider = self._focuser.get_target_geometry
        else:
            self._geometry_provider = None

    @contextmanager
    def target_window(self) -> Iterator[None]:
        if self.auto_focus and self._focuser is not None:
            with self._focuser.focused():
                yield
        else:
            yield

    def _resolve_abs(
        self, frame_x: float, frame_y: float, frame_size: tuple[int, int]
    ) -> Optional[tuple[int, int, bool]]:
        if self._geometry_provider is not None:
            geom = self._geometry_provider()
            if geom is None:
                # Target window is missing/minimized; refuse to click primary monitor blindly.
                return None
            use_virtual_desk = True
        else:
            use_virtual_desk = False
            screen_w = float(self._user32.GetSystemMetrics(0) or frame_size[0] or 1920)
            screen_h = float(self._user32.GetSystemMetrics(1) or frame_size[1] or 1080)
            geom = WindowGeometry(
                x=0.0,
                y=0.0,
                width=screen_w,
                height=screen_h,
                desktop_width=screen_w,
                desktop_height=screen_h,
            )
        dx, dy = map_frame_to_desktop(frame_x, frame_y, frame_size, geom)
        ax, ay = map_desktop_to_abs(dx, dy, geom.desktop_width, geom.desktop_height, max_abs=65535)
        return ax, ay, use_virtual_desk

    def _send_mouse_input_locked(self, dx: int, dy: int, mouse_data: int, flags: int) -> bool:
        inp = _Win32Input(
            type=self._INPUT_MOUSE,
            mi=_Win32MouseInput(
                dx=int(dx),
                dy=int(dy),
                mouseData=int(mouse_data) & 0xFFFFFFFF,
                dwFlags=int(flags),
                time=0,
                dwExtraInfo=0,
            ),
        )
        sent = self._user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))
        return int(sent) >= 1

    def _move_abs_locked(self, ax: int, ay: int, use_virtual_desk: bool) -> bool:
        move_flags = self._MOUSEEVENTF_MOVE | self._MOUSEEVENTF_ABSOLUTE
        if use_virtual_desk:
            move_flags |= self._MOUSEEVENTF_VIRTUALDESK
        return self._send_mouse_input_locked(ax, ay, 0, move_flags)

    def _nudge_hover_locked(self) -> None:
        """Send a tiny relative mouse move so Roblox's GUI hit-tester registers hover."""
        self._send_mouse_input_locked(1, 0, 0, self._MOUSEEVENTF_MOVE)
        time.sleep(0.01)
        self._send_mouse_input_locked(-1, 0, 0, self._MOUSEEVENTF_MOVE)
        time.sleep(0.015)

    def move(self, frame_x: float, frame_y: float, frame_size: tuple[int, int]) -> bool:
        with self._lock:
            if self._closed:
                return False
        with self.target_window():
            resolved = self._resolve_abs(frame_x, frame_y, frame_size)
            if resolved is None:
                return False
            ax, ay, use_virtual_desk = resolved
            with self._lock:
                if self._closed:
                    return False
                return self._move_abs_locked(ax, ay, use_virtual_desk)

    def click(
        self,
        frame_x: float,
        frame_y: float,
        frame_size: tuple[int, int],
        button: str = "left",
        hold: float = 0.04,
    ) -> bool:
        btn_key = button.lower()
        flags = self._BUTTON_FLAGS.get(btn_key)
        if flags is None:
            raise ValueError(f"Unsupported button for Win32PointerSender: {button!r}")
        down_flag, up_flag = flags
        with self._lock:
            if self._closed:
                return False
        with self.target_window():
            resolved = self._resolve_abs(frame_x, frame_y, frame_size)
            if resolved is None:
                return False
            ax, ay, use_virtual_desk = resolved
            with self._lock:
                if self._closed:
                    return False
                if not self._move_abs_locked(ax, ay, use_virtual_desk):
                    return False
                if hold > 0:
                    time.sleep(max(0.035, min(0.06, hold)))
                    self._nudge_hover_locked()
                if not self._send_mouse_input_locked(0, 0, 0, down_flag):
                    return False
                self._held_buttons.add(btn_key)
                try:
                    if hold > 0:
                        time.sleep(max(hold, 0.06))
                finally:
                    up_ok = self._send_mouse_input_locked(0, 0, 0, up_flag)
                    self._held_buttons.discard(btn_key)
                return up_ok

    def scroll(
        self,
        frame_x: float,
        frame_y: float,
        delta: int,
        frame_size: tuple[int, int],
        step_delay: float = 0.03,
    ) -> bool:
        steps = int(delta)
        with self._lock:
            if self._closed:
                return False
        with self.target_window():
            resolved = self._resolve_abs(frame_x, frame_y, frame_size)
            if resolved is None:
                return False
            ax, ay, use_virtual_desk = resolved
            with self._lock:
                if self._closed:
                    return False
                if not self._move_abs_locked(ax, ay, use_virtual_desk):
                    return False
                if steps == 0:
                    return True
                if step_delay <= 0:
                    return self._send_mouse_input_locked(
                        0, 0, steps * self._WHEEL_DELTA, self._MOUSEEVENTF_WHEEL
                    )
                time.sleep(0.025)
                self._nudge_hover_locked()
                direction = 1 if steps > 0 else -1
                count = abs(steps)
                ok = True
                for idx in range(count):
                    if not self._send_mouse_input_locked(
                        0, 0, direction * self._WHEEL_DELTA, self._MOUSEEVENTF_WHEEL
                    ):
                        ok = False
                        break
                    if idx < count - 1:
                        time.sleep(step_delay)
                return ok

    def close(self) -> None:
        atexit.unregister(self.close)
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for btn_key in list(self._held_buttons):
                flags = self._BUTTON_FLAGS.get(btn_key)
                if flags is not None:
                    try:
                        self._send_mouse_input_locked(0, 0, 0, flags[1])
                    except Exception:
                        pass
            self._held_buttons.clear()


class NullPointerSender(PointerSender):
    """Dry-run / test pointer sender that records actions without OS side effects."""

    name = "null"

    def __init__(self) -> None:
        self.events: list[dict[str, object]] = []
        self._lock = threading.Lock()

    def move(self, frame_x: float, frame_y: float, frame_size: tuple[int, int]) -> bool:
        with self._lock:
            self.events.append(
                {
                    "action": "move",
                    "x": float(frame_x),
                    "y": float(frame_y),
                    "frame_size": tuple(frame_size),
                }
            )
        return True

    def click(
        self,
        frame_x: float,
        frame_y: float,
        frame_size: tuple[int, int],
        button: str = "left",
        hold: float = 0.04,
    ) -> bool:
        with self._lock:
            self.events.append(
                {
                    "action": "click",
                    "x": float(frame_x),
                    "y": float(frame_y),
                    "frame_size": tuple(frame_size),
                    "button": button,
                    "hold": hold,
                }
            )
        return True

    def scroll(
        self,
        frame_x: float,
        frame_y: float,
        delta: int,
        frame_size: tuple[int, int],
        step_delay: float = 0.03,
    ) -> bool:
        with self._lock:
            self.events.append(
                {
                    "action": "scroll",
                    "x": float(frame_x),
                    "y": float(frame_y),
                    "delta": int(delta),
                    "frame_size": tuple(frame_size),
                }
            )
        return True


_GLOBAL_POINTER: Optional[PointerSender] = None
_POINTER_LOCK = threading.Lock()


def create_pointer_sender(backend: Optional[str] = None) -> PointerSender:
    choice = (
        backend
        or os.environ.get("BRAUTODRIVE_POINTER")
        or os.environ.get("BRAUTODRIVE_INPUT", "auto")
    ).lower()
    if choice == "null":
        return NullPointerSender()
    if choice == "xdotool":
        return XdotoolPointerSender()
    if choice == "evdev":
        return EvdevPointerSender()
    if choice in ("win32", "pydirectinput"):
        return Win32PointerSender()

    if sys.platform == "win32":
        try:
            return Win32PointerSender()
        except Exception:
            return NullPointerSender()

    # Linux auto: prefer evdev (/dev/uinput), fall back to xdotool if available, then null
    try:
        return EvdevPointerSender()
    except Exception:
        pass
    if shutil.which("xdotool") and (os.environ.get("BRAUTODRIVE_X11_DISPLAY") or os.environ.get("DISPLAY")):
        try:
            return XdotoolPointerSender()
        except Exception:
            pass
    return NullPointerSender()


def get_pointer_sender() -> PointerSender:
    global _GLOBAL_POINTER
    with _POINTER_LOCK:
        if _GLOBAL_POINTER is None:
            _GLOBAL_POINTER = create_pointer_sender()
        return _GLOBAL_POINTER


def close_pointer_sender() -> None:
    global _GLOBAL_POINTER
    with _POINTER_LOCK:
        if _GLOBAL_POINTER is not None:
            _GLOBAL_POINTER.close()
            _GLOBAL_POINTER = None
