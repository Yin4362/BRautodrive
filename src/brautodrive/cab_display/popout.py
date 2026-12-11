"""Standalone pop-out Cab Display HUD window (ETCS DMI / E233 TIMS + transparency)."""

from __future__ import annotations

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
        self._drag_origin = (event.x_root - self.winfo_x(), event.y_root - self.winfo_y())

    def _do_drag(self, event) -> None:
        if self._borderless:
            x = event.x_root - self._drag_origin[0]
            y = event.y_root - self._drag_origin[1]
            self.geometry(f"+{x}+{y}")

    def _toggle_topmost(self) -> None:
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
        self._borderless = not self._borderless
        try:
            self.overrideredirect(self._borderless)
            self.attributes("-topmost", self._topmost)
        except tk.TclError:
            self._borderless = False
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
        clamped = max(0.35, min(1.0, float(alpha)))
        try:
            self.attributes("-alpha", clamped)
        except tk.TclError:
            pass
        if hasattr(self, "_alpha_lbl"):
            self._alpha_lbl.config(text=f"{int(round(clamped * 100))}%")
            self._alpha_var.set(round(clamped * 100))

    def set_goa_mode(self, goa: str) -> None:
        if hasattr(self, "_goa_var"):
            self._goa_var.set(goa)

    def set_mode(self, mode: str) -> None:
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
