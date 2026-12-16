"""ERA_ERTMS_015560 ETCS DMI Tkinter panel with Pillow-antialiased CSG."""

from __future__ import annotations

import math
import re
import sys
import tkinter as tk
import unicodedata
from typing import Optional

from PIL import Image, ImageDraw, ImageTk

from .train_data_panel import ETCSDataEntryView

from .telemetry import (
    CabActions,
    CabTelemetry,
    ETCS_BLACK,
    ETCS_DARK_BLUE,
    ETCS_DARK_GREY,
    ETCS_GREY,
    ETCS_MEDIUM_GREY,
    ETCS_ORANGE,
    ETCS_PASP_DARK,
    ETCS_PASP_LIGHT,
    ETCS_PLANNING_HORIZONS,
    ETCS_RED,
    ETCS_SHADOW,
    ETCS_WHITE,
    ETCS_YELLOW,
    GoAMode,
    etcs_approx_mode,
    etcs_csg_state,
    etcs_pasp_width_ratio,
    etcs_planning_distance_ratio,
    etcs_planning_scale_lines,
    etcs_round_target_distance,
    etcs_supervision_colors,
    goa_standby_hint,
    log_distance_ratio,
)

UI_FONT = "Microsoft JhengHei" if sys.platform == "win32" else "Noto Sans CJK TC"
MONO_FONT = "Consolas" if sys.platform == "win32" else "DejaVu Sans Mono"
# UK RSSB GERT8402 mph dial for 125 mph stock (clean 20 mph major / 10 mph medium / 5 mph minor ticks)
MAX_MPH = 140.0


def _finite(val: Optional[float]) -> Optional[float]:
    if val is None:
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def _polar(cx: float, cy: float, r: float, deg: float) -> tuple[float, float]:
    rad = math.radians(deg - 90.0)
    return cx + r * math.cos(rad), cy + r * math.sin(rad)


def _mph_to_deg(mph: float) -> float:
    clamped = max(0.0, min(MAX_MPH, float(mph)))
    return -144.0 + (clamped / MAX_MPH) * 288.0


def _tk_arc_angles(start_deg: float, end_deg: float) -> tuple[float, float]:
    """Convert clockwise-from-12-o'clock degrees to Tkinter Canvas arc (start, extent)."""
    tk_start = 90.0 - end_deg
    extent = max(0.0, end_deg - start_deg)
    return tk_start, extent


def _compact_dmi_log(line: str, max_cols: int = 38) -> str:
    """Format a status log line to fit cleanly inside ETCS DMI Area E without mid-number clipping."""
    s = line.strip()
    m = re.match(
        r"^(\[\d{2}:\d{2}:\d{2}\])\s+進階油門（[^）]+）\s*(\[[^\]]+\])：現速\s*(\S+)\s*->\s*目標\s*(\S+)，手柄調整至\s*(\S+)",
        s,
    )
    if m:
        s = f"{m.group(1)} {m.group(2)} {m.group(3)}→{m.group(4)} {m.group(5)}"
    else:
        s = re.sub(r"偵測到 Cancel AWS（[^）]*），已按 Q 鍵", "Cancel AWS -> Q", s)

    cols = 0
    out: list[str] = []
    for ch in s:
        w = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if cols + w > max_cols:
            if out:
                out[-1] = "…"
            break
        out.append(ch)
        cols += w
    return "".join(out)


class ETCSDMIPanel(tk.Frame):
    """Authentic ERA_ERTMS_015560 ETCS DMI panel (Zones A–G + Area F soft-keys)."""

    def __init__(self, master: tk.Misc, actions: CabActions, **kwargs) -> None:
        super().__init__(master, bg=ETCS_BLACK, **kwargs)
        self.actions = actions
        self._last_tel: CabTelemetry = CabTelemetry()
        self._pulse_phase: bool = False
        self._pulse_after_id: Optional[str] = None
        self._dial_photo: Optional[ImageTk.PhotoImage] = None
        self._dial_size: int = 264
        self._plan_horizon_idx: int = 1  # Index into ETCS_PLANNING_HORIZONS (default 2000 m)
        self._msg_scroll: int = 0
        self._data_entry_open = False
        self._data_entry_view: Optional[ETCSDataEntryView] = None
        self._data_entry_overlay: Optional[tk.Frame] = None

        self._build_layout()
        self.update_telemetry(self._last_tel)

    def destroy(self) -> None:
        aid = self._pulse_after_id
        self._pulse_after_id = None
        if aid is not None:
            try:
                self.after_cancel(aid)
            except tk.TclError:
                pass
        super().destroy()

    def _cell(self, parent: tk.Misc, **kw) -> tk.Frame:
        return tk.Frame(
            parent,
            bg=ETCS_DARK_BLUE,
            highlightbackground=ETCS_SHADOW,
            highlightthickness=1,
            bd=1,
            relief=tk.FLAT,
            **kw,
        )

    def _build_layout(self) -> None:
        # 3-column ERA 640x480 ratio: Left (A+B+C+E) | Middle (D+G) | Right (F soft-keys)
        self.columnconfigure(0, weight=52, uniform="etcs_col")
        self.columnconfigure(1, weight=39, uniform="etcs_col")
        self.columnconfigure(2, weight=9, uniform="etcs_col")
        self.rowconfigure(0, weight=1)

        # ---- LEFT COLUMN (Areas A+B, C, E) — ERA 640x480 ratio 300:50:100 ----
        left_col = tk.Frame(self, bg=ETCS_BLACK)
        left_col.grid(row=0, column=0, sticky="nsew")
        left_col.columnconfigure(0, weight=1)
        left_col.rowconfigure(0, weight=67)
        left_col.rowconfigure(1, weight=11)
        left_col.rowconfigure(2, weight=22)

        ab_frame = tk.Frame(left_col, bg=ETCS_BLACK)
        ab_frame.grid(row=0, column=0, sticky="nsew")
        ab_frame.columnconfigure(0, weight=16, uniform="ab")
        ab_frame.columnconfigure(1, weight=84, uniform="ab")
        ab_frame.rowconfigure(0, weight=1)

        # Area A (A1 LSSMA/blank, A2 digital target dist rounded 10m, A3 linear-log bar, A4 aux)
        area_a = self._cell(ab_frame)
        area_a.grid(row=0, column=0, sticky="nsew", padx=(0, 1), pady=(0, 1))
        self.a1_lbl = tk.Label(
            area_a,
            text="",
            font=(MONO_FONT, 10, "bold"),
            bg=ETCS_DARK_BLUE,
            fg=ETCS_GREY,
            width=4,
            height=1,
        )
        self.a1_lbl.pack(pady=(6, 2))
        self.a2_lbl = tk.Label(area_a, text="", font=(MONO_FONT, 9, "bold"), bg=ETCS_DARK_BLUE, fg=ETCS_GREY)
        self.a2_lbl.pack()
        self.a3_canvas = tk.Canvas(area_a, width=44, height=168, bg=ETCS_DARK_BLUE, highlightthickness=0)
        self.a3_canvas.pack(fill=tk.BOTH, expand=True, pady=2)
        self.a3_canvas.bind("<Configure>", lambda _e: self._draw_distance_bar(self._last_tel))
        self.a4_lbl = tk.Label(area_a, text="", font=(MONO_FONT, 8, "bold"), bg=ETCS_DARK_BLUE, fg=ETCS_GREY)
        self.a4_lbl.pack(pady=(0, 4))

        # Area B (Circular Speed Gauge)
        area_b = self._cell(ab_frame)
        area_b.grid(row=0, column=1, sticky="nsew", padx=(0, 1), pady=(0, 1))
        self.csg_canvas = tk.Canvas(
            area_b,
            width=self._dial_size,
            height=self._dial_size,
            bg=ETCS_DARK_BLUE,
            highlightthickness=0,
        )
        self.csg_canvas.pack(fill=tk.BOTH, expand=True)
        self.csg_canvas.bind("<Configure>", lambda _e: self._draw_csg(self._last_tel))
        self._render_static_csg_dial(self._dial_size)

        # Area C (ERA C1 Ack/AWS | C2-C6 Driving/Track | C8 Level | C9 Brake Intervention ST01)
        area_c = tk.Frame(left_col, bg=ETCS_BLACK)
        area_c.grid(row=1, column=0, sticky="nsew", pady=(0, 1))
        self.c_cells: dict[str, tk.Label] = {}
        c_defs = [
            ("aws", "AWS", ETCS_DARK_GREY, 2),
            ("ato", "ATO", ETCS_DARK_GREY, 1),
            ("door", "DOOR", ETCS_GREY, 1),
            ("plat", "PLAT", ETCS_DARK_GREY, 1),
            ("stop", "STOP", ETCS_DARK_GREY, 1),
            ("notch", "N", ETCS_GREY, 1),
            ("l2", "L2", ETCS_GREY, 1),
            ("bi", "", ETCS_DARK_BLUE, 1),
        ]
        for idx, (key, txt, fg, weight) in enumerate(c_defs):
            area_c.columnconfigure(idx, weight=weight, uniform="etcs_c")
            lbl = tk.Label(
                area_c,
                text=txt,
                font=(MONO_FONT, 9, "bold"),
                bg=ETCS_DARK_BLUE,
                fg=fg,
                highlightbackground=ETCS_SHADOW,
                highlightthickness=1,
            )
            lbl.grid(row=0, column=idx, sticky="nsew", padx=(0, 1))
            self.c_cells[key] = lbl
        area_c.rowconfigure(0, weight=1)

        # Area E (E1 Safe Radio ST03/ST04 | E5-E9 5-line message box | E10-E11 scroll buttons)
        area_e = tk.Frame(left_col, bg=ETCS_BLACK)
        area_e.grid(row=2, column=0, sticky="nsew")
        area_e.columnconfigure(0, weight=16, uniform="ae")
        area_e.columnconfigure(1, weight=70, uniform="ae")
        area_e.columnconfigure(2, weight=14, uniform="ae")
        area_e.rowconfigure(0, weight=1)

        e1 = self._cell(area_e)
        e1.grid(row=0, column=0, sticky="nsew", padx=(0, 1))
        self.e1_canvas = tk.Canvas(e1, width=30, height=28, bg=ETCS_DARK_BLUE, highlightthickness=0)
        self.e1_canvas.pack(pady=(10, 2))
        tk.Label(e1, text="RBC", font=(MONO_FONT, 7, "bold"), bg=ETCS_DARK_BLUE, fg=ETCS_GREY).pack()

        self.e_msg_frame = self._cell(area_e)
        self.e_msg_frame.grid(row=0, column=1, sticky="nsew", padx=(0, 1))
        self.e_lines: list[tk.Label] = []
        for i, fg in enumerate((ETCS_WHITE, ETCS_GREY, ETCS_GREY, ETCS_MEDIUM_GREY, ETCS_MEDIUM_GREY)):
            lbl = tk.Label(
                self.e_msg_frame,
                text="",
                font=(MONO_FONT, 7, "bold" if i == 0 else "normal"),
                bg=ETCS_DARK_BLUE,
                fg=fg,
                anchor="w",
                padx=4,
            )
            lbl.pack(fill=tk.X, expand=True)
            self.e_lines.append(lbl)

        e_scroll = tk.Frame(area_e, bg=ETCS_BLACK)
        e_scroll.grid(row=0, column=2, sticky="nsew", padx=(0, 1))
        e_scroll.columnconfigure(0, weight=1)
        e_scroll.rowconfigure(0, weight=1, uniform="e_scr")
        e_scroll.rowconfigure(1, weight=1, uniform="e_scr")
        self.e10_up_btn = tk.Button(
            e_scroll,
            text="▲",
            font=(MONO_FONT, 8, "bold"),
            bg=ETCS_DARK_BLUE,
            fg=ETCS_DARK_GREY,
            activebackground=ETCS_SHADOW,
            activeforeground=ETCS_WHITE,
            relief=tk.RAISED,
            bd=1,
            command=lambda: self._scroll_messages(-1),
        )
        self.e10_up_btn.grid(row=0, column=0, sticky="nsew", pady=(0, 1))
        self.e11_dn_btn = tk.Button(
            e_scroll,
            text="▼",
            font=(MONO_FONT, 8, "bold"),
            bg=ETCS_DARK_BLUE,
            fg=ETCS_DARK_GREY,
            activebackground=ETCS_SHADOW,
            activeforeground=ETCS_WHITE,
            relief=tk.RAISED,
            bd=1,
            command=lambda: self._scroll_messages(1),
        )
        self.e11_dn_btn.grid(row=1, column=0, sticky="nsew")

        # ---- MIDDLE COLUMN (Area D Planning Area + Area G Timetable/Telemetry — 300:150) ----
        mid_col = tk.Frame(self, bg=ETCS_BLACK)
        self.mid_col = mid_col
        mid_col.grid(row=0, column=1, sticky="nsew")
        mid_col.columnconfigure(0, weight=1)
        mid_col.rowconfigure(0, weight=67)
        mid_col.rowconfigure(1, weight=33)

        area_d = self._cell(mid_col)
        self.area_d = area_d
        area_d.grid(row=0, column=0, sticky="nsew", padx=(0, 1), pady=(0, 1))
        d_hdr = tk.Frame(area_d, bg=ETCS_DARK_BLUE)
        d_hdr.pack(fill=tk.X, padx=4, pady=(3, 1))
        self.d9_plus_btn = tk.Button(
            d_hdr,
            text="+",
            font=(MONO_FONT, 8, "bold"),
            bg=ETCS_DARK_BLUE,
            fg=ETCS_GREY,
            activebackground=ETCS_SHADOW,
            activeforeground=ETCS_WHITE,
            relief=tk.RAISED,
            bd=1,
            width=2,
            command=lambda: self._step_plan_horizon(1),
        )
        self.d9_plus_btn.pack(side=tk.LEFT, padx=(0, 2))
        self.d12_minus_btn = tk.Button(
            d_hdr,
            text="-",
            font=(MONO_FONT, 8, "bold"),
            bg=ETCS_DARK_BLUE,
            fg=ETCS_GREY,
            activebackground=ETCS_SHADOW,
            activeforeground=ETCS_WHITE,
            relief=tk.RAISED,
            bd=1,
            width=2,
            command=lambda: self._step_plan_horizon(-1),
        )
        self.d12_minus_btn.pack(side=tk.LEFT, padx=(0, 4))
        self.d_range_lbl = tk.Label(d_hdr, text="2000m", font=(MONO_FONT, 7, "bold"), bg=ETCS_DARK_BLUE, fg=ETCS_MEDIUM_GREY)
        self.d_range_lbl.pack(side=tk.LEFT)
        self.d_next_lbl = tk.Label(d_hdr, text="NEXT --", font=(MONO_FONT, 8, "bold"), bg=ETCS_DARK_BLUE, fg=ETCS_GREY)
        self.d_next_lbl.pack(side=tk.RIGHT)

        # Unlocated speed-change advisory bar (PL21/PL22 when target_dist_m is None)
        self.d_adv_lbl = tk.Label(
            area_d,
            text="",
            font=(MONO_FONT, 7, "bold"),
            bg=ETCS_DARK_BLUE,
            fg=ETCS_GREY,
            anchor="w",
            padx=6,
        )
        self.d_adv_lbl.pack(fill=tk.X)

        self.plan_canvas = tk.Canvas(area_d, width=210, height=192, bg=ETCS_DARK_BLUE, highlightthickness=0)
        self.plan_canvas.pack(fill=tk.BOTH, expand=True, padx=6, pady=2)
        self.plan_canvas.bind("<Configure>", lambda _e: self._draw_planning_area(self._last_tel))

        # Dual ATO START GoA2 bar inside bottom of Area D (ERA Table 4 colors)
        ato_box = tk.Frame(area_d, bg=ETCS_DARK_BLUE)
        ato_box.pack(fill=tk.X, padx=6, pady=(2, 5))
        ato_hdr = tk.Frame(ato_box, bg=ETCS_DARK_BLUE)
        ato_hdr.pack(fill=tk.X)
        tk.Label(ato_hdr, text="ATO DEPART (GoA2)", font=(MONO_FONT, 7, "bold"), bg=ETCS_DARK_BLUE, fg=ETCS_MEDIUM_GREY).pack(side=tk.LEFT)
        self.ato_hint_lbl = tk.Label(ato_hdr, text="STANDBY", font=(MONO_FONT, 7, "bold"), bg=ETCS_DARK_BLUE, fg=ETCS_MEDIUM_GREY)
        self.ato_hint_lbl.pack(side=tk.RIGHT)

        btn_row = tk.Frame(ato_box, bg=ETCS_DARK_BLUE)
        btn_row.pack(fill=tk.X, pady=(2, 0))
        btn_row.columnconfigure(0, weight=1)
        btn_row.columnconfigure(1, weight=1)
        self.ato_start_l = tk.Button(
            btn_row,
            text="ATO START L",
            font=(MONO_FONT, 8, "bold"),
            bg=ETCS_SHADOW,
            fg=ETCS_DARK_GREY,
            activebackground=ETCS_YELLOW,
            activeforeground=ETCS_BLACK,
            relief=tk.RAISED,
            bd=2,
            pady=3,
            command=self.actions.trigger_ato_start,
        )
        self.ato_start_l.grid(row=0, column=0, sticky="ew", padx=(0, 3))
        self.ato_start_r = tk.Button(
            btn_row,
            text="ATO START R",
            font=(MONO_FONT, 8, "bold"),
            bg=ETCS_SHADOW,
            fg=ETCS_DARK_GREY,
            activebackground=ETCS_YELLOW,
            activeforeground=ETCS_BLACK,
            relief=tk.RAISED,
            bd=2,
            pady=3,
            command=self.actions.trigger_ato_start,
        )
        self.ato_start_r.grid(row=0, column=1, sticky="ew", padx=(3, 0))

        # Area G (Depart / Clock / Accel / Handle)
        area_g = tk.Frame(mid_col, bg=ETCS_BLACK)
        self.area_g = area_g
        area_g.grid(row=1, column=0, sticky="nsew")
        area_g.columnconfigure(0, weight=1, uniform="ag")
        area_g.columnconfigure(1, weight=1, uniform="ag")
        area_g.rowconfigure(0, weight=1)

        g1 = self._cell(area_g)
        g1.grid(row=0, column=0, sticky="nsew", padx=(0, 1))
        tk.Label(g1, text="DEPART / LOCAL TIME", font=(MONO_FONT, 7), bg=ETCS_DARK_BLUE, fg=ETCS_MEDIUM_GREY).pack(anchor="w", padx=6, pady=(6, 0))
        self.g_time_lbl = tk.Label(g1, text="--:--  --:--:--", font=(MONO_FONT, 9, "bold"), bg=ETCS_DARK_BLUE, fg=ETCS_GREY)
        self.g_time_lbl.pack(anchor="w", padx=6)
        self.g_accel_lbl = tk.Label(g1, text="a: +0.00 m/s²", font=(MONO_FONT, 8), bg=ETCS_DARK_BLUE, fg=ETCS_GREY)
        self.g_accel_lbl.pack(anchor="w", padx=6)

        g2 = self._cell(area_g)
        g2.grid(row=0, column=1, sticky="nsew", padx=(0, 1))
        tk.Label(g2, text="HANDLE / REGIME", font=(MONO_FONT, 7), bg=ETCS_DARK_BLUE, fg=ETCS_MEDIUM_GREY).pack(anchor="e", padx=6, pady=(6, 0))
        self.g_hdl_lbl = tk.Label(g2, text="--", font=(MONO_FONT, 10, "bold"), bg=ETCS_DARK_BLUE, fg=ETCS_WHITE)
        self.g_hdl_lbl.pack(anchor="e", padx=6)
        self.g_reg_lbl = tk.Label(g2, text="COAST", font=(MONO_FONT, 8, "bold"), bg=ETCS_DARK_BLUE, fg=ETCS_GREY)
        self.g_reg_lbl.pack(anchor="e", padx=6)

        # ---- RIGHT COLUMN: Area F Vertical Soft-Key Strip (6 direct-action BRautodrive controls) ----
        area_f = tk.Frame(self, bg=ETCS_BLACK)
        area_f.grid(row=0, column=2, sticky="nsew")
        area_f.columnconfigure(0, weight=1)
        f_specs = [
            ("ato", "ATO\nOFF", self.actions.toggle_auto_drive),
            ("mon", "MON\nRUN", self.actions.toggle_monitoring),
            ("thr", "ARC\nTHROT", self.actions.toggle_throttle_mode),
            ("aws", "AWS\nDOOR", self.actions.test_door_aws),
            ("set", "SET\nPARAM", self.actions.open_settings),
            ("mode", "DMI\n→E233", lambda: self.actions.set_display_mode("e233")),
            ("data", "DATA\nENTRY", self._toggle_train_data_entry),
        ]
        self.f_btns: dict[str, tk.Button] = {}
        for row_i, (k, text, cmd) in enumerate(f_specs):
            area_f.rowconfigure(row_i, weight=1, uniform="etcs_f")
            btn = tk.Button(
                area_f,
                text=text,
                font=(MONO_FONT, 8, "bold"),
                bg=ETCS_DARK_BLUE,
                fg=ETCS_GREY,
                activebackground=ETCS_SHADOW,
                activeforeground=ETCS_WHITE,
                relief=tk.RAISED,
                bd=2,
                command=cmd,
            )
            btn.grid(row=row_i, column=0, sticky="nsew", pady=(0, 1))
            self.f_btns[k] = btn

    def _toggle_train_data_entry(self) -> None:
        if self._data_entry_open:
            self._close_train_data_entry()
            return
        self._data_entry_open = True
        self.area_d.grid_remove()
        self.area_g.grid_remove()
        overlay = tk.Frame(self.mid_col, bg=ETCS_DARK_BLUE)
        overlay.grid(row=0, column=0, rowspan=2, sticky="nsew")
        overlay.columnconfigure(0, weight=1)
        overlay.rowconfigure(0, weight=1)
        self._data_entry_overlay = overlay
        self._data_entry_view = ETCSDataEntryView(
            overlay,
            self._last_tel,
            on_confirm=lambda data: self.actions.apply_train_data(data) if self.actions.apply_train_data else None,
            on_close=self._close_train_data_entry,
        )
        self._data_entry_view.grid(row=0, column=0, sticky="nsew")
        self.f_btns["data"].config(text="DATA\nCLOSE", fg=ETCS_YELLOW)

    def _close_train_data_entry(self) -> None:
        self._data_entry_open = False
        if self._data_entry_overlay is not None:
            self._data_entry_overlay.destroy()
            self._data_entry_overlay = None
        self._data_entry_view = None
        self.area_d.grid()
        self.area_g.grid()
        if "data" in self.f_btns:
            if self._last_tel.train_length_m is not None:
                self.f_btns["data"].config(text=f"DATA\n{self._last_tel.train_length_m}m", fg=ETCS_GREY)
            else:
                self.f_btns["data"].config(text="DATA\n---m", fg=ETCS_ORANGE)

    def _step_plan_horizon(self, delta: int) -> None:
        new_idx = max(0, min(len(ETCS_PLANNING_HORIZONS) - 1, self._plan_horizon_idx + delta))
        if new_idx != self._plan_horizon_idx:
            self._plan_horizon_idx = new_idx
            self._draw_planning_area(self._last_tel)
            self._update_horizon_controls()

    def _update_horizon_controls(self) -> None:
        horizon_m = ETCS_PLANNING_HORIZONS[self._plan_horizon_idx]
        self.d_range_lbl.config(text=f"{horizon_m}m")
        self.d9_plus_btn.config(fg=ETCS_GREY if self._plan_horizon_idx < len(ETCS_PLANNING_HORIZONS) - 1 else ETCS_DARK_GREY)
        self.d12_minus_btn.config(fg=ETCS_GREY if self._plan_horizon_idx > 0 else ETCS_DARK_GREY)

    def _scroll_messages(self, delta: int) -> None:
        max_off = max(0, len(self._last_tel.recent_logs) - len(self.e_lines))
        self._msg_scroll = max(0, min(max_off, self._msg_scroll + delta))
        self._render_messages(self._last_tel)

    def _render_messages(self, tel: CabTelemetry) -> None:
        logs = list(reversed(tel.recent_logs))
        n_rows = len(self.e_lines)
        max_off = max(0, len(logs) - n_rows)
        self._msg_scroll = max(0, min(max_off, self._msg_scroll))
        visible = logs[self._msg_scroll : self._msg_scroll + n_rows]
        padded = visible + [""] * (n_rows - len(visible))
        for lbl, line in zip(self.e_lines, padded):
            lbl.config(text=_compact_dmi_log(line, max_cols=32))
        self.e10_up_btn.config(fg=ETCS_GREY if self._msg_scroll > 0 else ETCS_DARK_GREY)
        self.e11_dn_btn.config(fg=ETCS_GREY if self._msg_scroll < max_off else ETCS_DARK_GREY)
        # Yellow acknowledgement border on Area E message frame when unacknowledged alert is active
        if tel.aws_trig:
            self.e_msg_frame.config(highlightbackground=ETCS_YELLOW, highlightthickness=2)
        else:
            self.e_msg_frame.config(highlightbackground=ETCS_SHADOW, highlightthickness=1)

    def _render_static_csg_dial(self, size: int) -> None:
        """Pre-render 2x supersampled anti-aliased ETCS CSG ticks with Pillow."""
        scale = 2
        w = h = size * scale
        img = Image.new("RGB", (w, h), ETCS_DARK_BLUE)
        draw = ImageDraw.Draw(img)
        cx = cy = w / 2.0
        r_ring = size * 0.39 * scale
        bbox = [cx - r_ring, cy - r_ring, cx + r_ring, cy + r_ring]
        draw.arc(bbox, start=126, end=414, fill=ETCS_PASP_DARK, width=int(10 * scale))

        for v in range(0, int(MAX_MPH) + 1, 5):
            deg = _mph_to_deg(v)
            major = (v % 20 == 0)
            med = (v % 10 == 0)
            r_out = size * 0.355 * scale
            r_in = size * (0.29 if major else (0.315 if med else 0.332)) * scale
            x1, y1 = _polar(cx, cy, r_out, deg)
            x2, y2 = _polar(cx, cy, r_in, deg)
            draw.line([(x1, y1), (x2, y2)], fill=ETCS_WHITE if major else ETCS_GREY, width=int((2.2 if major else 1.2) * scale))

        img = img.resize((size, size), Image.Resampling.LANCZOS)
        self._dial_photo = ImageTk.PhotoImage(img)

    def _draw_csg(self, tel: CabTelemetry) -> None:
        if not self.winfo_exists():
            return
        c = self.csg_canvas
        c.delete("all")
        w = max(200, c.winfo_width() if c.winfo_width() > 20 else self._dial_size)
        h = max(200, c.winfo_height() if c.winfo_height() > 20 else self._dial_size)
        size = min(w, h)
        cx, cy = w / 2.0, h / 2.0 - 4.0

        if abs(size - self._dial_size) >= 16:
            self._dial_size = size
            self._render_static_csg_dial(size)
        if self._dial_photo is not None:
            c.create_image(cx, cy, image=self._dial_photo)

        r_ring = size * 0.39
        # Major dial numbers (0..140 mph in 20 mph steps per RSSB GERT8402)
        for v in range(0, int(MAX_MPH) + 1, 20):
            deg = _mph_to_deg(v)
            tx, ty = _polar(cx, cy, size * 0.24, deg)
            c.create_text(tx, ty, text=str(v), fill=ETCS_WHITE, font=(MONO_FONT, 9, "bold"))

        csg = etcs_csg_state(tel)
        hub_bg, hub_fg, _ = etcs_supervision_colors(csg.supervision)

        v_perm = csg.v_perm_mph
        v_tgt = csg.v_target_mph
        v_rel = csg.v_release_mph
        v_ref = _finite(tel.v_ref_mph)
        now_spd = _finite(tel.now_speed_mph)
        x0, y0, x1, y1 = cx - r_ring, cy - r_ring, cx + r_ring, cy + r_ring

        # ERA_ERTMS_015560 Table 9 CSG ring segments
        if v_rel is not None and v_rel > 0.0:
            rel_deg = _mph_to_deg(v_rel)
            s, e = _tk_arc_angles(-144.0, rel_deg)
            c.create_arc(x0, y0, x1, y1, start=s, extent=e, style=tk.ARC, outline=ETCS_MEDIUM_GREY, width=9)

        if v_perm is not None:
            perm_deg = _mph_to_deg(v_perm)
            tgt_val = min(v_perm, v_tgt) if v_tgt is not None else v_perm
            tgt_deg = _mph_to_deg(tgt_val)
            base_start_deg = _mph_to_deg(v_rel) if (v_rel is not None and v_rel > 0.0) else -144.0

            # 0 (or V_release) -> V_target (or V_perm in CSM): Dark Grey
            if tgt_deg > base_start_deg:
                s, e = _tk_arc_angles(base_start_deg, tgt_deg)
                c.create_arc(x0, y0, x1, y1, start=s, extent=e, style=tk.ARC, outline=ETCS_DARK_GREY, width=9)

            # V_target -> V_perm (TSM / RSM): White in NoS, Yellow in IndS/OvS/WaS/IntS
            if csg.target_arc_color is not None and perm_deg > tgt_deg:
                s, e = _tk_arc_angles(tgt_deg, perm_deg)
                c.create_arc(x0, y0, x1, y1, start=s, extent=e, style=tk.ARC, outline=csg.target_arc_color, width=9)

            # V_perm -> current speed (ONLY in Overspeed / Warning / Intervention)
            if csg.overspeed_arc_color is not None and now_spd is not None and now_spd > v_perm:
                ovs_deg = _mph_to_deg(now_spd)
                if ovs_deg > perm_deg:
                    s, e = _tk_arc_angles(perm_deg, ovs_deg)
                    c.create_arc(x0, y0, x1, y1, start=s, extent=e, style=tk.ARC, outline=csg.overspeed_arc_color, width=9)

            # Iconic inward permitted-speed hook at V_perm
            px1, py1 = _polar(cx, cy, r_ring + 4, perm_deg)
            px2, py2 = _polar(cx, cy, r_ring - 13, perm_deg)
            c.create_line(px1, py1, px2, py2, fill=csg.hook_color, width=5)

        # ATO v_ref advisory triangle (ERA Table 4 White)
        if v_ref is not None:
            rdeg = _mph_to_deg(v_ref)
            tip = _polar(cx, cy, r_ring - 10, rdeg)
            b1 = _polar(cx, cy, r_ring + 3, rdeg - 3.8)
            b2 = _polar(cx, cy, r_ring + 3, rdeg + 3.8)
            c.create_polygon(*tip, *b1, *b2, fill=ETCS_WHITE, outline=ETCS_DARK_BLUE)

        # Speed needle + filled supervision-colored center hub (B1)
        spd_val = now_spd if now_spd is not None else 0.0
        sdeg = _mph_to_deg(spd_val)
        n_tip = _polar(cx, cy, size * 0.36, sdeg)
        n_l = _polar(cx, cy, 4.5, sdeg - 90.0)
        n_r = _polar(cx, cy, 4.5, sdeg + 90.0)
        c.create_polygon(*n_tip, *n_l, *n_r, fill=hub_bg, outline="")

        r_hub = size * 0.105
        c.create_oval(cx - r_hub, cy - r_hub, cx + r_hub, cy + r_hub, fill=hub_bg, outline="")
        spd_txt = str(int(round(now_spd))) if now_spd is not None else "--"
        c.create_text(cx, cy, text=spd_txt, fill=hub_fg, font=(MONO_FONT, 16, "bold"))

        # Bottom B6 (Release Speed in RSM), B7 (project-approximated ETCS mode), and ATO GoA tag
        by = h - 18
        if v_rel is not None:
            c.create_rectangle(10, by - 12, 54, by + 12, fill=ETCS_DARK_BLUE, outline=ETCS_MEDIUM_GREY)
            c.create_text(32, by, text=str(int(round(v_rel))), fill=ETCS_MEDIUM_GREY, font=(MONO_FONT, 10, "bold"))
        mode_sym = etcs_approx_mode(tel)
        mode_bg = ETCS_RED if mode_sym == "TR" else ETCS_DARK_BLUE
        mode_fg = ETCS_WHITE if mode_sym == "TR" else ETCS_GREY
        c.create_rectangle(w - 54, by - 12, w - 10, by + 12, fill=mode_bg, outline=ETCS_DARK_GREY)
        c.create_text(w - 32, by, text=mode_sym, fill=mode_fg, font=(MONO_FONT, 10, "bold"))
        c.create_text(cx, by, text=f"ATO · {tel.goa_mode.value}", fill=ETCS_GREY, font=(MONO_FONT, 9, "bold"))
        if tel.at_plat and tel.virt_stop_m is not None:
            progress = max(0.0, tel.plat_dist_m)
            c.create_text(cx, by - 22, text=f"PLAT {progress:.0f}m  EST {tel.virt_stop_m:.0f}m",
                          fill=ETCS_YELLOW, font=(MONO_FONT, 8, "bold"))

    def _draw_distance_bar(self, tel: CabTelemetry) -> None:
        if not self.winfo_exists():
            return
        c = self.a3_canvas
        c.delete("all")
        w = max(40, c.winfo_width() if c.winfo_width() > 10 else 44)
        h = max(120, c.winfo_height() if c.winfo_height() > 10 else 168)
        bx0, bx1 = w - 13, w - 3
        y_top, y_bot = 6, h - 6
        c.create_rectangle(bx0, y_top, bx1, y_bot, fill=ETCS_DARK_BLUE, outline=ETCS_DARK_GREY)

        # ERA_ERTMS_015560 Table 12: all 11 ticks (0..1000 m), major long ticks at 0, 500, 1000
        for lbl_m in range(0, 1001, 100):
            ratio = log_distance_ratio(lbl_m, 1000.0) if lbl_m > 0 else 0.0
            yy = y_bot - ratio * (y_bot - y_top)
            is_major = lbl_m in (0, 500, 1000)
            tick_len = 8 if is_major else 4
            c.create_line(bx0 - tick_len, yy, bx0, yy, fill=ETCS_GREY if is_major else ETCS_MEDIUM_GREY)
            if is_major:
                c.create_text(bx0 - tick_len - 2, yy, text=str(lbl_m), anchor="e", fill=ETCS_GREY, font=(MONO_FONT, 7))

        csg = etcs_csg_state(tel)
        tgt_dist = _finite(tel.target_dist_m)
        virtual_active = tel.at_plat and tel.virt_stop_m is not None
        if tgt_dist is None and virtual_active:
            tgt_dist = _finite(tel.virt_stop_m)
        target_active = (
            tgt_dist is not None
            and (virtual_active or csg.regime in ("TSM", "RSM") or tel.signal_aspect == "RED" or tel.stop_mark)
        )
        if target_active:
            ratio = log_distance_ratio(tgt_dist, 1000.0)
            if ratio > 0.0:
                fill_y = y_bot - ratio * (y_bot - y_top)
                # ERA Section 8.2.2.1: A3 bar is always Grey (#C3C3C3)
                c.create_rectangle(bx0 + 1, fill_y, bx1 - 1, y_bot - 1, fill=ETCS_GREY, outline="")
            rounded_m = etcs_round_target_distance(tgt_dist)
            self.a2_lbl.config(text=str(rounded_m) if rounded_m is not None else "")
        else:
            self.a2_lbl.config(text="")

    def _draw_planning_area(self, tel: CabTelemetry) -> None:
        if not self.winfo_exists():
            return
        c = self.plan_canvas
        c.delete("all")
        w = max(160, c.winfo_width() if c.winfo_width() > 20 else 210)
        h = max(140, c.winfo_height() if c.winfo_height() > 20 else 205)
        y_top, y_bot = 10, h - 10
        x_scale = 34
        x_trk_end = 94
        x_pasp0 = x_trk_end + 2
        x_pasp1 = w - 4
        pasp_w = max(20, x_pasp1 - x_pasp0)

        horizon_m = ETCS_PLANNING_HORIZONS[self._plan_horizon_idx]
        scale_lines = etcs_planning_scale_lines(horizon_m)

        # Area D7 PASP background fill (official ERA PASP Dark #21314A)
        c.create_rectangle(x_pasp0, y_top, x_pasp1, y_bot, fill=ETCS_PASP_DARK, outline="")

        # Distance scale & 9 ERA Table 17 guide lines (linear 1st->2nd, log 2nd->9th)
        c.create_line(x_scale, y_top, x_scale, y_bot, fill=ETCS_DARK_GREY)
        c.create_line(x_trk_end, y_top, x_trk_end, y_bot, fill=ETCS_DARK_GREY)
        labeled_lines = {scale_lines[0], scale_lines[5], scale_lines[6], scale_lines[7], scale_lines[8]}
        major_lines = {scale_lines[0], scale_lines[7], scale_lines[8]}
        for m in reversed(scale_lines):
            r = etcs_planning_distance_ratio(m, horizon_m) if m > 0 else 0.0
            yy = y_bot - r * (y_bot - y_top)
            is_major = m in major_lines
            line_clr = ETCS_MEDIUM_GREY if is_major else ETCS_DARK_GREY
            c.create_line(x_scale, yy, x_pasp1, yy, fill=line_clr, width=2 if is_major else 1)
            if m in labeled_lines:
                c.create_text(x_scale - 4, yy, text=str(m), anchor="e", fill=ETCS_GREY if is_major else ETCS_MEDIUM_GREY, font=(MONO_FONT, 7))

        # Train zero line
        c.create_line(x_scale, y_bot, x_trk_end, y_bot, fill=ETCS_GREY, width=3)

        # PASP speed profile bars (ERA Section 8.3.4: 4 discrete widths in PASP Light #294A6B)
        lim = tel.effective_limit_mph or 0
        tgt = tel.target_speed_mph if tel.target_speed_mph is not None else lim
        tgt_dist = _finite(tel.target_dist_m)
        if tgt_dist is None and tel.at_plat:
            tgt_dist = _finite(tel.virt_stop_m)
        y_mark: Optional[float] = None
        if tgt_dist is not None:
            dist_r = etcs_planning_distance_ratio(tgt_dist, horizon_m)
            y_mark = y_bot - dist_r * (y_bot - y_top)

        if lim > 0:
            if tgt < lim and y_mark is not None:
                # Located speed reduction / EoA: draw stepped PASP at real distance
                if (y_bot - y_mark) > 1.0:
                    c.create_rectangle(x_pasp0, y_mark, x_pasp0 + pasp_w, y_bot, fill=ETCS_PASP_LIGHT, outline="")
                tgt_ratio = etcs_pasp_width_ratio(tgt, lim)
                if tgt_ratio > 0.0 and (y_mark - y_top) > 1.0:
                    tgt_w = pasp_w * tgt_ratio
                    c.create_rectangle(x_pasp0, y_top, x_pasp0 + tgt_w, y_mark, fill=ETCS_PASP_LIGHT, outline="")
                # Downward speed discontinuity triangle (PL22) + speed numeral
                tx = x_pasp0 + 8
                c.create_polygon(tx - 4, y_mark - 6, tx + 4, y_mark - 6, tx, y_mark, fill=ETCS_WHITE, outline="")
                c.create_text(tx + 8, max(y_top + 8, y_mark - 8), text=str(tgt), anchor="w", fill=ETCS_WHITE, font=(MONO_FONT, 8, "bold"))
                # Horizontal Yellow Indication Marker across D7 (ERA Section 8.3.4)
                c.create_line(x_pasp0, y_mark, x_pasp1, y_mark, fill=ETCS_YELLOW, width=2)
            else:
                c.create_rectangle(x_pasp0, y_top, x_pasp0 + pasp_w, y_bot, fill=ETCS_PASP_LIGHT, outline="")
            c.create_text(x_pasp0 + 8, y_bot - 10, text=str(lim), anchor="w", fill=ETCS_WHITE, font=(MONO_FONT, 8, "bold"))

        # Unlocated speed-change advisory (Guardrail: never plot PL21/PL22 at a made-up distance)
        upcoming = tel.upcoming_limit_mph
        adv_txt = ""
        adv_fg = ETCS_GREY
        adv_bg = ETCS_DARK_BLUE
        if lim > 0:
            if tgt < lim and y_mark is None:
                adv_txt = f"▼ {tgt} mph (DIST --)"
                adv_fg = ETCS_YELLOW
                adv_bg = ETCS_SHADOW
            elif upcoming is not None and upcoming > lim:
                adv_txt = f"▲ {upcoming} mph (DIST --)"
                adv_fg = ETCS_WHITE
                adv_bg = ETCS_SHADOW
            elif upcoming is not None and upcoming < lim and y_mark is None:
                adv_txt = f"▼ {upcoming} mph (DIST --)"
                adv_fg = ETCS_YELLOW
                adv_bg = ETCS_SHADOW
        self.d_adv_lbl.config(text=adv_txt, fg=adv_fg, bg=adv_bg)

        # Located Track condition / Signal / Stop mark marker (only placed on distance grid when distance is known)
        if y_mark is not None:
            if tel.signal_aspect == "RED":
                m_txt, m_bg, m_fg = "EOA RED", ETCS_RED, ETCS_WHITE
            elif tel.signal_aspect == "SHUNT":
                m_txt, m_bg, m_fg = "SHUNT", ETCS_SHADOW, ETCS_WHITE
            elif tel.stop_mark:
                m_txt, m_bg, m_fg = "STOP MK", ETCS_ORANGE, ETCS_BLACK
            elif tel.signal_aspect in ("Y", "YY"):
                m_txt, m_bg, m_fg = f"SIG {tel.signal_aspect}", ETCS_YELLOW, ETCS_BLACK
            elif tel.signal_aspect == "GREEN":
                m_txt, m_bg, m_fg = "SIG G", ETCS_SHADOW, ETCS_GREY
            else:
                m_txt, m_bg, m_fg = "TRACK", ETCS_SHADOW, ETCS_GREY

            my = max(y_top + 10, min(y_bot - 12, y_mark))
            c.create_rectangle(x_scale + 4, my - 9, x_trk_end - 4, my + 9, fill=m_bg, outline=m_fg)
            c.create_text((x_scale + x_trk_end) / 2.0, my, text=m_txt, fill=m_fg, font=(MONO_FONT, 7, "bold"))

    def _draw_radio_status(self, connected: bool) -> None:
        """Draw ERA_ERTMS_015560 E1 Safe Radio Connection icon (ST03 up / ST04 lost)."""
        c = self.e1_canvas
        c.delete("all")
        clr = ETCS_GREY if connected else ETCS_DARK_GREY
        # Upward & downward radio link arrows (ST03)
        c.create_line(9, 22, 9, 6, fill=clr, width=2)
        c.create_polygon(9, 4, 5, 10, 13, 10, fill=clr, outline="")
        c.create_line(21, 6, 21, 22, fill=clr, width=2)
        c.create_polygon(21, 24, 17, 18, 25, 18, fill=clr, outline="")
        if not connected:
            # Diagonal break slash (ST04)
            c.create_line(4, 24, 26, 4, fill=ETCS_GREY, width=2)

    def _schedule_pulse(self) -> None:
        if self._pulse_after_id is not None:
            return
        if not (self._last_tel.ready_to_depart or self._last_tel.aws_trig):
            return

        def _tick():
            self._pulse_after_id = None
            if not self.winfo_exists():
                return
            self._pulse_phase = not self._pulse_phase
            self._apply_pulse_styles(self._last_tel)
            if self._last_tel.ready_to_depart or self._last_tel.aws_trig:
                self._schedule_pulse()

        self._pulse_after_id = self.after(500, _tick)

    def _apply_pulse_styles(self, tel: CabTelemetry) -> None:
        if not self.winfo_exists():
            return
        if tel.ready_to_depart and tel.goa_mode == GoAMode.GOA2:
            bg = ETCS_YELLOW if self._pulse_phase else ETCS_SHADOW
            fg = ETCS_BLACK if self._pulse_phase else ETCS_YELLOW
            for btn in (self.ato_start_l, self.ato_start_r):
                btn.config(bg=bg, fg=fg, cursor="hand2")
            self.ato_hint_lbl.config(text=f"READY — PRESS / {tel.ato_start_hotkey}", fg=ETCS_YELLOW)
        else:
            for btn in (self.ato_start_l, self.ato_start_r):
                btn.config(bg=ETCS_SHADOW, fg=ETCS_DARK_GREY, cursor="arrow")
            self.ato_hint_lbl.config(text=goa_standby_hint(tel), fg=ETCS_MEDIUM_GREY)

        if tel.aws_trig:
            self.c_cells["aws"].config(
                bg=ETCS_YELLOW if self._pulse_phase else ETCS_DARK_BLUE,
                fg=ETCS_BLACK if self._pulse_phase else ETCS_YELLOW,
                highlightbackground=ETCS_YELLOW,
            )
        elif tel.aws_caution:
            self.c_cells["aws"].config(bg=ETCS_YELLOW, fg=ETCS_BLACK, highlightbackground=ETCS_SHADOW)
        else:
            self.c_cells["aws"].config(bg=ETCS_DARK_BLUE, fg=ETCS_DARK_GREY, highlightbackground=ETCS_SHADOW)

    def update_telemetry(self, tel: CabTelemetry) -> None:
        """Render the latest telemetry snapshot onto the ETCS DMI widgets."""
        self._last_tel = tel
        if not self.winfo_exists():
            return
        self._draw_csg(tel)
        self._draw_distance_bar(tel)
        self._draw_planning_area(tel)
        self._update_horizon_controls()

        # Area C cells (strict ERA Table 4 palette)
        csg = etcs_csg_state(tel)
        self.c_cells["ato"].config(fg=ETCS_WHITE if tel.auto_drive else ETCS_DARK_GREY)
        self.c_cells["door"].config(fg=ETCS_GREY if tel.doors_closed else ETCS_YELLOW)
        self.c_cells["plat"].config(fg=ETCS_WHITE if tel.at_plat else ETCS_DARK_GREY)
        self.c_cells["stop"].config(fg=ETCS_ORANGE if tel.stop_mark else ETCS_DARK_GREY)
        self.c_cells["notch"].config(
            text=tel.handle_label[:5] if tel.handle_label else "--",
            bg=ETCS_RED if tel.handle_label == "EB" else ETCS_DARK_BLUE,
            fg=ETCS_WHITE,
        )
        # Area C9 Brake Intervention (ST01)
        brake_intv = csg.supervision == "intervention" or tel.handle_label == "EB"
        self.c_cells["bi"].config(
            text="BI" if brake_intv else "",
            bg=ETCS_RED if brake_intv else ETCS_DARK_BLUE,
            fg=ETCS_WHITE if brake_intv else ETCS_DARK_BLUE,
        )

        # Area D next stop
        arr_mi = _finite(tel.arr_mi)
        if tel.at_plat and tel.virt_stop_m is not None:
            self.d_next_lbl.config(text=f"PLAT {tel.plat_dist_m:.0f}m · EST {tel.virt_stop_m:.0f}m")
        elif tel.at_plat:
            self.d_next_lbl.config(text="AT PLATFORM")
        elif arr_mi is not None:
            self.d_next_lbl.config(text=f"NEXT {arr_mi:.2f} mi")
        else:
            self.d_next_lbl.config(text="NEXT --")

        if tel.at_plat and tel.virt_stop_m is not None:
            self.a4_lbl.config(text=f"EST {tel.virt_stop_m:.0f}m")
        else:
            self.a4_lbl.config(text="")

        if "data" in self.f_btns and not self._data_entry_open:
            if tel.train_length_m is not None:
                self.f_btns["data"].config(text=f"DATA\n{tel.train_length_m}m", fg=ETCS_GREY)
            else:
                self.f_btns["data"].config(text="DATA\n---m", fg=ETCS_ORANGE)

        # Area E1 Safe Radio (ST03/ST04) & E5-E9 scrollable 5-line messages
        self._draw_radio_status(tel.monitoring)
        self._render_messages(tel)

        # Area G timetable & accel
        a_hat = _finite(tel.a_hat_mps2)
        self.g_time_lbl.config(text=f"{tel.depart_hm}  {tel.current_hms}")
        self.g_accel_lbl.config(text=f"a: {a_hat if a_hat is not None else 0.0:+.2f} m/s²")
        self.g_hdl_lbl.config(
            text=tel.handle_label,
            fg=ETCS_RED if tel.handle_label == "EB" else ETCS_WHITE,
        )
        self.g_reg_lbl.config(
            text=tel.regime.upper(),
            fg=ETCS_RED if tel.regime == "eb" else ETCS_WHITE,
        )

        # Area F soft-keys (strict ERA Table 4 palette)
        self.f_btns["ato"].config(
            text="ATO\nON" if tel.auto_drive else "ATO\nOFF",
            fg=ETCS_WHITE if tel.auto_drive else ETCS_GREY,
        )
        self.f_btns["mon"].config(
            text="MON\nRUN" if tel.monitoring else "MON\nPAUSE",
            fg=ETCS_WHITE if tel.monitoring else ETCS_ORANGE,
        )
        self.f_btns["thr"].config(
            text="ADV\nTHROT" if tel.throttle_mode == "advanced" else "ARC\nTHROT",
            fg=ETCS_WHITE if tel.throttle_mode == "advanced" else ETCS_GREY,
        )

        self._apply_pulse_styles(tel)
        self._schedule_pulse()
