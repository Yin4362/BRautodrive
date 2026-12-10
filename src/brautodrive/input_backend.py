"""Cross-platform keyboard input backends (evdev/uinput, xdotool, pydirectinput).

On Linux Wayland (KDE Plasma / KWin 6), kernel uinput events are routed by the
compositor only to the currently active window. To make unfocused inputs work
reliably when Sober is in the background, ``KWinWindowFocuser`` can briefly
activate the target window via KWin's D-Bus Scripting interface, deliver the
entire key sequence in one batch, and restore focus to the previous window.
"""

from __future__ import annotations

from contextlib import contextmanager
import os
import subprocess
import sys
import tempfile
import threading
import time
from typing import Iterator, Optional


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
                settle_sec = max(0.02, float(os.environ.get("BRAUTODRIVE_FOCUS_SETTLE_MS", "160")) / 1000.0)
            except ValueError:
                settle_sec = 0.16
        if restore_delay_sec is None:
            try:
                restore_delay_sec = max(0.02, float(os.environ.get("BRAUTODRIVE_RESTORE_DELAY_MS", "100")) / 1000.0)
            except ValueError:
                restore_delay_sec = 0.10
        self.settle_sec = settle_sec
        self.restore_delay_sec = restore_delay_sec
        self._lock = threading.Lock()
        self._depth = 0
        self._saved_prev_id: Optional[str] = None
        self._switched = False
        self._available: Optional[bool] = None
        self._script_counter = 0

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

    def _focus_target_and_capture_prev(self) -> Optional[str]:
        """Activate target window if not already active.

        Returns the previous window's internalId via a tiny temp file? No, KWin JS
        has no file I/O; instead we store the saved activeWindow in KWin's global
        object (or pass it via a tiny state variable? Each script has its own
        context, so we read the printed marker from journalctl only if needed, OR
        much faster & cleaner: run a single persistent KWin helper script? Even
        simpler: call a tiny D-Bus callback or keep a persistent KWin script?
        Wait: in KWin 6, ``workspace.windowList()`` + ``workspace.activeWindow``
        can be driven via a single script that listens? No, D-Bus shortcut/signal
        or storing previous window's internalId via a one-shot D-Bus call to our
        own process is instant and needs zero journalctl!).
        """
        # We use KWin's built-in `callDBus` if we want return values, OR we can
        # query KWin's active window + activate target in a single JS script that
        # calls back to a lightweight local D-Bus method, OR use a single
        # persistent script? Let's check: journalctl has ~5-15ms latency and zero
        # GLib mainloop requirement! Even better: we can use a tiny `dbus`
        # signal? Actually, KWin JS `print()` + `journalctl` isn't needed if we
        # just check whether Sober is active and restore via a tiny KWin JS
        # snippet using a known window stack... wait: KWin doesn't expose
        # `previousWindow` across separate scripts unless saved. Let's use
        # `journalctl` ONLY to read the single `BRAUTODRIVE_PREV:` line if
        # `restore_focus` is True, or even better: `kwin_wayland` stdout?
        # Wait: `dbus-python` `callDBus` from KWin JS is asynchronous and needs
        # a mainloop. Let's use a 1-line `journalctl -n 20` parse — fast (~10ms)
        # and completely thread-safe with a unique nonce!
        nonce = f"BRPREV_{os.getpid()}_{time.monotonic_ns()}"
        targets_js = "[" + ", ".join(f'"{t}"' for t in self.target_classes) + "]"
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
if (matchesTarget(act)) {{
    print("{nonce}:ALREADY_ACTIVE");
}} else {{
    const wins = workspace.windowList();
    let target = null;
    for (let i = 0; i < wins.length; i++) {{
        if (matchesTarget(wins[i])) {{
            target = wins[i];
            break;
        }}
    }}
    if (target) {{
        const prevId = act ? String(act.internalId) : "";
        print("{nonce}:SWITCHED:" + prevId);
        workspace.activeWindow = target;
    }} else {{
        print("{nonce}:NOT_FOUND");
    }}
}}
"""
        if not self._run_kwin_js(js, wait_sec=0.015):
            return None

        if not self.restore_focus:
            time.sleep(self.settle_sec)
            return None

        try:
            out = subprocess.run(
                [
                    "journalctl",
                    "--user",
                    "-u",
                    "plasma-kwin_wayland.service",
                    "-n",
                    "25",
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
                    payload = line.split(nonce + ":", 1)[1].strip()
                    if payload.startswith("SWITCHED:"):
                        self._switched = True
                        time.sleep(self.settle_sec)
                        prev_id = payload[len("SWITCHED:") :].strip()
                        return prev_id or None
                    return None
        except Exception:
            time.sleep(self.settle_sec)
        return None

    def _restore_window(self, prev_id: str) -> None:
        if not prev_id:
            return
        safe_id = prev_id.replace("\\", "\\\\").replace('"', '\\"')
        js = f"""
const wins = workspace.windowList();
for (let i = 0; i < wins.length; i++) {{
    if (String(wins[i].internalId) === "{safe_id}") {{
        workspace.activeWindow = wins[i];
        break;
    }}
}}
"""
        if self.restore_delay_sec > 0:
            time.sleep(self.restore_delay_sec)
        self._run_kwin_js(js, wait_sec=0.01)

    @contextmanager
    def focused(self) -> Iterator[None]:
        if not self.is_available():
            yield
            return
        with self._lock:
            self._depth += 1
            if self._depth == 1:
                self._switched = False
                self._saved_prev_id = self._focus_target_and_capture_prev()
        try:
            yield
        finally:
            with self._lock:
                self._depth -= 1
                if self._depth == 0:
                    prev_id = self._saved_prev_id
                    switched = self._switched
                    self._saved_prev_id = None
                    self._switched = False
                    if switched and self.restore_focus and prev_id:
                        self._restore_window(prev_id)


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


class DirectInputKeySender(KeySender):
    """Windows DirectInput key sender."""

    name = "pydirectinput"

    def __init__(self) -> None:
        import pydirectinput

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
            "p": ecodes.KEY_P,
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
    if choice == "pydirectinput":
        return DirectInputKeySender()

    if sys.platform == "win32":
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
