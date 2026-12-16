"""ETCS-style train-data editor shared by embedded and popup cab displays."""

from __future__ import annotations

from dataclasses import replace
import tkinter as tk
from tkinter import ttk
from typing import Callable, Optional

from ..train_data import CATALOG, FormationPreset, TrainData, clamp_coaches, clamp_train_length, compute_formation, quick_presets_for_profile
from .telemetry import (
    ETCS_DARK_BLUE, ETCS_GREY, ETCS_ORANGE, ETCS_SHADOW, ETCS_WHITE, ETCS_YELLOW,
    CabTelemetry,
)


class ETCSDataEntryView(tk.Frame):
    """Compact ETCS train-data editor with keypad and formation-builder modes."""

    def __init__(
        self,
        master: tk.Misc,
        telemetry: Optional[CabTelemetry] = None,
        on_confirm: Optional[Callable[[TrainData], None]] = None,
        on_close: Optional[Callable[[], None]] = None,
        **kwargs,
    ) -> None:
        super().__init__(master, bg=ETCS_DARK_BLUE, **kwargs)
        self.telemetry = telemetry or CabTelemetry()
        self.on_confirm = on_confirm or (lambda _data: None)
        self.on_close = on_close or (lambda: None)
        self.field = "length"
        self.mode = "KEYPAD"
        self.locked = self.telemetry.train_data_locked
        self.items: list[tuple[str, int]] = []
        self._preset_applied = False
        self._selected_unit = tk.StringVar(value=CATALOG[0].id)
        self._buffer = ""
        self._build()
        self.update_telemetry(self.telemetry)

    def _button(self, parent, text, command, *, bg=ETCS_SHADOW, fg=ETCS_WHITE, **kwargs):
        return tk.Button(parent, text=text, command=command, bg=bg, fg=fg,
                         activebackground=ETCS_YELLOW, activeforeground=ETCS_DARK_BLUE,
                         relief=tk.RAISED, bd=1, font=("TkFixedFont", 10, "bold"), **kwargs)

    def _build(self) -> None:
        self.columnconfigure(0, weight=1)
        header = tk.Frame(self, bg=ETCS_DARK_BLUE)
        header.grid(row=0, column=0, sticky="ew", padx=6, pady=4)
        tk.Label(header, text="TRAIN DATA ENTRY", bg=ETCS_DARK_BLUE, fg=ETCS_WHITE,
                 font=("TkFixedFont", 11, "bold")).pack(side=tk.LEFT)
        self.source_lbl = tk.Label(header, text="UNSET", bg=ETCS_SHADOW, fg=ETCS_GREY, padx=5)
        self.source_lbl.pack(side=tk.LEFT, padx=8)
        self.lock_btn = self._button(header, "LOCK", self._toggle_lock, bg=ETCS_SHADOW)
        self.lock_btn.pack(side=tk.LEFT)
        self._button(header, "✕", self.on_close, bg=ETCS_DARK_BLUE).pack(side=tk.RIGHT)

        fields = tk.Frame(self, bg=ETCS_DARK_BLUE)
        fields.grid(row=1, column=0, sticky="ew", padx=6)
        fields.columnconfigure((0, 1), weight=1)
        self.length_btn = self._button(fields, "LENGTH (m)\n---", lambda: self._focus("length"), bg=ETCS_DARK_BLUE)
        self.length_btn.grid(row=0, column=0, sticky="ew", padx=2)
        self.coaches_btn = self._button(fields, "COACHES\n--", lambda: self._focus("coaches"), bg=ETCS_DARK_BLUE)
        self.coaches_btn.grid(row=0, column=1, sticky="ew", padx=2)
        self.ocr_btn = self._button(self, "USE OCR", self._use_ocr, bg=ETCS_SHADOW, fg=ETCS_YELLOW)
        self.ocr_btn.grid(row=2, column=0, sticky="ew", padx=8, pady=3)

        tabs = tk.Frame(self, bg=ETCS_DARK_BLUE)
        tabs.grid(row=3, column=0, sticky="ew", padx=6)
        self.keypad_tab = self._button(tabs, "KEYPAD", lambda: self._set_mode("KEYPAD"))
        self.keypad_tab.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.consist_tab = self._button(tabs, "CONSIST", lambda: self._set_mode("CONSIST"))
        self.consist_tab.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.work = tk.Frame(self, bg=ETCS_DARK_BLUE)
        self.work.grid(row=4, column=0, sticky="nsew", padx=6, pady=4)
        self.rowconfigure(4, weight=1)

        footer = tk.Frame(self, bg=ETCS_DARK_BLUE)
        footer.grid(row=5, column=0, sticky="ew", padx=6, pady=5)
        self._button(footer, "YES — VALIDATE", self._confirm, bg=ETCS_YELLOW, fg=ETCS_DARK_BLUE).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=2)
        self._button(footer, "CLEAR", self._clear, bg=ETCS_SHADOW).pack(side=tk.LEFT, padx=2)
        self._render_mode()

    def update_telemetry(self, tel: CabTelemetry) -> None:
        self.telemetry = tel
        self.locked = tel.train_data_locked if not self.locked else self.locked
        self.length_btn.config(text=f"LENGTH (m)\n{tel.train_length_m if tel.train_length_m is not None else '---'}")
        self.coaches_btn.config(text=f"COACHES\n{tel.train_coaches if tel.train_coaches is not None else '--'}")
        sources = {"consist_ocr": "OCR", "preset": "PRESET", "manual": "MANUAL", "none": "UNSET"}
        self.source_lbl.config(text=sources.get(tel.train_data_source, "UNSET"))
        available = tel.ocr_length_m is not None
        self.ocr_btn.config(text=f"USE OCR ({tel.ocr_length_m}m" + (f" / {tel.ocr_coaches}c)" if tel.ocr_coaches else ")"), state=tk.NORMAL if available else tk.DISABLED)
        self.lock_btn.config(text="LOCKED" if self.locked else "LOCK", fg=ETCS_YELLOW if self.locked else ETCS_WHITE)

    def _focus(self, field: str) -> None:
        self.field = field
        self._buffer = ""
        self.length_btn.config(bg=ETCS_WHITE if field == "length" else ETCS_DARK_BLUE, fg=ETCS_DARK_BLUE if field == "length" else ETCS_WHITE)
        self.coaches_btn.config(bg=ETCS_WHITE if field == "coaches" else ETCS_DARK_BLUE, fg=ETCS_DARK_BLUE if field == "coaches" else ETCS_WHITE)

    def _value(self) -> Optional[int]:
        return self.telemetry.train_length_m if self.field == "length" else self.telemetry.train_coaches

    def _put_value(self, val: Optional[int]) -> None:
        self.locked = True
        if self.field == "length":
            self.telemetry = replace(self.telemetry, train_length_m=val, train_data_source="manual", train_data_label="Manual")
        else:
            self.telemetry = replace(self.telemetry, train_coaches=val, train_data_source="manual", train_data_label="Manual")
        self.update_telemetry(self.telemetry)

    def _key(self, key: str) -> None:
        if key == "CLR":
            self._buffer = ""
            self._put_value(None)
        elif key == "DEL":
            self._buffer = self._buffer[:-1]
            self._put_value(int(self._buffer) if self._buffer else None)
        elif key.startswith(("+", "-")):
            base = self._value() or (0 if self.field == "length" else 1)
            clamp = clamp_train_length if self.field == "length" else clamp_coaches
            self._put_value(clamp(base + int(key)))
        else:
            self._buffer += key
            self._put_value(clamp_train_length(self._buffer) if self.field == "length" else clamp_coaches(self._buffer))

    def _set_mode(self, mode: str) -> None:
        self.mode = mode
        self._render_mode()

    def _render_mode(self) -> None:
        for child in self.work.winfo_children():
            child.destroy()
        if self.mode == "KEYPAD":
            grid = tk.Frame(self.work, bg=ETCS_DARK_BLUE)
            grid.pack(fill=tk.BOTH, expand=True)
            keys = ("1", "2", "3", "4", "5", "6", "7", "8", "9", "CLR", "0", "DEL")
            for i, key in enumerate(keys):
                grid.columnconfigure(i % 3, weight=1)
                grid.rowconfigure(i // 3, weight=1)
                self._button(grid, key, lambda value=key: self._key(value)).grid(row=i // 3, column=i % 3, sticky="nsew", padx=2, pady=2)
            adjust = tk.Frame(self.work, bg=ETCS_DARK_BLUE)
            adjust.pack(fill=tk.X)
            for key in ("-10", "-5", "+5", "+10"):
                self._button(adjust, key, lambda value=key: self._key(value)).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=1)
        else:
            presets = tk.Frame(self.work, bg=ETCS_DARK_BLUE)
            presets.pack(fill=tk.X)
            for preset in quick_presets_for_profile(self.telemetry.train_profile_id):
                self._button(presets, preset.label, lambda p=preset: self._apply_preset(p), padx=3).pack(side=tk.LEFT, padx=1)
            picker = tk.Frame(self.work, bg=ETCS_DARK_BLUE)
            picker.pack(fill=tk.X, pady=2)
            select = ttk.Combobox(picker, textvariable=self._selected_unit, values=[u.id for u in CATALOG], state="readonly")
            select.pack(side=tk.LEFT, fill=tk.X, expand=True)
            self._button(picker, "+ ADD", lambda: self._add_unit(self._selected_unit.get())).pack(side=tk.LEFT, padx=(4, 0))
            for idx, (unit_id, count) in enumerate(self.items):
                unit = next(u for u in CATALOG if u.id == unit_id)
                row = tk.Frame(self.work, bg=ETCS_DARK_BLUE)
                row.pack(fill=tk.X)
                tk.Label(row, text=f"{unit.label} ×{count}", bg=ETCS_DARK_BLUE, fg=ETCS_WHITE).pack(side=tk.LEFT, expand=True, anchor="w")
                self._button(row, "−", lambda i=idx: self._change_count(i, -1)).pack(side=tk.LEFT)
                self._button(row, "+", lambda i=idx: self._change_count(i, 1)).pack(side=tk.LEFT)
                self._button(row, "CLR", lambda i=idx: self._remove_unit(i)).pack(side=tk.LEFT)
            self.formation_lbl = tk.Label(self.work, text="LENGTH ---m  ·  COACHES --", bg=ETCS_DARK_BLUE, fg=ETCS_YELLOW)
            self.formation_lbl.pack(fill=tk.X, pady=3)
            if self.items:
                length, coaches, _ = compute_formation(self.items)
                self.formation_lbl.config(text=f"LENGTH {length}m  ·  COACHES {coaches}")

    def _add_unit(self, unit_id: str) -> None:
        self._preset_applied = False
        for idx, (old, count) in enumerate(self.items):
            if old == unit_id:
                self.items[idx] = (old, count + 1)
                break
        else:
            self.items.append((unit_id, 1))
        self._sync_formation()
        self._render_mode()

    def _change_count(self, idx: int, delta: int) -> None:
        unit_id, count = self.items[idx]
        if count + delta <= 0:
            self.items.pop(idx)
        else:
            self.items[idx] = unit_id, count + delta
        self._sync_formation()
        self._render_mode()

    def _remove_unit(self, idx: int) -> None:
        self._preset_applied = False
        self.items.pop(idx)
        self._sync_formation()
        self._render_mode()

    def _sync_formation(self) -> None:
        length, coaches, label = compute_formation(self.items)
        self.telemetry = replace(
            self.telemetry,
            train_length_m=length or None,
            train_coaches=coaches or None,
            train_data_source="preset" if self._preset_applied else "manual",
            train_data_label=label,
        )
        self.update_telemetry(self.telemetry)

    def _apply_preset(self, preset: FormationPreset) -> None:
        self._preset_applied = True
        self.locked = True
        self.items = list(preset.items)
        length, coaches, label = compute_formation(self.items)
        self.telemetry = replace(
            self.telemetry,
            train_length_m=length,
            train_coaches=coaches,
            train_data_source="preset",
            train_data_label=label,
        )
        self.update_telemetry(self.telemetry)
        self._render_mode()

    def _toggle_lock(self) -> None:
        self.locked = not self.locked
        self.lock_btn.config(text="LOCKED" if self.locked else "LOCK", fg=ETCS_YELLOW if self.locked else ETCS_WHITE)

    def _use_ocr(self) -> None:
        if self.telemetry.ocr_length_m is None:
            return
        self.locked = False
        self.telemetry = replace(self.telemetry, train_length_m=self.telemetry.ocr_length_m, train_coaches=self.telemetry.ocr_coaches, train_data_source="consist_ocr", train_data_label="Consist OCR")
        self.update_telemetry(self.telemetry)

    def _confirm(self) -> None:
        length = clamp_train_length(self.telemetry.train_length_m)
        coaches = clamp_coaches(self.telemetry.train_coaches)
        source = self.telemetry.train_data_source if self.telemetry.train_data_source != "none" else ("preset" if self.items else "manual")
        self.on_confirm(TrainData(length, coaches, source, self.telemetry.train_data_label, True, self.locked))
        self.on_close()

    def _clear(self) -> None:
        self.on_confirm(TrainData())
        self.on_close()


def open_train_data_dialog(
    master: tk.Misc,
    telemetry: CabTelemetry,
    on_confirm: Callable[[TrainData], None],
) -> tk.Toplevel:
    """Open the shared train-data editor in an ETCS-styled top-level window."""
    dialog = tk.Toplevel(master)
    dialog.title("ETCS Train Data Entry")
    dialog.configure(bg=ETCS_DARK_BLUE)
    dialog.transient(master.winfo_toplevel())
    view = ETCSDataEntryView(dialog, telemetry, on_confirm, dialog.destroy)
    view.pack(fill=tk.BOTH, expand=True)
    dialog.minsize(440, 420)
    return dialog
