"""Tkinter overlay UI and autopilot monitoring loop for BRautodrive."""

from dataclasses import replace
import logging
import queue
import re
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

logger = logging.getLogger(__name__)

from .ato import CautionSignalTracker, resolve_stop_mark_control, speed_reduction_envelope_mph
from .cab_display import (
    CabActions,
    CabDisplayWindow,
    CabTelemetry,
    E233TIMSPanel,
    ETCSDMIPanel,
    ETCSDataEntryView,
    open_train_data_dialog,
    GlobalHotkeyListener,
    GoADepartureController,
    GoAMode,
)
from .capture import create_capturer
from .config import (
    ACCEL_KEY,
    ARR_CONFIRM_READS,
    BRAKE_KEY,
    CHANGE_STREAK_MIN,
    KEY_WORKER_MAX_SEC,
    LOOP_SLEEP,
    MAX_LIMIT,
    MAX_SPD_JUMP,
    METERS_PER_MILE,
    MIN_LIMIT,
    PLAT_50_MI,
    PLAT_60_MI,
    PLAT_BRAKE_SPD,
    PLAT_CLOSE_METERS,
    PLAT_CLOSE_MI,
    PLAT_NO_ACCEL_MI,
    SIG_SAVE_INT,
    SPD_CHANGING_WINDOW,
    SPEED_CHANGE_COOLDOWN,
    SPEED_HOLD_TIME,
    SPEED_STEP_INTERVAL,
    STABLE_READS,
    STALL_READS,
    STOP_CONFIRM_READS,
    WIN_H,
    WIN_W,
    ZERO_READS,
)
from .controls import (
    SpeedLimitDebouncer,
    hold_key_until,
    in_plat_zone,
    press_key,
    press_t3,
    resolve_tier,
    round_step,
    test_door_aws,
)
from .goa4 import GoA4Controller, park_cursor
from .goa4_vision import find_guard_request_accept_button
from .hud_pipeline import (
    HudLoopState,
    default_live_flags,
    filter_speed_reading,
    is_hud_occluded,
    should_release_eb_at_standstill,
    should_send_depart_close_doors,
    should_send_remind_close_doors,
    update_distance_state,
)
from .input_backend import close_key_sender, get_key_sender, reset_shared_focusers
from .ocr import (
    classify_remind_ui,
    count_dots,
    extract_expt_time,
    get_uk_time_hms,
    grab_rgb,
    has_bright,
    has_color,
    has_shunt_signal,
    has_stop_mark,
    ocr_dist_variants,
    ocr_img,
    ocr_speed_digits,
    parse_arrsta_dist,
    parse_hm_with_half,
    parse_sec,
    parse_signal_distance,
    parse_timetable_stations,
    read_power_prompt_progress,
    read_throttle_bar,
    read_throttle_bar_state,
    read_two_handle_brake_bar,
    read_two_handle_brake_state,
    read_two_handle_power_bar,
)
from .ocr_engine import RegionOCRCache, reset_ocr_engine
from .pointer_backend import close_pointer_sender, get_pointer_sender
from .power_mode import PowerModeController, infer_power_capabilities
from .profiles import (
    GOA4_REGION_KEYS,
    TrainProfile,
    load_region_profiles,
    load_train_profiles,
    slugify_train_id,
    upsert_train_profile,
)
from .region_editor import RegionEditorWindow
from .settings import (
    AppSettings,
    DEFAULT_ATO_START_HOTKEY,
    GoA4Settings,
    MAX_FOCUS_SETTLE_MS,
    MAX_OCR_WORKERS,
    MAX_RESTORE_DELAY_MS,
    MAX_WINDOW_ALPHA,
    MIN_FOCUS_SETTLE_MS,
    MIN_OCR_WORKERS,
    MIN_RESTORE_DELAY_MS,
    MIN_WINDOW_ALPHA,
    SETTING_GROUPS,
    SETTING_SPECS,
    SPECS_BY_KEY,
    VALID_CAPTURE_BACKENDS,
    VALID_DISPLAY_MODES,
    VALID_FILTER_FALLBACKS,
    VALID_GOA4_POLICIES,
    VALID_GOA_MODES,
    VALID_INPUT_BACKENDS,
    VALID_OCR_BACKENDS,
    VALID_POINTER_BACKENDS,
    VALID_SERVICE_TYPES,
    load_app_settings,
    save_app_settings,
    validate_setting_value,
)
from .status import StatusBadge, StatusLogBuffer, StatusSnapshot, compute_status_badges
from .throttle import AdvancedThrottleController
from .train_data import TrainData

UI_FONT = "Microsoft JhengHei" if sys.platform == "win32" else "Noto Sans CJK TC"
MONO_FONT = "Consolas" if sys.platform == "win32" else "DejaVu Sans Mono"


class BRMonitorApp:
    def __init__(self, root):
        self.root = root
        root.title("British Railway 自動駕駛輔助系統")
        root.geometry(f"{WIN_W}x{WIN_H}")
        root.minsize(WIN_W, 520)
        root.resizable(True, True)
        root.configure(bg="#141820")

        self.topmost = False
        root.attributes("-topmost", False)

        self.monitoring = self.remindUI = self.door_on = self.auto_limit = True
        self.auto_drive = self.fullscreen = self.aws_trig = self.door_closed_trig = False
        self.plat_braked = self.plat_t_done = self.plat_decel = self.red_braked = self.key_busy = False
        self.limit_init_adj = self.red_stopped_hold = self.drive_just_enabled = self.door_closed_fast_start = False

        self.stop_ev = threading.Event()
        self.lock = threading.Lock()
        self.notified_hm = self.prev_spd = self.last_arr_key = None
        self.last_applied = self.cand_lim = self.cfg_target = self.last_sig_key = None
        self.saved_sig_lim = self.last_white_lim = self.last_yel_lim = None
        self._last_upcoming_lim: Optional[int] = None
        self._last_upcoming_seen_t = 0.0
        self._lim_debouncer = SpeedLimitDebouncer()
        self._last_yel_seen_t = 0.0
        self._has_depart = False
        self._is_pass_station = False
        self.door_prompt_seen = False
        self.open_doors_ready = False
        self.open_doors_trig = False
        self._open_doors_sent_t = 0.0
        self._last_open_doors_t = 0.0
        self.doors_open = False
        self.close_doors_ready = False
        self.close_doors_trig = False
        self._close_doors_sent_t = 0.0
        self._depart_t3_sent_t = 0.0
        self.signal_bell_ready = False
        self.signal_bell_trig = False
        self._signal_bell_sent_t = 0.0
        self._aws_sent_t = 0.0
        self._stop_wait_since = 0.0
        self._creep_active = False
        self._creep_pulse_start = 0.0
        self._creep_pulses = 0
        self._creep_cooldown_until = 0.0
        self._last_stop_mark_m = None
        self._last_stop_mark_t = 0.0
        self._stop_mark_nodist_since = 0.0
        self._spd_jump_cand = None
        self._spd_jump_streak = 0
        self._caution_tracker = CautionSignalTracker()
        self._aws_caution_latched = False
        self._red_clear_streak = 0
        self._hud_occluded = False
        self._last_idle_alert_key = None
        self._last_raw_spd_ok = False
        self._last_start_engines_t = 0.0
        self._last_pantograph_t = 0.0
        self._last_battery_t = 0.0
        self._power_hold_active = None
        self._power_hold_done = threading.Event()
        self._power_hold_miss_cnt = 0
        self._power_hold_last_ocr_t = 0.0
        self._gauge_in_eb = False
        self._eb_hold_done = threading.Event()
        self._eb_released_trig = False
        self._eb_released_this_stop = False
        self._last_eb_release_t = 0.0
        self._speeding_warning = False
        self._speeding_warning_until = 0.0
        self._speeding_logged = False
        self._cur_station_name = None
        self._then_station_name = None
        self._last_no_power_flag = False
        self.spd_change_dir = self.zero_streak = self.cand_cnt = self.same_spd_cnt = self.arr_streak = self.spd_change_streak = 0
        self.last_act_t = self.last_sig_save_t = self.last_spd_change_t = self.key_busy_since = 0.0
        self.read_times = {}
        self._ocr_cache = RegionOCRCache()

        # Load region & train profiles
        self.region_profiles, default_reg = load_region_profiles()
        self.region_profile = self.region_profiles[default_reg]
        self.train_profiles, default_train_id = load_train_profiles()
        self.train_profile = next(
            (t for t in self.train_profiles if t.id == default_train_id),
            self.train_profiles[0],
        )
        self.app_settings = load_app_settings()
        self.train_data = TrainData(
            self.app_settings.train_length_m,
            self.app_settings.train_coaches,
            self.app_settings.train_data_source,
            self.app_settings.train_data_label,
            self.app_settings.train_length_m is not None,
            self.app_settings.train_data_locked,
        )
        self._last_ocr_train_data: TrainData | None = None
        self.app_settings.apply_runtime_env(preserve_existing=True)
        self.display_mode = self.app_settings.display_mode
        self.window_alpha = self.app_settings.window_alpha
        self.goa_ctrl = GoADepartureController(self.app_settings.goa_mode)
        self.goa4_ctrl = GoA4Controller(self.app_settings.goa4, get_pointer_sender())
        self._last_guard_req_check_t = 0.0
        self._last_guard_req_click_t = 0.0
        self.throttle_mode = "arcade"  # "arcade" or "advanced"
        self.adv_ctrl = AdvancedThrottleController(
            self.train_profile,
            ato_params=self.app_settings.to_ato_params(),
        )
        self.power_ctrl = PowerModeController(
            infer_power_capabilities(self.train_profile.name, self.train_profile.power_modes)
        )
        self.last_adv_t = 0.0
        self._adv_worker_inflight = False
        self._adv_step_gen = 0
        self._pointer_lock = threading.Lock()
        self._hud_loop_state = HudLoopState()
        self._ui_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._ui_poll_after_id: str | None = None
        self._live_gauge_seen = False
        self._worker_threads: set[threading.Thread] = set()
        self._latest_frame = None
        self._capturer = None
        self._reopen_capturer = False
        self._loop_thread: threading.Thread | None = None
        self._region_editor = None
        self._settings_dialog = None
        self._embedded_cab_panel: tk.Frame | None = None
        self._popout_win: CabDisplayWindow | None = None
        self._alpha_save_after_id: str | None = None
        self._last_cab_push_t = 0.0
        self._last_sig_aspect = "UNKNOWN"
        self._last_target_dist_m: float | None = None
        self._last_target_hm = "--:--"
        self._last_curr_hms = "--:--:--"
        self._status_log = StatusLogBuffer(max_entries=100, dedup_window_s=5.0)
        self._rendered_badges: tuple[StatusBadge, ...] = ()
        self._badge_wrap_w = WIN_W - 64
        self._live_flags = default_live_flags()
        self._cab_actions = CabActions(
            toggle_auto_drive=self._toggle_drive,
            toggle_monitoring=self._toggle_mon,
            toggle_throttle_mode=self._toggle_throttle_mode,
            test_door_aws=self._test_btn,
            open_settings=self._open_settings_dialog,
            set_display_mode=self._set_display_mode,
            cycle_display_mode=self._cycle_display_mode,
            toggle_popout=self._toggle_popout,
            set_goa_mode=self._set_goa_mode,
            set_alpha=self._set_window_alpha,
            trigger_ato_start=self._trigger_ato_start,
            apply_train_data=self._apply_train_data,
            open_train_data=self._open_train_data_dialog,
        )

        self._build_ui()
        self._poll_ui_queue()
        self._apply_window_alpha(self.window_alpha)
        self._hotkey_listener = GlobalHotkeyListener(
            self.app_settings.ato_start_hotkey,
            on_trigger=self._on_global_ato_start_hotkey,
        )
        self._hotkey_listener.bind_tk_widget(root)
        self._hotkey_listener.start()
        root.bind("<F11>", lambda _: self._set_fs(not self.fullscreen))
        root.bind("<Escape>", lambda _: self._set_fs(False))
        # Pre-warm virtual keyboard backend so udev/KWin binds it before first input
        self._spawn_worker(get_key_sender)
        self._loop_thread = threading.Thread(target=self._loop, daemon=True)
        self._loop_thread.start()
        root.protocol("WM_DELETE_WINDOW", self._close)

    def _enqueue_ui(self, fn) -> None:
        """Queue a callback to run on the Tk main thread without off-thread root.after()."""
        if not self.stop_ev.is_set():
            self._ui_queue.put(fn)

    def _poll_ui_queue(self) -> None:
        self._ui_poll_after_id = None
        if self.stop_ev.is_set():
            return
        try:
            if not self.root.winfo_exists():
                return
        except tk.TclError:
            return
        for _ in range(64):
            try:
                fn = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            if self.stop_ev.is_set():
                return
            try:
                fn()
            except tk.TclError:
                return
            except Exception:
                logger.debug("Queued UI callback failed", exc_info=True)
        if not self.stop_ev.is_set():
            try:
                self._ui_poll_after_id = self.root.after(20, self._poll_ui_queue)
            except tk.TclError:
                pass

    def _spawn_worker(self, target, args=()) -> threading.Thread:
        """Spawn a tracked daemon worker thread so shutdown/settings reload can drain it."""
        def _runner():
            try:
                target(*args)
            except Exception:
                logger.debug("Background worker raised", exc_info=True)
            finally:
                with self.lock:
                    self._worker_threads.discard(threading.current_thread())

        t = threading.Thread(target=_runner, daemon=True)
        with self.lock:
            self._worker_threads.add(t)
        t.start()
        return t

    def _join_workers(self, timeout: float = 1.0) -> None:
        deadline = time.monotonic() + max(0.0, float(timeout))
        cur = threading.current_thread()
        with self.lock:
            threads = [t for t in self._worker_threads if t is not cur]
        for t in threads:
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                break
            if t.is_alive():
                t.join(timeout=rem)

    def _build_ui(self):
        bg, card, fg, mut = "#141820", "#1e2430", "#f1f5f9", "#94a3b8"
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(1, weight=1)

        hdr = tk.Frame(self.root, bg=bg, padx=16)
        hdr.grid(row=0, column=0, sticky="ew", pady=(10, 6))
        tk.Label(hdr, text="British Railway 自動駕駛輔助系統", font=(UI_FONT, 13, "bold"), bg=bg, fg=fg).pack(side=tk.LEFT)
        self.badge = tk.Label(hdr, text="偵測中 (AWS/關門:開)", font=(UI_FONT, 9, "bold"), bg="#166534", fg="#dcfce7", padx=8, pady=3)
        self.badge.pack(side=tk.RIGHT)

        # Cab Display Mode, Pop-Out, GoA, and Opacity controls in header
        self._popout_btn = tk.Button(
            hdr,
            text="彈出儀表",
            font=(UI_FONT, 8, "bold"),
            bg="#334155",
            fg=fg,
            relief=tk.FLAT,
            padx=7,
            pady=2,
            command=self._toggle_popout,
        )
        self._popout_btn.pack(side=tk.RIGHT, padx=(6, 8))

        self._mode_var = tk.StringVar(value=self._mode_label(self.display_mode))
        self._mode_cb = ttk.Combobox(
            hdr,
            textvariable=self._mode_var,
            values=["Classic", "ETCS DMI", "E233 TIMS"],
            state="readonly",
            width=10,
        )
        self._mode_cb.pack(side=tk.RIGHT, padx=(4, 0))
        self._mode_cb.bind("<<ComboboxSelected>>", self._on_display_mode_selected)

        self._goa_var = tk.StringVar(value=self.goa_ctrl.mode.value)
        self._goa_cb = ttk.Combobox(
            hdr,
            textvariable=self._goa_var,
            values=list(VALID_GOA_MODES),
            state="readonly",
            width=6,
        )
        self._goa_cb.pack(side=tk.RIGHT, padx=(6, 4))
        self._goa_cb.bind("<<ComboboxSelected>>", lambda _: self._set_goa_mode(self._goa_var.get()))

        self._alpha_var = tk.DoubleVar(value=round(self.window_alpha * 100))
        self._alpha_scale = tk.Scale(
            hdr,
            from_=int(MIN_WINDOW_ALPHA * 100),
            to=int(MAX_WINDOW_ALPHA * 100),
            orient=tk.HORIZONTAL,
            variable=self._alpha_var,
            showvalue=False,
            length=66,
            sliderlength=11,
            bg=bg,
            troughcolor="#1e293b",
            highlightthickness=0,
            bd=0,
            command=self._on_main_alpha_slide,
        )
        self._alpha_scale.pack(side=tk.RIGHT, padx=(2, 4))
        tk.Label(hdr, text="透明度", font=(UI_FONT, 8), bg=bg, fg=mut).pack(side=tk.RIGHT)

        self._content_host = tk.Frame(self.root, bg=bg)
        self._content_host.grid(row=1, column=0, sticky="nsew", padx=16)
        self._content_host.columnconfigure(0, weight=1)
        self._content_host.rowconfigure(0, weight=1)

        cf = tk.Frame(self._content_host, bg=card, padx=16, pady=12)
        self._classic_frame = cf
        cf.grid(row=0, column=0, sticky="nsew")
        for c in range(3):
            cf.columnconfigure(c, weight=1)

        def info_cell(col, sticky, anc, title, init, color):
            f = tk.Frame(cf, bg=card)
            f.grid(row=0, column=col, sticky=sticky, pady=(0, 8))
            tk.Label(f, text=title, font=(UI_FONT, 9), bg=card, fg=mut).pack(anchor=anc)
            v = tk.StringVar(value=init)
            row = tk.Frame(f, bg=card)
            row.pack(anchor=anc)
            tk.Label(row, textvariable=v, font=(MONO_FONT, 20, "bold"), bg=card, fg=color).pack(side=tk.LEFT)
            return v, row

        self.target_v, _ = info_cell(0, "w", "w", "出發時間 (Target)", "--:--", "#38bdf8")
        self.curr_v, _ = info_cell(1, "n", "n", "目前時間 (Current)", "--:--:--", "#facc15")
        self.spd_v, spd_row = info_cell(2, "e", "e", "限速辨識 (Speed Limit)", "--", "#facc15")

        self.lim_btn = tk.Button(spd_row, text="自動設定: 開", font=(UI_FONT, 8, "bold"), bg="#0284c7", fg="#fff", relief=tk.FLAT, padx=6, pady=2, command=self._toggle_limit)
        self.lim_btn.pack(side=tk.LEFT, padx=(6, 0))

        self.now_v = tk.StringVar(value="Now Speed: --")
        self.next_v = tk.StringVar(value="Next Stop: --")
        self.sig_v = tk.StringVar(value="Signal: --")
        for col, st, anc, var, clr in ((0, "w", "w", self.now_v, "#34d399"), (1, "n", "n", self.next_v, "#fbbf24"), (2, "e", "e", self.sig_v, "#93c5fd")):
            f = tk.Frame(cf, bg=card)
            f.grid(row=1, column=col, sticky=st, pady=(0, 6))
            tk.Label(f, textvariable=var, font=(UI_FONT, 9, "bold"), bg=card, fg=clr).pack(anchor=anc)

        # Profile & throttle mode bar
        pbar = tk.Frame(cf, bg=card)
        pbar.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(2, 6))

        self.mode_btn = tk.Button(
            pbar,
            text="油門: 街機 (Arcade)",
            font=(UI_FONT, 9, "bold"),
            bg="#334155",
            fg=fg,
            relief=tk.FLAT,
            padx=8,
            pady=3,
            command=self._toggle_throttle_mode,
        )
        self.mode_btn.pack(side=tk.LEFT)

        tk.Label(pbar, text="列車:", font=(UI_FONT, 9), bg=card, fg=mut).pack(side=tk.LEFT, padx=(10, 4))
        self.train_var = tk.StringVar(value=self.train_profile.name)
        self.train_cb = ttk.Combobox(
            pbar,
            textvariable=self.train_var,
            values=[t.name for t in self.train_profiles],
            state="readonly",
            width=15,
        )
        self.train_cb.pack(side=tk.LEFT)
        self.train_cb.bind("<<ComboboxSelected>>", self._on_train_selected)

        tk.Button(
            pbar,
            text="+ 新增列車",
            font=(UI_FONT, 8, "bold"),
            bg="#475569",
            fg="#fff",
            relief=tk.FLAT,
            padx=6,
            pady=2,
            command=self._open_add_train_dialog,
        ).pack(side=tk.LEFT, padx=(6, 0))

        self.handle_v = tk.StringVar(value="Handle: --")
        tk.Label(pbar, textvariable=self.handle_v, font=(MONO_FONT, 9, "bold"), bg=card, fg="#c084fc").pack(side=tk.LEFT, padx=(10, 0))

        tk.Button(
            pbar,
            text="編輯區域",
            font=(UI_FONT, 8, "bold"),
            bg="#475569",
            fg="#fff",
            relief=tk.FLAT,
            padx=6,
            pady=2,
            command=self._open_region_editor,
        ).pack(side=tk.RIGHT, padx=(6, 0))

        self.reg_var = tk.StringVar(value=self.region_profile.name)
        self.reg_cb = ttk.Combobox(
            pbar,
            textvariable=self.reg_var,
            values=list(self.region_profiles.keys()),
            state="readonly",
            width=14,
        )
        self.reg_cb.pack(side=tk.RIGHT)
        self.reg_cb.bind("<<ComboboxSelected>>", self._on_region_selected)
        tk.Label(pbar, text="畫面:", font=(UI_FONT, 9), bg=card, fg=mut).pack(side=tk.RIGHT, padx=(0, 4))

        ttk.Separator(cf, orient="horizontal").grid(row=3, column=0, columnspan=3, sticky="ew", pady=4)

        self.badge_bar = tk.Frame(cf, bg=card)
        self.badge_bar.grid(row=4, column=0, columnspan=3, sticky="ew", pady=(2, 4))
        self.badge_bar.bind("<Configure>", self._on_badge_bar_resize)

        self.detail_v = tk.StringVar(value="等待畫面出現 Depart...")
        tk.Label(cf, textvariable=self.detail_v, font=(UI_FONT, 10), bg=card, fg=fg, anchor="w", justify=tk.LEFT).grid(row=5, column=0, columnspan=3, sticky="ew", pady=(2, 4))

        log_hdr = tk.Frame(cf, bg=card)
        log_hdr.grid(row=6, column=0, columnspan=3, sticky="ew", pady=(2, 2))
        tk.Label(log_hdr, text="狀態紀錄 (Status Log)", font=(UI_FONT, 8, "bold"), bg=card, fg=mut).pack(side=tk.LEFT)
        tk.Button(
            log_hdr,
            text="清除",
            font=(UI_FONT, 8),
            bg="#334155",
            fg=fg,
            relief=tk.FLAT,
            padx=6,
            pady=1,
            command=self._clear_status_log,
        ).pack(side=tk.RIGHT)

        cf.rowconfigure(7, weight=1)
        log_frame = tk.Frame(cf, bg="#0f172a")
        log_frame.grid(row=7, column=0, columnspan=3, sticky="nsew")
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)

        self.status_log_text = tk.Text(
            log_frame,
            height=6,
            wrap=tk.WORD,
            bg="#0f172a",
            fg="#cbd5e1",
            font=(UI_FONT, 9),
            relief=tk.FLAT,
            padx=8,
            pady=6,
            state=tk.DISABLED,
            cursor="arrow",
        )
        self.status_log_text.grid(row=0, column=0, sticky="nsew")
        log_scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.status_log_text.yview)
        log_scroll.grid(row=0, column=1, sticky="ns")
        self.status_log_text.configure(yscrollcommand=log_scroll.set)
        self.status_log_text.tag_configure("info", foreground="#94a3b8")
        self.status_log_text.tag_configure("action", foreground="#38bdf8")
        self.status_log_text.tag_configure("warn", foreground="#fbbf24")
        self.status_log_text.tag_configure("error", foreground="#f87171")

        self._render_status_badges(compute_status_badges(self._build_status_snapshot()))
        self._log_status("尚未執行按鍵操作", level="info")

        ctrl = tk.Frame(self.root, bg=bg, padx=16)
        ctrl.grid(row=2, column=0, sticky="ew", pady=(10, 14))
        self.mon_btn = tk.Button(ctrl, text="暫停偵測", font=(UI_FONT, 10, "bold"), bg="#2563eb", fg="white", relief=tk.FLAT, padx=12, pady=6, command=self._toggle_mon)
        self.mon_btn.pack(side=tk.LEFT)
        tk.Button(ctrl, text="測試關門/AWS", font=(UI_FONT, 10, "bold"), bg="#334155", fg=fg, relief=tk.FLAT, padx=10, pady=6, command=self._test_btn).pack(side=tk.LEFT, padx=(8, 0))
        self.drv_btn = tk.Button(ctrl, text="自動駕駛: 關", font=(UI_FONT, 10, "bold"), bg="#334155", fg=fg, relief=tk.FLAT, padx=10, pady=6, command=self._toggle_drive)
        self.drv_btn.pack(side=tk.LEFT, padx=(8, 0))
        self.top_btn = tk.Button(ctrl, text="置頂: 關", font=(UI_FONT, 10, "bold"), bg="#334155", fg=fg, relief=tk.FLAT, padx=10, pady=6, command=self._toggle_top)
        self.top_btn.pack(side=tk.LEFT, padx=(8, 0))
        tk.Button(ctrl, text="參數設定", font=(UI_FONT, 10, "bold"), bg="#334155", fg=fg, relief=tk.FLAT, padx=10, pady=6, command=self._open_settings_dialog).pack(side=tk.LEFT, padx=(8, 0))
        self.train_data_btn = tk.Button(ctrl, text="列車資料: --", font=(UI_FONT, 10, "bold"), bg="#334155", fg=fg, relief=tk.FLAT, padx=10, pady=6, command=self._open_train_data_dialog)
        self.train_data_btn.pack(side=tk.LEFT, padx=(8, 0))
        self._refresh_train_data_button()
        self.fs_btn = tk.Button(ctrl, text="全螢幕", font=(UI_FONT, 10), bg="#334155", fg=fg, relief=tk.FLAT, padx=10, pady=6, command=lambda: self._set_fs(not self.fullscreen))
        self.fs_btn.pack(side=tk.RIGHT)

        if self.display_mode != "classic":
            self._mount_embedded_mode(self.display_mode)

    @staticmethod
    def _mode_label(mode: str) -> str:
        return {"classic": "Classic", "etcs": "ETCS DMI", "e233": "E233 TIMS"}.get(mode, "Classic")

    @staticmethod
    def _label_to_mode(label: str) -> str:
        return {"Classic": "classic", "ETCS DMI": "etcs", "E233 TIMS": "e233"}.get(label, "classic")

    def _auto_doors_enabled(self) -> bool:
        return bool(self.door_on and self.goa_ctrl.auto_doors_enabled)

    def _apply_window_alpha(self, alpha: float) -> None:
        clamped = max(MIN_WINDOW_ALPHA, min(MAX_WINDOW_ALPHA, float(alpha)))
        self.window_alpha = clamped
        try:
            self.root.attributes("-alpha", clamped)
        except tk.TclError:
            pass
        if self._popout_win is not None:
            try:
                if self._popout_win.winfo_exists():
                    self._popout_win.set_alpha(clamped)
            except tk.TclError:
                pass

    def _on_main_alpha_slide(self, val_str: str) -> None:
        try:
            pct = float(val_str)
        except ValueError:
            return
        self._set_window_alpha(pct / 100.0)

    def _set_window_alpha(self, alpha: float) -> None:
        clamped = max(MIN_WINDOW_ALPHA, min(MAX_WINDOW_ALPHA, float(alpha)))
        self._apply_window_alpha(clamped)
        if hasattr(self, "_alpha_var"):
            self._alpha_var.set(round(clamped * 100))
        self.app_settings.window_alpha = clamped
        if self._alpha_save_after_id is not None:
            try:
                self.root.after_cancel(self._alpha_save_after_id)
            except tk.TclError:
                pass

        def _flush_alpha_save():
            self._alpha_save_after_id = None
            if self.stop_ev.is_set():
                return
            try:
                save_app_settings(self.app_settings)
            except OSError:
                pass

        try:
            self._alpha_save_after_id = self.root.after(400, _flush_alpha_save)
        except (tk.TclError, RuntimeError):
            _flush_alpha_save()

    def _mount_embedded_mode(self, mode: str) -> None:
        if self._embedded_cab_panel is not None:
            self._embedded_cab_panel.destroy()
            self._embedded_cab_panel = None

        if mode == "classic":
            self._classic_frame.grid(row=0, column=0, sticky="nsew")
        else:
            self._classic_frame.grid_remove()
            panel_cls = ETCSDMIPanel if mode == "etcs" else E233TIMSPanel
            self._embedded_cab_panel = panel_cls(self._content_host, self._cab_actions)
            self._embedded_cab_panel.grid(row=0, column=0, sticky="nsew")
            self._embedded_cab_panel.update_telemetry(self._build_cab_telemetry())

    def _on_display_mode_selected(self, _event=None) -> None:
        self._set_display_mode(self._label_to_mode(self._mode_var.get()))

    def _set_display_mode(self, mode: str) -> None:
        norm = mode if mode in VALID_DISPLAY_MODES else "classic"
        self.display_mode = norm
        self.app_settings.display_mode = norm
        if hasattr(self, "_mode_var"):
            self._mode_var.set(self._mode_label(norm))
        self._mount_embedded_mode(norm)
        if self._popout_win is not None and norm in ("etcs", "e233"):
            try:
                if self._popout_win.winfo_exists():
                    self._popout_win.set_mode(norm)
            except tk.TclError:
                pass
        try:
            save_app_settings(self.app_settings)
        except OSError:
            pass
        self._log_status(f"已切換儀表顯示模式：{self._mode_label(norm)}", level="action")

    def _cycle_display_mode(self) -> None:
        order = ("classic", "etcs", "e233")
        nxt = order[(order.index(self.display_mode) + 1) % len(order)] if self.display_mode in order else "etcs"
        self._set_display_mode(nxt)

    def _toggle_popout(self) -> None:
        if self._popout_win is not None:
            try:
                if self._popout_win.winfo_exists():
                    self._popout_win._handle_close()
                    return
            except tk.TclError:
                pass
            self._popout_win = None

        init_mode = self.display_mode if self.display_mode in ("etcs", "e233") else "etcs"
        self._popout_win = CabDisplayWindow(
            self.root,
            self._cab_actions,
            initial_mode=init_mode,
            initial_alpha=self.window_alpha,
            initial_goa=self.goa_ctrl.mode.value,
            on_close=self._on_popout_closed,
        )
        self._hotkey_listener.bind_tk_widget(self._popout_win)
        self._popout_win.update_telemetry(self._build_cab_telemetry())
        self._popout_btn.config(text="收回儀表", bg="#0284c7", fg="#ffffff")
        self._log_status(f"已開啟獨立彈出儀表視窗（{self._mode_label(init_mode)}）", level="action")

    def _on_popout_closed(self) -> None:
        self._popout_win = None
        try:
            self._popout_btn.config(text="彈出儀表", bg="#334155", fg="#f1f5f9")
        except tk.TclError:
            pass

    def _set_goa_mode(self, mode: str) -> None:
        parsed = GoAMode.parse(mode)
        self.goa_ctrl.set_mode(parsed)
        self.app_settings.goa_mode = parsed.value
        if hasattr(self, "_goa_var"):
            self._goa_var.set(parsed.value)
        if self._popout_win is not None:
            try:
                if self._popout_win.winfo_exists():
                    self._popout_win.set_goa_mode(parsed.value)
            except tk.TclError:
                pass
        try:
            save_app_settings(self.app_settings)
        except OSError:
            pass
        if parsed == GoAMode.GOA2:
            self._log_status(
                f"已切換至 GoA2（手動開關車門，出發須按 ATO START 或 {self.app_settings.ato_start_hotkey}）",
                level="action",
            )
        elif parsed == GoAMode.GOA4:
            self._log_status("已切換至 GoA4（全自動開關車門、路線延續與自動發車）", level="action")
        else:
            self._log_status("已切換至 GoA3（自動開關車門與自動發車）", level="action")
        self._push_cab_telemetry(force=True)

    def _on_global_ato_start_hotkey(self) -> None:
        self._enqueue_ui(self._trigger_ato_start)

    def _trigger_ato_start(self) -> None:
        if not self.goa_ctrl.confirm_departure():
            return
        with self.lock:
            self.door_prompt_seen = False
            self.door_closed_fast_start = True
            for k in ("now_speed", "speed_limit", "arrsta", "signal", "distance"):
                self.read_times.pop(k, None)
        self._log_status("GoA2 ATO START 已確認，解除停車保持並出發", level="action")
        self._push_cab_telemetry(force=True)

    def _build_cab_telemetry(self) -> CabTelemetry:
        dec = self.adv_ctrl.last_decision
        flags = self._live_flags
        tp = self.train_profile
        if self.signal_bell_ready:
            door_st = "bell"
        elif self.close_doors_ready:
            door_st = "close_ready"
        elif self.doors_open:
            door_st = "open"
        elif self.open_doors_ready:
            door_st = "open_ready"
        else:
            door_st = "closed"

        use_live_hdl = self.throttle_mode == "advanced" or self._live_gauge_seen
        hdl_pos = (
            self.adv_ctrl.handle_pos
            if use_live_hdl
            else (dec.handle if dec is not None else 0.0)
        )
        hdl_lbl = self.adv_ctrl.format_handle() if use_live_hdl else "--"
        recent = tuple(e.format() for e in self._status_log.entries[-20:])

        return CabTelemetry(
            now_speed_mph=float(self.prev_spd) if self.prev_spd is not None else None,
            civil_limit_mph=self.last_white_lim,
            yellow_limit_mph=self.last_yel_lim,
            upcoming_limit_mph=self._last_upcoming_lim,
            sig_cap_mph=flags["sig_cap"],
            v_ref_mph=dec.v_ref_mph if dec is not None else None,
            v_env_mph=dec.v_env_mph if dec is not None else None,
            a_hat_mps2=dec.a_hat if dec is not None else 0.0,
            a_cmd_mps2=dec.a_cmd if dec is not None else 0.0,
            regime=dec.regime if dec is not None else "coast",
            handle_pos=float(hdl_pos),
            handle_label=hdl_lbl,
            signal_aspect=self._last_sig_aspect,
            target_dist_m=self._last_target_dist_m,
            arr_mi=flags["arr_mi"],
            at_plat=bool(flags["at_plat"]),
            stop_mark=bool(flags["stop_mark"]),
            is_pass_station=self._is_pass_station,
            doors_closed=not (self.doors_open or self.open_doors_ready or self.close_doors_ready),
            door_state=door_st,
            aws_trig=self.aws_trig,
            aws_caution=self._aws_caution_latched,
            monitoring=self.monitoring,
            auto_drive=self.auto_drive,
            auto_limit=self.auto_limit,
            throttle_mode=self.throttle_mode,
            goa_mode=self.goa_ctrl.mode,
            goa4_state=self.goa4_ctrl.state,
            ready_to_depart=self.goa_ctrl.ready_to_depart,
            ato_start_hotkey=self.app_settings.ato_start_hotkey,
            depart_hm=self._last_target_hm,
            current_hms=self._last_curr_hms,
            train_name=tp.name,
            power_notches=tp.power_notches,
            brake_notches=tp.brake_notches,
            recent_logs=recent,
            train_length_m=self.train_data.length_m,
            train_coaches=self.train_data.coaches,
            train_data_source=self.train_data.source,
            train_data_label=self.train_data.preset_label,
            train_data_validated=self.train_data.validated,
            train_data_locked=self.train_data.locked,
            ocr_length_m=self._last_ocr_train_data.length_m if self._last_ocr_train_data else None,
            ocr_coaches=self._last_ocr_train_data.coaches if self._last_ocr_train_data else None,
            plat_dist_m=dec.plat_dist_m if dec is not None else 0.0,
            virt_stop_m=dec.virt_stop_m if dec is not None else None,
            train_profile_id=tp.id,
        )

    def _refresh_train_data_button(self) -> None:
        button = getattr(self, "train_data_btn", None)
        if button is None:
            return
        data = self.train_data
        text = f"列車資料: {data.length_m}m ({data.coaches}c)" if data.length_m is not None else "列車資料: --"
        button.config(text=text)

    def _open_train_data_dialog(self) -> None:
        open_train_data_dialog(self.root, self._build_cab_telemetry(), self._apply_train_data)

    def _apply_train_data(self, train_data: TrainData) -> None:
        self.train_data = train_data
        self._refresh_train_data_button()
        self.app_settings.train_length_m = train_data.length_m
        self.app_settings.train_coaches = train_data.coaches
        self.app_settings.train_data_source = train_data.source
        self.app_settings.train_data_label = train_data.preset_label
        self.app_settings.train_data_locked = train_data.locked
        params = replace(
            self.adv_ctrl.ato.params,
            train_length_m=float(train_data.length_m) if train_data.validated and train_data.length_m else None,
            plat_clear_margin_m=self.app_settings.plat_clear_margin_m,
        )
        self.adv_ctrl.set_ato_params(params)
        save_app_settings(self.app_settings)
        self._push_cab_telemetry(force=True)

    def _apply_partial_consist_length(self, consist_length) -> None:
        self._last_ocr_train_data = TrainData(
            length_m=consist_length.length_m,
            coaches=consist_length.coaches,
            source="consist_ocr",
            preset_label="Consist OCR",
            validated=True,
        )
        if not self.train_data.locked:
            self._apply_train_data(self._last_ocr_train_data)
            self._ui(alt=f"偵測列車長度 {consist_length.length_m} m")
        self._push_cab_telemetry(force=True)

    def _push_cab_telemetry(self, force: bool = False) -> None:
        has_embedded = self._embedded_cab_panel is not None
        has_popout = self._popout_win is not None
        if not (has_embedded or has_popout):
            return
        now = time.monotonic()
        if not force and (now - self._last_cab_push_t) < 0.10:
            return
        self._last_cab_push_t = now
        tel = self._build_cab_telemetry()

        def _apply():
            if self.stop_ev.is_set():
                return
            if self._embedded_cab_panel is not None:
                try:
                    if self._embedded_cab_panel.winfo_exists():
                        self._embedded_cab_panel.update_telemetry(tel)
                except tk.TclError:
                    pass
            if self._popout_win is not None:
                try:
                    if self._popout_win.winfo_exists():
                        self._popout_win.update_telemetry(tel)
                except tk.TclError:
                    pass

        self._enqueue_ui(_apply)

    def _apply_settings(self, settings: AppSettings) -> None:
        prev = self.app_settings
        self.app_settings = settings
        settings.apply_runtime_env()
        self.adv_ctrl.set_ato_params(settings.to_ato_params())
        self.goa_ctrl.set_mode(settings.goa_mode)
        self.goa4_ctrl.update_settings(settings.goa4)
        self._apply_window_alpha(settings.window_alpha)
        if hasattr(self, "_goa_var"):
            self._goa_var.set(settings.goa_mode)
        if self._popout_win is not None:
            try:
                if self._popout_win.winfo_exists():
                    self._popout_win.set_goa_mode(settings.goa_mode)
                    if settings.display_mode in ("etcs", "e233"):
                        self._popout_win.set_mode(settings.display_mode)
            except tk.TclError:
                pass
        if hasattr(self, "_alpha_var"):
            self._alpha_var.set(round(settings.window_alpha * 100))
        if hasattr(self, "_hotkey_listener"):
            self._hotkey_listener.set_chord(settings.ato_start_hotkey)
        if settings.display_mode != self.display_mode:
            self.display_mode = settings.display_mode
            if hasattr(self, "_mode_var"):
                self._mode_var.set(self._mode_label(settings.display_mode))
            self._mount_embedded_mode(settings.display_mode)

        focus_or_target_changed = (
            prev.target_window != settings.target_window
            or prev.auto_focus != settings.auto_focus
            or prev.restore_focus != settings.restore_focus
            or prev.focus_settle_ms != settings.focus_settle_ms
            or prev.restore_delay_ms != settings.restore_delay_ms
        )
        need_key_reset = prev.input_backend != settings.input_backend or focus_or_target_changed
        need_ptr_reset = prev.pointer_backend != settings.pointer_backend or focus_or_target_changed
        if need_key_reset or need_ptr_reset:
            # Abort any active long holds and let in-flight input workers finish before
            # tearing down key/pointer backends so no held key gets orphaned.
            self._power_hold_done.set()
            self._eb_hold_done.set()
            self._join_workers(timeout=0.6)
        if need_key_reset:
            close_key_sender()
            if focus_or_target_changed:
                reset_shared_focusers()
            self._spawn_worker(get_key_sender)
        if need_ptr_reset:
            with self._pointer_lock:
                close_pointer_sender()
                if focus_or_target_changed and not need_key_reset:
                    reset_shared_focusers()
                self.goa4_ctrl.set_pointer(get_pointer_sender())
        if prev.ocr_backend != settings.ocr_backend or prev.ocr_workers != settings.ocr_workers:
            reset_ocr_engine()
        if prev.capture_backend != settings.capture_backend or prev.target_window != settings.target_window:
            if self._loop_thread is None or not self._loop_thread.is_alive():
                with self.lock:
                    self._reopen_capturer = False
                self._loop_thread = threading.Thread(target=self._loop, daemon=True)
                self._loop_thread.start()
            else:
                with self.lock:
                    self._reopen_capturer = True

        try:
            save_app_settings(settings)
            self._log_status("已套用並儲存參數設定", level="action")
        except OSError as e:
            self._log_status(f"參數已套用但儲存失敗：{e}", level="error")

    def _open_settings_dialog(self):
        if self._settings_dialog is not None:
            try:
                if self._settings_dialog.winfo_exists():
                    self._settings_dialog.lift()
                    self._settings_dialog.focus_force()
                    return
            except tk.TclError:
                pass
            self._settings_dialog = None

        dlg = tk.Toplevel(self.root)
        self._settings_dialog = dlg
        dlg.title("參數設定 (Parameters)")
        dlg.geometry("880x600")
        dlg.minsize(760, 480)
        bg, card, fg, mut = "#141820", "#1e293b", "#f1f5f9", "#94a3b8"
        dlg.configure(bg=bg)
        dlg.transient(self.root)

        style = ttk.Style(dlg)
        style.configure("Settings.TNotebook", background=bg, borderwidth=0)
        style.configure("Settings.TNotebook.Tab", padding=(8, 5), font=(UI_FONT, 9, "bold"))

        hdr = tk.Frame(dlg, bg=bg, padx=14, pady=10)
        hdr.pack(fill=tk.X)
        tk.Label(hdr, text="系統與 ATO 參數設定", font=(UI_FONT, 12, "bold"), bg=bg, fg=fg).pack(side=tk.LEFT)
        tk.Label(hdr, text="修改後點選「套用並儲存」立即生效", font=(UI_FONT, 9), bg=bg, fg=mut).pack(side=tk.RIGHT)

        nb = ttk.Notebook(dlg, style="Settings.TNotebook")
        nb.pack(fill=tk.BOTH, expand=True, padx=14, pady=(0, 8))

        tab_scroll_binders: list[tuple[tk.Canvas, tk.Frame]] = []

        def _make_scrollable_tab(title: str) -> tk.Frame:
            outer = tk.Frame(nb, bg=card)
            nb.add(outer, text=title)
            canvas = tk.Canvas(outer, bg=card, highlightthickness=0, bd=0)
            vsb = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
            canvas.configure(yscrollcommand=vsb.set)
            vsb.pack(side=tk.RIGHT, fill=tk.Y)
            canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
            inner = tk.Frame(canvas, bg=card, padx=12, pady=10)
            win_id = canvas.create_window((0, 0), window=inner, anchor="nw")

            def _on_inner_cfg(_e):
                canvas.configure(scrollregion=canvas.bbox("all"))

            def _on_canvas_cfg(e):
                canvas.itemconfigure(win_id, width=e.width)

            inner.bind("<Configure>", _on_inner_cfg)
            canvas.bind("<Configure>", _on_canvas_cfg)
            tab_scroll_binders.append((canvas, inner))
            return inner

        def _bind_tab_wheel_locally() -> None:
            for canvas, inner in tab_scroll_binders:
                def _attach(widget: tk.Misc, cv: tk.Canvas = canvas) -> None:
                    if not isinstance(widget, (tk.Spinbox, ttk.Spinbox, ttk.Combobox)):
                        widget.bind(
                            "<MouseWheel>",
                            lambda e, c=cv: c.yview_scroll(-1 if e.delta > 0 else 1, "units"),
                            add="+",
                        )
                        widget.bind("<Button-4>", lambda _e, c=cv: c.yview_scroll(-2, "units"), add="+")
                        widget.bind("<Button-5>", lambda _e, c=cv: c.yview_scroll(2, "units"), add="+")
                    for child in widget.winfo_children():
                        _attach(child)

                _attach(canvas)
                _attach(inner)

        vars_by_key: dict[str, tk.StringVar] = {}
        for grp_id, grp_title in SETTING_GROUPS:
            tab = _make_scrollable_tab(grp_title)
            tab.columnconfigure(1, weight=0)
            tab.columnconfigure(3, weight=1)

            specs = [s for s in SETTING_SPECS if s.group == grp_id]
            for row, spec in enumerate(specs):
                cur_val = getattr(self.app_settings, spec.key)
                sv = tk.StringVar(value=f"{cur_val:g}")
                vars_by_key[spec.key] = sv
                tk.Label(
                    tab,
                    text=spec.label,
                    font=(UI_FONT, 9, "bold"),
                    bg=card,
                    fg=fg,
                    anchor="w",
                ).grid(row=row, column=0, sticky="w", padx=(0, 10), pady=5)
                ent = tk.Entry(
                    tab,
                    textvariable=sv,
                    width=10,
                    font=(MONO_FONT, 9),
                    bg="#0f172a",
                    fg="#f8fafc",
                    insertbackground="#f8fafc",
                    relief=tk.FLAT,
                    justify=tk.RIGHT,
                )
                ent.grid(row=row, column=1, sticky="ew", padx=(0, 6), pady=5, ipady=3)
                tk.Label(
                    tab,
                    text=spec.unit,
                    font=(MONO_FONT, 8),
                    bg=card,
                    fg="#38bdf8",
                    width=6,
                    anchor="w",
                ).grid(row=row, column=2, sticky="w", padx=(0, 8), pady=5)
                tk.Label(
                    tab,
                    text=f"{spec.hint} [{spec.min_val:g}..{spec.max_val:g}]",
                    font=(UI_FONT, 8),
                    bg=card,
                    fg=mut,
                    anchor="w",
                ).grid(row=row, column=3, sticky="w", pady=5)

        # Display & GoA tab
        disp_tab = _make_scrollable_tab("顯示與 GoA")
        disp_mode_v = tk.StringVar(value=self.app_settings.display_mode)
        goa_mode_v = tk.StringVar(value=self.app_settings.goa_mode)
        alpha_v = tk.StringVar(value=f"{self.app_settings.window_alpha:.2f}")
        hotkey_v = tk.StringVar(value=self.app_settings.ato_start_hotkey)

        tk.Label(disp_tab, text="儀表顯示模式 (display_mode)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=0, column=0, sticky="w", padx=(0, 10), pady=6)
        ttk.Combobox(disp_tab, textvariable=disp_mode_v, values=list(VALID_DISPLAY_MODES), state="readonly", width=14).grid(row=0, column=1, sticky="w", pady=6)
        tk.Label(disp_tab, text="classic / etcs / e233", font=(UI_FONT, 8), bg=card, fg=mut).grid(row=0, column=2, sticky="w", padx=(10, 0))

        tk.Label(disp_tab, text="自動化等級 (goa_mode)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=1, column=0, sticky="w", padx=(0, 10), pady=6)
        ttk.Combobox(disp_tab, textvariable=goa_mode_v, values=list(VALID_GOA_MODES), state="readonly", width=14).grid(row=1, column=1, sticky="w", pady=6)
        tk.Label(disp_tab, text="GoA2=手動開關門+ATO START出發；GoA3=自動開關門；GoA4=自動接續路線", font=(UI_FONT, 8), bg=card, fg=mut).grid(row=1, column=2, sticky="w", padx=(10, 0))

        tk.Label(disp_tab, text="視窗透明度 (window_alpha)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=2, column=0, sticky="w", padx=(0, 10), pady=6)
        tk.Entry(disp_tab, textvariable=alpha_v, width=14, font=(MONO_FONT, 9), bg="#0f172a", fg="#f8fafc", insertbackground="#f8fafc", relief=tk.FLAT, justify=tk.RIGHT).grid(row=2, column=1, sticky="w", pady=6, ipady=3)
        tk.Label(disp_tab, text=f"範圍 [{MIN_WINDOW_ALPHA:g}..{MAX_WINDOW_ALPHA:g}]", font=(UI_FONT, 8), bg=card, fg=mut).grid(row=2, column=2, sticky="w", padx=(10, 0))

        tk.Label(disp_tab, text="ATO START 熱鍵 (ato_start_hotkey)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=3, column=0, sticky="w", padx=(0, 10), pady=6)
        tk.Entry(disp_tab, textvariable=hotkey_v, width=14, font=(MONO_FONT, 9), bg="#0f172a", fg="#f8fafc", insertbackground="#f8fafc", relief=tk.FLAT).grid(row=3, column=1, sticky="w", pady=6, ipady=3)
        tk.Label(disp_tab, text="預設 LAlt+RAlt（以 + 串接多鍵同時按下）", font=(UI_FONT, 8), bg=card, fg=mut).grid(row=3, column=2, sticky="w", padx=(10, 0))

        # Capture, Input, Focus & OCR tab
        io_tab = _make_scrollable_tab("擷取與輸入")
        io_tab.columnconfigure(1, weight=0)
        io_tab.columnconfigure(2, weight=1)
        cap_backend_v = tk.StringVar(value=self.app_settings.capture_backend)
        inp_backend_v = tk.StringVar(value=self.app_settings.input_backend)
        ptr_backend_v = tk.StringVar(value=self.app_settings.pointer_backend)
        target_win_v = tk.StringVar(value=self.app_settings.target_window)
        auto_focus_v = tk.BooleanVar(value=bool(self.app_settings.auto_focus))
        restore_focus_v = tk.BooleanVar(value=bool(self.app_settings.restore_focus))
        focus_settle_v = tk.StringVar(value=str(self.app_settings.focus_settle_ms))
        restore_delay_v = tk.StringVar(value=str(self.app_settings.restore_delay_ms))
        ocr_backend_v = tk.StringVar(value=self.app_settings.ocr_backend)
        ocr_workers_v = tk.StringVar(value=str(self.app_settings.ocr_workers))

        tk.Label(io_tab, text="畫面擷取後端 (capture_backend)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=0, column=0, sticky="w", padx=(0, 10), pady=5)
        ttk.Combobox(io_tab, textvariable=cap_backend_v, values=list(VALID_CAPTURE_BACKENDS), state="readonly", width=16).grid(row=0, column=1, sticky="w", pady=5)
        tk.Label(io_tab, text="auto=僅擷取 Roblox 視窗 (Windows) / PipeWire (Wayland)；也可選 dxgi / mss", font=(UI_FONT, 8), bg=card, fg=mut).grid(row=0, column=2, sticky="w", padx=(10, 0))

        tk.Label(io_tab, text="鍵盤輸入後端 (input_backend)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=1, column=0, sticky="w", padx=(0, 10), pady=5)
        ttk.Combobox(io_tab, textvariable=inp_backend_v, values=list(VALID_INPUT_BACKENDS), state="readonly", width=16).grid(row=1, column=1, sticky="w", pady=5)
        tk.Label(io_tab, text="vigem_x360=虛擬 Xbox 360 手把不搶焦點（需 ViGEmBus）；auto/win32_sendinput=掃描碼+自動切焦", font=(UI_FONT, 8), bg=card, fg=mut).grid(row=1, column=2, sticky="w", padx=(10, 0))

        tk.Label(io_tab, text="滑鼠指標後端 (pointer_backend)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=2, column=0, sticky="w", padx=(0, 10), pady=5)
        ttk.Combobox(io_tab, textvariable=ptr_backend_v, values=list(VALID_POINTER_BACKENDS), state="readonly", width=16).grid(row=2, column=1, sticky="w", pady=5)
        tk.Label(io_tab, text="GoA4 自動點擊使用的滑鼠後端（預設 auto）", font=(UI_FONT, 8), bg=card, fg=mut).grid(row=2, column=2, sticky="w", padx=(10, 0))

        tk.Label(io_tab, text="目標視窗名稱 (target_window)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=3, column=0, sticky="w", padx=(0, 10), pady=5)
        tk.Entry(io_tab, textvariable=target_win_v, width=18, font=(MONO_FONT, 9), bg="#0f172a", fg="#f8fafc", insertbackground="#f8fafc", relief=tk.FLAT).grid(row=3, column=1, sticky="ew", pady=5, ipady=3)
        tk.Label(io_tab, text="留空=自動偵測 Roblox/Sober；可填逗號分隔之程序/視窗名", font=(UI_FONT, 8), bg=card, fg=mut).grid(row=3, column=2, sticky="w", padx=(10, 0))

        tk.Label(io_tab, text="非焦點自動切焦 (auto_focus)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=4, column=0, sticky="w", padx=(0, 10), pady=5)
        tk.Checkbutton(
            io_tab,
            text="Roblox 在背景時自動短暫切至前景送出按鍵/點擊",
            variable=auto_focus_v,
            bg=card,
            fg=fg,
            selectcolor="#0f172a",
            activebackground=card,
            activeforeground=fg,
            font=(UI_FONT, 9),
        ).grid(row=4, column=1, columnspan=2, sticky="w", pady=5)

        tk.Label(io_tab, text="送出後恢復焦點 (restore_focus)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=5, column=0, sticky="w", padx=(0, 10), pady=5)
        tk.Checkbutton(
            io_tab,
            text="按鍵/點擊送完後自動切回原本使用中的視窗",
            variable=restore_focus_v,
            bg=card,
            fg=fg,
            selectcolor="#0f172a",
            activebackground=card,
            activeforeground=fg,
            font=(UI_FONT, 9),
        ).grid(row=5, column=1, columnspan=2, sticky="w", pady=5)

        tk.Label(io_tab, text="切焦穩定延遲 (focus_settle_ms)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=6, column=0, sticky="w", padx=(0, 10), pady=5)
        tk.Entry(io_tab, textvariable=focus_settle_v, width=10, font=(MONO_FONT, 9), bg="#0f172a", fg="#f8fafc", insertbackground="#f8fafc", relief=tk.FLAT, justify=tk.RIGHT).grid(row=6, column=1, sticky="w", pady=5, ipady=3)
        tk.Label(io_tab, text=f"ms，範圍 [{MIN_FOCUS_SETTLE_MS}..{MAX_FOCUS_SETTLE_MS}]（切換至 Roblox 後等待就緒）", font=(UI_FONT, 8), bg=card, fg=mut).grid(row=6, column=2, sticky="w", padx=(10, 0))

        tk.Label(io_tab, text="恢復焦點延遲 (restore_delay_ms)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=7, column=0, sticky="w", padx=(0, 10), pady=5)
        tk.Entry(io_tab, textvariable=restore_delay_v, width=10, font=(MONO_FONT, 9), bg="#0f172a", fg="#f8fafc", insertbackground="#f8fafc", relief=tk.FLAT, justify=tk.RIGHT).grid(row=7, column=1, sticky="w", pady=5, ipady=3)
        tk.Label(io_tab, text=f"ms，範圍 [{MIN_RESTORE_DELAY_MS}..{MAX_RESTORE_DELAY_MS}]（最後放開按鍵後等待再切回）", font=(UI_FONT, 8), bg=card, fg=mut).grid(row=7, column=2, sticky="w", padx=(10, 0))

        tk.Label(io_tab, text="OCR 引擎後端 (ocr_backend)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=8, column=0, sticky="w", padx=(0, 10), pady=5)
        ttk.Combobox(io_tab, textvariable=ocr_backend_v, values=list(VALID_OCR_BACKENDS), state="readonly", width=16).grid(row=8, column=1, sticky="w", pady=5)
        tk.Label(io_tab, text="auto=優先內嵌 libtesseract，失敗回退 pytesseract", font=(UI_FONT, 8), bg=card, fg=mut).grid(row=8, column=2, sticky="w", padx=(10, 0))

        tk.Label(io_tab, text="OCR 並行執行緒 (ocr_workers)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=9, column=0, sticky="w", padx=(0, 10), pady=5)
        tk.Entry(io_tab, textvariable=ocr_workers_v, width=10, font=(MONO_FONT, 9), bg="#0f172a", fg="#f8fafc", insertbackground="#f8fafc", relief=tk.FLAT, justify=tk.RIGHT).grid(row=9, column=1, sticky="w", pady=5, ipady=3)
        tk.Label(io_tab, text=f"範圍 [{MIN_OCR_WORKERS}..{MAX_OCR_WORKERS}]（libtesseract 執行緒池大小）", font=(UI_FONT, 8), bg=card, fg=mut).grid(row=9, column=2, sticky="w", padx=(10, 0))

        # GoA4 Route tab
        goa4_tab = _make_scrollable_tab("GoA4 路線")
        goa4_tab.columnconfigure(1, weight=1)
        g4 = self.app_settings.goa4
        goa4_reset_flag = [False]

        goa4_policy_v = tk.StringVar(value=g4.policy)
        goa4_svc_vars: dict[str, tk.BooleanVar] = {
            st: tk.BooleanVar(value=(st in g4.service_types)) for st in VALID_SERVICE_TYPES
        }
        goa4_allowed_v = tk.StringVar(value=", ".join(g4.allowed_destinations))
        goa4_excluded_v = tk.StringVar(value=", ".join(g4.excluded_destinations))
        goa4_spread_v = tk.BooleanVar(value=bool(g4.spread_mode))
        goa4_min_dur_v = tk.StringVar(value="" if g4.min_duration_mins is None else str(g4.min_duration_mins))
        goa4_max_dur_v = tk.StringVar(value="" if g4.max_duration_mins is None else str(g4.max_duration_mins))
        goa4_min_stops_v = tk.StringVar(value="" if g4.min_stops is None else str(g4.min_stops))
        goa4_max_stops_v = tk.StringVar(value="" if g4.max_stops is None else str(g4.max_stops))
        goa4_fallback_v = tk.StringVar(value=g4.filter_fallback)
        goa4_scrolls_v = tk.StringVar(value=str(g4.max_scrolls))
        goa4_poll_v = tk.StringVar(value=f"{g4.poll_interval_sec:g}")
        goa4_click_cd_v = tk.StringVar(value=f"{g4.click_cooldown_sec:g}")
        goa4_retries_v = tk.StringVar(value=str(g4.max_retries))
        goa4_hud_grace_v = tk.StringVar(value=f"{g4.hud_missing_grace_sec:g}")
        goa4_hud_timeout_v = tk.StringVar(value=f"{g4.hud_ready_timeout_sec:g}")

        tk.Label(goa4_tab, text="選路策略 (policy)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=0, column=0, sticky="w", padx=(0, 10), pady=4)
        ttk.Combobox(goa4_tab, textvariable=goa4_policy_v, values=list(VALID_GOA4_POLICIES), state="readonly", width=16).grid(row=0, column=1, sticky="w", pady=4)
        tk.Label(goa4_tab, text="coins_per_min / highest_coins / shortest / random", font=(UI_FONT, 8), bg=card, fg=mut).grid(row=0, column=2, sticky="w", padx=(10, 0))

        tk.Label(goa4_tab, text="允許車種 (service_types)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=1, column=0, sticky="w", padx=(0, 10), pady=4)
        svc_frame = tk.Frame(goa4_tab, bg=card)
        svc_frame.grid(row=1, column=1, columnspan=2, sticky="w", pady=4)
        svc_labels = {
            "ECS": "ECS (E)",
            "Intercity": "Intercity (I)",
            "Semifast": "Semifast (S)",
            "Regional": "Regional (R)",
            "Shuttle": "Shuttle (S)",
        }
        for st in VALID_SERVICE_TYPES:
            tk.Checkbutton(
                svc_frame,
                text=svc_labels.get(st, st),
                variable=goa4_svc_vars[st],
                bg=card,
                fg=fg,
                selectcolor="#0f172a",
                activebackground=card,
                activeforeground=fg,
                font=(UI_FONT, 8),
            ).pack(side=tk.LEFT, padx=(0, 6))
        tk.Label(svc_frame, text="（全不勾=不限）", font=(UI_FONT, 8), bg=card, fg=mut).pack(side=tk.LEFT)

        tk.Label(goa4_tab, text="白名單目的地 (allowed)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=2, column=0, sticky="w", padx=(0, 10), pady=4)
        tk.Entry(goa4_tab, textvariable=goa4_allowed_v, width=28, font=(MONO_FONT, 9), bg="#0f172a", fg="#f8fafc", insertbackground="#f8fafc", relief=tk.FLAT).grid(row=2, column=1, sticky="ew", pady=4, ipady=3)
        tk.Label(goa4_tab, text="逗號分隔，例如 Pencarn, Cuffley", font=(UI_FONT, 8), bg=card, fg=mut).grid(row=2, column=2, sticky="w", padx=(10, 0))

        tk.Label(goa4_tab, text="黑名單目的地 (excluded)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=3, column=0, sticky="w", padx=(0, 10), pady=4)
        tk.Entry(goa4_tab, textvariable=goa4_excluded_v, width=28, font=(MONO_FONT, 9), bg="#0f172a", fg="#f8fafc", insertbackground="#f8fafc", relief=tk.FLAT).grid(row=3, column=1, sticky="ew", pady=4, ipady=3)
        tk.Label(goa4_tab, text="逗號分隔，永不選擇的終點站", font=(UI_FONT, 8), bg=card, fg=mut).grid(row=3, column=2, sticky="w", padx=(10, 0))

        tk.Label(goa4_tab, text="點對點輪巡 (spread_mode)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=4, column=0, sticky="w", padx=(0, 10), pady=4)
        tk.Checkbutton(
            goa4_tab,
            text="優先選擇造訪次數最少的目的地",
            variable=goa4_spread_v,
            bg=card,
            fg=fg,
            selectcolor="#0f172a",
            activebackground=card,
            activeforeground=fg,
            font=(UI_FONT, 9),
        ).grid(row=4, column=1, columnspan=2, sticky="w", pady=4)

        tk.Label(goa4_tab, text="車程限制 (min / max 分鐘)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=5, column=0, sticky="w", padx=(0, 10), pady=4)
        dur_frame = tk.Frame(goa4_tab, bg=card)
        dur_frame.grid(row=5, column=1, sticky="w", pady=4)
        tk.Entry(dur_frame, textvariable=goa4_min_dur_v, width=7, font=(MONO_FONT, 9), bg="#0f172a", fg="#f8fafc", insertbackground="#f8fafc", relief=tk.FLAT, justify=tk.RIGHT).pack(side=tk.LEFT, ipady=3)
        tk.Label(dur_frame, text=" ~ ", font=(MONO_FONT, 9), bg=card, fg=mut).pack(side=tk.LEFT)
        tk.Entry(dur_frame, textvariable=goa4_max_dur_v, width=7, font=(MONO_FONT, 9), bg="#0f172a", fg="#f8fafc", insertbackground="#f8fafc", relief=tk.FLAT, justify=tk.RIGHT).pack(side=tk.LEFT, ipady=3)
        tk.Label(goa4_tab, text="留空表示不限制（非負整數）", font=(UI_FONT, 8), bg=card, fg=mut).grid(row=5, column=2, sticky="w", padx=(10, 0))

        tk.Label(goa4_tab, text="停站數限制 (min / max 站)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=6, column=0, sticky="w", padx=(0, 10), pady=4)
        stops_frame = tk.Frame(goa4_tab, bg=card)
        stops_frame.grid(row=6, column=1, sticky="w", pady=4)
        tk.Entry(stops_frame, textvariable=goa4_min_stops_v, width=7, font=(MONO_FONT, 9), bg="#0f172a", fg="#f8fafc", insertbackground="#f8fafc", relief=tk.FLAT, justify=tk.RIGHT).pack(side=tk.LEFT, ipady=3)
        tk.Label(stops_frame, text=" ~ ", font=(MONO_FONT, 9), bg=card, fg=mut).pack(side=tk.LEFT)
        tk.Entry(stops_frame, textvariable=goa4_max_stops_v, width=7, font=(MONO_FONT, 9), bg="#0f172a", fg="#f8fafc", insertbackground="#f8fafc", relief=tk.FLAT, justify=tk.RIGHT).pack(side=tk.LEFT, ipady=3)
        tk.Label(goa4_tab, text="留空表示不限制（非負整數）", font=(UI_FONT, 8), bg=card, fg=mut).grid(row=6, column=2, sticky="w", padx=(10, 0))

        tk.Label(goa4_tab, text="無符合路線時 (filter_fallback)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=7, column=0, sticky="w", padx=(0, 10), pady=4)
        ttk.Combobox(goa4_tab, textvariable=goa4_fallback_v, values=list(VALID_FILTER_FALLBACKS), state="readonly", width=12).grid(row=7, column=1, sticky="w", pady=4)
        tk.Label(goa4_tab, text="relax=逐層放寬條件；stop=暫停等待手動操作", font=(UI_FONT, 8), bg=card, fg=mut).grid(row=7, column=2, sticky="w", padx=(10, 0))

        tk.Label(goa4_tab, text="清單最大捲動次數 (max_scrolls)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=8, column=0, sticky="w", padx=(0, 10), pady=4)
        tk.Entry(goa4_tab, textvariable=goa4_scrolls_v, width=8, font=(MONO_FONT, 9), bg="#0f172a", fg="#f8fafc", insertbackground="#f8fafc", relief=tk.FLAT, justify=tk.RIGHT).grid(row=8, column=1, sticky="w", pady=4, ipady=3)
        tk.Label(goa4_tab, text="範圍 [0..10]，0 表示僅從目前可見卡片挑選", font=(UI_FONT, 8), bg=card, fg=mut).grid(row=8, column=2, sticky="w", padx=(10, 0))

        tk.Label(goa4_tab, text="畫面偵測週期 (poll_interval_sec)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=9, column=0, sticky="w", padx=(0, 10), pady=4)
        tk.Entry(goa4_tab, textvariable=goa4_poll_v, width=8, font=(MONO_FONT, 9), bg="#0f172a", fg="#f8fafc", insertbackground="#f8fafc", relief=tk.FLAT, justify=tk.RIGHT).grid(row=9, column=1, sticky="w", pady=4, ipady=3)
        tk.Label(goa4_tab, text="秒，範圍 [0.1..10]（GoA4 掃描選路介面間隔）", font=(UI_FONT, 8), bg=card, fg=mut).grid(row=9, column=2, sticky="w", padx=(10, 0))

        tk.Label(goa4_tab, text="點擊冷卻時間 (click_cooldown_sec)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=10, column=0, sticky="w", padx=(0, 10), pady=4)
        tk.Entry(goa4_tab, textvariable=goa4_click_cd_v, width=8, font=(MONO_FONT, 9), bg="#0f172a", fg="#f8fafc", insertbackground="#f8fafc", relief=tk.FLAT, justify=tk.RIGHT).grid(row=10, column=1, sticky="w", pady=4, ipady=3)
        tk.Label(goa4_tab, text="秒，範圍 [0.2..10]（兩次自動點擊間的最短間隔）", font=(UI_FONT, 8), bg=card, fg=mut).grid(row=10, column=2, sticky="w", padx=(10, 0))

        tk.Label(goa4_tab, text="單步最大重試 (max_retries)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=11, column=0, sticky="w", padx=(0, 10), pady=4)
        tk.Entry(goa4_tab, textvariable=goa4_retries_v, width=8, font=(MONO_FONT, 9), bg="#0f172a", fg="#f8fafc", insertbackground="#f8fafc", relief=tk.FLAT, justify=tk.RIGHT).grid(row=11, column=1, sticky="w", pady=4, ipady=3)
        tk.Label(goa4_tab, text="次，範圍 [1..20]（同一畫面步驟重試上限）", font=(UI_FONT, 8), bg=card, fg=mut).grid(row=11, column=2, sticky="w", padx=(10, 0))

        tk.Label(goa4_tab, text="HUD 消失寬限 (hud_missing_grace_sec)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=12, column=0, sticky="w", padx=(0, 10), pady=4)
        tk.Entry(goa4_tab, textvariable=goa4_hud_grace_v, width=8, font=(MONO_FONT, 9), bg="#0f172a", fg="#f8fafc", insertbackground="#f8fafc", relief=tk.FLAT, justify=tk.RIGHT).grid(row=12, column=1, sticky="w", pady=4, ipady=3)
        tk.Label(goa4_tab, text="秒，範圍 [0..10]（判定結算/選路前的 HUD 消失寬限）", font=(UI_FONT, 8), bg=card, fg=mut).grid(row=12, column=2, sticky="w", padx=(10, 0))

        tk.Label(goa4_tab, text="HUD 載入逾時 (hud_ready_timeout_sec)", font=(UI_FONT, 9, "bold"), bg=card, fg=fg).grid(row=13, column=0, sticky="w", padx=(0, 10), pady=4)
        tk.Entry(goa4_tab, textvariable=goa4_hud_timeout_v, width=8, font=(MONO_FONT, 9), bg="#0f172a", fg="#f8fafc", insertbackground="#f8fafc", relief=tk.FLAT, justify=tk.RIGHT).grid(row=13, column=1, sticky="w", pady=4, ipady=3)
        tk.Label(goa4_tab, text="秒，範圍 [2..120]（確認開班後等待駕駛 HUD 出現上限）", font=(UI_FONT, 8), bg=card, fg=mut).grid(row=13, column=2, sticky="w", padx=(10, 0))

        _bind_tab_wheel_locally()

        err_v = tk.StringVar(value="")
        tk.Label(dlg, textvariable=err_v, font=(UI_FONT, 9), bg=bg, fg="#f87171", anchor="w").pack(fill=tk.X, padx=16, pady=(0, 4))

        def _reset_defaults():
            defaults = AppSettings()
            for k, sv in vars_by_key.items():
                sv.set(f"{getattr(defaults, k):g}")
            disp_mode_v.set(defaults.display_mode)
            goa_mode_v.set(defaults.goa_mode)
            alpha_v.set(f"{defaults.window_alpha:.2f}")
            hotkey_v.set(defaults.ato_start_hotkey)
            cap_backend_v.set(defaults.capture_backend)
            inp_backend_v.set(defaults.input_backend)
            ptr_backend_v.set(defaults.pointer_backend)
            target_win_v.set(defaults.target_window)
            auto_focus_v.set(bool(defaults.auto_focus))
            restore_focus_v.set(bool(defaults.restore_focus))
            focus_settle_v.set(str(defaults.focus_settle_ms))
            restore_delay_v.set(str(defaults.restore_delay_ms))
            ocr_backend_v.set(defaults.ocr_backend)
            ocr_workers_v.set(str(defaults.ocr_workers))
            g4_def = defaults.goa4
            goa4_policy_v.set(g4_def.policy)
            for st, bv in goa4_svc_vars.items():
                bv.set(st in g4_def.service_types)
            goa4_allowed_v.set(", ".join(g4_def.allowed_destinations))
            goa4_excluded_v.set(", ".join(g4_def.excluded_destinations))
            goa4_spread_v.set(bool(g4_def.spread_mode))
            goa4_min_dur_v.set("" if g4_def.min_duration_mins is None else str(g4_def.min_duration_mins))
            goa4_max_dur_v.set("" if g4_def.max_duration_mins is None else str(g4_def.max_duration_mins))
            goa4_min_stops_v.set("" if g4_def.min_stops is None else str(g4_def.min_stops))
            goa4_max_stops_v.set("" if g4_def.max_stops is None else str(g4_def.max_stops))
            goa4_fallback_v.set(g4_def.filter_fallback)
            goa4_scrolls_v.set(str(g4_def.max_scrolls))
            goa4_poll_v.set(f"{g4_def.poll_interval_sec:g}")
            goa4_click_cd_v.set(f"{g4_def.click_cooldown_sec:g}")
            goa4_retries_v.set(str(g4_def.max_retries))
            goa4_hud_grace_v.set(f"{g4_def.hud_missing_grace_sec:g}")
            goa4_hud_timeout_v.set(f"{g4_def.hud_ready_timeout_sec:g}")
            goa4_reset_flag[0] = True
            err_v.set("已填入預設值，請點選「套用並儲存」生效")

        def _parse_opt_nonneg_int_field(raw: str, label: str) -> tuple[int | None, str | None]:
            s = raw.strip()
            if not s:
                return None, None
            try:
                v = int(s)
                if v < 0:
                    raise ValueError
                return v, None
            except ValueError:
                return None, f"{label} 必須為非負整數或留空"

        def _save_and_apply():
            parsed: dict[str, object] = {
                "train_length_m": self.app_settings.train_length_m,
                "train_coaches": self.app_settings.train_coaches,
                "train_data_source": self.app_settings.train_data_source,
                "train_data_label": self.app_settings.train_data_label,
                "train_data_locked": self.app_settings.train_data_locked,
            }
            for spec in SETTING_SPECS:
                val, err = validate_setting_value(spec.key, vars_by_key[spec.key].get())
                if err is not None:
                    err_v.set(err)
                    return
                assert val is not None
                parsed[spec.key] = val
            try:
                a_val = float(alpha_v.get().strip())
                if not (MIN_WINDOW_ALPHA <= a_val <= MAX_WINDOW_ALPHA):
                    raise ValueError
            except ValueError:
                err_v.set(f"視窗透明度必須介於 {MIN_WINDOW_ALPHA:g} 與 {MAX_WINDOW_ALPHA:g} 之間")
                return

            min_dur, err = _parse_opt_nonneg_int_field(goa4_min_dur_v.get(), "最短車程")
            if err is not None:
                err_v.set(err)
                return
            max_dur, err = _parse_opt_nonneg_int_field(goa4_max_dur_v.get(), "最長車程")
            if err is not None:
                err_v.set(err)
                return
            if min_dur is not None and max_dur is not None and min_dur > max_dur:
                err_v.set("最短車程不可大於最長車程")
                return
            min_stops, err = _parse_opt_nonneg_int_field(goa4_min_stops_v.get(), "最少停站數")
            if err is not None:
                err_v.set(err)
                return
            max_stops, err = _parse_opt_nonneg_int_field(goa4_max_stops_v.get(), "最多停站數")
            if err is not None:
                err_v.set(err)
                return
            if min_stops is not None and max_stops is not None and min_stops > max_stops:
                err_v.set("最少停站數不可大於最多停站數")
                return
            try:
                max_scrolls = int(goa4_scrolls_v.get().strip())
                if not (0 <= max_scrolls <= 10):
                    raise ValueError
            except ValueError:
                err_v.set("清單最大捲動次數必須介於 0 與 10 之間")
                return

            try:
                focus_settle_ms = int(focus_settle_v.get().strip())
                if not (MIN_FOCUS_SETTLE_MS <= focus_settle_ms <= MAX_FOCUS_SETTLE_MS):
                    raise ValueError
            except ValueError:
                err_v.set(f"切焦穩定延遲必須介於 {MIN_FOCUS_SETTLE_MS} 與 {MAX_FOCUS_SETTLE_MS} ms 之間")
                return

            try:
                restore_delay_ms = int(restore_delay_v.get().strip())
                if not (MIN_RESTORE_DELAY_MS <= restore_delay_ms <= MAX_RESTORE_DELAY_MS):
                    raise ValueError
            except ValueError:
                err_v.set(f"恢復焦點延遲必須介於 {MIN_RESTORE_DELAY_MS} 與 {MAX_RESTORE_DELAY_MS} ms 之間")
                return

            try:
                ocr_workers = int(ocr_workers_v.get().strip())
                if not (MIN_OCR_WORKERS <= ocr_workers <= MAX_OCR_WORKERS):
                    raise ValueError
            except ValueError:
                err_v.set(f"OCR 並行執行緒必須介於 {MIN_OCR_WORKERS} 與 {MAX_OCR_WORKERS} 之間")
                return

            def _parse_range_float(raw: str, lo: float, hi: float, label: str) -> tuple[float | None, str | None]:
                try:
                    v = float(raw.strip())
                    if not (lo <= v <= hi):
                        raise ValueError
                    return v, None
                except ValueError:
                    return None, f"{label} 必須介於 {lo:g} 與 {hi:g} 之間"

            poll_sec, err = _parse_range_float(goa4_poll_v.get(), 0.1, 10.0, "GoA4 畫面偵測週期")
            if err is not None:
                err_v.set(err)
                return
            click_cd_sec, err = _parse_range_float(goa4_click_cd_v.get(), 0.2, 10.0, "GoA4 點擊冷卻時間")
            if err is not None:
                err_v.set(err)
                return
            try:
                max_retries = int(goa4_retries_v.get().strip())
                if not (1 <= max_retries <= 20):
                    raise ValueError
            except ValueError:
                err_v.set("GoA4 單步最大重試必須介於 1 與 20 之間")
                return
            hud_grace_sec, err = _parse_range_float(goa4_hud_grace_v.get(), 0.0, 10.0, "GoA4 HUD 消失寬限")
            if err is not None:
                err_v.set(err)
                return
            hud_timeout_sec, err = _parse_range_float(goa4_hud_timeout_v.get(), 2.0, 120.0, "GoA4 HUD 載入逾時")
            if err is not None:
                err_v.set(err)
                return

            hk = hotkey_v.get().strip() or DEFAULT_ATO_START_HOTKEY
            parsed["display_mode"] = disp_mode_v.get()
            parsed["goa_mode"] = goa_mode_v.get()
            parsed["window_alpha"] = a_val
            parsed["ato_start_hotkey"] = hk
            parsed["capture_backend"] = cap_backend_v.get()
            parsed["input_backend"] = inp_backend_v.get()
            parsed["pointer_backend"] = ptr_backend_v.get()
            parsed["target_window"] = target_win_v.get().strip()
            parsed["auto_focus"] = bool(auto_focus_v.get())
            parsed["restore_focus"] = bool(restore_focus_v.get())
            parsed["focus_settle_ms"] = focus_settle_ms
            parsed["restore_delay_ms"] = restore_delay_ms
            parsed["ocr_backend"] = ocr_backend_v.get()
            parsed["ocr_workers"] = ocr_workers

            goa4_base = GoA4Settings().to_dict() if goa4_reset_flag[0] else self.app_settings.goa4.to_dict()
            goa4_base.update(
                {
                    "policy": goa4_policy_v.get(),
                    "service_types": [st for st in VALID_SERVICE_TYPES if goa4_svc_vars[st].get()],
                    "allowed_destinations": [
                        s.strip() for s in re.split(r"[,，]", goa4_allowed_v.get()) if s.strip()
                    ],
                    "excluded_destinations": [
                        s.strip() for s in re.split(r"[,，]", goa4_excluded_v.get()) if s.strip()
                    ],
                    "spread_mode": bool(goa4_spread_v.get()),
                    "min_duration_mins": min_dur,
                    "max_duration_mins": max_dur,
                    "min_stops": min_stops,
                    "max_stops": max_stops,
                    "filter_fallback": goa4_fallback_v.get(),
                    "max_scrolls": max_scrolls,
                    "poll_interval_sec": poll_sec,
                    "click_cooldown_sec": click_cd_sec,
                    "max_retries": max_retries,
                    "hud_missing_grace_sec": hud_grace_sec,
                    "hud_ready_timeout_sec": hud_timeout_sec,
                }
            )
            parsed["goa4"] = goa4_base

            new_settings = AppSettings.from_dict(parsed)
            self._apply_settings(new_settings)
            _close_dlg()

        def _close_dlg():
            self._settings_dialog = None
            dlg.destroy()

        def _reset_learned():
            self.adv_ctrl.reset_learned_dynamics()
            self.train_profile.brake_curve = None
            self.train_profile.tract_curve = None
            try:
                upsert_train_profile(self.train_profile)
            except OSError:
                pass
            self._log_status(f"已重設 {self.train_profile.name} 的線上學習加減速曲線", level="action")
            err_v.set(f"已重設 {self.train_profile.name} 的學習曲線（將依新編組重新學習）")

        btn_bar = tk.Frame(dlg, bg=bg, padx=14, pady=10)
        btn_bar.pack(fill=tk.X)
        tk.Button(
            btn_bar,
            text="重設預設值",
            font=(UI_FONT, 9),
            bg="#475569",
            fg="#fff",
            relief=tk.FLAT,
            padx=10,
            pady=5,
            command=_reset_defaults,
        ).pack(side=tk.LEFT)
        tk.Button(
            btn_bar,
            text="重設學習曲線",
            font=(UI_FONT, 9),
            bg="#7c2d12",
            fg="#ffedd5",
            relief=tk.FLAT,
            padx=10,
            pady=5,
            command=_reset_learned,
        ).pack(side=tk.LEFT, padx=(8, 0))
        tk.Button(
            btn_bar,
            text="取消",
            font=(UI_FONT, 9),
            bg="#334155",
            fg=fg,
            relief=tk.FLAT,
            padx=12,
            pady=5,
            command=_close_dlg,
        ).pack(side=tk.RIGHT, padx=(8, 0))
        tk.Button(
            btn_bar,
            text="套用並儲存",
            font=(UI_FONT, 9, "bold"),
            bg="#0d9488",
            fg="#fff",
            relief=tk.FLAT,
            padx=14,
            pady=5,
            command=_save_and_apply,
        ).pack(side=tk.RIGHT)
        dlg.protocol("WM_DELETE_WINDOW", _close_dlg)

    def _toggle_throttle_mode(self):
        with self.lock:
            self.throttle_mode = "advanced" if self.throttle_mode == "arcade" else "arcade"
            self._adv_step_gen += 1
        self.adv_ctrl.reset_state()
        is_adv = self.throttle_mode == "advanced"
        self.mode_btn.config(
            text="油門: 進階 (Advanced)" if is_adv else "油門: 街機 (Arcade)",
            bg="#7c3aed" if is_adv else "#334155",
            fg="white" if is_adv else "#f1f5f9",
        )
        self.handle_v.set(f"Handle: {self.adv_ctrl.format_handle()}" if is_adv else "Handle: --")
        self._refresh_status_badges()
        self._push_cab_telemetry(force=True)
        self._log_status(
            f"已切換至進階油門模式（{self.train_profile.name}）"
            if is_adv
            else "已切換至街機油門模式（5 mph W/S 步進）"
        )

    def _save_learned_brake_curve(self):
        b_curve = self.adv_ctrl.export_brake_curve()
        t_curve = self.adv_ctrl.export_tract_curve()
        changed = False
        if b_curve and b_curve != self.train_profile.brake_curve:
            self.train_profile.brake_curve = b_curve
            changed = True
        if t_curve and t_curve != self.train_profile.tract_curve:
            self.train_profile.tract_curve = t_curve
            changed = True
        if changed:
            try:
                upsert_train_profile(self.train_profile)
            except OSError:
                pass

    def _on_train_selected(self, _event=None):
        sel_name = self.train_var.get()
        for t in self.train_profiles:
            if t.name == sel_name:
                self._save_learned_brake_curve()
                with self.lock:
                    self.train_profile = t
                    self._ocr_cache.clear()
                    self._spd_jump_cand = None
                    self._spd_jump_streak = 0
                self.adv_ctrl.set_profile(t)
                self.adv_ctrl.reset_state()
                self.power_ctrl.set_capabilities(infer_power_capabilities(t.name, t.power_modes))
                self.power_ctrl.reset()
                self._log_status(
                    f"已切換列車設定：{t.name}（{t.power_notches}P/{t.brake_notches}B, "
                    f"{'單手柄' if t.control_mode == 'combined' else '雙手柄'}）"
                )
                break

    def _on_region_selected(self, _event=None):
        name = self.reg_var.get()
        if name in self.region_profiles:
            with self.lock:
                self.region_profile = self.region_profiles[name]
                self._ocr_cache.clear()
            self._log_status(f"已切換畫面區域設定：{name}")

    def _get_latest_frame(self):
        # Serve the latest cached frame copied by the capture loop rather than
        # invoking cap.grab_frame() from the Tk main thread (DXGI/MSS thread safety).
        with self.lock:
            frame = self._latest_frame
        return frame.copy() if frame is not None else None

    def _open_region_editor(self):
        if self._region_editor is not None:
            try:
                if self._region_editor.win.winfo_exists():
                    self._region_editor.win.lift()
                    self._region_editor.win.focus_force()
                    return
            except tk.TclError:
                pass
            self._region_editor = None

        def on_saved(profiles, active_name):
            self.region_profiles = profiles
            self.reg_cb["values"] = list(profiles.keys())
            if active_name in profiles:
                self.reg_var.set(active_name)
                with self.lock:
                    self.region_profile = profiles[active_name]
                    self._ocr_cache.clear()
                self._log_status(f"已套用畫面區域設定：{active_name}")

        self._region_editor = RegionEditorWindow(
            self.root,
            frame_provider=self._get_latest_frame,
            initial_profile_name=self.region_profile.name,
            on_saved=on_saved,
        )

    def _open_add_train_dialog(self):
        dlg = tk.Toplevel(self.root)
        dlg.title("新增 / 更新列車設定")
        dlg.configure(bg="#1e2430")
        dlg.resizable(False, False)
        dlg.transient(self.root)
        dlg.grab_set()

        fg, bg = "#f1f5f9", "#1e2430"
        fields = [
            ("列車名稱 (例: Class 377)", "name", ""),
            ("加速檔數 (Power Notches)", "power_notches", "4"),
            ("煞車檔數 (Brake Notches)", "brake_notches", "3"),
            ("無段加速滿行程 (ms)", "power_full_range_ms", "980"),
            ("無段煞車滿行程 (ms)", "brake_full_range_ms", "755"),
        ]
        vars_map = {}
        for row_i, (lbl, key, default) in enumerate(fields):
            tk.Label(dlg, text=lbl, font=(UI_FONT, 9), bg=bg, fg=fg).grid(row=row_i, column=0, sticky="w", padx=12, pady=5)
            v = tk.StringVar(value=default)
            tk.Entry(dlg, textvariable=v, width=22).grid(row=row_i, column=1, padx=12, pady=5)
            vars_map[key] = v

        mode_v = tk.StringVar(value="combined")
        tk.Label(dlg, text="手柄類型", font=(UI_FONT, 9), bg=bg, fg=fg).grid(row=5, column=0, sticky="w", padx=12, pady=5)
        ttk.Combobox(dlg, textvariable=mode_v, values=["combined", "two_handle"], state="readonly", width=19).grid(row=5, column=1, padx=12, pady=5)

        np_v = tk.BooleanVar(value=True)
        nb_v = tk.BooleanVar(value=True)
        tk.Checkbutton(dlg, text="有段加速 (Notched Power)", variable=np_v, bg=bg, fg=fg, selectcolor="#334155", activebackground=bg, activeforeground=fg).grid(row=6, column=0, columnspan=2, sticky="w", padx=12, pady=3)
        tk.Checkbutton(dlg, text="有段煞車 (Notched Brakes)", variable=nb_v, bg=bg, fg=fg, selectcolor="#334155", activebackground=bg, activeforeground=fg).grid(row=7, column=0, columnspan=2, sticky="w", padx=12, pady=3)

        def save():
            name = vars_map["name"].get().strip()
            if not name:
                messagebox.showerror("錯誤", "請輸入列車名稱", parent=dlg)
                return
            try:
                tid = slugify_train_id(name)
                name_low = name.strip().lower()
                existing = next(
                    (t for t in self.train_profiles if t.id == tid or t.name.strip().lower() == name_low),
                    None,
                )
                if existing is not None:
                    tid = existing.id
                prof = TrainProfile(
                    id=tid,
                    name=name,
                    control_mode=mode_v.get(),
                    power_notches=max(1, int(vars_map["power_notches"].get())),
                    brake_notches=max(1, int(vars_map["brake_notches"].get())),
                    notched_power=bool(np_v.get()),
                    notched_brakes=bool(nb_v.get()),
                    power_full_range_ms=max(100, int(vars_map["power_full_range_ms"].get())),
                    brake_full_range_ms=max(100, int(vars_map["brake_full_range_ms"].get())),
                    power_delay_ms=existing.power_delay_ms if existing else 50,
                    brake_delay_ms=existing.brake_delay_ms if existing else 50,
                    power_up_key=existing.power_up_key if existing else "w",
                    power_down_key=existing.power_down_key if existing else "s",
                    brake_apply_key=existing.brake_apply_key if existing else "a",
                    brake_release_key=existing.brake_release_key if existing else "d",
                    eb_key=existing.eb_key if existing else "e",
                    a_max_tract=existing.a_max_tract if existing else None,
                    a_max_brake=existing.a_max_brake if existing else None,
                    brake_curve=existing.brake_curve if existing else None,
                    tract_curve=existing.tract_curve if existing else None,
                    power_modes=existing.power_modes if existing else None,
                )
            except ValueError:
                messagebox.showerror("錯誤", "檔數與毫秒值必須為整數", parent=dlg)
                return

            self.train_profiles = upsert_train_profile(prof)
            self.train_cb["values"] = [t.name for t in self.train_profiles]
            self.train_var.set(prof.name)
            with self.lock:
                self.train_profile = prof
                self._ocr_cache.clear()
            self.adv_ctrl.set_profile(prof)
            self.adv_ctrl.reset_state()
            self.power_ctrl.set_capabilities(infer_power_capabilities(prof.name, prof.power_modes))
            self.power_ctrl.reset()
            self._log_status(f"已儲存列車設定至 profiles/trains.json：{prof.name}")
            dlg.destroy()

        btn_row = tk.Frame(dlg, bg=bg)
        btn_row.grid(row=8, column=0, columnspan=2, pady=(8, 12))
        tk.Button(btn_row, text="儲存", font=(UI_FONT, 9, "bold"), bg="#0284c7", fg="#fff", relief=tk.FLAT, padx=14, pady=4, command=save).pack(side=tk.LEFT, padx=6)
        tk.Button(btn_row, text="取消", font=(UI_FONT, 9), bg="#334155", fg=fg, relief=tk.FLAT, padx=12, pady=4, command=dlg.destroy).pack(side=tk.LEFT, padx=6)

    def _reset_targets(self, clear_arr=False, clear_red=False):
        with self.lock:
            self.cfg_target = self.cand_lim = None
            self.limit_init_adj = False
            self.cand_cnt = 0
            if clear_arr:
                self.last_arr_key = None
            if clear_red:
                self.red_braked = False
                self.red_stopped_hold = False

    def _reset_route_state(self) -> None:
        """Reset door, platform, departure, and ATO state between routes."""
        with self.lock:
            self._adv_step_gen += 1
            self._last_raw_spd_ok = False
            self._live_flags = default_live_flags()
            self._hud_loop_state.reset()
        self.door_prompt_seen = False
        self.open_doors_ready = False
        self.open_doors_trig = False
        self._open_doors_sent_t = 0.0
        self._last_open_doors_t = 0.0
        self.doors_open = False
        self.close_doors_ready = False
        self.close_doors_trig = False
        self._close_doors_sent_t = 0.0
        self._depart_t3_sent_t = 0.0
        self.signal_bell_ready = False
        self.signal_bell_trig = False
        self._signal_bell_sent_t = 0.0
        self._aws_sent_t = 0.0
        self.door_closed_trig = False
        self.door_closed_fast_start = False
        self.plat_braked = False
        self.plat_t_done = False
        self.plat_decel = False
        self._has_depart = False
        self._is_pass_station = False
        self.notified_hm = None
        self._stop_wait_since = 0.0
        self._creep_active = False
        self._creep_pulses = 0
        self._last_stop_mark_m = None
        self._last_stop_mark_t = 0.0
        self._stop_mark_nodist_since = 0.0
        self.last_yel_lim = None
        self.saved_sig_lim = None
        self.last_white_lim = None
        self._lim_debouncer.reset()
        self._last_lim_read = (None, False, None)
        self.prev_spd = None
        self._spd_jump_cand = None
        self._spd_jump_streak = 0
        self.aws_trig = False
        self._aws_caution_latched = False
        self._red_clear_streak = 0
        self._hud_occluded = False
        self._caution_tracker.reset()
        self._last_sig_aspect = "UNKNOWN"
        self._last_target_dist_m = None
        self._last_idle_alert_key = None
        self.read_times.clear()
        self._reset_targets(clear_arr=True, clear_red=True)
        self.goa_ctrl.reset()
        self.adv_ctrl.reset_state()
        self._gauge_in_eb = False
        self._eb_released_trig = False
        self._eb_released_this_stop = False
        self._last_eb_release_t = 0.0
        self._speeding_warning = False
        self._speeding_warning_until = 0.0
        self._speeding_logged = False
        self._cur_station_name = None
        self._then_station_name = None
        self.power_ctrl.reset()

    def _apply_consist_stats(self, stats) -> None:
        """Apply passively detected Consist Stats accel/brake/power modes to active ATO params."""
        tract_spec = SPECS_BY_KEY["a_max_tract"]
        brake_spec = SPECS_BY_KEY["a_max_brake"]
        a_tract = max(tract_spec.min_val, min(tract_spec.max_val, float(stats.acceleration_mps2)))
        a_brake = max(brake_spec.min_val, min(brake_spec.max_val, float(stats.braking_mps2)))
        with self.adv_ctrl._lock:
            self.adv_ctrl.ato.params = replace(
                self.adv_ctrl.ato.params,
                a_max_tract=a_tract,
                a_max_brake=a_brake,
            )
        self._last_ocr_train_data = TrainData(
            length_m=stats.length_m,
            coaches=stats.coaches,
            source="consist_ocr",
            preset_label="Consist OCR",
            validated=True,
        )
        if not self.train_data.locked:
            self._apply_train_data(self._last_ocr_train_data)
        pmodes = getattr(stats, "power_modes", None)
        if pmodes:
            caps = infer_power_capabilities(self.train_profile.name, pmodes)
            if caps:
                self.power_ctrl.set_capabilities(caps)
        self._ui(
            alt=(
                f"已套用 Consist Stats 至 ATO："
                f"極速 {stats.top_speed_mph} mph、"
                f"牽引 {a_tract:.2f} m/s²、煞車 {a_brake:.2f} m/s²（{stats.coaches} 節）"
            )
        )

    def _toggle_limit(self):
        self.auto_limit = not self.auto_limit
        self._reset_targets(True, True)
        self.lim_btn.config(text="自動設定: 開" if self.auto_limit else "自動設定: 關", bg="#0284c7" if self.auto_limit else "#334155", fg="#fff" if self.auto_limit else "#f1f5f9")
        self._refresh_status_badges()
        self._log_status("已開啟「自動設定」（依限速與條件自動判定）" if self.auto_limit else "已關閉「自動設定」（停用自動限速與自動降速）")

    def _toggle_top(self):
        self.topmost = not self.topmost
        self.root.attributes("-topmost", self.topmost)
        self.top_btn.config(text="置頂: 開" if self.topmost else "置頂: 關", bg="#7c3aed" if self.topmost else "#334155", fg="white" if self.topmost else "#f1f5f9")
        self._log_status("已開啟視窗永遠置頂" if self.topmost else "已關閉視窗永遠置頂")

    def _key_worker(self, k, cnt, interval):
        start_t = time.monotonic()
        try:
            with get_key_sender().target_window():
                for i in range(cnt):
                    if self.stop_ev.is_set() or (time.monotonic() - start_t) > KEY_WORKER_MAX_SEC:
                        break
                    press_key(k, SPEED_HOLD_TIME)
                    if i < cnt - 1:
                        if self.stop_ev.wait(interval):
                            break
        except Exception:
            logger.debug("Key worker failed for key=%s", k, exc_info=True)
        finally:
            with self.lock:
                self.key_busy = False
                self.key_busy_since = 0.0
                self.last_act_t = time.monotonic()

    def _start_keys(self, k, target, curr, interval=SPEED_STEP_INTERVAL):
        rk, cnt = round_step(target - curr)
        cnt = min(cnt, 25)
        now_m = time.monotonic()
        with self.lock:
            self.key_busy = self.limit_init_adj = True
            self.key_busy_since = now_m
            self.cfg_target = self.last_applied = target
        self._spawn_worker(self._key_worker, args=(k, cnt, interval))
        return rk, cnt

    def _test_btn(self):
        self._log_status("測試關門/AWS：執行按 T 鍵 3 次並按 Q 鍵 1 次...")
        self._spawn_worker(test_door_aws)

    def _set_auto_drive(self, enabled, reason=None):
        with self.lock:
            self.auto_drive = enabled
            self._adv_step_gen += 1
            self.last_applied = self.cand_lim = self.cfg_target = self.last_sig_key = self.last_arr_key = None
            self.cand_cnt = self.same_spd_cnt = 0
            self.limit_init_adj = self.red_braked = self.red_stopped_hold = False
            self._last_stop_mark_m = None
            self._last_stop_mark_t = 0.0
            self._stop_mark_nodist_since = 0.0
            self.drive_just_enabled = enabled
            if enabled:
                for k in ("now_speed", "speed_limit", "arrsta", "signal", "distance"):
                    self.read_times.pop(k, None)
        with self.adv_ctrl._lock:
            self.adv_ctrl.ato.reset()
            self.adv_ctrl.last_decision = None

        def apply_btn():
            if self.stop_ev.is_set():
                return
            try:
                if not self.root.winfo_exists():
                    return
                self.drv_btn.config(
                    text="自動駕駛: 開" if self.auto_drive else "自動駕駛: 關",
                    bg="#0d9488" if self.auto_drive else "#334155",
                    fg="white" if self.auto_drive else "#f1f5f9",
                )
                self._refresh_status_badges()
                self._push_cab_telemetry(force=True)
                if reason:
                    self._log_status(reason)
                else:
                    self._log_status("自動駕駛已啟用，立即監測限速並開始加速..." if self.auto_drive else "自動駕駛已關閉")
            except tk.TclError:
                pass

        self._enqueue_ui(apply_btn)

    def _toggle_drive(self):
        self._set_auto_drive(not self.auto_drive)

    def _set_fs(self, st):
        self.fullscreen = st
        self.root.attributes("-fullscreen", st)
        self.root.attributes("-topmost", self.topmost)
        self.fs_btn.config(text="離開全螢幕" if st else "全螢幕")

    def _toggle_mon(self):
        self.monitoring = self.remindUI = self.door_on = not self.monitoring
        if self.monitoring:
            self.mon_btn.config(text="暫停偵測", bg="#2563eb")
            self.badge.config(text="偵測中 (AWS/關門:開)", bg="#166534", fg="#dcfce7")
            self.detail_v.set("已恢復偵測（AWS 與自動關門已同步開啟）...")
        else:
            self.aws_trig = False
            self._aws_caution_latched = False
            with self.lock:
                self._caution_tracker.reset()
            self.door_closed_trig = False
            self.open_doors_ready = False
            self.open_doors_trig = False
            self.doors_open = False
            self.close_doors_ready = False
            self.close_doors_trig = False
            self.signal_bell_ready = False
            self.signal_bell_trig = False
            self.mon_btn.config(text="繼續偵測", bg="#d97706")
            self.badge.config(text="已暫停 (AWS/關門:關)", bg="#78350f", fg="#fef3c7")
            self.detail_v.set("偵測已暫停（AWS 與自動關門已同步關閉）")
        self._refresh_status_badges()
        self._push_cab_telemetry(force=True)

    def _build_status_snapshot(self) -> StatusSnapshot:
        dec = self.adv_ctrl.last_decision
        flags = self._live_flags
        return StatusSnapshot(
            monitoring=self.monitoring,
            auto_drive=self.auto_drive,
            auto_limit=self.auto_limit,
            throttle_mode=self.throttle_mode,
            eb_active=bool(self._gauge_in_eb or self.adv_ctrl.eb_active),
            has_red=bool(flags["has_red"]),
            red_hold=bool(flags["red_hold"]),
            shunt_sig=bool(flags.get("shunt_sig", False)),
            stop_mark=bool(flags["stop_mark"]),
            at_plat=bool(flags["at_plat"]),
            arr_act=bool(flags["arr_act"]),
            arr_mi=flags["arr_mi"],
            is_pass_station=self._is_pass_station,
            creep_active=self._creep_active,
            open_doors_ready=self.open_doors_ready,
            doors_open=self.doors_open,
            close_doors_ready=self.close_doors_ready,
            signal_bell_ready=self.signal_bell_ready,
            door_prompt_seen=self.door_prompt_seen,
            aws_trig=self.aws_trig,
            aws_caution=self._aws_caution_latched,
            yellow_limit=self.last_yel_lim,
            sig_cap=flags["sig_cap"],
            ato_regime=dec.regime if dec is not None else None,
            key_busy=bool(self.key_busy or self.adv_ctrl.busy),
        )

    def _on_badge_bar_resize(self, event):
        new_w = max(240, int(event.width))
        if abs(new_w - self._badge_wrap_w) >= 24:
            self._badge_wrap_w = new_w
            self._render_status_badges(self._rendered_badges, force=True)

    def _render_status_badges(self, badges: tuple[StatusBadge, ...], force: bool = False):
        if not force and badges == self._rendered_badges:
            return
        try:
            if not self.badge_bar.winfo_exists():
                return
        except tk.TclError:
            return
        self._rendered_badges = badges
        for child in self.badge_bar.winfo_children():
            child.destroy()

        card_bg = "#1e2430"
        max_w = max(self._badge_wrap_w, self.badge_bar.winfo_width(), WIN_W - 64)
        row_frame = tk.Frame(self.badge_bar, bg=card_bg)
        row_frame.pack(fill=tk.X, anchor="w")
        used_w = 0

        for b in badges:
            # Estimate pill width (CJK chars ~14px, ASCII ~8px, plus padding & margin)
            est_w = sum(14 if ord(ch) > 127 else 8 for ch in b.text) + 22
            if used_w > 0 and (used_w + est_w) > max_w:
                row_frame = tk.Frame(self.badge_bar, bg=card_bg)
                row_frame.pack(fill=tk.X, anchor="w", pady=(3, 0))
                used_w = 0
            tk.Label(
                row_frame,
                text=b.text,
                font=(UI_FONT, 8, "bold"),
                bg=b.bg,
                fg=b.fg,
                padx=8,
                pady=2,
            ).pack(side=tk.LEFT, padx=(0, 5))
            used_w += est_w

    def _refresh_status_badges(self):
        self._render_status_badges(compute_status_badges(self._build_status_snapshot()))

    def _log_status(self, message: str, level: str | None = None):
        changed, updated_last = self._status_log.append(message, level=level)
        if not changed:
            return
        entries = self._status_log.entries
        if not entries:
            return
        entry = entries[-1]
        try:
            if not self.status_log_text.winfo_exists():
                return
            at_bottom = self.status_log_text.yview()[1] >= 0.99
            self.status_log_text.configure(state=tk.NORMAL)
            if updated_last and self.status_log_text.get("1.0", "end-1c"):
                self.status_log_text.delete("end-2l", "end-1l")
            self.status_log_text.insert(tk.END, entry.format() + "\n", entry.level)
            line_count = int(self.status_log_text.index("end-1c").split(".")[0]) - 1
            overflow = line_count - self._status_log.max_entries
            if overflow > 0:
                self.status_log_text.delete("1.0", f"{overflow + 1}.0")
            self.status_log_text.configure(state=tk.DISABLED)
            if at_bottom:
                self.status_log_text.see(tk.END)
        except tk.TclError:
            pass

    def _clear_status_log(self):
        self._status_log.clear()
        self.status_log_text.configure(state=tk.NORMAL)
        self.status_log_text.delete("1.0", tk.END)
        self.status_log_text.configure(state=tk.DISABLED)

    def _ui(self, **kw):
        if kw.get("target") is not None:
            self._last_target_hm = str(kw["target"])
        if kw.get("curr") is not None:
            self._last_curr_hms = str(kw["curr"])
        mapping = {
            "target": self.target_v,
            "curr": self.curr_v,
            "now": self.now_v,
            "spd": self.spd_v,
            "nxt": self.next_v,
            "sig": self.sig_v,
            "det": self.detail_v,
            "hdl": self.handle_v,
        }

        def apply():
            if self.stop_ev.is_set():
                return
            try:
                if not self.root.winfo_exists():
                    return
                alt = kw.get("alt")
                alt_level = kw.get("alt_level")
                badges = kw.get("badges")
                for k, v in kw.items():
                    if v is not None and k in mapping:
                        mapping[k].set(v)
                if alt is not None:
                    self._log_status(alt, level=alt_level)
                if badges is not None:
                    self._render_status_badges(badges)
            except tk.TclError:
                pass

        self._enqueue_ui(apply)

    def _start_power_hold(self, flag: str, key: str, label: str, reason: str | None = None) -> bool:
        """Hold a power-control key (O / P / 9) until the progress bar fills or the prompt clears."""
        with self.lock:
            if self._power_hold_active is not None:
                return False
            self._power_hold_active = flag
            self._power_hold_done.clear()
            self._power_hold_miss_cnt = 0
            self._power_hold_last_ocr_t = 0.0

        def _worker():
            try:
                held = hold_key_until(
                    key,
                    lambda: (
                        self.stop_ev.is_set()
                        or self._power_hold_done.is_set()
                        or not self.monitoring
                        or not self.goa_ctrl.auto_doors_enabled
                    ),
                    min_hold=0.35,
                    max_hold=5.0,
                    poll_interval=0.04,
                )
                end_t = time.monotonic()
                if not self.stop_ev.is_set():
                    new_mode = self.power_ctrl.on_hold_completed(flag, end_t)
                    if new_mode and new_mode != "unknown":
                        self.adv_ctrl.set_power_mode(new_mode)
                    self._ui(alt=f"remindUI：{label} 長按 {key.upper()} 鍵完成（{held:.1f}s）")
            finally:
                end_t = time.monotonic()
                with self.lock:
                    self._power_hold_active = None
                    if flag in ("start_engines", "stop_engines"):
                        self._last_start_engines_t = end_t
                    elif flag in ("raise_pantograph", "lower_pantograph"):
                        self._last_pantograph_t = end_t
                    elif flag in ("enable_battery", "disable_battery"):
                        self._last_battery_t = end_t

        self._spawn_worker(_worker)
        if reason:
            self._ui(alt=f"動力切換：{reason}（持續按住 {key.upper()} 鍵直到進度條填滿...）")
        else:
            self._ui(alt=f"remindUI 偵測到 {label}，持續按住 {key.upper()} 鍵直到進度條填滿...")
        return True

    def _poll(self, key, now, fn, default=None, interval=None):
        eff_int = self.app_settings.read_interval if interval is None else interval
        if (now - self.read_times.get(key, -1e9)) < eff_int:
            return default
        self.read_times[key] = now
        return fn()

    def _ocr_kwargs(self):
        rp = self.region_profile
        return {
            "scale": rp.ocr_scale,
            "border": rp.ocr_border,
            "median_filter": rp.ocr_median_filter,
        }

    def _active_regions(self):
        return self.region_profile.regions_for_control_mode(self.train_profile.control_mode)

    def _read_speed(self, sct, now, frame=None):
        def _do():
            rp = self.region_profile
            regs = self._active_regions()
            spd_box = regs.get("now_speed")
            if spd_box is None:
                return self.prev_spd, f"Now Speed: {self.prev_spd if self.prev_spd is not None else '--'}"
            img = grab_rgb(sct, spd_box, frame=frame)
            kw = self._ocr_kwargs()
            inv = rp.ocr_border > 0
            val, raw = self._ocr_cache.get_or_compute(
                ("now_speed", inv, kw["scale"], kw["border"], kw["median_filter"]),
                img,
                lambda im: ocr_speed_digits(
                    im,
                    inv=inv,
                    min_val=0,
                    max_val=MAX_LIMIT,
                    multiples_of_5=False,
                    **kw,
                ),
                now=now,
            )
            self._last_raw_spd_ok = val is not None
            val, self._spd_jump_cand, self._spd_jump_streak = filter_speed_reading(
                val,
                self.prev_spd,
                self._spd_jump_cand,
                self._spd_jump_streak,
                max_jump=MAX_SPD_JUMP,
            )
            if val == 0:
                self.zero_streak = self.zero_streak + 1 if has_bright(img) else 0
                spd = 0 if (self.zero_streak >= ZERO_READS or (self.prev_spd is not None and self.prev_spd <= 5)) else self.prev_spd
            else:
                self.zero_streak = 0
                spd = val if val is not None else self.prev_spd
            if spd is not None:
                if self.prev_spd is not None and spd != self.prev_spd:
                    new_dir = 1 if spd > self.prev_spd else -1
                    self.spd_change_streak = (self.spd_change_streak + 1) if new_dir == self.spd_change_dir else 1
                    self.spd_change_dir = new_dir
                    self.last_spd_change_t = now
                    self.same_spd_cnt = 1
                else:
                    self.same_spd_cnt += 1
                    if (now - self.last_spd_change_t) > SPD_CHANGING_WINDOW:
                        self.spd_change_dir = 0
                        self.spd_change_streak = 0
                self.prev_spd = spd
            return spd, f"Now Speed: {spd if spd is not None else (raw or '--')}"

        res = self._poll("now_speed", now, _do)
        in_win = (now - self.last_spd_change_t) <= SPD_CHANGING_WINDOW
        spd_changing = (self.spd_change_dir != 0) and in_win
        spd_moving_down = (self.spd_change_dir < 0) and (self.spd_change_streak >= CHANGE_STREAK_MIN) and in_win
        if res is not None:
            spd, now_disp = res
            return True, spd, spd_changing, spd_moving_down, now_disp
        return False, self.prev_spd, spd_changing, spd_moving_down, None

    def _read_arrsta(self, sct, now, frame=None, is_pass=False):
        def _do():
            arr_box = self._active_regions().get("arrsta")
            if arr_box is None:
                return False, False, "Next Stop: --", None, None, False, None
            a_img = grab_rgb(sct, arr_box, frame=frame)
            raw = self._ocr_cache.get_or_compute(
                ("arrsta",),
                a_img,
                ocr_dist_variants,
                now=now,
            )
            norm = " ".join(raw.lower().replace(",", ".").replace(";", ".").replace(":", ".").split())
            at_plat = bool(re.search(r"\b(?:at\s*platform|platform)\b", norm))
            arr_mi, dist_lbl = parse_arrsta_dist(norm)

            # Passing station ("Pass" header): do NOT treat as a stopping station
            if is_pass and not at_plat:
                self.arr_streak = 0
                self.plat_decel = self.plat_braked = self.plat_t_done = False
                lbl = f"Pass ({dist_lbl})" if dist_lbl else "Pass"
                return False, False, f"Next Stop: {lbl}", None, None, False, None

            raw_active = at_plat or (arr_mi is not None)
            if raw_active:
                self.arr_streak += 1
            else:
                self.arr_streak = 0

            active = self.arr_streak >= ARR_CONFIRM_READS
            eff_plat = active and at_plat
            eff_mi = arr_mi if active else None
            no_accel = eff_plat or (eff_mi is not None and eff_mi <= PLAT_NO_ACCEL_MI)

            plat_cap = plat_tag = None
            if active and self.auto_limit and eff_mi is not None:
                if eff_mi <= PLAT_50_MI:
                    plat_cap, plat_tag = 50, dist_lbl or f"in {eff_mi:g}mi"
                elif eff_mi <= PLAT_60_MI:
                    plat_cap, plat_tag = 60, dist_lbl or f"in {eff_mi:g}mi"

            if eff_plat:
                lbl = "At platform"
            elif active and dist_lbl:
                lbl = dist_lbl
            elif raw:
                lbl = f"-- [{raw[:14]}]"
            else:
                lbl = "--"

            if active:
                if self.spd_change_dir < 0:
                    self.plat_decel = True
            else:
                self.plat_decel = self.plat_braked = self.plat_t_done = False
            return active, eff_plat, f"Next Stop: {lbl}", plat_cap, plat_tag, no_accel, eff_mi

        res = self._poll("arrsta", now, _do)
        if res is not None:
            return (True,) + res
        return False, False, False, None, None, None, False, None

    def _resolve_limit(self, sct, now, spd, dist_mi, y_dots, r_dots, l_dots, g_dots, plat_cap, plat_tag, frame=None, stop_mark=False, shunt_sig=False, arr_act=False, at_plat=False, arr_mi=None):
        if stop_mark or shunt_sig:
            has_red = False
            has_green = False
            eff_y = 0
        else:
            has_red = r_dots >= 1
            has_green = g_dots >= 1
            eff_y = y_dots if y_dots > 0 else (l_dots if (not has_red and not has_green and 1 <= l_dots <= 2) else 0)
        has_clear_sig = (not has_red) and (shunt_sig or (y_dots >= 1) or (g_dots >= 1))

        # Red starter signal beyond the upcoming platform start: roll into platform instead of holding still
        red_beyond_plat = bool(
            has_red
            and arr_act
            and not at_plat
            and arr_mi is not None
            and dist_mi is not None
            and dist_mi > arr_mi
            and (dist_mi * METERS_PER_MILE) > 28.0
        )
        # Only hold at standstill for a red signal when actually close (<= 65 m) or distance is unknown.
        # If stopped 0.40 mi (644 m) before a red signal (e.g. after an EB or station departure), allow
        # ATO to draw forward smoothly up to the signal under the red braking envelope.
        red_close = bool(
            has_red
            and not red_beyond_plat
            and (dist_mi is None or (dist_mi * METERS_PER_MILE) <= 65.0)
        )

        if red_beyond_plat or stop_mark:
            self.red_stopped_hold = False
            self._red_clear_streak = 0
        elif spd == 0 and self.zero_streak >= ZERO_READS and red_close:
            self.red_stopped_hold = True
            self.red_braked = False
            self._red_clear_streak = 0
        elif self.red_stopped_hold and (not has_red) and has_clear_sig:
            self._red_clear_streak += 1
            if self._red_clear_streak >= 2:
                self.red_stopped_hold = False
                self._red_clear_streak = 0
        else:
            self._red_clear_streak = 0

        if not has_red:
            self.red_braked = False
        if has_green:
            self._aws_caution_latched = False

        sig_cap = sig_tag = None
        force_45 = False
        if self.auto_limit:
            p_ato = self.adv_ctrl.ato.params
            learned_svc = (
                self.adv_ctrl.ato.brake_curve.effective_service_decel(
                    float(spd), p_ato.a_service, p_ato.a_max_brake
                )
                if spd is not None
                else p_ato.a_service
            )
            sig_decel = min(p_ato.a_signal_approach, learned_svc * 0.80)
            civil_ref = self.last_yel_lim if self.last_yel_lim is not None else self.last_white_lim
            with self.lock:
                sig_cap, force_45, sig_tag = self._caution_tracker.update(
                    now=now,
                    eff_y=eff_y,
                    has_red=has_red,
                    has_green=has_green,
                    stop_mark=stop_mark,
                    shunt_sig=shunt_sig,
                    dist_mi=dist_mi,
                    spd_mph=spd,
                    civil_ref_mph=civil_ref,
                    a_decel=sig_decel,
                    t_delay=p_ato.t_delay,
                    advanced_mode=(self.throttle_mode == "advanced"),
                )
        else:
            with self.lock:
                self._caution_tracker.reset()

        saved_disp = None
        if sig_cap is not None:
            if now - self.last_sig_save_t >= SIG_SAVE_INT:
                self.last_sig_save_t = now
                self.saved_sig_lim = sig_cap
                saved_disp = f"{sig_cap}"
        else:
            self.saved_sig_lim = None

        def _read_spd_lim():
            rp = self.region_profile
            lim_box = self._active_regions().get("speed_limit")
            if lim_box is None:
                return None, False, None
            s_img = grab_rgb(sct, lim_box, frame=frame)
            kw = self._ocr_kwargs()
            inv = rp.ocr_border > 0
            raw_n, _ = self._ocr_cache.get_or_compute(
                ("speed_limit", inv, kw["scale"], kw["border"], kw["median_filter"]),
                s_img,
                lambda im: ocr_speed_digits(
                    im,
                    inv=inv,
                    min_val=MIN_LIMIT,
                    max_val=MAX_LIMIT,
                    multiples_of_5=True,
                    **kw,
                ),
                now=now,
                max_age_s=8.0,
            )
            is_yel = has_color(s_img, "yellow")
            ocr_lim = raw_n if (raw_n is not None and MIN_LIMIT <= raw_n <= MAX_LIMIT) else None
            return raw_n, is_yel, ocr_lim

        lim_read = self._poll("speed_limit", now, _read_spd_lim, interval=self.app_settings.speed_limit_read_interval)
        if lim_read is not None:
            raw_n, raw_yel, raw_lim = lim_read
            ocr_lim, is_yel = self._lim_debouncer.update(raw_lim, raw_yel)
            self._last_lim_read = (raw_n, is_yel, ocr_lim)
        elif hasattr(self, "_last_lim_read"):
            raw_n, is_yel, ocr_lim = self._last_lim_read
        else:
            raw_n = ocr_lim = None
            is_yel = False

        # Record yellow speed limit in memory as the future target speed until we enter it.
        # Only adopt a yellow future limit when it is a reduction (or when no current limit is known),
        # so an upcoming higher speed limit does not cause premature acceleration in a lower zone.
        yel_lim = None
        if ocr_lim is not None:
            if is_yel:
                self._last_upcoming_lim = ocr_lim
                self._last_upcoming_seen_t = now
                if self.last_white_lim is None or ocr_lim < self.last_white_lim:
                    yel_lim = self.last_yel_lim = ocr_lim
                    self._last_yel_seen_t = now
            else:
                self.last_white_lim = ocr_lim
                if self._last_upcoming_lim is not None and (
                    ocr_lim == self._last_upcoming_lim or (now - self._last_upcoming_seen_t) > 60.0
                ):
                    self._last_upcoming_lim = None
                if self.last_yel_lim is not None:
                    entered_new_lim = ocr_lim <= self.last_yel_lim
                    expired = (now - self._last_yel_seen_t) > 60.0 and (spd is None or spd <= self.last_yel_lim + 5)
                    if entered_new_lim or expired:
                        self.last_yel_lim = None
        elif is_yel and raw_n is not None and MIN_LIMIT <= raw_n <= MAX_LIMIT:
            yel_lim = self.last_yel_lim = raw_n
            self._last_upcoming_lim = raw_n
            self._last_yel_seen_t = now
            self._last_upcoming_seen_t = now

        # Keep remembered yellow future speed limit active even if HUD stops flashing yellow
        if yel_lim is None and self.last_yel_lim is not None:
            yel_lim = self.last_yel_lim

        eff_low = eff_low_tag = None
        base_other = resolve_tier(self.last_white_lim, yel_lim or self.last_yel_lim, sig_cap or self.saved_sig_lim, None)[0]
        if self.auto_limit:
            if force_45:
                self.last_yel_lim = None
            elif plat_cap is not None and self.throttle_mode != "advanced":
                if base_other is not None and base_other < plat_cap:
                    eff_low, eff_low_tag = base_other, f"既有較低限速{base_other}（小於新限速{plat_cap}）"
                else:
                    eff_low, eff_low_tag = plat_cap, f"{plat_tag} 新限速{plat_cap}"
            else:
                if yel_lim is not None:
                    self.last_yel_lim = yel_lim
                act_y = yel_lim if yel_lim is not None else self.last_yel_lim
                if act_y is not None and sig_cap is not None and act_y < sig_cap:
                    sig_cap = saved_disp = yel_lim = None
                    eff_low, eff_low_tag = act_y, f"更低黃色限速{act_y}"
                elif self.last_white_lim is not None and sig_cap is not None and self.last_white_lim < sig_cap:
                    sig_cap = saved_disp = None
                    eff_low, eff_low_tag = self.last_white_lim, f"既有較低限速{self.last_white_lim}"

        norm_lim = None if (self.auto_limit and (force_45 or eff_low is not None or yel_lim is not None or sig_cap is not None)) else self.last_white_lim
        target, src = resolve_tier(norm_lim, yel_lim, sig_cap, eff_low)

        if force_45:
            target, src, disp = 45, "signal", "45"
        else:
            cands = [v for v in (yel_lim, self.last_yel_lim, sig_cap, self.saved_sig_lim) if v is not None]
            if plat_cap is not None and target == plat_cap and (yel_lim is not None or self.last_yel_lim is not None):
                disp = f"{target} (黃)"
            elif ocr_lim is not None and not is_yel and cands and ocr_lim < max(cands):
                target, src, disp = ocr_lim, "limit", f"{ocr_lim}"
            elif self.auto_limit and target is not None:
                if src == "lower":
                    is_y = (yel_lim is not None or self.last_yel_lim is not None) and (target == (yel_lim if yel_lim is not None else self.last_yel_lim))
                    disp = f"{target} (黃)" if is_y else f"{target}"
                elif src == "signal" and saved_disp is not None:
                    disp = saved_disp
                elif src == "yellow" and self.last_white_lim is not None and self.last_white_lim > target:
                    disp = f"{self.last_white_lim}→{target} (黃)"
                else:
                    disp = f"{target} (黃)" if src == "yellow" else f"{target}"
            else:
                val = norm_lim if norm_lim is not None else ocr_lim
                disp = f"{val}" if val is not None else "--"

        return {
            "disp": disp,
            "target": target,
            "src": src,
            "sig_cap": sig_cap,
            "sig_tag": sig_tag,
            "low_tag": eff_low_tag,
            "force_45": force_45,
            "has_red": has_red,
            "red_close": red_close,
            "red_hold": self.red_stopped_hold and has_red and not red_beyond_plat,
            "red_beyond_plat": red_beyond_plat,
            "shunt_sig": shunt_sig,
        }

    def _run_advanced_step(
        self,
        now,
        spd,
        lim,
        arr_act,
        at_plat,
        no_accel,
        is_stopped,
        arr_mi=None,
        dist_mi=None,
        stop_mark=False,
        creep_forward=False,
    ):
        with self.lock:
            if (
                (now - self.last_adv_t) < self.app_settings.adv_control_interval
                or self.adv_ctrl.busy
                or self._adv_worker_inflight
            ):
                return
            self.last_adv_t = now
            self._adv_worker_inflight = True

        # "in x miles" in the timetable (arr_mi) is to the START of the platform, NOT the stop mark.
        # Only the stop mark's own distance (dist_mi when stop_mark is True, or dead-reckoned on dropout)
        # is the actual stopping point.
        stop_dist_m, mark_force_stop, eff_no_accel = resolve_stop_mark_control(
            stop_mark=stop_mark,
            dist_mi=dist_mi,
            at_plat=at_plat,
            now=now,
            spd_mph=spd,
            last_stop_mark_m=self._last_stop_mark_m,
            last_stop_mark_t=self._last_stop_mark_t,
            nodist_since=self._stop_mark_nodist_since,
            door_prompt_seen=self.door_prompt_seen,
            creep_forward=creep_forward,
        )
        plat_start_dist_m = (arr_mi * METERS_PER_MILE) if (arr_act and arr_mi is not None and not at_plat) else None
        red_dist_m = (dist_mi * METERS_PER_MILE) if (lim["has_red"] and dist_mi is not None) else None
        red_beyond_plat = bool(
            lim.get("red_beyond_plat")
            or (
                red_dist_m is not None
                and plat_start_dist_m is not None
                and not at_plat
                and red_dist_m > plat_start_dist_m
                and red_dist_m > 28.0
            )
        )

        departing_goa2 = self.goa_ctrl.is_departing
        eff_at_plat = False if departing_goa2 else at_plat
        if departing_goa2:
            stop_dist_m = None
            mark_force_stop = False
            eff_no_accel = False

        red_close = bool(lim.get("red_close", red_dist_m is None or red_dist_m <= 65.0))
        force_stop = False if creep_forward else bool(
            (lim["red_hold"] and not red_beyond_plat)
            or self.goa_ctrl.is_holding_departure
            or (lim["target"] == 0)
            or (lim["has_red"] and spd == 0 and red_close and not red_beyond_plat)
            or (lim["has_red"] and red_dist_m is None)
            or mark_force_stop
            or (eff_at_plat and (is_stopped or self.door_prompt_seen))
        )

        # Platform creep curve inside ATOController caps and decays target speed when at_plat=True.
        eff_target = lim["target"]

        if (no_accel and not departing_goa2) or force_stop:
            eff_no_accel = True

        in_eb_now = bool(self._gauge_in_eb or self.adv_ctrl.eb_active)
        speeding_now = bool(self._speeding_warning or now < self._speeding_warning_until)

        desired = self.adv_ctrl.compute_desired_position(
            target_speed=eff_target,
            now_speed=spd,
            spd_change_dir=self.spd_change_dir,
            force_stop=force_stop,
            no_accel=eff_no_accel,
            now_time=now,
            stop_dist_m=stop_dist_m,
            red_dist_m=red_dist_m,
            plat_start_dist_m=plat_start_dist_m,
            at_plat=eff_at_plat,
            stop_mark=False if departing_goa2 else stop_mark,
            creep_forward=creep_forward,
            caution_active=(lim.get("sig_cap") is not None),
            shunt_sig=bool(lim.get("shunt_sig")),
            in_eb=in_eb_now,
            speeding_warning=speeding_now,
            stop_dist_live=(dist_mi is not None),
        )
        dec = self.adv_ctrl.last_decision
        regime_tag = f" [{dec.regime}]" if dec is not None else ""
        shown_tgt = (
            int(round(dec.v_ref_mph))
            if (dec is not None and dec.v_ref_mph is not None)
            else lim["target"]
        )

        with self.lock:
            step_gen = self._adv_step_gen

        def _step_still_valid() -> bool:
            with self.lock:
                return (
                    not self.stop_ev.is_set()
                    and self._adv_step_gen == step_gen
                    and self.auto_drive
                    and self.auto_limit
                    and self.throttle_mode == "advanced"
                    and not self._hud_occluded
                )

        def _worker():
            try:
                if not _step_still_valid():
                    return
                eb_req = bool(dec is not None and dec.emergency_brake)
                if eb_req:
                    # Preempt any active 5s power hold immediately so EB can take focus
                    self._power_hold_done.set()
                    # If already in EB (or still within the post-engage animation grace), do not re-hold 'E'
                    if self.adv_ctrl.eb_active or self._gauge_in_eb:
                        self._ui(hdl=f"Handle: {self.adv_ctrl.format_handle()}")
                        return
                    self._eb_hold_done.clear()
                    moved = self.adv_ctrl.apply_emergency_brake(
                        True,
                        stop_ev=self.stop_ev,
                        hold_done_ev=self._eb_hold_done,
                    )
                    hdl = self.adv_ctrl.format_handle()
                    if moved:
                        self._eb_released_this_stop = False
                        dist_parts = []
                        if red_dist_m is not None:
                            dist_parts.append(f"紅燈 {red_dist_m:.0f}m")
                        if stop_dist_m is not None:
                            dist_parts.append(f"停車標 {stop_dist_m:.0f}m")
                        dist_desc = " / ".join(dist_parts) if dist_parts else "接近紅燈/停車標"
                        self._ui(
                            hdl=f"Handle: {hdl}",
                            alt=f"ATP 緊急制動 (EB)：現速 {spd}，{dist_desc}，自動觸發緊急煞車",
                        )
                    return
                if self.adv_ctrl.eb_active or self._gauge_in_eb:
                    # British Railway locks Emergency Brake until standstill (0 mph) and
                    # holds door-interlock brake while doors are open at a platform:
                    # never attempt EB release while moving or spam release/B3 while holding.
                    now_eb = time.monotonic()
                    doors_blocking_eb = bool(
                        self.doors_open
                        or self.close_doors_ready
                        or self.signal_bell_ready
                        or (self.open_doors_trig and (now_eb - self._last_open_doors_t) < 10.0)
                    )
                    if not should_release_eb_at_standstill(
                        spd=spd,
                        force_stop=force_stop,
                        doors_blocking_eb=doors_blocking_eb,
                        eb_released_this_stop=self._eb_released_this_stop,
                        now=now_eb,
                        last_eb_release_t=self._last_eb_release_t,
                    ):
                        self._ui(hdl=f"Handle: {self.adv_ctrl.format_handle()}")
                        return
                    if self.adv_ctrl.eb_grace_active(True):
                        self._ui(hdl=f"Handle: {self.adv_ctrl.format_handle()}")
                        return
                    # Force EB release when the in-game gauge indicates EB even if adv_ctrl.eb_active desynced
                    force_release = bool(self._gauge_in_eb and not self.adv_ctrl.eb_active)
                    released = self.adv_ctrl.apply_emergency_brake(
                        False,
                        force=force_release,
                        stop_ev=self.stop_ev,
                    )
                    if released:
                        self._gauge_in_eb = False
                        self._eb_released_this_stop = True
                        self._last_eb_release_t = time.monotonic()
                        self._ui(
                            hdl=f"Handle: {self.adv_ctrl.format_handle()}",
                            alt="已停穩 (0 mph)，自動解除緊急制動 (EB)",
                        )
                if not _step_still_valid():
                    return
                moved = self.adv_ctrl.apply_target_position(desired, stop_ev=self.stop_ev)
                hdl = self.adv_ctrl.format_handle()
                if moved:
                    self._ui(
                        hdl=f"Handle: {hdl}",
                        alt=f"進階油門（{self.train_profile.name}）{regime_tag}：現速 {spd} -> 目標 {shown_tgt}，手柄調整至 {hdl}",
                    )
                else:
                    self._ui(hdl=f"Handle: {hdl}")
            finally:
                with self.lock:
                    self._adv_worker_inflight = False

        self._spawn_worker(_worker)

    def _loop(self):
        hst = self._hud_loop_state
        hst.reset()
        hst.last_full_frame_t = 0.0

        self._ui(det="正在啟動畫面擷取（若為 Wayland，請在彈出視窗中選取 Sober）...")
        capturer = create_capturer()
        try:
            capturer.open()
        except Exception as e:
            self._ui(det=f"畫面擷取啟動失敗：{e}", alt=f"畫面擷取啟動失敗：{e}", alt_level="error")
            return

        try:
            sct = capturer
            with self.lock:
                self._capturer = sct
            while not self.stop_ev.is_set():
                reopen = False
                with self.lock:
                    if self._reopen_capturer:
                        self._reopen_capturer = False
                        reopen = True
                if reopen or sct is None:
                    if sct is not None:
                        with self.lock:
                            self._capturer = None
                        try:
                            sct.close()
                        except Exception:
                            logger.debug("Error closing old capturer", exc_info=True)
                        sct = None
                        capturer = None
                    new_cap = create_capturer()
                    try:
                        new_cap.open()
                        capturer = new_cap
                        sct = new_cap
                        with self.lock:
                            self._capturer = sct
                    except Exception as e:
                        try:
                            new_cap.close()
                        except Exception:
                            pass
                        self._ui(det=f"切換畫面擷取失敗：{e}", alt=f"切換畫面擷取失敗：{e}", alt_level="error")
                        self.stop_ev.wait(1.0)
                        continue
                if not self.monitoring:
                    time.sleep(0.15)
                    continue
                try:
                    now = time.monotonic()
                    with self.lock:
                        rp = self.region_profile
                        tp = self.train_profile
                    regs = rp.regions_for_control_mode(tp.control_mode)
                    need_full = (
                        self.goa_ctrl.mode == GoAMode.GOA4
                        or self.goa4_ctrl.state != "idle"
                        or (now - hst.last_full_frame_t) >= 2.0
                    )
                    if need_full:
                        frame = sct.grab_frame()
                        if frame is not None:
                            hst.last_full_frame_t = now
                            with self.lock:
                                self._latest_frame = frame
                    else:
                        hud_boxes = [box for k, box in regs.items() if k not in GOA4_REGION_KEYS]
                        frame = sct.grab_hud_frame(hud_boxes)
                    if frame is None:
                        time.sleep(LOOP_SLEEP)
                        continue
                    okw = self._ocr_kwargs()
                    inv_txt = rp.ocr_border > 0

                    # 若 key_busy 超過上限時間仍未釋放，強制解鎖避免後續指令無法觸發
                    with self.lock:
                        if self.key_busy and self.key_busy_since > 0 and (now - self.key_busy_since) > KEY_WORKER_MAX_SEC:
                            self.key_busy = False
                            self.key_busy_since = 0.0
                            self.last_act_t = now

                    live_gauge_ok = False
                    if tp.control_mode == "two_handle":
                        brake_box = regs.get("brake_gauge") or regs.get("throttle_gauge")
                        power_box = regs.get("power_gauge")
                        b_pos, b_in_eb = (
                            read_two_handle_brake_state(
                                grab_rgb(sct, brake_box, frame=frame),
                                brake_notches=tp.brake_notches,
                            )
                            if brake_box is not None
                            else (None, False)
                        )
                        p_pos = (
                            read_two_handle_power_bar(grab_rgb(sct, power_box, frame=frame))
                            if power_box is not None
                            else None
                        )
                        if p_pos is not None or b_pos is not None:
                            live_gauge_ok = True
                            self._live_gauge_seen = True
                            if not self.adv_ctrl.eb_grace_active(b_in_eb):
                                self._gauge_in_eb = bool(b_in_eb)
                            self.adv_ctrl.sync_from_two_handle_gauges(p_pos, b_pos, in_eb=b_in_eb)
                            if self.throttle_mode == "advanced":
                                self._ui(hdl=f"Handle: {self.adv_ctrl.format_handle()}")
                    elif "throttle_gauge" in regs:
                        g_pos, g_in_eb = read_throttle_bar_state(grab_rgb(sct, regs["throttle_gauge"], frame=frame))
                        if g_pos is not None:
                            live_gauge_ok = True
                            self._live_gauge_seen = True
                            if not self.adv_ctrl.eb_grace_active(g_in_eb):
                                self._gauge_in_eb = bool(g_in_eb)
                            self.adv_ctrl.sync_from_gauge(g_pos, in_eb=g_in_eb)
                            if self.throttle_mode == "advanced":
                                self._ui(hdl=f"Handle: {self.adv_ctrl.format_handle()}")

                    # Zero-lag HUD occlusion check (e.g. in-game Map 'M' or pause menu hiding
                    # the bottom driving HUD): when the throttle/brake gauge vanishes, verify
                    # speed & speed-limit digits immediately before reading signals so map pixels
                    # can NEVER clear red_stopped_hold or trigger P4/4 / fake STOP MK.
                    has_gauge_box = (
                        bool(regs.get("brake_gauge") or regs.get("throttle_gauge") or regs.get("power_gauge"))
                        if tp.control_mode == "two_handle"
                        else ("throttle_gauge" in regs)
                    )
                    if has_gauge_box and not live_gauge_ok:
                        probe_spd_box = regs.get("now_speed")
                        probe_lim_box = regs.get("speed_limit")
                        probe_spd = (
                            self._ocr_cache.get_or_compute(
                                ("probe_now_speed", inv_txt, okw["scale"], okw["border"], okw["median_filter"]),
                                grab_rgb(sct, probe_spd_box, frame=frame),
                                lambda im: ocr_speed_digits(
                                    im,
                                    inv=inv_txt,
                                    min_val=0,
                                    max_val=MAX_LIMIT,
                                    multiples_of_5=False,
                                    **okw,
                                )[0],
                                now=now,
                                max_age_s=2.0,
                            )
                            if probe_spd_box is not None
                            else None
                        )
                        probe_lim = (
                            None
                            if (probe_spd is not None or probe_lim_box is None)
                            else self._ocr_cache.get_or_compute(
                                ("probe_speed_limit", inv_txt, okw["scale"], okw["border"], okw["median_filter"]),
                                grab_rgb(sct, probe_lim_box, frame=frame),
                                lambda im: ocr_speed_digits(
                                    im,
                                    inv=inv_txt,
                                    min_val=MIN_LIMIT,
                                    max_val=MAX_LIMIT,
                                    multiples_of_5=True,
                                    **okw,
                                )[0],
                                now=now,
                                max_age_s=2.0,
                            )
                        )
                        if is_hud_occluded(
                            has_gauge_box=has_gauge_box,
                            live_gauge_ok=live_gauge_ok,
                            probe_spd=probe_spd,
                            probe_lim=probe_lim,
                        ):
                            self._last_raw_spd_ok = False
                            if not self._hud_occluded:
                                self._hud_occluded = True
                                self._ui(alt="駕駛 HUD 被遮擋（地圖/選單開啟中），暫停油門控制並保持安全狀態")
                            if need_full:
                                with self._pointer_lock:
                                    act = self.goa4_ctrl.step(
                                        frame,
                                        False,
                                        now,
                                        active=(self.goa_ctrl.mode == GoAMode.GOA4),
                                        regions=regs,
                                    )
                                if act is not None and act.log_message:
                                    self._ui(alt=act.log_message)
                                if act is not None and act.consist_stats is not None:
                                    self._apply_consist_stats(act.consist_stats)
                                elif act is not None and act.consist_length is not None:
                                    self._apply_partial_consist_length(act.consist_length)
                                if act is not None and act.pause_ato and self.auto_drive:
                                    self._set_auto_drive(False, "偵測到路線結束/選路畫面，暫停自動駕駛")
                                if act is not None and act.reset_route_state:
                                    self._reset_route_state()
                            self._push_cab_telemetry()
                            time.sleep(LOOP_SLEEP)
                            continue
                    if self._hud_occluded:
                        self._hud_occluded = False
                        self._ui(alt="駕駛 HUD 已恢復顯示，繼續監測與控制")

                    remind_box = regs.get("remindUI")
                    if self.remindUI and remind_box is not None:
                        if self.adv_ctrl.busy and self.adv_ctrl.eb_active and not self._eb_hold_done.is_set():
                            eb_prog = read_power_prompt_progress(grab_rgb(sct, remind_box, frame=frame))
                            if eb_prog is not None and eb_prog >= 0.95:
                                self._eb_hold_done.set()

                        active_power_flag = self._power_hold_active
                        if active_power_flag is not None and not self._power_hold_done.is_set():
                            r_img_live = grab_rgb(sct, remind_box, frame=frame)
                            prog = read_power_prompt_progress(r_img_live)
                            if prog is not None and prog >= 0.96:
                                self._power_hold_done.set()
                            elif prog is not None:
                                self._power_hold_miss_cnt = 0
                            elif (now - self._power_hold_last_ocr_t) >= 0.12:
                                self._power_hold_last_ocr_t = now
                                live_txt = ocr_img(r_img_live, psm=6, inv=True, **okw)
                                live_flags = classify_remind_ui(live_txt)
                                if not live_flags.get(active_power_flag):
                                    self._power_hold_miss_cnt += 1
                                    if self._power_hold_miss_cnt >= 2:
                                        self._power_hold_done.set()
                                else:
                                    self._power_hold_miss_cnt = 0

                        def _read_remind():
                            r_img = grab_rgb(sct, remind_box, frame=frame)
                            return self._ocr_cache.get_or_compute(
                                ("remindUI", okw["scale"], okw["border"], okw["median_filter"]),
                                r_img,
                                lambda im: ocr_img(im, psm=6, inv=True, **okw),
                                now=now,
                                max_age_s=6.0,
                            )

                        remind_raw = self._poll("remindUI", now, _read_remind)
                        if remind_raw is not None:
                            rflags = classify_remind_ui(remind_raw)
                            self.power_ctrl.on_remind_flags(rflags, now)
                            self._last_no_power_flag = bool(rflags.get("no_power"))

                            if rflags.get("speeding"):
                                self._speeding_warning = True
                                self._speeding_warning_until = now + 1.5
                                if not self._speeding_logged:
                                    self._speeding_logged = True
                                    self._ui(alt="remindUI 偵測到超速警告 (You are speeding!)，立即強制減速至限速以下")
                            else:
                                self._speeding_warning = False
                                if now >= self._speeding_warning_until:
                                    self._speeding_logged = False

                            if rflags.get("emergency_brake_released"):
                                self._gauge_in_eb = False
                                if self.prev_spd is None or self.prev_spd <= 0.5:
                                    self._eb_released_this_stop = True
                                with self.adv_ctrl._lock:
                                    if not self.adv_ctrl.busy:
                                        self.adv_ctrl.eb_active = False
                                if not self._eb_released_trig:
                                    self._eb_released_trig = True
                                    self._ui(alt="remindUI 偵測到 Emergency brake released，緊急制動已解除")
                            else:
                                self._eb_released_trig = False

                            if rflags.get("signal_cleared") and self.red_stopped_hold and not self._live_flags.get("has_red"):
                                self.red_stopped_hold = False
                                self._red_clear_streak = 0
                                self._ui(alt=f"remindUI 偵測到訊號轉亮（{remind_raw}），解除紅燈停定保持")
                            if rflags["door_prompt"]:
                                self.door_prompt_seen = True
                                if self._creep_active:
                                    self._creep_active = False
                                    self._creep_cooldown_until = now + 2.0
                                    self._ui(alt=f"已偵測到車門提示（{remind_raw}），停止微調前進")

                            if rflags["open_doors"]:
                                self.open_doors_ready = True
                                self.doors_open = False
                                self.close_doors_ready = False
                                can_retry_open = (not self.open_doors_trig) or ((now - self._open_doors_sent_t) >= 2.5)
                                if self._auto_doors_enabled() and can_retry_open:
                                    is_retry = self.open_doors_trig
                                    self.open_doors_trig = True
                                    self._open_doors_sent_t = now
                                    self._last_open_doors_t = now
                                    self.plat_t_done = True
                                    self._spawn_worker(press_key, args=("t", 0.10))
                                    retry_tag = "（重試）" if is_retry else ""
                                    self._ui(alt=f"remindUI 偵測到 Open doors（{remind_raw}），已按 T 鍵開門{retry_tag}")
                            else:
                                self.open_doors_ready = False
                                self.open_doors_trig = False
                                self._open_doors_sent_t = 0.0

                            if rflags["doors_open"]:
                                if not self.doors_open:
                                    self.doors_open = True
                                    self.open_doors_ready = False
                                    self.close_doors_ready = False
                                    self.close_doors_trig = False
                                    self._close_doors_sent_t = 0.0
                                    self._ui(alt=f"remindUI 偵測到 Doors open（上客中：{remind_raw}）")
                            elif self.doors_open and not rflags["close_doors"]:
                                self.doors_open = False

                            if rflags["close_doors"]:
                                self.open_doors_ready = False
                                self.doors_open = False
                                if not self.close_doors_ready:
                                    self.close_doors_ready = True
                                    self._ui(alt=f"remindUI 偵測到 Close doors / loading complete（上客完成）")
                                can_retry_close = (not self.close_doors_trig) or ((now - self._close_doors_sent_t) >= 3.5)
                                if should_send_remind_close_doors(
                                    auto_doors_enabled=self._auto_doors_enabled(),
                                    can_retry_close=can_retry_close,
                                    has_depart=self._has_depart,
                                    depart_notified=(self.notified_hm is not None),
                                    now=now,
                                    depart_t3_sent_t=self._depart_t3_sent_t,
                                ):
                                    is_retry = self.close_doors_trig
                                    self.close_doors_trig = True
                                    self._close_doors_sent_t = now
                                    self.plat_braked = self.plat_decel = self.plat_t_done = False
                                    self._spawn_worker(press_t3, args=(self.stop_ev,))
                                    retry_tag = "（重試）" if is_retry else ""
                                    self._ui(alt=f"上客完成（Close doors），按 T 鍵關門{retry_tag}")
                            else:
                                self.close_doors_trig = False
                                self._close_doors_sent_t = 0.0

                            if rflags["signal_bell"]:
                                self.open_doors_ready = False
                                self.doors_open = False
                                self.close_doors_ready = False
                                self.signal_bell_ready = True
                                can_retry_bell = (not self.signal_bell_trig) or ((now - self._signal_bell_sent_t) >= 2.5)
                                if self._auto_doors_enabled() and can_retry_bell:
                                    is_retry = self.signal_bell_trig
                                    self.signal_bell_trig = True
                                    self._signal_bell_sent_t = now
                                    self.plat_braked = self.plat_decel = self.plat_t_done = False
                                    self._spawn_worker(press_key, args=("t", 0.10))
                                    retry_tag = "（重試）" if is_retry else ""
                                    self._ui(alt=f"remindUI 偵測到 Signal Bell（{remind_raw}），已按 T 鍵鳴鈴發車{retry_tag}")
                            else:
                                self.signal_bell_ready = False
                                self.signal_bell_trig = False
                                self._signal_bell_sent_t = 0.0

                            if rflags["cancel_aws"]:
                                can_retry_aws = (not self.aws_trig) or ((now - self._aws_sent_t) >= 2.0)
                                if can_retry_aws:
                                    is_retry = self.aws_trig
                                    self.aws_trig = True
                                    self._aws_sent_t = now
                                    self._aws_caution_latched = True
                                    # Abort any active 5s power hold immediately so AWS Q is not delayed
                                    self._power_hold_done.set()
                                    self._spawn_worker(press_key, args=("q", 0.10))
                                    retry_tag = "（重試）" if is_retry else ""
                                    self._ui(alt=f"偵測到 Cancel AWS（{remind_raw}），已按 Q 鍵{retry_tag}")
                            else:
                                self.aws_trig = False
                                self._aws_sent_t = 0.0

                            if self.goa_ctrl.auto_doors_enabled and self._power_hold_active is None:
                                if rflags.get("start_engines") and (now - self._last_start_engines_t) >= 1.5:
                                    self._start_power_hold("start_engines", "o", "Start Engines")
                                elif rflags.get("stop_engines") and (now - self._last_start_engines_t) >= 1.5:
                                    self._start_power_hold("stop_engines", "o", "Stop Engines")
                                elif rflags.get("lower_pantograph") and (now - self._last_pantograph_t) >= 1.5:
                                    self._start_power_hold("lower_pantograph", "p", "Lower Pantograph")
                                elif rflags.get("raise_pantograph") and (now - self._last_pantograph_t) >= 1.5:
                                    self._start_power_hold("raise_pantograph", "p", "Raise Pantograph")
                                elif rflags.get("enable_battery") and (now - self._last_battery_t) >= 1.5:
                                    self._start_power_hold("enable_battery", "9", "Enable Battery")
                                elif rflags.get("disable_battery") and (now - self._last_battery_t) >= 1.5:
                                    self._start_power_hold("disable_battery", "9", "Disable Battery")

                            if rflags["door_closed"]:
                                self.open_doors_ready = False
                                self.open_doors_trig = False
                                self._last_open_doors_t = 0.0
                                self.doors_open = False
                                self.close_doors_ready = False
                                self.close_doors_trig = False
                                self.signal_bell_ready = False
                                self.signal_bell_trig = False
                                if not self.door_closed_trig:
                                    self.door_closed_trig = True
                                    self.plat_braked = self.plat_decel = self.plat_t_done = False
                                    self.last_yel_lim = None
                                    self._last_stop_mark_m = None
                                    self._last_stop_mark_t = 0.0
                                    self._stop_mark_nodist_since = 0.0
                                    self._reset_targets(True, False)
                                    if self.goa_ctrl.mode == GoAMode.GOA2:
                                        self.goa_ctrl.on_doors_closed_detected()
                                        self._ui(
                                            alt=f"GoA2：偵測到 Door Closed（{remind_raw}），請按 ATO START（或 {self.app_settings.ato_start_hotkey}）發車"
                                        )
                                    else:
                                        with self.lock:
                                            self.door_closed_fast_start = True
                                            for k in ("now_speed", "speed_limit", "arrsta", "signal", "distance"):
                                                self.read_times.pop(k, None)
                                        if not self.auto_drive:
                                            self._set_auto_drive(True, f"remindUI 偵測到 Door Closed（{remind_raw}），立即監測限速並開始加速")
                                        else:
                                            self._ui(alt=f"remindUI 偵測到 Door Closed（{remind_raw}），立即監測限速並開始加速")
                            else:
                                self.door_closed_trig = False

                    door_closed_now = self.door_closed_fast_start
                    if door_closed_now:
                        self.door_closed_fast_start = False

                    just_started = self.drive_just_enabled
                    if just_started:
                        self.drive_just_enabled = False

                    if door_closed_now or just_started:
                        with self.lock:
                            for k in ("now_speed", "speed_limit", "arrsta", "signal", "distance"):
                                self.read_times.pop(k, None)

                    spd_ok, spd, spd_changing, spd_moving_down, now_disp = self._read_speed(sct, now, frame=frame)

                    zero_spd_now = bool(self.auto_drive and spd == 0)
                    fast_accel_trigger = bool(door_closed_now or just_started or zero_spd_now)

                    def _read_depart():
                        dep_box = regs.get("depart")
                        if dep_box is None:
                            return ""
                        d_img = grab_rgb(sct, dep_box, frame=frame)
                        return self._ocr_cache.get_or_compute(
                            ("depart", inv_txt, okw["scale"], okw["border"], okw["median_filter"]),
                            d_img,
                            lambda im: ocr_img(im, inv=inv_txt, **okw),
                            now=now,
                        )

                    dep_raw = self._poll("depart", now, _read_depart)
                    if dep_raw is not None:
                        dep_low = dep_raw.lower()
                        self._has_depart = "depart" in dep_low
                        self._is_pass_station = bool(re.search(r"\bpass\b", dep_low))
                    has_depart = self._has_depart
                    is_pass_station = self._is_pass_station

                    arr_ok, a_act, a_plat, a_nxt, a_plat_cap, a_plat_tag, a_no_acc, a_mi = self._read_arrsta(
                        sct, now, frame=frame, is_pass=is_pass_station
                    )
                    if arr_ok:
                        hst.last_arr_state = (a_act, a_plat, a_nxt, a_plat_cap, a_plat_tag, a_no_acc, a_mi)
                    arr_act, at_plat, nxt_disp, plat_cap, plat_tag, no_accel, arr_mi = hst.last_arr_state

                    def _read_signal_box():
                        sig_box = regs.get("signal")
                        if sig_box is None:
                            return (0, 0, 0, 0), False, False, False
                        sig_img = grab_rgb(sct, sig_box, frame=frame)
                        dots = count_dots(sig_img, min_area=rp.min_dot_area)
                        shunt = has_shunt_signal(sig_img, dots=dots, min_area=rp.min_dot_area)
                        stop_m = False if shunt else has_stop_mark(
                            sig_img,
                            dots=dots,
                            min_area=rp.min_dot_area,
                            shunt_sig=shunt,
                        )
                        return dots, stop_m, shunt, has_bright(sig_img, th=95, ratio=0.02)

                    sig_read = self._poll("signal", now, _read_signal_box)
                    if sig_read is not None:
                        hst.last_dots, hst.last_stop_mark, hst.last_shunt_sig, hst.last_sig_ink = sig_read
                    y_dots, r_dots, l_dots, g_dots = hst.last_dots
                    stop_mark = hst.last_stop_mark
                    shunt_sig = hst.last_shunt_sig

                    has_red_sig = bool(not stop_mark and not shunt_sig and r_dots >= 1)
                    if has_red_sig and not hst.prev_has_red_sig:
                        # Signal aspect just transitioned to RED (e.g. just passed a single-yellow
                        # signal at 0..15 m into a new block whose red signal is 0.4-1.0 mi ahead):
                        # discard the stale distance from the previous signal and force a fresh read.
                        hst.last_dist_mi = None
                        hst.last_dist_t = 0.0
                        hst.dist_none_streak = 0
                        hst.dist_drop_cand_m = None
                        hst.dist_drop_streak = 0
                        hst.red_appeared_t = now
                        hst.red_close_confirm = 0
                        with self.lock:
                            self.read_times.pop("distance", None)
                    elif not has_red_sig:
                        hst.red_close_confirm = 0
                    hst.prev_has_red_sig = has_red_sig

                    allow_plain_m = bool(arr_act or at_plat or stop_mark or has_red_sig or self._creep_active)
                    def _read_distance():
                        dst_box = regs.get("distance")
                        if dst_box is None:
                            return ""
                        dst_img = grab_rgb(sct, dst_box, frame=frame)
                        return self._ocr_cache.get_or_compute(
                            ("distance", allow_plain_m),
                            dst_img,
                            lambda im: ocr_dist_variants(
                                im,
                                validator=lambda t: parse_signal_distance(t, allow_plain_meters=allow_plain_m)[0] is not None,
                                whitelist="0123456789.inmlesydftcCoOYDMILES",
                            ),
                            now=now,
                        )

                    dist_read = self._poll("distance", now, _read_distance)
                    p_mi = p_unit = p_m = None
                    if dist_read is not None:
                        p_mi, p_unit, p_m = parse_signal_distance(dist_read, allow_plain_meters=allow_plain_m)
                    dist_mi, sig_disp = update_distance_state(
                        hst,
                        now=now,
                        dist_read=dist_read,
                        p_mi=p_mi,
                        p_unit=p_unit,
                        p_m=p_m,
                        spd=spd,
                        has_red_sig=has_red_sig,
                        at_plat=bool(at_plat),
                        stop_mark=bool(stop_mark),
                        creep_active=bool(self._creep_active),
                    )

                    # Contextual fallback for unusual stop mark designs: when approaching/at a stopping
                    # platform with no colour-light aspect (r/g/y == 0; white l_dots allowed), treat as stop mark.
                    no_aspect_dots = (y_dots == 0 and r_dots == 0 and g_dots == 0)
                    if (
                        not stop_mark
                        and not shunt_sig
                        and not is_pass_station
                        and no_aspect_dots
                        and hst.last_sig_ink
                        and (
                            (
                                (at_plat or (arr_act and arr_mi is not None and arr_mi <= 0.25))
                                and dist_mi is not None
                                and dist_mi <= 0.30
                            )
                            or (
                                at_plat
                                and self._last_stop_mark_m is not None
                                and (now - self._last_stop_mark_t) <= 6.0
                            )
                        )
                    ):
                        stop_mark = True

                    if stop_mark and dist_mi is not None:
                        cand_m = dist_mi * METERS_PER_MILE
                        elapsed_sm = max(0.0, now - self._last_stop_mark_t) if self._last_stop_mark_t > 0.0 else 999.0
                        spd_mps_sm = (float(spd) if spd is not None else 35.0) * 0.44704
                        expected_sm = (
                            max(0.0, self._last_stop_mark_m - spd_mps_sm * elapsed_sm)
                            if self._last_stop_mark_m is not None
                            else None
                        )
                        # Reject impossible single-frame upward or downward distance jump on a stop mark
                        bad_up_jump = (
                            self._last_stop_mark_m is not None
                            and self._last_stop_mark_m <= 60.0
                            and elapsed_sm <= 2.5
                            and cand_m > self._last_stop_mark_m + 40.0
                        )
                        bad_down_jump = (
                            expected_sm is not None
                            and elapsed_sm <= 6.0
                            and cand_m < expected_sm - max(25.0, spd_mps_sm * elapsed_sm * 0.5 + 15.0)
                        )
                        if bad_up_jump or bad_down_jump:
                            dist_mi = None
                            if self._stop_mark_nodist_since == 0.0:
                                self._stop_mark_nodist_since = now
                        else:
                            self._last_stop_mark_m = cand_m
                            self._last_stop_mark_t = now
                            self._stop_mark_nodist_since = 0.0
                    elif stop_mark and dist_mi is None:
                        if self._stop_mark_nodist_since == 0.0:
                            self._stop_mark_nodist_since = now
                    elif shunt_sig:
                        self._stop_mark_nodist_since = 0.0
                        self._last_stop_mark_m = None
                    else:
                        self._stop_mark_nodist_since = 0.0
                        if spd is not None and spd > 6 and not arr_act and not at_plat:
                            self._last_stop_mark_m = None

                    lim = self._resolve_limit(
                        sct, now, spd, dist_mi, y_dots, r_dots, l_dots, g_dots,
                        plat_cap, plat_tag, frame=frame, stop_mark=stop_mark, shunt_sig=shunt_sig,
                        arr_act=arr_act, at_plat=at_plat, arr_mi=arr_mi,
                    )
                    self._live_flags = {
                        "has_red": bool(lim["has_red"]),
                        "red_hold": bool(lim["red_hold"]),
                        "shunt_sig": bool(shunt_sig),
                        "stop_mark": bool(stop_mark),
                        "at_plat": bool(at_plat),
                        "arr_act": bool(arr_act),
                        "arr_mi": arr_mi,
                        "sig_cap": lim["sig_cap"],
                    }
                    # Update GoA2 state machine & cab display telemetry fields
                    self.goa_ctrl.update(
                        auto_drive=self.auto_drive,
                        speed_mph=float(spd) if spd is not None else None,
                        at_plat=bool(at_plat),
                        doors_open=self.doors_open,
                        open_doors_ready=self.open_doors_ready,
                        close_doors_ready=self.close_doors_ready,
                        signal_bell_ready=self.signal_bell_ready,
                        has_red=bool(lim["has_red"]),
                        red_hold=bool(lim["red_hold"]),
                    )

                    # GoA4 route-completion guard, route continuation, and passive Consist Stats
                    live_lim_raw = getattr(self, "_last_lim_read", (None, False, None))[0]
                    hud_visible = bool(
                        self._last_raw_spd_ok
                        or (live_lim_raw is not None)
                        or (dist_mi is not None)
                    )
                    if need_full:
                        with self._pointer_lock:
                            act = self.goa4_ctrl.step(
                                frame,
                                hud_visible,
                                now,
                                active=(self.goa_ctrl.mode == GoAMode.GOA4),
                                regions=regs,
                            )
                    else:
                        act = None
                    if act is not None and act.log_message:
                        self._ui(alt=act.log_message)
                    if act is not None and act.consist_stats is not None:
                        self._apply_consist_stats(act.consist_stats)
                    elif act is not None and act.consist_length is not None:
                        self._apply_partial_consist_length(act.consist_length)
                    if act is not None and act.pause_ato and self.auto_drive:
                        self._set_auto_drive(False, "偵測到路線結束/選路畫面，暫停自動駕駛")
                    if act is not None and act.reset_route_state:
                        self._reset_route_state()
                    if act is not None and act.resume_ato and not self.auto_drive:
                        self._set_auto_drive(True, "GoA4 已完成新路線載入，恢復自動駕駛")

                    goa4_blocking = bool((act is not None and act.pause_ato) or self.goa4_ctrl.state != "idle")
                    if (
                        need_full
                        and not goa4_blocking
                        and self.goa_ctrl.auto_doors_enabled
                        and (now - self._last_guard_req_check_t) >= 1.0
                        and (now - self._last_guard_req_click_t) >= 3.0
                    ):
                        self._last_guard_req_check_t = now
                        accept_pos = find_guard_request_accept_button(frame)
                        if accept_pos is not None:
                            with self._pointer_lock:
                                clicked = bool(
                                    self.goa4_ctrl._pointer.click(
                                        accept_pos[0], accept_pos[1], (frame.width, frame.height)
                                    )
                                )
                                if clicked:
                                    park_cursor(self.goa4_ctrl._pointer, (frame.width, frame.height))
                            self._last_guard_req_click_t = now
                            if clicked:
                                self._ui(alt="偵測到 Guard Request，已自動點擊 Accept")
                            else:
                                self._ui(alt="偵測到 Guard Request，但點擊 Accept 失敗", alt_level="warn")
                    if not goa4_blocking and self.power_ctrl.is_multimode:
                        # Poll bottom-right timetable station names slowly (1.5 s) for bi-mode/tri-mode switching
                        dep_r = regs.get("depart")
                        arr_r = regs.get("arrsta")
                        thm_r = regs.get("target_hm")
                        if dep_r and arr_r and thm_r:
                            st_w = int(thm_r["left"]) - int(dep_r["left"])
                            st_h = int(arr_r["top"]) - int(dep_r["top"])
                            if st_w >= 40 and st_h >= 24:
                                st_box = {
                                    "left": int(dep_r["left"]),
                                    "top": int(dep_r["top"]),
                                    "width": st_w,
                                    "height": st_h,
                                }

                                def _read_stations():
                                    s_img = grab_rgb(sct, st_box, frame=frame)
                                    raw_st = self._ocr_cache.get_or_compute(
                                        ("timetable_stations",),
                                        s_img,
                                        lambda im: ocr_img(im, psm=6, inv=True, scale=3, border=12),
                                        now=now,
                                        max_age_s=6.0,
                                    )
                                    return parse_timetable_stations(raw_st)

                                st_res = self._poll("timetable_stations", now, _read_stations, interval=1.5)
                                if st_res is not None:
                                    c_st, t_st = st_res
                                    if c_st:
                                        self._cur_station_name = c_st
                                    if t_st is not None or c_st:
                                        self._then_station_name = t_st

                        if self.goa_ctrl.auto_doors_enabled:
                            dec_last = self.adv_ctrl.last_decision
                            p_act = self.power_ctrl.step(
                                now=now,
                                current_station=self._cur_station_name,
                                then_station=self._then_station_name,
                                dist_mi=arr_mi if arr_mi is not None else dist_mi,
                                at_plat=bool(at_plat),
                                speed_mph=float(spd) if spd is not None else None,
                                target_speed_mph=float(lim["target"]) if lim["target"] is not None else None,
                                handle_pos=self.adv_ctrl.handle_pos,
                                a_hat=dec_last.a_hat if dec_last is not None else 0.0,
                                force_stop=bool(lim["red_hold"] or lim["has_red"] or self.goa_ctrl.is_holding_departure),
                                hold_busy=(self._power_hold_active is not None),
                                no_power_now=self._last_no_power_flag,
                            )
                            if p_act is not None:
                                self._start_power_hold(p_act.flag, p_act.key, p_act.label, reason=p_act.reason)
                    if not goa4_blocking:
                        if lim["has_red"]:
                            self._last_sig_aspect = "RED"
                        elif shunt_sig:
                            self._last_sig_aspect = "SHUNT"
                        elif y_dots >= 2:
                            self._last_sig_aspect = "YY"
                        elif y_dots >= 1:
                            self._last_sig_aspect = "Y"
                        elif g_dots >= 1:
                            self._last_sig_aspect = "GREEN"
                        else:
                            self._last_sig_aspect = "UNKNOWN"

                        # Prefer signal/stop-mark distance for the Planning Area marker so an
                        # EOA RED or SIG marker is plotted at its actual distance instead of the
                        # station NEXT distance (which is already displayed in Area D header).
                        if dist_mi is not None and dist_mi >= 0.0:
                            self._last_target_dist_m = dist_mi * METERS_PER_MILE
                        elif arr_act and arr_mi is not None and arr_mi >= 0.0:
                            self._last_target_dist_m = arr_mi * METERS_PER_MILE
                        else:
                            self._last_target_dist_m = None

                    self._ui(
                        now=now_disp if spd_ok else None,
                        spd=lim["disp"],
                        nxt=nxt_disp if arr_ok else None,
                        sig=sig_disp if dist_read is not None else None,
                        badges=compute_status_badges(self._build_status_snapshot()),
                    )
                    self._push_cab_telemetry()

                    if goa4_blocking:
                        time.sleep(LOOP_SLEEP)
                        continue

                    arr_started = plat_started = False
                    idle_key = None
                    idle_msg = None
                    if zero_spd_now and lim["has_red"] and lim.get("red_close", True):
                        idle_key = "zero_red"
                        idle_msg = "現時速度為 0 且偵測到紅燈訊號，暫停起步"
                    elif zero_spd_now and lim["target"] is None:
                        idle_key = "zero_nolim"
                        idle_msg = "現時速度為 0，正在辨識目標限速中..."
                    elif lim["red_hold"] and spd == 0 and not self.auto_drive:
                        idle_key = "red_hold"
                        idle_msg = "紅燈停定狀態（比照停站機制），等待訊號轉為黃色、白色或綠色..."
                    if idle_key != self._last_idle_alert_key:
                        self._last_idle_alert_key = idle_key
                        if idle_msg is not None:
                            self._ui(alt=idle_msg)

                    stop_zone_active = (not fast_accel_trigger and arr_act) or (self.auto_limit and lim["has_red"] and not fast_accel_trigger)
                    is_stopped = (spd == 0) and (self.zero_streak >= STOP_CONFIRM_READS) and (self.spd_change_dir == 0)

                    if self.auto_limit and not lim["red_hold"] and stop_zone_active and spd is not None:
                        if is_stopped:
                            self.plat_braked = False
                            self.red_braked = False
                            if at_plat and not self.plat_t_done and self._auto_doors_enabled():
                                self.plat_t_done = True
                                self._last_open_doors_t = now
                                self._spawn_worker(press_key, args=("t", 0.04))
                                self._ui(alt="At platform 且確認車輛已停定，已立即按 T 鍵開門")
                        elif spd > 0 and self.throttle_mode == "arcade":
                            # Arcade mode heuristic braking: only brake for station when stop mark / platform is close
                            near_station_brake = stop_mark or at_plat or (arr_mi is not None and arr_mi <= 0.12)
                            if arr_act and not near_station_brake and not lim["has_red"]:
                                continue_arcade_stop = False
                            else:
                                continue_arcade_stop = True
                            if continue_arcade_stop:
                                ratio = dist_mi / spd if (dist_mi is not None and spd > 0) else None
                                r_hit = in_plat_zone(ratio)
                                c_hit = (
                                    (dist_mi is not None and dist_mi < PLAT_CLOSE_MI and (stop_mark or lim["has_red"] or at_plat))
                                    or (stop_mark and dist_mi is None and self._stop_mark_nodist_since > 0.0 and (now - self._stop_mark_nodist_since) >= 0.5)
                                )
                                o_hit = (spd > PLAT_BRAKE_SPD) and (stop_mark or at_plat or lim["has_red"])
                                braked_flag = self.plat_braked if arr_act else self.red_braked
                                src_lbl = "ArrSta" if arr_act else "紅燈訊號"
                                if (r_hit or c_hit or o_hit) and not braked_flag:
                                    if c_hit:
                                        if dist_mi is not None:
                                            dm = dist_mi * METERS_PER_MILE
                                            rsn, tag = f"{src_lbl} 生效且距離 {dm:.0f}m < {PLAT_CLOSE_METERS:.0f}m（現速 {spd}）", f"stop_close_m:{spd}:{dm:.0f}"
                                        else:
                                            rsn, tag = f"停車標距離消失（已接近停車點，現速 {spd}）", f"stop_mark_nodist:{spd}"
                                    elif r_hit:
                                        rsn, tag = f"{src_lbl} 生效且距離/現速={ratio:.4f}（3~3.5 或 0.003~0.0035）", f"stop_ratio_0:{spd}:{ratio:.4f}"
                                    else:
                                        rsn, tag = f"{src_lbl} 生效且現速 {spd} > {PLAT_BRAKE_SPD}", f"stop_over45_0:{spd}"
                                    if arr_act:
                                        self.plat_braked = self.plat_decel = True
                                    if lim["has_red"]:
                                        self.red_braked = True
                                    with self.lock:
                                        self.last_sig_key = tag
                                    rk, cnt = self._start_keys(BRAKE_KEY, 0, spd)
                                    self._ui(spd="0", alt=f"{rsn}，開始按 {BRAKE_KEY.upper()} 鍵 {cnt} 次將速度減至 0（約 {rk}mph）")
                                    plat_started = True

                    # Reset EB-released-this-stop once moving again
                    if spd is not None and spd > 2:
                        self._eb_released_this_stop = False

                    # Reset door/creep state once train is clearly moving away from a station
                    if spd is not None and spd > 6:
                        self.door_prompt_seen = False
                        self.open_doors_ready = False
                        self.open_doors_trig = False
                        self._last_open_doors_t = 0.0
                        self.doors_open = False
                        self.close_doors_ready = False
                        self.close_doors_trig = False
                        self._depart_t3_sent_t = 0.0
                        self.signal_bell_ready = False
                        self.signal_bell_trig = False
                        self._stop_wait_since = 0.0
                        self._creep_active = False
                        self._creep_pulses = 0

                    # Self-correction creep targeting OCR stop mark / signal position
                    near_stop = at_plat or stop_mark or (arr_act and arr_mi is not None and arr_mi <= 0.06)
                    at_zero_dist = dist_mi is not None and dist_mi <= 0.0
                    if self.auto_drive and not lim["has_red"]:
                        if self._creep_active:
                            if self.door_prompt_seen or at_zero_dist or (now - self._creep_pulse_start) >= 2.0 or (spd is not None and spd >= 6):
                                self._creep_active = False
                                self._creep_cooldown_until = now + 1.8
                                self._stop_wait_since = 0.0
                                if self.throttle_mode == "arcade" and not self.key_busy and spd is not None and spd > 0:
                                    self._start_keys(BRAKE_KEY, 0, spd)
                        elif is_stopped and near_stop and (dist_mi is not None and dist_mi > 0.0) and not self.door_prompt_seen and self._creep_pulses < 3 and now >= self._creep_cooldown_until:
                            if self._stop_wait_since == 0.0:
                                self._stop_wait_since = now
                            elif (now - self._stop_wait_since) >= 1.5:
                                self._creep_active = True
                                self._creep_pulse_start = now
                                self._creep_pulses += 1
                                self._stop_wait_since = 0.0
                                self._ui(alt=f"未偵測到車門提示，緩慢微調前進對齊停車標（第 {self._creep_pulses}/3 次）...")
                                if self.throttle_mode == "arcade" and not self.key_busy:
                                    self._start_keys(ACCEL_KEY, 5, 0)
                        elif not is_stopped:
                            self._stop_wait_since = 0.0
                    else:
                        self._creep_active = False
                        self._stop_wait_since = 0.0

                    if self.throttle_mode == "advanced":
                        allow_drv = self.auto_drive and self.auto_limit
                        if allow_drv:
                            self._run_advanced_step(
                                now,
                                spd,
                                lim,
                                arr_act,
                                at_plat,
                                no_accel,
                                is_stopped,
                                arr_mi=arr_mi,
                                dist_mi=dist_mi,
                                stop_mark=stop_mark,
                                creep_forward=self._creep_active,
                            )
                    else:
                        if not plat_started and not lim["red_hold"] and plat_cap is not None and lim["target"] is not None and spd is not None and spd > (lim["target"] + self.app_settings.overspeed_brake_margin_mph):
                            fkey = f"{lim['low_tag']}:{lim['target']}"
                            with self.lock:
                                can_run = not self.key_busy and (fkey != self.last_arr_key or (now - self.last_act_t) >= SPEED_CHANGE_COOLDOWN * 1.5) and (now - self.last_act_t) >= SPEED_CHANGE_COOLDOWN
                                if can_run:
                                    self.last_arr_key = fkey
                            if can_run:
                                rk, cnt = self._start_keys(BRAKE_KEY, lim["target"], spd)
                                self._ui(spd=f"{lim['target']}", alt=f"進站新限速（{lim['low_tag']}）生效，現速 {spd} > {lim['target']}，按 {BRAKE_KEY.upper()} 鍵 {cnt} 次降至 {lim['target']}（約 {rk}mph）")
                                arr_started = True
                        elif plat_cap is None or lim["target"] is None or (spd is not None and spd <= lim["target"]):
                            self.last_arr_key = None

                        tgt, src = lim["target"], lim["src"]
                        allow_drv = self.auto_drive and self.auto_limit
                        blocking_stop = (
                            self.goa_ctrl.is_holding_departure
                            or (lim["red_hold"] and not fast_accel_trigger)
                            or (at_plat and self.plat_braked and not fast_accel_trigger)
                        )
                        allow_spd_adj = not (arr_started or plat_started or blocking_stop or spd_moving_down)
                        if allow_spd_adj and allow_drv and tgt is not None and spd is not None:
                            has_low = src == "lower"
                            has_sig = lim["sig_cap"] is not None or src == "signal"
                            valid = (MIN_LIMIT <= tgt <= MAX_LIMIT) or (tgt == 0 and has_sig)
                            if valid and spd != tgt:
                                min_r = 1 if (fast_accel_trigger or has_low or lim["force_45"]) else STABLE_READS
                                act_k = act_lbl = None
                                with self.lock:
                                    if zero_spd_now or (self.cfg_target is not None and self.cfg_target != tgt):
                                        self.cfg_target = None
                                        self.limit_init_adj = False
                                    if tgt == self.cand_lim:
                                        self.cand_cnt += 1
                                    else:
                                        self.cand_lim, self.cand_cnt, self.cfg_target, self.limit_init_adj = tgt, 1, None, False
                                    stalled_under = (not spd_changing) and (spd < tgt) and (self.same_spd_cnt >= STALL_READS)
                                    if stalled_under:
                                        self.cfg_target = None
                                        self.limit_init_adj = False
                                    ramping_under = spd_changing and spd <= tgt
                                    if ramping_under:
                                        self.cfg_target = tgt
                                    handled = (not zero_spd_now) and self.cfg_target == tgt and spd <= tgt
                                    rk, pc = round_step(tgt - spd)
                                    near_tgt_skip = (not zero_spd_now) and abs(tgt - spd) <= 1
                                    cooldown_ok = fast_accel_trigger or ((now - self.last_act_t) >= SPEED_CHANGE_COOLDOWN)
                                    if not near_tgt_skip and not ((not zero_spd_now and self.key_busy) or ramping_under or handled) and self.cand_cnt >= min_r and cooldown_ok:
                                        close_stop_mark = stop_mark and (dist_mi is None or (dist_mi * METERS_PER_MILE) <= 45.0)
                                        if (tgt == 0 and spd > 0) or (tgt > 0 and spd > tgt + self.app_settings.overspeed_brake_margin_mph):
                                            act_k = BRAKE_KEY
                                        elif spd < tgt and not self.limit_init_adj and (door_closed_now or (not close_stop_mark and (fast_accel_trigger or (not arr_act and not no_accel)))) and not lim["has_red"] and not (lim["force_45"] and spd >= 45):
                                            act_k = ACCEL_KEY
                                        if act_k:
                                            self.last_sig_key = f"{src}:{tgt}->{spd}"
                                            stall_tag = "現速維持不動且低於限速，" if (act_k == ACCEL_KEY and stalled_under) else ""
                                            note = (
                                                f"{lim['sig_tag']}，" if lim["force_45"]
                                                else f"進站限速（{lim['low_tag']}）生效，" if has_low
                                                else f"{lim['sig_tag'] or '訊號限速生效'}，" if src == "signal"
                                                else "黃色限速生效，" if src == "yellow" else stall_tag
                                            )
                                            diff = tgt - spd
                                            act_lbl = f"{note}現速 {spd} -> 限速 {tgt}（差值 {diff:+d}，計算值 {rk}mph），按 {'S 鍵減回' if act_k == BRAKE_KEY else 'W 鍵加回'} {pc} 次"
                                if act_k:
                                    self._start_keys(act_k, tgt, spd, SPEED_STEP_INTERVAL)
                                    self._ui(alt=f"自動駕駛：{act_lbl}")

                    # British Railway in-game clock is real-world UK time (Europe/London, GMT/BST).
                    # Use system UK time directly; fall back to OCR only if tzdata is unavailable.
                    uk_hms = get_uk_time_hms()
                    if uk_hms is not None:
                        c_hms = hst.last_c_hms = uk_hms
                    else:
                        def _read_current_hms():
                            chms_box = regs.get("current_hms")
                            if chms_box is None:
                                return None
                            c_img = grab_rgb(sct, chms_box, frame=frame)
                            for sc in (2, 3):
                                raw_c = ocr_img(c_img, "0123456789:", inv=inv_txt, scale=sc, border=rp.ocr_border, median_filter=rp.ocr_median_filter)
                                m_cur = re.search(r"(?<!\d)(\d{2}:\d{2}:\d{2})(?!\d)", raw_c)
                                if m_cur and parse_sec(m_cur.group(1), True) is not None:
                                    return m_cur.group(1)
                            return None

                        cur_hms = self._poll("current_hms", now, _read_current_hms)
                        if cur_hms is not None:
                            hst.last_c_hms = cur_hms
                        c_hms = hst.last_c_hms

                    if has_depart:
                        def _read_target():
                            ex_box = regs.get("expt_depart")
                            tgt_box = regs.get("target_hm")
                            if ex_box is None and tgt_box is None:
                                return None, False
                            if ex_box is not None:
                                ex_img = grab_rgb(sct, ex_box, frame=frame)
                                for sc in (3, 4):
                                    ex_txt = ocr_img(ex_img, inv=inv_txt, scale=sc, border=rp.ocr_border, median_filter=rp.ocr_median_filter)
                                    ex_sec = extract_expt_time(ex_txt)
                                    if ex_sec is not None:
                                        return ex_sec, True
                            if tgt_box is not None:
                                tgt_img = grab_rgb(sct, tgt_box, frame=frame)
                                for th in (125, 150):
                                    for sc in (2, 3):
                                        tgt_txt = ocr_img(tgt_img, inv=inv_txt, scale=sc, border=rp.ocr_border, median_filter=rp.ocr_median_filter, threshold=th)
                                        ex_sec = extract_expt_time(tgt_txt)
                                        if ex_sec is not None:
                                            return ex_sec, True
                                        t_s = parse_hm_with_half(tgt_txt)
                                        if t_s is not None:
                                            return t_s, False
                                # Whitelist fallback for tricky digits like "11:11" or "11:58"
                                for th in (145, 125):
                                    tgt_wl = ocr_img(tgt_img, "0123456789:", inv=inv_txt, scale=3, border=rp.ocr_border, median_filter=rp.ocr_median_filter, threshold=th)
                                    t_s = parse_hm_with_half(tgt_wl)
                                    if t_s is not None:
                                        return t_s, False
                            return None, False

                        tgt_read = self._poll("target_hm", now, _read_target)
                        if tgt_read is not None:
                            self._last_tgt_read = tgt_read
                        t_sec, use_ex = getattr(self, "_last_tgt_read", (None, False))
                        c_sec = parse_sec(c_hms, True) if c_hms else None

                        if t_sec is not None and c_sec is not None:
                            hh, mm, ss = t_sec // 3600, (t_sec % 3600) // 60, t_sec % 60
                            n_tgt = f"{hh:02d}:{mm:02d}:{ss:02d}" if ss else f"{hh:02d}:{mm:02d}"
                            raw_diff = c_sec - t_sec
                            if raw_diff < -43200:
                                diff_s = raw_diff + 86400
                            elif raw_diff > 43200:
                                diff_s = raw_diff - 86400
                            else:
                                diff_s = raw_diff
                            closed = self.notified_hm == n_tgt
                            if should_send_depart_close_doors(
                                auto_doors_enabled=self._auto_doors_enabled(),
                                diff_s=diff_s,
                                already_notified=closed,
                                spd=spd,
                                doors_open=self.doors_open,
                                open_doors_ready=self.open_doors_ready,
                                close_doors_ready=self.close_doors_ready,
                                now=now,
                                last_open_doors_t=self._last_open_doors_t,
                            ):
                                self.notified_hm = n_tgt
                                self._depart_t3_sent_t = now
                                self.plat_braked = self.plat_decel = self.plat_t_done = False
                                self.close_doors_ready = False
                                self._spawn_worker(press_t3, args=(self.stop_ev,))
                                self._ui(target=n_tgt, curr=c_hms, det=f"時間已同步，延遲 0.5 秒後按 T 鍵 3 次（目標 {n_tgt}，來源 {'Expt.' if use_ex else 'target_hm'}），持續偵測 Current 時間", alt=f"上次按 T：{n_tgt}（於 {c_hms}，延遲 0.5 秒）")
                            else:
                                det = f"已完成關門（目標 {n_tgt}），持續偵測 Current 時間（{c_hms}）" if closed else (f"已偵測到 Expt.，出發時間已替換為 {n_tgt}" if use_ex else f"已偵測到 Depart，目標 {n_tgt}，持續偵測 Current 時間")
                                self._ui(target=n_tgt, curr=c_hms, det=det)
                        else:
                            self._ui(curr=c_hms, det="已偵測到 Depart，持續偵測 Current 時間與等待清晰目標時間...")
                    else:
                        self.notified_hm = None
                        self._depart_t3_sent_t = 0.0
                        self._ui(
                            target="--:--",
                            curr=c_hms,
                            det=f"等待畫面出現 Depart...（持續偵測 Current 時間：{c_hms}）" if c_hms else "等待畫面出現 Depart...",
                        )
                except Exception as e:
                    self._ui(det=f"讀取錯誤：{e}", alt=f"讀取錯誤：{e}", alt_level="error")
                time.sleep(LOOP_SLEEP)
        finally:
            with self.lock:
                self._capturer = None
            if capturer is not None:
                try:
                    capturer.close()
                except Exception:
                    logger.debug("Error closing capturer on loop exit", exc_info=True)

    def _close(self):
        self._save_learned_brake_curve()
        self.stop_ev.set()
        self._power_hold_done.set()
        self._eb_hold_done.set()
        for attr in ("_ui_poll_after_id", "_alpha_save_after_id"):
            aid = getattr(self, attr, None)
            if aid is not None:
                try:
                    self.root.after_cancel(aid)
                except tk.TclError:
                    pass
                setattr(self, attr, None)
        if hasattr(self, "_hotkey_listener"):
            self._hotkey_listener.stop()
        # Drain the monitoring loop and any active input worker threads before
        # tearing down key/pointer senders so no held keys are orphaned.
        if self._loop_thread is not None and self._loop_thread.is_alive():
            self._loop_thread.join(timeout=1.5)
        self._join_workers(timeout=1.5)
        if self._settings_dialog is not None:
            try:
                self._settings_dialog.destroy()
            except tk.TclError:
                pass
            self._settings_dialog = None
        if self._region_editor is not None:
            try:
                self._region_editor._closed = True
                self._region_editor.win.destroy()
            except tk.TclError:
                pass
            self._region_editor = None
        if self._popout_win is not None:
            try:
                self._popout_win.destroy()
            except tk.TclError:
                pass
            self._popout_win = None
        if self._embedded_cab_panel is not None:
            try:
                self._embedded_cab_panel.destroy()
            except tk.TclError:
                pass
            self._embedded_cab_panel = None
        close_key_sender()
        close_pointer_sender()
        reset_shared_focusers()
        self.root.destroy()
