"""Cross-platform keyboard input backends (evdev/uinput, xdotool, pydirectinput).

On Linux Wayland (KDE Plasma / KWin 6), kernel uinput events are routed by the
compositor only to the currently active window. To make unfocused inputs work
reliably when Sober is in the background, ``KWinWindowFocuser`` can briefly
activate the target window via KWin's D-Bus Scripting interface, deliver the
entire key sequence in one batch, and restore focus to the previous window.
"""

from __future__ import annotations

import ctypes
from contextlib import contextmanager
from dataclasses import dataclass
import json
import math
import os
import subprocess
import sys
import tempfile
import threading
import time
from typing import Iterator, Optional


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

            bus = dbus.SessionBus()
            obj = bus.get_object("org.kde.KWin", "/Scripting")
            dbus.Interface(obj, "org.freedesktop.DBus.Peer").Ping()
            self._available = True
        except Exception:
            self._available = False
        return self._available

    def _run_kwin_js(self, js_code: str, wait_sec: float = 0.02) -> bool:
        """Load, execute, and unload a short-lived KWin 6 script."""
        try:
            import dbus

            bus = dbus.SessionBus()
            scripting = bus.get_object("org.kde.KWin", "/Scripting")
            iface = dbus.Interface(scripting, "org.kde.kwin.Scripting")

            self._script_counter += 1
            plugin_name = f"brautodrive_focus_{os.getpid()}_{self._script_counter}"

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

    def _poll_journal_for_nonce(self, nonce: str, max_wait_sec: float = 0.12) -> Optional[str]:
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
                        "30",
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

        payload = self._poll_journal_for_nonce(nonce, max_wait_sec=0.12)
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
            payload = self._poll_journal_for_nonce(nonce, max_wait_sec=0.12)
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
        with self._lock:
            self._depth += 1
            entered_outer = self._depth == 1
            try:
                if entered_outer:
                    self._switched = False
                    self._saved_prev_id, self._saved_prev_desktop = self._focus_target_and_capture_prev()
                yield
            finally:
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
            if hold > 0:
                time.sleep(hold)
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

    def __init__(self, user32=None) -> None:
        if user32 is None:
            if sys.platform != "win32":
                raise RuntimeError("Win32SendInputKeySender is only available on Windows")
            user32 = ctypes.windll.user32
        self._user32 = user32
        self._scancode_cache: dict[str, tuple[int, bool]] = {}
        self._lock = threading.Lock()
        self._setup_ctypes()
        try:
            from .platform_win import enable_high_res_timer

            enable_high_res_timer()
        except Exception:
            pass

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

    def _resolve_key(self, key: str) -> tuple[int, bool]:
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

    def _send_scancode(self, key: str, is_up: bool) -> None:
        sc, is_ext = self._resolve_key(key)
        flags = self.KEYEVENTF_SCANCODE
        if is_ext:
            flags |= self.KEYEVENTF_EXTENDEDKEY
        if is_up:
            flags |= self.KEYEVENTF_KEYUP
        ki = self._KEYBDINPUT(wVk=0, wScan=sc, dwFlags=flags, time=0, dwExtraInfo=0)
        inp = self._INPUT(type=self.INPUT_KEYBOARD, ii=self._INPUT_UNION(ki=ki))
        with self._lock:
            self._user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))

    def key_down(self, key: str) -> None:
        self._send_scancode(key, is_up=False)

    def key_up(self, key: str) -> None:
        self._send_scancode(key, is_up=True)


class DirectInputKeySender(KeySender):
    """Windows DirectInput key sender (fallback with PAUSE disabled)."""

    name = "pydirectinput"

    def __init__(self) -> None:
        import pydirectinput

        pydirectinput.PAUSE = 0.0
        pydirectinput.FAILSAFE = False
        self._pdi = pydirectinput

    def key_down(self, key: str) -> None:
        self._pdi.keyDown(key)

    def key_up(self, key: str) -> None:
        self._pdi.keyUp(key)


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
        self._keymap = {
            "w": ecodes.KEY_W,
            "s": ecodes.KEY_S,
            "a": ecodes.KEY_A,
            "d": ecodes.KEY_D,
            "t": ecodes.KEY_T,
            "q": ecodes.KEY_Q,
            "e": ecodes.KEY_E,
            "o": ecodes.KEY_O,
            "p": ecodes.KEY_P,
            "9": ecodes.KEY_9,
            "space": ecodes.KEY_SPACE,
            "esc": ecodes.KEY_ESC,
            "escape": ecodes.KEY_ESC,
            "slash": ecodes.KEY_SLASH,
            "/": ecodes.KEY_SLASH,
            "enter": ecodes.KEY_ENTER,
        }
        self._lock = threading.Lock()
        # Use default UInput capabilities (full keyboard keys) so udev sets
        # ID_INPUT_KEYBOARD=1 and libinput/kwin_wayland accepts events from it.
        self._ui = UInput(name="BRautodrive Virtual Keyboard")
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
        self._focuser = focuser if focuser is not None else KWinWindowFocuser(restore_focus=restore_focus)

    @contextmanager
    def target_window(self) -> Iterator[None]:
        if self.auto_focus and self._focuser is not None:
            with self._focuser.focused():
                yield
        else:
            yield

    def _code(self, key: str) -> int:
        k = key.lower()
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

    def key_up(self, key: str) -> None:
        code = self._code(key)
        with self._lock:
            if self._ui is None:
                return
            self._ui.write(self._ecodes.EV_KEY, code, 0)
            self._ui.syn()

    def close(self) -> None:
        with self._lock:
            if self._ui is not None:
                try:
                    self._ui.close()
                except Exception:
                    pass
                self._ui = None


class XdotoolKeySender(KeySender):
    """Linux X11 / nested Xephyr / gamescope key sender via xdotool."""

    name = "xdotool"

    def __init__(self, display: Optional[str] = None, window_id: Optional[str] = None) -> None:
        self.display = display or os.environ.get("BRAUTODRIVE_X11_DISPLAY")
        self.window_id = window_id or os.environ.get("BRAUTODRIVE_X11_WINDOW")

    def _run(self, action: str, key: str) -> None:
        cmd = ["xdotool", action]
        if self.window_id:
            cmd += ["--window", str(self.window_id)]
        cmd.append(key.lower())
        env = os.environ.copy()
        if self.display:
            env["DISPLAY"] = self.display
        subprocess.run(cmd, env=env, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def key_down(self, key: str) -> None:
        self._run("keydown", key)

    def key_up(self, key: str) -> None:
        self._run("keyup", key)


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
    if choice == "pydirectinput":
        return DirectInputKeySender()

    if sys.platform == "win32":
        try:
            return Win32SendInputKeySender()
        except Exception:
            return DirectInputKeySender()

    # Linux auto: prefer evdev (/dev/uinput), fall back to xdotool, then null
    try:
        return EvdevKeySender()
    except Exception:
        pass
    try:
        return XdotoolKeySender()
    except Exception:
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
