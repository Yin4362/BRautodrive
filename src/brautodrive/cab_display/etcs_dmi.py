"""ERA_ERTMS_015560 ETCS DMI Tkinter panel with Pillow-antialiased CSG."""

from __future__ import annotations

import math
import re
import sys
import tkinter as tk
import unicodedata
from typing import Optional

from PIL import Image, ImageDraw, ImageTk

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
    ETCS_RED,
    ETCS_SHADOW,
    ETCS_WHITE,
    ETCS_YELLOW,
    GoAMode,
    etcs_supervision_colors,
    etcs_supervision_state,
    goa_standby_hint,
    log_distance_ratio,
)

UI_FONT = "Microsoft JhengHei" if sys.platform == "win32" else "Noto Sans CJK TC"
MONO_FONT = "Consolas" if sys.platform == "win32" else "DejaVu Sans Mono"
MAX_MPH = 125.0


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

        # ---- LEFT COLUMN (Areas A+B, C, E) ----
        left_col = tk.Frame(self, bg=ETCS_BLACK)
        left_col.grid(row=0, column=0, sticky="nsew")
        left_col.columnconfigure(0, weight=1)
        left_col.rowconfigure(0, weight=64)
        left_col.rowconfigure(1, weight=11)
        left_col.rowconfigure(2, weight=25)

        ab_frame = tk.Frame(left_col, bg=ETCS_BLACK)
        ab_frame.grid(row=0, column=0, sticky="nsew")
        ab_frame.columnconfigure(0, weight=18, uniform="ab")
        ab_frame.columnconfigure(1, weight=82, uniform="ab")
        ab_frame.rowconfigure(0, weight=1)

        # Area A (Supervision square, digital target dist, log bar, target speed)
        area_a = self._cell(ab_frame)
        area_a.grid(row=0, column=0, sticky="nsew", padx=(0, 1), pady=(0, 1))
        self.a1_lbl = tk.Label(
            area_a,
            text="!",
            font=(MONO_FONT, 11, "bold"),
            bg=ETCS_DARK_BLUE,
            fg=ETCS_DARK_BLUE,
            width=3,
            height=1,
            bd=1,
            relief=tk.SOLID,
        )
        self.a1_lbl.pack(pady=(6, 4))
        self.a2_lbl = tk.Label(area_a, text="--", font=(MONO_FONT, 9, "bold"), bg=ETCS_DARK_BLUE, fg=ETCS_GREY)
        self.a2_lbl.pack()
        self.a3_canvas = tk.Canvas(area_a, width=44, height=168, bg=ETCS_DARK_BLUE, highlightthickness=0)
        self.a3_canvas.pack(fill=tk.BOTH, expand=True, pady=2)
        self.a3_canvas.bind("<Configure>", lambda _e: self._draw_distance_bar(self._last_tel))
        self.a4_lbl = tk.Label(area_a, text="--", font=(MONO_FONT, 10, "bold"), bg=ETCS_DARK_BLUE, fg=ETCS_YELLOW)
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

        # Area C (7 flat supervision cells)
        area_c = tk.Frame(left_col, bg=ETCS_BLACK)
        area_c.grid(row=1, column=0, sticky="nsew", pady=(0, 1))
        self.c_cells: dict[str, tk.Label] = {}
        c_defs = [
            ("l2", "L2", ETCS_GREY),
            ("ato", "ATO", "#38bdf8"),
            ("aws", "AWS", ETCS_DARK_GREY),
            ("door", "DOOR", "#4ade80"),
            ("plat", "PLAT", ETCS_DARK_GREY),
            ("stop", "STOP", ETCS_DARK_GREY),
            ("notch", "N", ETCS_GREY),
        ]
        for idx, (key, txt, fg) in enumerate(c_defs):
            area_c.columnconfigure(idx, weight=1, uniform="etcs_c")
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

        # Area E (Monitoring icon + 3-line message box)
        area_e = tk.Frame(left_col, bg=ETCS_BLACK)
        area_e.grid(row=2, column=0, sticky="nsew")
        area_e.columnconfigure(0, weight=18, uniform="ae")
        area_e.columnconfigure(1, weight=82, uniform="ae")
        area_e.rowconfigure(0, weight=1)

        e1 = self._cell(area_e)
        e1.grid(row=0, column=0, sticky="nsew", padx=(0, 1))
        self.e1_dot = tk.Canvas(e1, width=22, height=22, bg=ETCS_DARK_BLUE, highlightthickness=0)
        self.e1_dot.pack(pady=(12, 2))
        self._e1_oval = self.e1_dot.create_oval(4, 4, 18, 18, fill="#34d399", outline="")
        tk.Label(e1, text="MON", font=(MONO_FONT, 8, "bold"), bg=ETCS_DARK_BLUE, fg=ETCS_GREY).pack()

        e_msg = self._cell(area_e)
        e_msg.grid(row=0, column=1, sticky="nsew", padx=(0, 1))
        self.e_lines: list[tk.Label] = []
        for i, fg in enumerate((ETCS_WHITE, ETCS_MEDIUM_GREY, ETCS_DARK_GREY)):
            lbl = tk.Label(
                e_msg,
                text="",
                font=(MONO_FONT, 8, "bold" if i == 0 else "normal"),
                bg=ETCS_DARK_BLUE,
                fg=fg,
                anchor="w",
                padx=6,
            )
            lbl.pack(fill=tk.X, expand=True)
            self.e_lines.append(lbl)

        # ---- MIDDLE COLUMN (Area D Planning Area + Area G Timetable/Telemetry) ----
        mid_col = tk.Frame(self, bg=ETCS_BLACK)
        mid_col.grid(row=0, column=1, sticky="nsew")
        mid_col.columnconfigure(0, weight=1)
        mid_col.rowconfigure(0, weight=75)
        mid_col.rowconfigure(1, weight=25)

        area_d = self._cell(mid_col)
        area_d.grid(row=0, column=0, sticky="nsew", padx=(0, 1), pady=(0, 1))
        d_hdr = tk.Frame(area_d, bg=ETCS_DARK_BLUE)
        d_hdr.pack(fill=tk.X, padx=6, pady=(4, 2))
        tk.Label(d_hdr, text="PLANNING AREA", font=(MONO_FONT, 8, "bold"), bg=ETCS_DARK_BLUE, fg=ETCS_GREY).pack(side=tk.LEFT)
        self.d_next_lbl = tk.Label(d_hdr, text="NEXT --", font=(MONO_FONT, 8, "bold"), bg=ETCS_DARK_BLUE, fg=ETCS_YELLOW)
        self.d_next_lbl.pack(side=tk.RIGHT)

        self.plan_canvas = tk.Canvas(area_d, width=210, height=205, bg="#04162c", highlightthickness=0)
        self.plan_canvas.pack(fill=tk.BOTH, expand=True, padx=6, pady=2)
        self.plan_canvas.bind("<Configure>", lambda _e: self._draw_planning_area(self._last_tel))

        # Dual ATO START GoA2 bar inside bottom of Area D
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
            bg="#071f17",
            fg="#4b7a62",
            activebackground="#15803d",
            activeforeground="#ffffff",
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
            bg="#071f17",
            fg="#4b7a62",
            activebackground="#15803d",
            activeforeground="#ffffff",
            relief=tk.RAISED,
            bd=2,
            pady=3,
            command=self.actions.trigger_ato_start,
        )
        self.ato_start_r.grid(row=0, column=1, sticky="ew", padx=(3, 0))

        # Area G (Depart / Clock / Accel / Handle)
        area_g = tk.Frame(mid_col, bg=ETCS_BLACK)
        area_g.grid(row=1, column=0, sticky="nsew")
        area_g.columnconfigure(0, weight=1, uniform="ag")
        area_g.columnconfigure(1, weight=1, uniform="ag")
        area_g.rowconfigure(0, weight=1)

        g1 = self._cell(area_g)
        g1.grid(row=0, column=0, sticky="nsew", padx=(0, 1))
        tk.Label(g1, text="DEPART / UK TIME", font=(MONO_FONT, 7), bg=ETCS_DARK_BLUE, fg=ETCS_MEDIUM_GREY).pack(anchor="w", padx=6, pady=(6, 0))
        self.g_time_lbl = tk.Label(g1, text="--:--  --:--:--", font=(MONO_FONT, 9, "bold"), bg=ETCS_DARK_BLUE, fg=ETCS_YELLOW)
        self.g_time_lbl.pack(anchor="w", padx=6)
        self.g_accel_lbl = tk.Label(g1, text="a: +0.00 m/s²", font=(MONO_FONT, 8), bg=ETCS_DARK_BLUE, fg=ETCS_GREY)
        self.g_accel_lbl.pack(anchor="w", padx=6)

        g2 = self._cell(area_g)
        g2.grid(row=0, column=1, sticky="nsew", padx=(0, 1))
        tk.Label(g2, text="HANDLE / REGIME", font=(MONO_FONT, 7), bg=ETCS_DARK_BLUE, fg=ETCS_MEDIUM_GREY).pack(anchor="e", padx=6, pady=(6, 0))
        self.g_hdl_lbl = tk.Label(g2, text="--", font=(MONO_FONT, 10, "bold"), bg=ETCS_DARK_BLUE, fg=ETCS_WHITE)
        self.g_hdl_lbl.pack(anchor="e", padx=6)
        self.g_reg_lbl = tk.Label(g2, text="COAST", font=(MONO_FONT, 8, "bold"), bg=ETCS_DARK_BLUE, fg="#38bdf8")
        self.g_reg_lbl.pack(anchor="e", padx=6)

        # ---- RIGHT COLUMN: Area F Vertical Soft-Key Strip ----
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
                activebackground="#10294a",
                activeforeground=ETCS_WHITE,
                relief=tk.RAISED,
                bd=2,
                command=cmd,
            )
            btn.grid(row=row_i, column=0, sticky="nsew", pady=(0, 1))
            self.f_btns[k] = btn

    def _render_static_csg_dial(self, size: int) -> None:
        """Pre-render 2x supersampled anti-aliased ETCS CSG ticks with Pillow."""
        scale = 2
        w = h = size * scale
        img = Image.new("RGB", (w, h), ETCS_DARK_BLUE)
        draw = ImageDraw.Draw(img)
        cx = cy = w / 2.0
        r_ring = size * 0.39 * scale
        bbox = [cx - r_ring, cy - r_ring, cx + r_ring, cy + r_ring]
        draw.arc(bbox, start=126, end=414, fill="#223650", width=int(10 * scale))

        for v in range(0, int(MAX_MPH) + 1, 5):
            deg = _mph_to_deg(v)
            major = (v % 25 == 0)
            med = (v % 10 == 0)
            r_out = size * 0.355 * scale
            r_in = size * (0.29 if major else (0.315 if med else 0.33)) * scale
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
        # Major dial numbers
        for v in range(0, int(MAX_MPH) + 1, 25):
            deg = _mph_to_deg(v)
            tx, ty = _polar(cx, cy, size * 0.24, deg)
            c.create_text(tx, ty, text=str(v), fill=ETCS_WHITE, font=(MONO_FONT, 9, "bold"))

        sup = etcs_supervision_state(tel)
        hub_bg, hub_fg, a1_bg = etcs_supervision_colors(sup)

        eff_lim = tel.effective_limit_mph
        tgt_spd = tel.target_speed_mph
        v_env = _finite(tel.v_env_mph)
        v_ref = _finite(tel.v_ref_mph)
        now_spd = _finite(tel.now_speed_mph)
        x0, y0, x1, y1 = cx - r_ring, cy - r_ring, cx + r_ring, cy + r_ring

        if eff_lim is not None:
            perm_deg = _mph_to_deg(eff_lim)
            tgt_deg = _mph_to_deg(tgt_spd if tgt_spd is not None else eff_lim)
            if tgt_deg > -144.0:
                s, e = _tk_arc_angles(-144.0, tgt_deg)
                c.create_arc(x0, y0, x1, y1, start=s, extent=e, style=tk.ARC, outline=ETCS_DARK_GREY, width=9)
            if perm_deg > tgt_deg:
                s, e = _tk_arc_angles(tgt_deg, perm_deg)
                ring_clr = ETCS_YELLOW if (tgt_spd is not None and tgt_spd < eff_lim) else ETCS_GREY
                c.create_arc(x0, y0, x1, y1, start=s, extent=e, style=tk.ARC, outline=ring_clr, width=9)

            # Braking envelope warning arc
            if v_env is not None and v_env < eff_lim:
                env_deg = _mph_to_deg(v_env)
                s, e = _tk_arc_angles(env_deg, perm_deg)
                env_clr = ETCS_RED if sup == "intervention" else ETCS_ORANGE
                c.create_arc(x0, y0, x1, y1, start=s, extent=e, style=tk.ARC, outline=env_clr, width=9)
                hx1, hy1 = _polar(cx, cy, r_ring + 4, env_deg)
                hx2, hy2 = _polar(cx, cy, r_ring - 12, env_deg)
                c.create_line(hx1, hy1, hx2, hy2, fill=env_clr, width=4)

            # Iconic inward permitted-speed hook
            px1, py1 = _polar(cx, cy, r_ring + 4, perm_deg)
            px2, py2 = _polar(cx, cy, r_ring - 13, perm_deg)
            hook_clr = ETCS_RED if sup == "intervention" else (ETCS_YELLOW if sup in ("warning", "overspeed") else ETCS_WHITE)
            c.create_line(px1, py1, px2, py2, fill=hook_clr, width=5)

        # Cyan ATO v_ref triangle
        if v_ref is not None:
            rdeg = _mph_to_deg(v_ref)
            tip = _polar(cx, cy, r_ring - 10, rdeg)
            b1 = _polar(cx, cy, r_ring + 3, rdeg - 3.8)
            b2 = _polar(cx, cy, r_ring + 3, rdeg + 3.8)
            c.create_polygon(*tip, *b1, *b2, fill="#38bdf8", outline="")

        # Speed needle + filled supervision-colored center hub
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

        # Bottom B6 (Limit), B7 (Mode), and ATO GoA tag
        by = h - 18
        c.create_rectangle(10, by - 12, 58, by + 12, fill=ETCS_DARK_BLUE, outline=ETCS_DARK_GREY)
        c.create_text(34, by, text=str(eff_lim) if eff_lim is not None else "--", fill=ETCS_YELLOW, font=(MONO_FONT, 10, "bold"))
        c.create_rectangle(w - 58, by - 12, w - 10, by + 12, fill=ETCS_DARK_BLUE, outline=ETCS_DARK_GREY)
        mode_sym = "SB" if tel.regime == "hold" else ("FS" if tel.auto_drive else "OS")
        c.create_text(w - 34, by, text=mode_sym, fill=ETCS_GREY, font=(MONO_FONT, 10, "bold"))
        c.create_text(cx, by, text=f"ATO · {tel.goa_mode.value}", fill="#38bdf8", font=(MONO_FONT, 9, "bold"))

        # Update Area A1 square color
        self.a1_lbl.config(bg=a1_bg, fg=ETCS_WHITE if a1_bg == ETCS_RED else (ETCS_BLACK if a1_bg != ETCS_DARK_BLUE else ETCS_DARK_BLUE))

    def _draw_distance_bar(self, tel: CabTelemetry) -> None:
        if not self.winfo_exists():
            return
        c = self.a3_canvas
        c.delete("all")
        w = max(40, c.winfo_width() if c.winfo_width() > 10 else 44)
        h = max(120, c.winfo_height() if c.winfo_height() > 10 else 168)
        bx0, bx1 = w - 14, w - 4
        y_top, y_bot = 6, h - 6
        c.create_rectangle(bx0, y_top, bx1, y_bot, fill=ETCS_DARK_BLUE, outline=ETCS_DARK_GREY)

        for lbl_m in (1000, 500, 200, 100, 0):
            ratio = log_distance_ratio(lbl_m, 1000.0) if lbl_m > 0 else 0.0
            yy = y_bot - ratio * (y_bot - y_top)
            c.create_text(bx0 - 3, yy, text=str(lbl_m), anchor="e", fill=ETCS_MEDIUM_GREY, font=(MONO_FONT, 7))
            c.create_line(bx0, yy, bx1, yy, fill=ETCS_DARK_GREY)

        tgt_dist = _finite(tel.target_dist_m)
        ratio = log_distance_ratio(tgt_dist, 1000.0)
        if ratio > 0.0:
            fill_y = y_bot - ratio * (y_bot - y_top)
            sup = etcs_supervision_state(tel)
            clr = ETCS_RED if sup == "intervention" else (ETCS_YELLOW if _finite(tel.v_env_mph) is not None else ETCS_GREY)
            c.create_rectangle(bx0 + 1, fill_y, bx1 - 1, y_bot - 1, fill=clr, outline="")

        self.a2_lbl.config(text=f"{int(round(tgt_dist))}" if tgt_dist is not None else "--")
        tgt = tel.target_speed_mph
        self.a4_lbl.config(text=str(tgt) if tgt is not None else "--")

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

        # Distance scale & guide lines
        c.create_line(x_scale, y_top, x_scale, y_bot, fill=ETCS_DARK_GREY)
        c.create_line(x_trk_end, y_top, x_trk_end, y_bot, fill="#1c3557")
        for m in (2000, 1000, 500, 250, 0):
            r = log_distance_ratio(m, 2000.0) if m > 0 else 0.0
            yy = y_bot - r * (y_bot - y_top)
            c.create_text(x_scale - 4, yy, text=str(m), anchor="e", fill=ETCS_MEDIUM_GREY, font=(MONO_FONT, 7))
            c.create_line(x_scale, yy, w - 4, yy, fill="#102540")

        # Train zero line
        c.create_line(x_scale, y_bot, x_trk_end, y_bot, fill=ETCS_GREY, width=3)

        # PASP speed profile block
        pasp_w = max(20, w - x_trk_end - 8)
        lim = tel.effective_limit_mph or 0
        tgt = tel.target_speed_mph if tel.target_speed_mph is not None else lim
        lim_w = max(12.0, (min(MAX_MPH, lim) / MAX_MPH) * pasp_w) if lim > 0 else 0.0

        tgt_dist = _finite(tel.target_dist_m)
        dist_r = log_distance_ratio(tgt_dist, 2000.0)
        y_mark = y_bot - dist_r * (y_bot - y_top)

        if lim_w > 0:
            if tgt < lim and tgt_dist is not None:
                if (y_bot - y_mark) > 1.0:
                    c.create_rectangle(x_trk_end + 2, y_mark, x_trk_end + 2 + lim_w, y_bot, fill=ETCS_PASP_LIGHT, outline=ETCS_GREY)
                if (y_mark - y_top) > 1.0:
                    tgt_w = max(6.0, (min(MAX_MPH, tgt) / MAX_MPH) * pasp_w)
                    c.create_rectangle(x_trk_end + 2, y_top, x_trk_end + 2 + tgt_w, y_mark, fill=ETCS_PASP_DARK, outline=ETCS_YELLOW)
                c.create_text(x_trk_end + 8, y_top + 10, text=str(tgt), anchor="w", fill=ETCS_YELLOW, font=(MONO_FONT, 8, "bold"))
            else:
                c.create_rectangle(x_trk_end + 2, y_top, x_trk_end + 2 + lim_w, y_bot, fill=ETCS_PASP_LIGHT, outline=ETCS_GREY)
            c.create_text(x_trk_end + 8, y_bot - 10, text=str(lim), anchor="w", fill=ETCS_WHITE, font=(MONO_FONT, 8, "bold"))

        # Track condition / Signal / Stop mark marker
        if tel.signal_aspect == "RED":
            m_txt, m_bg, m_fg = "EOA RED", "#7f1d1d", "#fee2e2"
        elif tel.signal_aspect == "SHUNT":
            m_txt, m_bg, m_fg = "SHUNT", "#164e63", "#cffafe"
        elif tel.stop_mark:
            m_txt, m_bg, m_fg = "STOP MK", "#7c2d12", "#ffedd5"
        elif tel.signal_aspect in ("Y", "YY"):
            m_txt, m_bg, m_fg = f"SIG {tel.signal_aspect}", "#713f12", "#fef9c3"
        elif tel.signal_aspect == "GREEN":
            m_txt, m_bg, m_fg = "SIG G", "#064e3b", "#ecfdf5"
        else:
            m_txt, m_bg, m_fg = "TRACK", "#1e293b", "#cbd5e1"

        my = max(y_top + 10, min(y_bot - 12, y_mark))
        c.create_rectangle(x_scale + 4, my - 9, x_trk_end - 4, my + 9, fill=m_bg, outline=m_fg)
        c.create_text((x_scale + x_trk_end) / 2.0, my, text=m_txt, fill=m_fg, font=(MONO_FONT, 7, "bold"))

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
            bg = "#22c55e" if self._pulse_phase else "#15803d"
            for btn in (self.ato_start_l, self.ato_start_r):
                btn.config(bg=bg, fg="#ffffff", cursor="hand2")
            self.ato_hint_lbl.config(text=f"READY — PRESS / {tel.ato_start_hotkey}", fg="#4ade80")
        else:
            for btn in (self.ato_start_l, self.ato_start_r):
                btn.config(bg="#071f17", fg="#4b7a62", cursor="arrow")
            self.ato_hint_lbl.config(text=goa_standby_hint(tel), fg=ETCS_MEDIUM_GREY)

        if tel.aws_trig:
            self.c_cells["aws"].config(
                bg=ETCS_YELLOW if self._pulse_phase else "#78350f",
                fg=ETCS_BLACK if self._pulse_phase else ETCS_YELLOW,
            )
        elif tel.aws_caution:
            self.c_cells["aws"].config(bg=ETCS_YELLOW, fg=ETCS_BLACK)
        else:
            self.c_cells["aws"].config(bg=ETCS_DARK_BLUE, fg=ETCS_DARK_GREY)

    def update_telemetry(self, tel: CabTelemetry) -> None:
        """Render the latest telemetry snapshot onto the ETCS DMI widgets."""
        self._last_tel = tel
        if not self.winfo_exists():
            return
        self._draw_csg(tel)
        self._draw_distance_bar(tel)
        self._draw_planning_area(tel)

        # Area C cells
        self.c_cells["ato"].config(fg="#38bdf8" if tel.auto_drive else ETCS_DARK_GREY)
        self.c_cells["door"].config(fg="#4ade80" if tel.doors_closed else "#38bdf8")
        self.c_cells["plat"].config(fg="#38bdf8" if tel.at_plat else ETCS_DARK_GREY)
        self.c_cells["stop"].config(fg=ETCS_ORANGE if tel.stop_mark else ETCS_DARK_GREY)
        self.c_cells["notch"].config(
            text=tel.handle_label[:5] if tel.handle_label else "--",
            bg=ETCS_RED if tel.handle_label == "EB" else ETCS_DARK_BLUE,
            fg="#ffffff" if tel.handle_label == "EB" else ETCS_WHITE,
        )

        # Area D next stop
        arr_mi = _finite(tel.arr_mi)
        if tel.at_plat:
            self.d_next_lbl.config(text="AT PLATFORM")
        elif arr_mi is not None:
            self.d_next_lbl.config(text=f"NEXT {arr_mi:.2f} mi")
        else:
            self.d_next_lbl.config(text="NEXT --")

        # Area E monitoring dot & messages
        self.e1_dot.itemconfig(self._e1_oval, fill="#34d399" if tel.monitoring else "#f59e0b")
        logs = tel.recent_logs[-3:]
        padded = list(reversed(logs)) + [""] * (3 - len(logs))
        for lbl, line in zip(self.e_lines, padded):
            lbl.config(text=_compact_dmi_log(line))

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
            fg=ETCS_RED if tel.regime == "eb" else "#38bdf8",
        )

        # Area F soft-keys
        self.f_btns["ato"].config(
            text="ATO\nON" if tel.auto_drive else "ATO\nOFF",
            fg="#4ade80" if tel.auto_drive else ETCS_GREY,
        )
        self.f_btns["mon"].config(
            text="MON\nRUN" if tel.monitoring else "MON\nPAUSE",
            fg="#38bdf8" if tel.monitoring else ETCS_ORANGE,
        )
        self.f_btns["thr"].config(
            text="ADV\nTHROT" if tel.throttle_mode == "advanced" else "ARC\nTHROT",
            fg="#c084fc" if tel.throttle_mode == "advanced" else ETCS_GREY,
        )

        self._apply_pulse_styles(tel)
        self._schedule_pulse()
