"""Standalone pop-out Cab Display HUD window (ETCS DMI / E233 TIMS + transparency)."""

from __future__ import annotations

import ctypes
import ctypes.util
import sys
import tkinter as tk
from tkinter import ttk
from typing import Callable, Optional

from ..settings import VALID_GOA_MODES
from .e233_tims import E233TIMSPanel
from .etcs_dmi import ETCSDMIPanel
from .telemetry import CabActions, CabTelemetry

UI_FONT = "Microsoft JhengHei" if sys.platform == "win32" else "Noto Sans CJK TC"
MONO_FONT = "Consolas" if sys.platform == "win32" else "DejaVu Sans Mono"

_X11_LIB = None
_X11_INIT_DONE = False

_X11_CLIENT_MESSAGE = 33
_X11_CURRENT_TIME = 0
_X11_SUBSTRUCTURE_NOTIFY_MASK = 1 << 19
_X11_SUBSTRUCTURE_REDIRECT_MASK = 1 << 20
_NET_WM_MOVERESIZE_MOVE = 8


class _XClientMessageEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("message_type", ctypes.c_ulong),
        ("format", ctypes.c_int),
        ("data", ctypes.c_long * 5),
        ("_pad", ctypes.c_long * 12),
    ]


def _load_libx11():
    """Lazily load libX11 on Linux for Motif decoration hints and EWMH drag."""
    global _X11_LIB, _X11_INIT_DONE
    if _X11_INIT_DONE:
        return _X11_LIB
    _X11_INIT_DONE = True
    if not sys.platform.startswith("linux"):
        return None
    try:
        lib_name = ctypes.util.find_library("X11") or "libX11.so.6"
        lib = ctypes.CDLL(lib_name)
        lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        lib.XOpenDisplay.restype = ctypes.c_void_p
        lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
        lib.XCloseDisplay.restype = ctypes.c_int
        lib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        lib.XDefaultRootWindow.restype = ctypes.c_ulong
        lib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        lib.XInternAtom.restype = ctypes.c_ulong
        lib.XChangeProperty.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        lib.XChangeProperty.restype = ctypes.c_int
        lib.XQueryTree.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_uint),
        ]
        lib.XQueryTree.restype = ctypes.c_int
        lib.XFree.argtypes = [ctypes.c_void_p]
        lib.XFree.restype = ctypes.c_int
        lib.XUngrabPointer.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        lib.XUngrabPointer.restype = ctypes.c_int
        lib.XSendEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_long,
            ctypes.c_void_p,
        ]
        lib.XSendEvent.restype = ctypes.c_int
        lib.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.XSync.restype = ctypes.c_int
        _X11_LIB = lib
    except Exception:
        _X11_LIB = None
    return _X11_LIB


def _x11_toplevel_window_id(lib, dpy, tk_win_id: int) -> int:
    """Resolve Tk's X11 wrapper window (the actual WM client window)."""
    root_r = ctypes.c_ulong()
    parent_r = ctypes.c_ulong()
    children = ctypes.c_void_p()
    nchildren = ctypes.c_uint()
    if lib.XQueryTree(
        dpy,
        tk_win_id,
        ctypes.byref(root_r),
        ctypes.byref(parent_r),
        ctypes.byref(children),
        ctypes.byref(nchildren),
    ):
        if children.value:
            lib.XFree(children)
        if parent_r.value and parent_r.value != root_r.value:
            return int(parent_r.value)
    return int(tk_win_id)


def _set_x11_window_decorations(tk_win: tk.Misc, decorated: bool) -> bool:
    """Toggle WM titlebar/borders via _MOTIF_WM_HINTS on X11 and XWayland."""
    lib = _load_libx11()
    if lib is None:
        return False
    try:
        tk_win.update_idletasks()
        win_id = int(tk_win.winfo_id())
    except Exception:
        return False
    dpy = lib.XOpenDisplay(None)
    if not dpy:
        return False
    try:
        target_id = _x11_toplevel_window_id(lib, dpy, win_id)
        atom = lib.XInternAtom(dpy, b"_MOTIF_WM_HINTS", 0)
        if not atom:
            return False
        # flags=2 (MWM_HINTS_DECORATIONS), functions=0, decorations=1/0, input_mode=0, status=0
        hints = (ctypes.c_ulong * 5)(2, 0, 1 if decorated else 0, 0, 0)
        lib.XChangeProperty(dpy, target_id, atom, atom, 32, 0, hints, 5)
        lib.XSync(dpy, 0)
        return True
    except Exception:
        return False
    finally:
        lib.XCloseDisplay(dpy)


def _start_x11_wm_move(tk_win: tk.Misc, x_root: int, y_root: int) -> bool:
    """Ask the X11/XWayland WM to initiate an interactive window move."""
    lib = _load_libx11()
    if lib is None:
        return False
    try:
        # Release any active Tk pointer grab on Tk's own X11 connection before
        # handing interactive move control to the WM (XUngrabPointer on a fresh
        # XOpenDisplay connection cannot release Tk's grab).
        tk_win.grab_release()
        tk_win.update_idletasks()
        win_id = int(tk_win.winfo_id())
    except Exception:
        return False
    dpy = lib.XOpenDisplay(None)
    if not dpy:
        return False
    try:
        target_id = _x11_toplevel_window_id(lib, dpy, win_id)
        root_win = lib.XDefaultRootWindow(dpy)
        atom = lib.XInternAtom(dpy, b"_NET_WM_MOVERESIZE", 0)
        if not atom or not root_win:
            return False
        ev = _XClientMessageEvent()
        ev.type = _X11_CLIENT_MESSAGE
        ev.send_event = 1
        ev.display = dpy
        ev.window = target_id
        ev.message_type = atom
        ev.format = 32
        ev.data[0] = int(x_root)
        ev.data[1] = int(y_root)
        ev.data[2] = _NET_WM_MOVERESIZE_MOVE
        ev.data[3] = 1  # Button1
        ev.data[4] = 1  # Source indication: normal application
        mask = _X11_SUBSTRUCTURE_REDIRECT_MASK | _X11_SUBSTRUCTURE_NOTIFY_MASK
        ok = bool(lib.XSendEvent(dpy, root_win, 0, mask, ctypes.byref(ev)))
        lib.XSync(dpy, 0)
        return ok
    except Exception:
        return False
    finally:
        lib.XCloseDisplay(dpy)


class CabDisplayWindow(tk.Toplevel):
    """Pop-out standalone cab instrument HUD with opacity, pin, and borderless support."""

    def __init__(
        self,
        master: tk.Misc,
        actions: CabActions,
        initial_mode: str = "etcs",
        initial_alpha: float = 0.95,
        initial_goa: str = "GoA3",
        on_close: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__(master)
        self.actions = actions
        self._on_close_cb = on_close
        self._mode = initial_mode if initial_mode in ("etcs", "e233") else "etcs"
        self._topmost = True
        self._borderless = False
        self._wm_dragging = False
        self._drag_origin: tuple[int, int] = (0, 0)
        self._active_panel: Optional[tk.Frame] = None
        self._last_tel: CabTelemetry = CabTelemetry()

        self.title("BRautodrive Cab Display HUD")
        self.geometry("760x490")
        self.minsize(640, 400)
        self.configure(bg="#0d131a")
        self.attributes("-topmost", True)
        self.set_alpha(initial_alpha)

        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        # Compact HUD chrome bar (draggable when borderless)
        self._bar = tk.Frame(self, bg="#0d1624", padx=8, pady=4)
        self._bar.grid(row=0, column=0, sticky="ew")
        self._bar.bind("<ButtonPress-1>", self._start_drag)
        self._bar.bind("<B1-Motion>", self._do_drag)
        self._bar.bind("<ButtonRelease-1>", self._end_drag)

        self._title_lbl = tk.Label(
            self._bar,
            text="Cab HUD — ETCS DMI",
            font=(MONO_FONT, 9, "bold"),
            bg="#0d1624",
            fg="#e2e8f0",
        )
        self._title_lbl.pack(side=tk.LEFT)
        self._title_lbl.bind("<ButtonPress-1>", self._start_drag)
        self._title_lbl.bind("<B1-Motion>", self._do_drag)
        self._title_lbl.bind("<ButtonRelease-1>", self._end_drag)

        # Mode buttons
        self._etcs_btn = tk.Button(
            self._bar,
            text="ETCS",
            font=(MONO_FONT, 8, "bold"),
            bg="#0284c7",
            fg="#ffffff",
            relief=tk.FLAT,
            padx=7,
            pady=1,
            command=lambda: self.actions.set_display_mode("etcs"),
        )
        self._etcs_btn.pack(side=tk.LEFT, padx=(10, 2))
        self._e233_btn = tk.Button(
            self._bar,
            text="E233",
            font=(MONO_FONT, 8, "bold"),
            bg="#334155",
            fg="#cbd5e1",
            relief=tk.FLAT,
            padx=7,
            pady=1,
            command=lambda: self.actions.set_display_mode("e233"),
        )
        self._e233_btn.pack(side=tk.LEFT, padx=(0, 8))

        # GoA selector
        self._goa_var = tk.StringVar(value=initial_goa)
        goa_cb = ttk.Combobox(
            self._bar,
            textvariable=self._goa_var,
            values=list(VALID_GOA_MODES),
            state="readonly",
            width=6,
        )
        goa_cb.pack(side=tk.LEFT, padx=(0, 8))
        goa_cb.bind("<<ComboboxSelected>>", lambda _: self.actions.set_goa_mode(self._goa_var.get()))

        # Right-side HUD controls: Dock, Borderless, Pin, Alpha
        tk.Button(
            self._bar,
            text="Dock",
            font=(MONO_FONT, 8, "bold"),
            bg="#334155",
            fg="#f1f5f9",
            relief=tk.FLAT,
            padx=7,
            pady=1,
            command=self._handle_close,
        ).pack(side=tk.RIGHT, padx=(4, 0))

        self._hud_btn = tk.Button(
            self._bar,
            text="Frame",
            font=(MONO_FONT, 8, "bold"),
            bg="#334155",
            fg="#cbd5e1",
            relief=tk.FLAT,
            padx=6,
            pady=1,
            command=self._toggle_borderless,
        )
        self._hud_btn.pack(side=tk.RIGHT, padx=(4, 0))

        self._pin_btn = tk.Button(
            self._bar,
            text="PIN:ON",
            font=(MONO_FONT, 8, "bold"),
            bg="#7c3aed",
            fg="#ffffff",
            relief=tk.FLAT,
            padx=6,
            pady=1,
            command=self._toggle_topmost,
        )
        self._pin_btn.pack(side=tk.RIGHT, padx=(4, 0))

        self._alpha_var = tk.DoubleVar(value=round(initial_alpha * 100))
        self._alpha_lbl = tk.Label(
            self._bar,
            text=f"{int(round(initial_alpha * 100))}%",
            font=(MONO_FONT, 8),
            bg="#0d1624",
            fg="#94a3b8",
            width=4,
        )
        self._alpha_lbl.pack(side=tk.RIGHT)
        self._alpha_scale = tk.Scale(
            self._bar,
            from_=35,
            to=100,
            orient=tk.HORIZONTAL,
            variable=self._alpha_var,
            showvalue=False,
            length=78,
            sliderlength=12,
            bg="#0d1624",
            troughcolor="#1e293b",
            highlightthickness=0,
            bd=0,
            command=self._on_alpha_slide,
        )
        self._alpha_scale.pack(side=tk.RIGHT, padx=(4, 2))
        tk.Label(self._bar, text="Alpha", font=(MONO_FONT, 8), bg="#0d1624", fg="#94a3b8").pack(side=tk.RIGHT)

        # Body container
        self._body = tk.Frame(self, bg="#031122")
        self._body.grid(row=1, column=0, sticky="nsew")
        self._body.columnconfigure(0, weight=1)
        self._body.rowconfigure(0, weight=1)

        self.set_mode(self._mode)
        self.protocol("WM_DELETE_WINDOW", self._handle_close)

    def _start_drag(self, event) -> None:
        self._wm_dragging = False
        self._drag_origin = (event.x_root - self.winfo_x(), event.y_root - self.winfo_y())
        if self._borderless and sys.platform.startswith("linux"):
            if _start_x11_wm_move(self, event.x_root, event.y_root):
                self._wm_dragging = True

    def _do_drag(self, event) -> None:
        if not self.winfo_exists():
            return
        if self._borderless and not self._wm_dragging:
            x = event.x_root - self._drag_origin[0]
            y = event.y_root - self._drag_origin[1]
            self.geometry(f"+{x}+{y}")

    def _end_drag(self, _event=None) -> None:
        self._wm_dragging = False

    def _toggle_topmost(self) -> None:
        if not self.winfo_exists():
            return
        self._topmost = not self._topmost
        try:
            self.attributes("-topmost", self._topmost)
        except tk.TclError:
            pass
        self._pin_btn.config(
            text="PIN:ON" if self._topmost else "PIN:OFF",
            bg="#7c3aed" if self._topmost else "#334155",
            fg="#ffffff" if self._topmost else "#cbd5e1",
        )

    def _toggle_borderless(self) -> None:
        if not self.winfo_exists():
            return
        prev_borderless = self._borderless
        target = not prev_borderless
        applied_motif = False
        if sys.platform.startswith("linux"):
            applied_motif = _set_x11_window_decorations(self, not target)
        if applied_motif:
            self._borderless = target
            try:
                self.attributes("-topmost", self._topmost)
            except tk.TclError:
                pass
        else:
            try:
                if sys.platform.startswith("linux"):
                    self.withdraw()
                    self.overrideredirect(target)
                    self.deiconify()
                else:
                    self.overrideredirect(target)
                self._borderless = target
                self.attributes("-topmost", self._topmost)
            except tk.TclError:
                try:
                    self._borderless = bool(self.overrideredirect())
                except tk.TclError:
                    self._borderless = prev_borderless
        self._hud_btn.config(
            text="HUD" if self._borderless else "Frame",
            bg="#0d9488" if self._borderless else "#334155",
            fg="#ffffff" if self._borderless else "#cbd5e1",
        )

    def _on_alpha_slide(self, val_str: str) -> None:
        try:
            pct = float(val_str)
        except ValueError:
            return
        alpha = max(0.35, min(1.0, pct / 100.0))
        self.set_alpha(alpha)
        self.actions.set_alpha(alpha)

    def set_alpha(self, alpha: float) -> None:
        if not self.winfo_exists():
            return
        clamped = max(0.35, min(1.0, float(alpha)))
        try:
            self.attributes("-alpha", clamped)
        except tk.TclError:
            pass
        if hasattr(self, "_alpha_lbl"):
            self._alpha_lbl.config(text=f"{int(round(clamped * 100))}%")
            self._alpha_var.set(round(clamped * 100))

    def set_goa_mode(self, goa: str) -> None:
        if self.winfo_exists() and hasattr(self, "_goa_var"):
            self._goa_var.set(goa)

    def set_mode(self, mode: str) -> None:
        if not self.winfo_exists():
            return
        target = mode if mode in ("etcs", "e233") else "etcs"
        if self._active_panel is not None and target == self._mode:
            return
        self._mode = target
        if self._active_panel is not None:
            self._active_panel.destroy()
            self._active_panel = None

        if target == "etcs":
            self._active_panel = ETCSDMIPanel(self._body, self.actions)
            self._title_lbl.config(text="Cab HUD — ETCS DMI")
            self._etcs_btn.config(bg="#0284c7", fg="#ffffff")
            self._e233_btn.config(bg="#334155", fg="#cbd5e1")
        else:
            self._active_panel = E233TIMSPanel(self._body, self.actions)
            self._title_lbl.config(text="Cab HUD — E233 TIMS")
            self._etcs_btn.config(bg="#334155", fg="#cbd5e1")
            self._e233_btn.config(bg="#0284c7", fg="#ffffff")

        self._active_panel.grid(row=0, column=0, sticky="nsew")
        self._active_panel.update_telemetry(self._last_tel)

    def update_telemetry(self, tel: CabTelemetry) -> None:
        self._last_tel = tel
        if self._active_panel is not None and self.winfo_exists():
            self._active_panel.update_telemetry(tel)

    def _handle_close(self) -> None:
        cb = self._on_close_cb
        self._on_close_cb = None
        try:
            self.destroy()
        except tk.TclError:
            pass
        if cb is not None:
            cb()
