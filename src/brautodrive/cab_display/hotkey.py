"""Global & Tkinter multi-key chord hotkey listener (default: LAlt+RAlt)."""

from __future__ import annotations

import sys
import threading
import time
from typing import Callable, Iterable, Optional

# Canonical key name -> (Win32 VK code, Linux evdev keycode, Tk keysyms)
_KEY_TABLE: dict[str, tuple[int, int, tuple[str, ...]]] = {
    "lalt": (0xA4, 56, ("Alt_L",)),
    "ralt": (0xA5, 100, ("Alt_R", "ISO_Level3_Shift")),
    "lctrl": (0xA2, 29, ("Control_L",)),
    "rctrl": (0xA3, 97, ("Control_R",)),
    "lshift": (0xA0, 42, ("Shift_L",)),
    "rshift": (0xA1, 54, ("Shift_R",)),
    "space": (0x20, 57, ("space",)),
    "enter": (0x0D, 28, ("Return", "KP_Enter")),
    "return": (0x0D, 28, ("Return", "KP_Enter")),
}

_ALIASES: dict[str, str] = {
    "leftalt": "lalt",
    "alt_l": "lalt",
    "rightalt": "ralt",
    "alt_r": "ralt",
    "leftctrl": "lctrl",
    "ctrl_l": "lctrl",
    "control_l": "lctrl",
    "rightctrl": "rctrl",
    "ctrl_r": "rctrl",
    "control_r": "rctrl",
    "leftshift": "lshift",
    "shift_l": "lshift",
    "rightshift": "rshift",
    "shift_r": "rshift",
}


def normalize_key_token(token: str) -> str:
    """Normalize a single hotkey token (e.g. 'LeftAlt' -> 'lalt', 'g' -> 'g')."""
    t = token.strip().lower().replace("-", "").replace(" ", "")
    return _ALIASES.get(t, t)


def parse_hotkey_chord(chord: str) -> tuple[str, ...]:
    """Parse a '+'-separated chord string into unique normalized key tokens."""
    seen: list[str] = []
    for part in str(chord).split("+"):
        tok = normalize_key_token(part)
        if tok and tok not in seen:
            seen.append(tok)
    return tuple(seen) if seen else ("lalt", "ralt")


def _token_to_vk(token: str) -> Optional[int]:
    if token in _KEY_TABLE:
        return _KEY_TABLE[token][0]
    if len(token) == 1 and "a" <= token <= "z":
        return ord(token.upper())
    if len(token) == 1 and "0" <= token <= "9":
        return ord(token)
    if token.startswith("f") and token[1:].isdigit():
        fn = int(token[1:])
        if 1 <= fn <= 12:
            return 0x70 + (fn - 1)
    return None


def _token_to_evdev(token: str) -> Optional[int]:
    if token in _KEY_TABLE:
        return _KEY_TABLE[token][1]
    try:
        import evdev

        key_name = None
        if len(token) == 1 and ("a" <= token <= "z" or "0" <= token <= "9"):
            key_name = f"KEY_{token.upper()}"
        elif token.startswith("f") and token[1:].isdigit():
            fn = int(token[1:])
            if 1 <= fn <= 12:
                key_name = f"KEY_F{fn}"
        if key_name is not None:
            return getattr(evdev.ecodes, key_name, None)
    except Exception:
        pass
    return None


def _keysym_to_token(keysym: str) -> str:
    for canon, (_, _, syms) in _KEY_TABLE.items():
        if keysym in syms:
            return canon
    return normalize_key_token(keysym)


class ChordEdgeDetector:
    """Edge-triggered multi-key chord detector.

    Fires once when every key in ``chord`` is simultaneously pressed, and
    re-arms only after at least one key in the chord is released.
    """

    def __init__(self, chord: Iterable[str]) -> None:
        self._chord: frozenset[str] = frozenset(normalize_key_token(k) for k in chord if k)
        if not self._chord:
            self._chord = frozenset(("lalt", "ralt"))
        self._down: set[str] = set()
        self._armed: bool = True

    @property
    def chord(self) -> frozenset[str]:
        return self._chord

    def set_chord(self, chord: Iterable[str]) -> None:
        parsed = frozenset(normalize_key_token(k) for k in chord if k)
        if parsed:
            self._chord = parsed
        self._down.clear()
        self._armed = True

    def update_pressed_set(self, pressed: set[str]) -> bool:
        """Evaluate a full snapshot of currently pressed canonical keys."""
        self._down = set(pressed)
        if self._chord.issubset(self._down):
            if self._armed:
                self._armed = False
                return True
            return False
        self._armed = True
        return False

    def on_key_event(self, token: str, is_down: bool) -> bool:
        """Process a single key press/release edge and return True on chord fire."""
        norm = normalize_key_token(token)
        if is_down:
            self._down.add(norm)
        else:
            self._down.discard(norm)
        return self.update_pressed_set(self._down)


class GlobalHotkeyListener:
    """Cross-platform global chord listener with Win32, Linux evdev, and Tk fallback."""

    def __init__(
        self,
        chord: str,
        on_trigger: Callable[[], None],
        poll_interval_s: float = 0.05,
    ) -> None:
        self._tokens = parse_hotkey_chord(chord)
        self._on_trigger = on_trigger
        self._poll_interval_s = max(0.02, float(poll_interval_s))
        self._detector = ChordEdgeDetector(self._tokens)
        self._tk_detector = ChordEdgeDetector(self._tokens)
        self._lock = threading.Lock()
        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def chord_label(self) -> str:
        return "+".join(t.upper() for t in self._tokens)

    def set_chord(self, chord: str) -> None:
        tokens = parse_hotkey_chord(chord)
        with self._lock:
            self._tokens = tokens
            self._detector.set_chord(tokens)
            self._tk_detector.set_chord(tokens)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_ev.clear()
        if sys.platform == "win32":
            self._thread = threading.Thread(target=self._run_win32, daemon=True)
            self._thread.start()
        elif sys.platform == "linux":
            self._thread = threading.Thread(target=self._run_linux_evdev, daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop_ev.set()

    def bind_tk_widget(self, widget) -> None:
        """Attach local Tkinter key bindings as an always-available fallback."""
        def _on_press(ev):
            tok = _keysym_to_token(getattr(ev, "keysym", ""))
            with self._lock:
                fired = self._tk_detector.on_key_event(tok, True)
            if fired:
                self._fire()

        def _on_release(ev):
            tok = _keysym_to_token(getattr(ev, "keysym", ""))
            with self._lock:
                self._tk_detector.on_key_event(tok, False)

        try:
            widget.bind("<KeyPress>", _on_press, add="+")
            widget.bind("<KeyRelease>", _on_release, add="+")
        except Exception:
            pass

    def _fire(self) -> None:
        try:
            self._on_trigger()
        except Exception:
            pass

    def _run_win32(self) -> None:
        try:
            import ctypes
            user32 = ctypes.windll.user32
        except Exception:
            return

        while not self._stop_ev.is_set():
            with self._lock:
                tokens = self._tokens
            pressed: set[str] = set()
            for tok in tokens:
                vk = _token_to_vk(tok)
                if vk is not None and (user32.GetAsyncKeyState(vk) & 0x8000):
                    pressed.add(tok)
            with self._lock:
                fired = self._detector.update_pressed_set(pressed)
            if fired:
                self._fire()
            time.sleep(self._poll_interval_s)

    def _run_linux_evdev(self) -> None:
        try:
            import evdev
            import select
        except Exception:
            return

        devices = []
        try:
            for path in evdev.list_devices():
                try:
                    dev = evdev.InputDevice(path)
                    caps = dev.capabilities()
                    if evdev.ecodes.EV_KEY in caps:
                        keys = set(caps[evdev.ecodes.EV_KEY])
                        # Keyboard devices carry left/right alt or space
                        if 56 in keys or 57 in keys:
                            devices.append(dev)
                        else:
                            dev.close()
                    else:
                        dev.close()
                except OSError:
                    continue
        except Exception:
            return

        if not devices:
            return

        try:
            while not self._stop_ev.is_set():
                r, _, _ = select.select(devices, [], [], 0.15)
                for dev in r:
                    try:
                        for ev in dev.read():
                            if ev.type != evdev.ecodes.EV_KEY or ev.value not in (0, 1):
                                continue
                            with self._lock:
                                tokens = self._tokens
                            matched_tok = None
                            for tok in tokens:
                                code = _token_to_evdev(tok)
                                if code is not None and ev.code == code:
                                    matched_tok = tok
                                    break
                            if matched_tok is not None:
                                with self._lock:
                                    fired = self._detector.on_key_event(matched_tok, ev.value == 1)
                                if fired:
                                    self._fire()
                    except OSError:
                        continue
        finally:
            for dev in devices:
                try:
                    dev.close()
                except Exception:
                    pass
