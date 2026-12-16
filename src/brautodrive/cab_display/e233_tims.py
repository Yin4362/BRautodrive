"""JR East E233 Glass Cockpit (計器モニタ) + TIMS Tkinter panel (JRETS / E233-3000 style)."""

from __future__ import annotations

import math
import sys
import tkinter as tk
from typing import Optional

from PIL import Image, ImageDraw, ImageTk

from .telemetry import (
    CabActions,
    CabTelemetry,
    GoAMode,
    e233_bc_kpa,
    e233_low_bc_standstill_warning,
    etcs_supervision_state,
    goa_standby_hint,
    log_distance_ratio,
)

UI_FONT = "Microsoft JhengHei" if sys.platform == "win32" else "Noto Sans CJK TC"
MONO_FONT = "Consolas" if sys.platform == "win32" else "DejaVu Sans Mono"
MAX_MPH = 125.0

BG_BEZEL = "#141619"
BG_SCREEN = "#2b2f34"
BG_SUB = "#22262b"
BG_CARD = "#4e545b"
BG_LAMP_OFF = "#1d2024"
FG_MUTED = "#9ca3af"
FG_LIGHT = "#e5e7eb"


def _finite(val: Optional[float]) -> Optional[float]:
    if val is None:
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def _polar(cx: float, cy: float, r: float, deg: float) -> tuple[float, float]:
    rad = math.radians(deg - 90.0)
    return cx + r * math.cos(rad), cy + r * math.sin(rad)


def _e233_mph_to_deg(mph: float) -> float:
    clamped = max(0.0, min(MAX_MPH, float(mph)))
    return -135.0 + (clamped / MAX_MPH) * 245.0


def _tk_arc_angles(start_deg: float, end_deg: float) -> tuple[float, float]:
    return 90.0 - end_deg, max(0.0, end_deg - start_deg)


def _vertical_text(s: str) -> str:
    return "\n".join(list(s))


class E233TIMSPanel(tk.Frame):
    """Matte charcoal-grey JR East E233 Monitor 1 (計器) + Monitor 2 (TIMS)."""

    def __init__(self, master: tk.Misc, actions: CabActions, **kwargs) -> None:
        super().__init__(master, bg=BG_BEZEL, padx=6, pady=6, **kwargs)
        self.actions = actions
        self._last_tel: CabTelemetry = CabTelemetry()
        self._pulse_phase: bool = False
        self._pulse_after_id: Optional[str] = None
        self._dial_photo: Optional[ImageTk.PhotoImage] = None
        self._dial_size: int = 200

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

    def _build_layout(self) -> None:
        self.columnconfigure(0, weight=1, uniform="e233_mon")
        self.columnconfigure(1, weight=1, uniform="e233_mon")
        self.rowconfigure(0, weight=1)

        # ================= MONITOR 1: 計器モニタ (Left) =================
        mon1 = tk.Frame(self, bg=BG_SCREEN, bd=2, relief=tk.SUNKEN, padx=6, pady=6)
        mon1.grid(row=0, column=0, sticky="nsew", padx=(0, 4))
        mon1.columnconfigure(0, weight=1)
        mon1.rowconfigure(1, weight=1)

        # Top row: Mini lamps + 2 half-moon dials (left) | Vertical security lamps (right)
        top1 = tk.Frame(mon1, bg=BG_SCREEN)
        top1.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        top1.columnconfigure(0, weight=42, uniform="m1t")
        top1.columnconfigure(1, weight=58, uniform="m1t")

        tl = tk.Frame(top1, bg=BG_SCREEN)
        tl.grid(row=0, column=0, sticky="nsew", padx=(0, 4))
        mini_row = tk.Frame(tl, bg=BG_SCREEN)
        mini_row.pack(fill=tk.X, pady=(0, 4))
        for i in range(3):
            mini_row.columnconfigure(i, weight=1, uniform="ml")
        self.lamp_door = tk.Label(mini_row, text="戸閉", font=(UI_FONT, 8, "bold"), bg="#86efac", fg="#052e16", bd=1, relief=tk.SOLID)
        self.lamp_door.grid(row=0, column=0, sticky="ew", padx=1)
        self.lamp_ato = tk.Label(mini_row, text="ATO", font=(MONO_FONT, 8, "bold"), bg="#38bdf8", fg="#082f49", bd=1, relief=tk.SOLID)
        self.lamp_ato.grid(row=0, column=1, sticky="ew", padx=1)
        self.lamp_teisoku = tk.Label(mini_row, text="定速", font=(UI_FONT, 8, "bold"), bg="#3f454d", fg=FG_MUTED, bd=1, relief=tk.SOLID)
        self.lamp_teisoku.grid(row=0, column=2, sticky="ew", padx=1)

        self.mini_canvas = tk.Canvas(tl, width=148, height=54, bg=BG_SUB, highlightthickness=1, highlightbackground="#3d434a")
        self.mini_canvas.pack(fill=tk.BOTH, expand=True)
        self.mini_canvas.bind("<Configure>", lambda _e: self._draw_mini_dials(self._last_tel))

        # 7 Vertical-text security lamps
        tr = tk.Frame(top1, bg=BG_SCREEN)
        tr.grid(row=0, column=1, sticky="nsew")
        v_defs = [
            ("ato", "ATO"),
            ("pat", "パタ接近"),
            ("b_act", "ブレ動作"),
            ("b_rel", "ブレ開放"),
            ("plat", "定位置"),
            ("mark", "停目"),
            ("aws", "AWS"),
        ]
        self.vlamps: dict[str, tk.Label] = {}
        for idx, (k, txt) in enumerate(v_defs):
            tr.columnconfigure(idx, weight=1, uniform="vl")
            lbl = tk.Label(
                tr,
                text=_vertical_text(txt),
                font=(UI_FONT, 7, "bold"),
                bg=BG_LAMP_OFF,
                fg="#6b7280",
                bd=1,
                relief=tk.SOLID,
                justify=tk.CENTER,
            )
            lbl.grid(row=0, column=idx, sticky="nsew", padx=1)
            self.vlamps[k] = lbl
        tr.rowconfigure(0, weight=1)

        # Bottom row: Vertical BC/MR bars (left) + Flat Matte Speedometer (right)
        bot1 = tk.Frame(mon1, bg=BG_SCREEN)
        bot1.grid(row=1, column=0, sticky="nsew")
        bot1.columnconfigure(0, weight=42, uniform="m1b")
        bot1.columnconfigure(1, weight=58, uniform="m1b")
        bot1.rowconfigure(0, weight=1)

        bc_col = tk.Frame(bot1, bg=BG_SCREEN)
        bc_col.grid(row=0, column=0, sticky="nsew", padx=(0, 4))
        pills = tk.Frame(bc_col, bg=BG_SCREEN)
        pills.pack(fill=tk.X, pady=(0, 4))
        for i in range(3):
            pills.columnconfigure(i, weight=1, uniform="bp")
        self.pill_eb = tk.Label(pills, text="非常", font=(UI_FONT, 8, "bold"), bg="#3a3f46", fg=FG_MUTED, bd=1, relief=tk.SOLID)
        self.pill_eb.grid(row=0, column=0, sticky="ew", padx=1)
        self.pill_hold = tk.Label(pills, text="抑速", font=(UI_FONT, 8, "bold"), bg="#3a3f46", fg=FG_MUTED, bd=1, relief=tk.SOLID)
        self.pill_hold.grid(row=0, column=1, sticky="ew", padx=1)
        self.pill_notch = tk.Label(pills, text="N", font=(MONO_FONT, 8, "bold"), bg="#1c2024", fg=FG_LIGHT, bd=1, relief=tk.SOLID)
        self.pill_notch.grid(row=0, column=2, sticky="ew", padx=1)

        self.bc_canvas = tk.Canvas(bc_col, width=148, height=160, bg=BG_SCREEN, highlightthickness=0)
        self.bc_canvas.pack(fill=tk.BOTH, expand=True)
        self.bc_canvas.bind("<Configure>", lambda _e: self._draw_bc_mr_bars(self._last_tel))

        bc_foot = tk.Frame(bc_col, bg=BG_SCREEN)
        bc_foot.pack(fill=tk.X)
        self.bc_warn_lbl = tk.Label(bc_foot, text="BC 0", font=(MONO_FONT, 8, "bold"), bg="#1c2024", fg=FG_MUTED, padx=3)
        self.bc_warn_lbl.pack(side=tk.LEFT)
        self.acc_lbl = tk.Label(bc_foot, text="+0.00 m/s²", font=(MONO_FONT, 8), bg=BG_SCREEN, fg=FG_MUTED)
        self.acc_lbl.pack(side=tk.RIGHT)

        # Speedometer canvas
        self.spd_canvas = tk.Canvas(bot1, width=210, height=205, bg=BG_SCREEN, highlightthickness=0)
        self.spd_canvas.grid(row=0, column=1, sticky="nsew")
        self.spd_canvas.bind("<Configure>", lambda _e: self._draw_speedometer(self._last_tel))
        self._render_static_e233_dial(self._dial_size)

        # ================= MONITOR 2: TIMS 運転画面 (Right) =================
        mon2 = tk.Frame(self, bg=BG_SCREEN, bd=2, relief=tk.SUNKEN, padx=6, pady=6)
        mon2.grid(row=0, column=1, sticky="nsew", padx=(4, 0))
        mon2.columnconfigure(0, weight=1)

        # Top black TIMS status strip
        top_bar = tk.Frame(mon2, bg="#0e1012", highlightbackground="#3a4048", highlightthickness=1, padx=6, pady=4)
        top_bar.pack(fill=tk.X, pady=(0, 4))
        self.tims_clock_lbl = tk.Label(top_bar, text="--:--:--", font=(MONO_FONT, 9, "bold"), bg="#0e1012", fg=FG_LIGHT)
        self.tims_clock_lbl.pack(side=tk.LEFT)
        self.tims_spd_lbl = tk.Label(top_bar, text="-- mph", font=(MONO_FONT, 9), bg="#0e1012", fg="#d1d5db")
        self.tims_spd_lbl.pack(side=tk.LEFT, padx=(12, 0))
        self.tims_dist_lbl = tk.Label(top_bar, text="-- m", font=(MONO_FONT, 9, "bold"), bg="#0e1012", fg="#fde047")
        self.tims_dist_lbl.pack(side=tk.LEFT, padx=(12, 0))
        self.tims_goa_lbl = tk.Label(top_bar, text="ATO GoA3", font=(MONO_FONT, 8, "bold"), bg="#06b6d4", fg="#082f49", padx=5, pady=1)
        self.tims_goa_lbl.pack(side=tk.RIGHT)

        # Train / Signal / Depart header
        info_row = tk.Frame(mon2, bg=BG_SCREEN)
        info_row.pack(fill=tk.X, pady=(0, 4))
        self.tims_train_lbl = tk.Label(info_row, text="列車 Train", font=(UI_FONT, 8, "bold"), bg=BG_SCREEN, fg=FG_LIGHT)
        self.tims_train_lbl.pack(side=tk.LEFT)
        self.tims_sig_lbl = tk.Label(info_row, text="信号 --", font=(MONO_FONT, 8, "bold"), bg=BG_SCREEN, fg="#4ade80")
        self.tims_sig_lbl.pack(side=tk.LEFT, padx=(12, 0))
        self.tims_dep_lbl = tk.Label(info_row, text="発車 --:--", font=(MONO_FONT, 8, "bold"), bg=BG_SCREEN, fg="#38bdf8")
        self.tims_dep_lbl.pack(side=tk.RIGHT)

        # Light-grey TIMS route/station progress card
        route_card = tk.Frame(mon2, bg=BG_CARD, highlightbackground="#6b727a", highlightthickness=1, padx=8, pady=6)
        route_card.pack(fill=tk.X, pady=(0, 5))
        rc_top = tk.Frame(route_card, bg=BG_CARD)
        rc_top.pack(fill=tk.X)
        tk.Label(rc_top, text="PREV", font=(MONO_FONT, 8, "bold"), bg=BG_CARD, fg="#d1d5db").pack(side=tk.LEFT)
        self.tims_next_lbl = tk.Label(rc_top, text="NEXT STOP · --", font=(MONO_FONT, 9, "bold"), bg=BG_CARD, fg="#fde047")
        self.tims_next_lbl.pack(side=tk.LEFT, expand=True)
        self.train_data_btn = tk.Button(rc_top, text="TRAIN DATA", font=(MONO_FONT, 7, "bold"),
                                        bg=BG_SUB, fg="#fde047", relief=tk.RAISED, bd=1,
                                        command=self.actions.open_train_data or (lambda: None))
        self.train_data_btn.pack(side=tk.RIGHT, padx=(2, 4))
        tk.Label(rc_top, text="NEXT", font=(MONO_FONT, 8, "bold"), bg=BG_CARD, fg="#d1d5db").pack(side=tk.RIGHT)

        self.prog_canvas = tk.Canvas(route_card, height=22, bg=BG_CARD, highlightthickness=0)
        self.prog_canvas.pack(fill=tk.X, pady=3)
        self.prog_canvas.bind("<Configure>", lambda _e: self._draw_progress_bar(self._last_tel))

        self.tims_log_lbl = tk.Label(route_card, text="等待資料...", font=(MONO_FONT, 8), bg=BG_CARD, fg="#fef08a", anchor="w")
        self.tims_log_lbl.pack(fill=tk.X)

        # Car-by-car Door Status + Consist Silhouette + Motor Unit (Unit_Car)
        consist_box = tk.Frame(mon2, bg=BG_SUB, highlightbackground="#484e56", highlightthickness=1, padx=6, pady=5)
        consist_box.pack(fill=tk.X, pady=(0, 5))

        door_row = tk.Frame(consist_box, bg=BG_SUB)
        door_row.pack(fill=tk.X, pady=(0, 2))
        tk.Label(door_row, text="ドア", font=(UI_FONT, 7, "bold"), bg=BG_SUB, fg=FG_MUTED, width=4, anchor="w").pack(side=tk.LEFT)
        self.door_cars: list[tk.Label] = []
        for _ in range(8):
            lbl = tk.Label(door_row, text="閉", font=(UI_FONT, 7, "bold"), bg="#eab308", fg="#1c1917", bd=1, relief=tk.SOLID)
            lbl.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=1)
            self.door_cars.append(lbl)

        car_row = tk.Frame(consist_box, bg=BG_SUB)
        car_row.pack(fill=tk.X, pady=(0, 2))
        tk.Label(car_row, text="▶", font=(MONO_FONT, 8, "bold"), bg=BG_SUB, fg="#86efac", width=4).pack(side=tk.LEFT)
        for num in range(8, 0, -1):
            tk.Label(
                car_row,
                text=str(num),
                font=(MONO_FONT, 7),
                bg="#2c3138",
                fg="#d1d5db",
                bd=1,
                relief=tk.SOLID,
            ).pack(side=tk.LEFT, expand=True, fill=tk.X, padx=1)

        unit_row = tk.Frame(consist_box, bg=BG_SUB)
        unit_row.pack(fill=tk.X)
        tk.Label(unit_row, text="主回", font=(UI_FONT, 7, "bold"), bg=BG_SUB, fg=FG_MUTED, width=4, anchor="w").pack(side=tk.LEFT)
        self.unit_cars: list[tk.Frame] = []
        for idx in range(8):
            is_motor = idx in (1, 2, 5, 6)
            cell = tk.Frame(unit_row, height=7, bg="#2c3138" if is_motor else "#1c2024", bd=1 if is_motor else 0, relief=tk.SOLID)
            cell.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=1)
            if is_motor:
                self.unit_cars.append(cell)

        # GoA2 Dual ATO START row
        ato_row = tk.Frame(mon2, bg=BG_SCREEN)
        ato_row.pack(fill=tk.X, pady=(0, 5))
        ato_row.columnconfigure(0, weight=34)
        ato_row.columnconfigure(1, weight=33)
        ato_row.columnconfigure(2, weight=33)

        ato_info = tk.Frame(ato_row, bg=BG_SCREEN)
        ato_info.grid(row=0, column=0, sticky="w")
        tk.Label(ato_info, text="ATO 出発 (GoA2)", font=(UI_FONT, 8, "bold"), bg=BG_SCREEN, fg=FG_LIGHT).pack(anchor="w")
        self.ato_hint_lbl = tk.Label(ato_info, text="STANDBY", font=(MONO_FONT, 7, "bold"), bg=BG_SCREEN, fg=FG_MUTED)
        self.ato_hint_lbl.pack(anchor="w")

        self.ato_start_l = tk.Button(
            ato_row,
            text="ATO START L",
            font=(MONO_FONT, 8, "bold"),
            bg="#152b1e",
            fg="#5b8c6e",
            relief=tk.RAISED,
            bd=2,
            pady=4,
            command=self.actions.trigger_ato_start,
        )
        self.ato_start_l.grid(row=0, column=1, sticky="ew", padx=2)
        self.ato_start_r = tk.Button(
            ato_row,
            text="ATO START R",
            font=(MONO_FONT, 8, "bold"),
            bg="#152b1e",
            fg="#5b8c6e",
            relief=tk.RAISED,
            bd=2,
            pady=4,
            command=self.actions.trigger_ato_start,
        )
        self.ato_start_r.grid(row=0, column=2, sticky="ew", padx=2)

        # Bottom 6-key matte grey beveled TIMS function strip
        fbar = tk.Frame(mon2, bg=BG_SCREEN)
        fbar.pack(fill=tk.X, side=tk.BOTTOM)
        fkeys = [
            ("ato", "自動駕駛", self.actions.toggle_auto_drive),
            ("mon", "偵測中", self.actions.toggle_monitoring),
            ("thr", "街機油門", self.actions.toggle_throttle_mode),
            ("aws", "AWS/關門", self.actions.test_door_aws),
            ("set", "參數設定", self.actions.open_settings),
            ("mode", "切換ETCS", lambda: self.actions.set_display_mode("etcs")),
        ]
        self.fbtns: dict[str, tk.Button] = {}
        for idx, (k, txt, cmd) in enumerate(fkeys):
            fbar.columnconfigure(idx, weight=1, uniform="e233_fk")
            b = tk.Button(
                fbar,
                text=txt,
                font=(UI_FONT, 8, "bold"),
                bg="#5c626b",
                fg="#f3f4f6",
                activebackground="#767d87",
                activeforeground="#ffffff",
                relief=tk.RAISED,
                bd=2,
                pady=4,
                command=cmd,
            )
            b.grid(row=0, column=idx, sticky="ew", padx=1)
            self.fbtns[k] = b

    def _render_static_e233_dial(self, size: int) -> None:
        scale = 2
        w = h = size * scale
        img = Image.new("RGB", (w, h), BG_SCREEN)
        draw = ImageDraw.Draw(img)
        cx = cy = w / 2.0
        r = size * 0.44 * scale
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill="#23272c", outline="#525861", width=int(1.6 * scale))

        for v in range(0, int(MAX_MPH) + 1, 5):
            deg = _e233_mph_to_deg(v)
            major = (v % 20 == 0)
            r_out = size * 0.39 * scale
            r_in = size * (0.335 if major else 0.36) * scale
            p1 = _polar(cx, cy, r_out, deg)
            p2 = _polar(cx, cy, r_in, deg)
            draw.line([p1, p2], fill="#f3f4f6" if major else "#9ca3af", width=int((2.0 if major else 1.0) * scale))

        img = img.resize((size, size), Image.Resampling.LANCZOS)
        self._dial_photo = ImageTk.PhotoImage(img)

    def _draw_mini_dials(self, tel: CabTelemetry) -> None:
        if not self.winfo_exists():
            return
        c = self.mini_canvas
        c.delete("all")
        w = max(120, c.winfo_width() if c.winfo_width() > 20 else 148)
        h = max(46, c.winfo_height() if c.winfo_height() > 20 else 54)
        half = w / 2.0
        cy = h - 8.0
        r = min(half * 0.38, h * 0.65)

        a_hat = _finite(tel.a_hat_mps2) or 0.0
        h_pos = _finite(tel.handle_pos) or 0.0
        for idx, (val_deg, label) in enumerate((
            (max(-75.0, min(75.0, (a_hat / 1.2) * 75.0)), "m/s²"),
            (max(-75.0, min(75.0, h_pos * 75.0)), tel.handle_label[:4]),
        )):
            cx = half * (0.5 + idx)
            c.create_arc(cx - r, cy - r, cx + r, cy + r, start=0, extent=180, style=tk.ARC, outline="#9ca3af", width=2)
            nx, ny = _polar(cx, cy, r - 2, val_deg)
            c.create_line(cx, cy, nx, ny, fill="#ffffff", width=2)
            c.create_oval(cx - 2.5, cy - 2.5, cx + 2.5, cy + 2.5, fill="#d1d5db", outline="")
            c.create_text(cx, cy - r * 0.42, text=label, fill="#d1d5db", font=(MONO_FONT, 7, "bold"))

    def _draw_bc_mr_bars(self, tel: CabTelemetry) -> None:
        if not self.winfo_exists():
            return
        c = self.bc_canvas
        c.delete("all")
        w = max(120, c.winfo_width() if c.winfo_width() > 20 else 148)
        h = max(130, c.winfo_height() if c.winfo_height() > 20 else 160)
        y_top, y_bot = 18, h - 8
        bar_h = max(40, y_bot - y_top)

        half_w = w / 2.0
        bar_w = max(14, min(22, int(w * 0.14)))
        bc_x0 = 6
        bc_x1 = bc_x0 + bar_w
        mr_x0 = max(int(half_w) + 2, bc_x1 + 28)
        mr_x1 = min(w - 28, mr_x0 + bar_w)
        if mr_x1 <= mr_x0 + 8:
            bar_w = max(10, int((w - 60) / 2))
            bc_x0 = 4
            bc_x1 = bc_x0 + bar_w
            mr_x0 = int(half_w) + 2
            mr_x1 = mr_x0 + bar_w

        # BC bar (left)
        c.create_text((bc_x0 + bc_x1) / 2.0, 8, text="BC kPa", fill="#d1d5db", font=(MONO_FONT, 7, "bold"))
        c.create_rectangle(bc_x0, y_top, bc_x1, y_bot, fill="#1c2024", outline="#4b525c")
        # 200 kPa dashed line
        y_200 = y_bot - 0.25 * bar_h
        c.create_line(bc_x0, y_200, bc_x1, y_200, fill="#f59e0b", dash=(2, 2))

        is_eb = "EB" in (tel.handle_label or "").upper()
        sup = etcs_supervision_state(tel)
        bc_kpa = e233_bc_kpa(tel.handle_pos, is_eb=is_eb, red_intervention=(sup == "intervention"))
        bc_ratio = min(1.0, bc_kpa / 800.0)
        if bc_ratio > 0.0:
            fy = y_bot - bc_ratio * bar_h
            c.create_rectangle(bc_x0 + 1, fy, bc_x1 - 1, y_bot - 1, fill="#6b7280", outline="")
            c.create_line(bc_x0 + 1, fy, bc_x1 - 1, fy, fill="#ffffff", width=3)

        for kpa in (800, 600, 400, 200, 0):
            yy = y_bot - (kpa / 800.0) * bar_h
            c.create_text(bc_x1 + 3, yy, text=str(kpa), anchor="w", fill=FG_MUTED, font=(MONO_FONT, 7))

        # MR bar (right)
        c.create_text((mr_x0 + mr_x1) / 2.0, 8, text="MR kPa", fill="#d1d5db", font=(MONO_FONT, 7, "bold"))
        c.create_rectangle(mr_x0, y_top, mr_x1, y_bot, fill="#1c2024", outline="#4b525c")
        mr_fill_y = y_bot - 0.55 * bar_h
        c.create_rectangle(mr_x0 + 1, mr_fill_y, mr_x1 - 1, y_bot - 1, fill="#5c2b2b", outline="")
        mr_mark_y = y_bot - 0.44 * bar_h
        c.create_rectangle(mr_x0 + 1, mr_mark_y - 2, mr_x1 - 1, mr_mark_y + 2, fill="#ef4444", outline="")

        for kpa in (1000, 900, 800, 700):
            yy = y_bot - ((kpa - 700.0) / 300.0) * bar_h
            c.create_text(mr_x1 + 3, yy, text=str(kpa), anchor="w", fill=FG_MUTED, font=(MONO_FONT, 7))

        # BC200 warning label
        low_bc = e233_low_bc_standstill_warning(tel.now_speed_mph, bc_kpa)
        self.bc_warn_lbl.config(
            text="BC<200!" if low_bc else f"BC {bc_kpa}",
            bg="#b91c1c" if low_bc else "#1c2024",
            fg="#ffffff" if low_bc else FG_MUTED,
        )

    def _draw_speedometer(self, tel: CabTelemetry) -> None:
        if not self.winfo_exists():
            return
        c = self.spd_canvas
        c.delete("all")
        w = max(180, c.winfo_width() if c.winfo_width() > 20 else 210)
        h = max(180, c.winfo_height() if c.winfo_height() > 20 else 205)
        size = min(w, h)
        cx, cy = w / 2.0, h / 2.0

        if abs(size - self._dial_size) >= 16:
            self._dial_size = size
            self._render_static_e233_dial(size)
        if self._dial_photo is not None:
            c.create_image(cx, cy, image=self._dial_photo)

        r_arc = size * 0.415
        for v in range(0, int(MAX_MPH) + 1, 20):
            deg = _e233_mph_to_deg(v)
            tx, ty = _polar(cx, cy, size * 0.275, deg)
            c.create_text(tx, ty, text=str(v), fill=FG_LIGHT, font=(MONO_FONT, 8, "bold"))

        eff_lim = tel.effective_limit_mph
        v_env = _finite(tel.v_env_mph)
        v_ref = _finite(tel.v_ref_mph)
        now_spd = _finite(tel.now_speed_mph)
        x0, y0, x1, y1 = cx - r_arc, cy - r_arc, cx + r_arc, cy + r_arc
        if eff_lim is not None:
            s, e = _tk_arc_angles(-135.0, _e233_mph_to_deg(eff_lim))
            c.create_arc(x0, y0, x1, y1, start=s, extent=e, style=tk.ARC, outline="#4ade80", width=4)
            if v_env is not None and v_env < eff_lim:
                s2, e2 = _tk_arc_angles(_e233_mph_to_deg(v_env), _e233_mph_to_deg(eff_lim))
                c.create_arc(
                    x0, y0, x1, y1,
                    start=s2, extent=e2,
                    style=tk.ARC,
                    outline="#ef4444" if tel.signal_aspect == "RED" else "#f59e0b",
                    width=4,
                )

        if v_ref is not None:
            rdeg = _e233_mph_to_deg(v_ref)
            tip = _polar(cx, cy, r_arc - 7, rdeg)
            b1 = _polar(cx, cy, r_arc + 3, rdeg - 4.0)
            b2 = _polar(cx, cy, r_arc + 3, rdeg + 4.0)
            c.create_polygon(*tip, *b1, *b2, fill="#38bdf8", outline="")

        spd = now_spd if now_spd is not None else 0.0
        sdeg = _e233_mph_to_deg(spd)
        tip = _polar(cx, cy, size * 0.37, sdeg)
        bl = _polar(cx, cy, 3.0, sdeg - 90.0)
        br = _polar(cx, cy, 3.0, sdeg + 90.0)
        c.create_polygon(*tip, *bl, *br, fill="#f3f4f6", outline="")
        c.create_oval(cx - 5, cy - 5, cx + 5, cy + 5, fill="#d1d5db", outline="#23272c")

        # Bottom-right italic digital speed tucked in open dial gap
        sup = etcs_supervision_state(tel)
        dig_clr = "#ef4444" if sup == "intervention" else ("#fde047" if sup in ("warning", "overspeed") else "#ffffff")
        spd_txt = str(int(round(now_spd))) if now_spd is not None else "--"
        c.create_text(cx + size * 0.18, cy + size * 0.31, text=spd_txt, anchor="e", fill=dig_clr, font=(MONO_FONT, 19, "bold italic"))
        c.create_text(cx + size * 0.20, cy + size * 0.32, text="mph", anchor="w", fill="#d1d5db", font=(MONO_FONT, 8))

        ref_txt = str(int(round(v_ref))) if v_ref is not None else "--"
        lim_txt = str(eff_lim) if eff_lim is not None else "--"
        c.create_text(8, h - 8, text=f"LIM {lim_txt} · REF {ref_txt}", anchor="sw", fill="#fde047", font=(MONO_FONT, 8, "bold"))

    def _draw_progress_bar(self, tel: CabTelemetry) -> None:
        if not self.winfo_exists():
            return
        c = self.prog_canvas
        c.delete("all")
        w = max(140, c.winfo_width() if c.winfo_width() > 20 else 260)
        h = 22
        cy = h / 2.0
        c.create_line(8, cy, w - 8, cy, fill=BG_SCREEN, width=4)
        tgt_dist = _finite(tel.target_dist_m)
        ratio = 1.0 - log_distance_ratio(tgt_dist, 1000.0) if tgt_dist is not None else 0.0
        px = 8 + max(0.0, min(1.0, ratio)) * (w - 16)
        c.create_line(8, cy, px, cy, fill="#86efac", width=5)
        c.create_oval(px - 5, cy - 5, px + 5, cy + 5, fill="#86efac", outline="#14532d", width=2)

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
            bg = "#4ade80" if self._pulse_phase else "#16a34a"
            for btn in (self.ato_start_l, self.ato_start_r):
                btn.config(bg=bg, fg="#052e16", cursor="hand2")
            self.ato_hint_lbl.config(text=f"READY — PRESS / {tel.ato_start_hotkey}", fg="#4ade80")
        else:
            for btn in (self.ato_start_l, self.ato_start_r):
                btn.config(bg="#152b1e", fg="#5b8c6e", cursor="arrow")
            self.ato_hint_lbl.config(
                text=goa_standby_hint(tel),
                fg=FG_MUTED,
            )

        if tel.aws_trig:
            self.vlamps["aws"].config(
                bg="#ef4444" if self._pulse_phase else "#7f1d1d",
                fg="#ffffff",
            )
        elif tel.aws_caution:
            self.vlamps["aws"].config(bg="#eab308", fg="#111827")
        else:
            self.vlamps["aws"].config(bg=BG_LAMP_OFF, fg="#6b7280")

    def update_telemetry(self, tel: CabTelemetry) -> None:
        """Render the latest telemetry snapshot onto the E233 Glass Cockpit + TIMS."""
        self._last_tel = tel
        if not self.winfo_exists():
            return
        self._draw_mini_dials(tel)
        self._draw_bc_mr_bars(tel)
        self._draw_speedometer(tel)
        self._draw_progress_bar(tel)

        # Monitor 1 lamps
        self.lamp_door.config(
            text="戸閉" if tel.doors_closed else "戸開",
            bg="#86efac" if tel.doors_closed else "#38bdf8",
            fg="#052e16" if tel.doors_closed else "#082f49",
        )
        self.lamp_ato.config(
            bg="#38bdf8" if tel.auto_drive else "#3f454d",
            fg="#082f49" if tel.auto_drive else FG_MUTED,
        )
        is_cruise = tel.regime in ("tract", "cruise", "coast") and tel.auto_drive
        self.lamp_teisoku.config(
            bg="#86efac" if is_cruise else "#3f454d",
            fg="#052e16" if is_cruise else FG_MUTED,
        )

        h_pos = _finite(tel.handle_pos) or 0.0
        a_hat = _finite(tel.a_hat_mps2) or 0.0
        now_spd = _finite(tel.now_speed_mph)
        tgt_dist = _finite(tel.target_dist_m)
        arr_mi = _finite(tel.arr_mi)
        v_env = _finite(tel.v_env_mph)

        is_braking = h_pos < -0.02
        self.vlamps["ato"].config(bg="#86efac" if tel.auto_drive else BG_LAMP_OFF, fg="#052e16" if tel.auto_drive else "#6b7280")
        self.vlamps["pat"].config(bg="#fde047" if v_env is not None else BG_LAMP_OFF, fg="#1c1917" if v_env is not None else "#6b7280")
        self.vlamps["b_act"].config(bg="#fb923c" if is_braking else BG_LAMP_OFF, fg="#1c1917" if is_braking else "#6b7280")
        self.vlamps["b_rel"].config(bg="#86efac" if not is_braking else BG_LAMP_OFF, fg="#052e16" if not is_braking else "#6b7280")
        self.vlamps["plat"].config(bg="#38bdf8" if tel.at_plat else BG_LAMP_OFF, fg="#082f49" if tel.at_plat else "#6b7280")
        self.vlamps["mark"].config(bg="#fde047" if tel.stop_mark else BG_LAMP_OFF, fg="#1c1917" if tel.stop_mark else "#6b7280")

        is_eb = "EB" in (tel.handle_label or "").upper()
        eb_lit = is_eb or tel.regime == "eb"
        self.pill_eb.config(
            bg="#dc2626" if eb_lit else "#3a3f46",
            fg="#ffffff" if eb_lit else FG_MUTED,
        )
        self.pill_hold.config(
            bg="#eab308" if tel.regime in ("hold", "creep") else "#3a3f46",
            fg="#1c1917" if tel.regime in ("hold", "creep") else FG_MUTED,
        )
        self.pill_notch.config(
            text=tel.handle_label[:4] if tel.handle_label else "--",
            bg="#b45309" if is_braking else ("#0369a1" if h_pos > 0.02 else "#1c2024"),
            fg="#ffffff" if abs(h_pos) > 0.02 else FG_LIGHT,
        )
        self.acc_lbl.config(text=f"{a_hat:+.2f} m/s²")

        # Monitor 2 TIMS
        self.tims_clock_lbl.config(text=tel.current_hms)
        spd_txt = f"{int(round(now_spd))} mph" if now_spd is not None else "-- mph"
        self.tims_spd_lbl.config(text=spd_txt)
        self.tims_dist_lbl.config(text=f"{int(round(tgt_dist))} m" if tgt_dist is not None else "-- m")
        self.tims_goa_lbl.config(text=f"ATO {tel.goa_mode.value}")
        self.tims_train_lbl.config(text=f"列車 {tel.train_name[:14]}")
        sig_clr = "#ef4444" if tel.signal_aspect == "RED" else ("#fde047" if tel.signal_aspect in ("Y", "YY") else "#4ade80")
        self.tims_sig_lbl.config(text=f"信号 {tel.signal_aspect}", fg=sig_clr)
        self.tims_dep_lbl.config(text=f"発車 {tel.depart_hm}")

        if tel.at_plat and tel.virt_stop_m is not None:
            self.tims_next_lbl.config(text=f"PLAT {tel.plat_dist_m:.0f}m / EST {tel.virt_stop_m:.0f}m")
        elif tel.at_plat:
            self.tims_next_lbl.config(text="AT PLATFORM")
        elif arr_mi is not None:
            self.tims_next_lbl.config(text=f"NEXT STOP · {arr_mi:.2f} mi")
        else:
            self.tims_next_lbl.config(text="NEXT STOP · --")

        self.tims_log_lbl.config(text=tel.recent_logs[-1][:52] if tel.recent_logs else "待機中...")

        # Car-by-car doors & motor units
        for dc in self.door_cars:
            dc.config(
                text="閉" if tel.doors_closed else "開",
                bg="#eab308" if tel.doors_closed else "#38bdf8",
            )
        spd_pos = (now_spd or 0.0) > 0.5
        for uc in self.unit_cars:
            if h_pos > 0.02:
                uc.config(bg="#22c55e")
            elif is_braking and spd_pos:
                uc.config(bg="#06b6d4")
            else:
                uc.config(bg="#2c3138")

        # Bottom function keys
        self.fbtns["ato"].config(
            text="自動駕駛:開" if tel.auto_drive else "自動駕駛:關",
            bg="#2e854d" if tel.auto_drive else "#5c626b",
        )
        self.fbtns["mon"].config(
            text="偵測中" if tel.monitoring else "已暫停",
            bg="#5c626b" if tel.monitoring else "#b45309",
        )
        self.fbtns["thr"].config(
            text="進階油門" if tel.throttle_mode == "advanced" else "街機油門",
            bg="#6d28d9" if tel.throttle_mode == "advanced" else "#5c626b",
        )

        self._apply_pulse_styles(tel)
        self._schedule_pulse()
