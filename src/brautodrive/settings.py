"""Persistent application & ATO physics settings with validation metadata."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import logging
import math
import os
import sys
from typing import Optional

from .ato import ATOParams
from .config import (
    ADV_CONTROL_INTERVAL,
    OVERSPEED_BRAKE_MARGIN_MPH,
    READ_INTERVAL,
    SPEED_LIMIT_READ_INTERVAL,
)
from .profiles import _atomic_write_json, _parse_bool_field, _profiles_dir
from .train_data import clamp_coaches, clamp_train_length

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SettingSpec:
    """Metadata describing a single editable parameter in the Settings page."""

    group: str
    key: str
    label: str
    unit: str
    min_val: float
    max_val: float
    hint: str


SETTING_GROUPS: tuple[tuple[str, str], ...] = (
    ("physics", "物理與煞車"),
    ("station", "進站與微調"),
    ("cruise", "巡航與 PID"),
    ("timing", "輪詢節奏"),
)

VALID_DISPLAY_MODES: tuple[str, ...] = ("classic", "etcs", "e233")
VALID_GOA_MODES: tuple[str, ...] = ("GoA2", "GoA3", "GoA4")
VALID_GOA4_POLICIES: tuple[str, ...] = ("coins_per_min", "highest_coins", "shortest", "random")
VALID_SERVICE_TYPES: tuple[str, ...] = ("ECS", "Intercity", "Semifast", "Regional", "Shuttle")
VALID_FILTER_FALLBACKS: tuple[str, ...] = ("relax", "stop")
VALID_CAPTURE_BACKENDS: tuple[str, ...] = ("auto", "roblox", "dxgi", "mss", "pipewire")
VALID_INPUT_BACKENDS: tuple[str, ...] = (
    "auto",
    "vigem_x360",
    "win32_sendinput",
    "postmessage",
    "pydirectinput",
    "evdev",
    "xdotool",
    "null",
)
VALID_POINTER_BACKENDS: tuple[str, ...] = ("auto", "win32", "evdev", "xdotool", "null")
VALID_OCR_BACKENDS: tuple[str, ...] = ("auto", "libtesseract", "pytesseract")
_SERVICE_TYPE_BY_UPPER: dict[str, str] = {s.upper(): s for s in VALID_SERVICE_TYPES}
DEFAULT_ATO_START_HOTKEY = "LAlt+RAlt"
MIN_WINDOW_ALPHA = 0.35
MAX_WINDOW_ALPHA = 1.00
MIN_FOCUS_SETTLE_MS = 10
MAX_FOCUS_SETTLE_MS = 1000
MIN_RESTORE_DELAY_MS = 10
MAX_RESTORE_DELAY_MS = 1000
MIN_OCR_WORKERS = 1
MAX_OCR_WORKERS = 4


def _parse_clamped_float(raw: object, default: float, min_val: float, max_val: float) -> float:
    if isinstance(raw, bool) or raw is None:
        return max(min_val, min(max_val, default))
    try:
        val = float(raw)  # type: ignore[arg-type]
        if not math.isfinite(val):
            val = default
    except (TypeError, ValueError, OverflowError):
        val = default
    return max(min_val, min(max_val, val))


def _parse_clamped_int(raw: object, default: int, min_val: int, max_val: int) -> int:
    if isinstance(raw, bool) or raw is None:
        return max(min_val, min(max_val, default))
    try:
        if isinstance(raw, float) and not math.isfinite(raw):
            return max(min_val, min(max_val, default))
        val = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return max(min_val, min(max_val, default))
    return max(min_val, min(max_val, val))


def _parse_optional_nonneg_int(raw: object) -> Optional[int]:
    if raw is None or raw == "" or isinstance(raw, bool):
        return None
    try:
        if isinstance(raw, float) and not math.isfinite(raw):
            return None
        return max(0, int(raw))  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None


def _parse_str_list(raw: object) -> list[str]:
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    for item in raw:
        if item is None:
            continue
        s = str(item).strip()
        if s:
            out.append(s)
    return out

SETTING_SPECS: tuple[SettingSpec, ...] = (
    # Physics & Braking
    SettingSpec("physics", "a_service", "常用煞車減速度 (a_service)", "m/s²", 0.20, 1.50, "ATO 進站/停紅燈的標準減速度"),
    SettingSpec("physics", "a_max_brake", "最大常用煞車 (a_max_brake)", "m/s²", 0.40, 2.00, "滿煞車手柄 (-1.0) 的預設減速度"),
    SettingSpec("physics", "a_max_tract", "最大牽引加速度 (a_max_tract)", "m/s²", 0.20, 2.50, "滿油門手柄 (+1.0) 的預設加速度"),
    SettingSpec("physics", "j_max", "收尾加加速度限制 (j_max)", "m/s³", 0.05, 1.00, "停車前平順收尾 (flare-out) 的 jerk 上限"),
    SettingSpec("physics", "t_delay", "反應延遲補償 (t_delay)", "s", 0.10, 3.00, "OCR + 迴圈 + 煞車建立時間補償"),
    SettingSpec("physics", "a_signal_approach", "黃燈減速度 (a_signal_approach)", "m/s²", 0.20, 1.50, "遠距單黃/雙黃訊號的舒適減速度"),
    SettingSpec("physics", "hold_brake_pos", "停車保持煞車 (hold_brake_pos)", "handle", -1.00, -0.10, "停穩時保持的煞車手柄比例（負值）"),
    # Station & Platform Creep
    SettingSpec("station", "stop_margin_m", "一般停車安全餘量 (stop_margin_m)", "m", 0.0, 30.0, "未見停車標時的停車提前量"),
    SettingSpec("station", "plat_clear_margin_m", "列車尾端進站餘量 (plat_clear_margin_m)", "m", 0.0, 30.0, "虛擬停車點需留在列車尾端完全進入月台後"),
    SettingSpec("station", "stop_mark_margin_m", "停車標餘量 (stop_mark_margin_m)", "m", 0.0, 15.0, "偵測到停車標/月台末端時的停車餘量"),
    SettingSpec("station", "stop_no_accel_dist_m", "停車前禁加速距離 (stop_no_accel_dist_m)", "m", 0.0, 200.0, "距離停車標/月台末端小於此距離時禁止加速"),
    SettingSpec("station", "eoa_no_accel_dist_m", "紅燈前禁加速距離 (eoa_no_accel_dist_m)", "m", 0.0, 600.0, "接近紅燈 (EOA) 小於此距離時無條件禁止加速"),
    SettingSpec("station", "eoa_max_accel_mph", "紅燈接近加速上限 (eoa_max_accel_mph)", "mph", 5.0, 80.0, "接近紅燈時超過此速度不再加速"),
    SettingSpec("station", "plat_entry_speed_mph", "進月台目標速 (plat_entry_speed_mph)", "mph", 5.0, 60.0, "進入月台起點時的目標速度"),
    SettingSpec("station", "plat_in_start_mph", "月台內起始上限 (plat_in_start_mph)", "mph", 5.0, 45.0, "進入月台後的初始最高速限"),
    SettingSpec("station", "plat_creep_min_mph", "月台緩行底速 (plat_creep_min_mph)", "mph", 1.0, 20.0, "月台遞減曲線的最低緩行速度"),
    SettingSpec("station", "plat_creep_decay_mph_per_s", "月台時間遞減率", "mph/s", 0.0, 5.0, "月台內每秒遞減的目標速度"),
    SettingSpec("station", "plat_creep_decay_mph_per_m", "月台距離遞減率", "mph/m", 0.0, 1.0, "月台內每公尺遞減的目標速度"),
    # Cruise, Overspeed & PID
    SettingSpec("cruise", "speed_buffer_mph", "限速安全緩衝 (speed_buffer_mph)", "mph", 0.0, 10.0, "ATO 目標速低於路線限速的餘量"),
    SettingSpec("cruise", "overspeed_brake_margin_mph", "超速滑行容許值", "mph", 0.0, 15.0, "超速在此範圍內僅滑行不主動煞車"),
    SettingSpec("cruise", "cruise_grace_mph", "巡航寬限上緣 (cruise_grace_mph)", "mph", 0.0, 5.0, "巡航加速至限速上方此寬限後切入滑行（須小於超速容許值）"),
    SettingSpec("cruise", "coast_reengage_drop_mph", "滑行再加速遲滯 (coast_reengage_drop_mph)", "mph", 0.5, 10.0, "切入滑行後須掉速超過此值才重新加電，避免頻繁切換"),
    SettingSpec("cruise", "coast_under_mps", "滑行下死區 (coast_under_mps)", "m/s", 0.0, 3.0, "低於目標速在此範圍內維持滑行"),
    SettingSpec("cruise", "coast_over_mps", "滑行上死區 (coast_over_mps)", "m/s", 0.0, 3.0, "高於目標速在此範圍內維持滑行"),
    SettingSpec("cruise", "kp", "比例增益 (Kp)", "1/s", 0.05, 2.00, "速度誤差比例項"),
    SettingSpec("cruise", "ki", "積分增益 (Ki)", "1/s²", 0.00, 0.50, "穩態速度誤差積分項"),
    SettingSpec("cruise", "kd", "微分阻尼 (Kd)", "-", 0.00, 1.00, "加速度估計阻尼，抑制震盪"),
    SettingSpec("cruise", "i_clamp", "積分上限 (i_clamp)", "m/s²", 0.00, 1.50, "抗積分飽和 (anti-windup) 夾限"),
    # Polling & Timing
    SettingSpec("timing", "adv_control_interval", "進階 ATO 控制週期", "s", 0.10, 2.00, "ATO 閉環計算與手柄調整間隔"),
    SettingSpec("timing", "read_interval", "一般 OCR 輪詢週期", "s", 0.05, 2.00, "速度、訊號、距離、站點讀取間隔"),
    SettingSpec("timing", "speed_limit_read_interval", "限速 OCR 輪詢週期", "s", 0.05, 1.00, "目前限速區域的讀取間隔"),
)

SPECS_BY_KEY: dict[str, SettingSpec] = {s.key: s for s in SETTING_SPECS}


@dataclass
class GoA4Settings:
    """Configuration for GoA4 unattended route selection and continuation."""

    policy: str = "coins_per_min"
    service_types: list[str] = field(default_factory=list)
    allowed_destinations: list[str] = field(default_factory=list)
    excluded_destinations: list[str] = field(default_factory=list)
    spread_mode: bool = False
    min_duration_mins: Optional[int] = None
    max_duration_mins: Optional[int] = None
    min_stops: Optional[int] = None
    max_stops: Optional[int] = None
    filter_fallback: str = "relax"
    max_scrolls: int = 2
    poll_interval_sec: float = 0.7
    click_cooldown_sec: float = 1.5
    max_retries: int = 3
    hud_missing_grace_sec: float = 1.2
    hud_ready_timeout_sec: float = 15.0

    @classmethod
    def from_dict(cls, data: object) -> "GoA4Settings":
        defaults = cls()
        if not isinstance(data, dict):
            return defaults

        raw_policy = data.get("policy")
        policy = str(raw_policy).strip() if raw_policy is not None else defaults.policy
        if policy not in VALID_GOA4_POLICIES:
            policy = defaults.policy

        service_types: list[str] = []
        raw_types = data.get("service_types")
        if isinstance(raw_types, (list, tuple)):
            for item in raw_types:
                if item is None:
                    continue
                canonical = _SERVICE_TYPE_BY_UPPER.get(str(item).strip().upper())
                if canonical is not None and canonical not in service_types:
                    service_types.append(canonical)

        raw_ff = data.get("filter_fallback")
        filter_fallback = str(raw_ff).strip().lower() if raw_ff is not None else defaults.filter_fallback
        if filter_fallback not in VALID_FILTER_FALLBACKS:
            filter_fallback = defaults.filter_fallback

        min_dur = _parse_optional_nonneg_int(data.get("min_duration_mins"))
        max_dur = _parse_optional_nonneg_int(data.get("max_duration_mins"))
        if min_dur is not None and max_dur is not None and min_dur > max_dur:
            max_dur = min_dur

        min_st = _parse_optional_nonneg_int(data.get("min_stops"))
        max_st = _parse_optional_nonneg_int(data.get("max_stops"))
        if min_st is not None and max_st is not None and min_st > max_st:
            max_st = min_st

        return cls(
            policy=policy,
            service_types=service_types,
            allowed_destinations=_parse_str_list(data.get("allowed_destinations")),
            excluded_destinations=_parse_str_list(data.get("excluded_destinations")),
            spread_mode=_parse_bool_field(data.get("spread_mode"), defaults.spread_mode),
            min_duration_mins=min_dur,
            max_duration_mins=max_dur,
            min_stops=min_st,
            max_stops=max_st,
            filter_fallback=filter_fallback,
            max_scrolls=_parse_clamped_int(data.get("max_scrolls"), defaults.max_scrolls, 0, 10),
            poll_interval_sec=_parse_clamped_float(data.get("poll_interval_sec"), defaults.poll_interval_sec, 0.1, 10.0),
            click_cooldown_sec=_parse_clamped_float(data.get("click_cooldown_sec"), defaults.click_cooldown_sec, 0.2, 10.0),
            max_retries=_parse_clamped_int(data.get("max_retries"), defaults.max_retries, 1, 20),
            hud_missing_grace_sec=_parse_clamped_float(
                data.get("hud_missing_grace_sec"), defaults.hud_missing_grace_sec, 0.0, 10.0
            ),
            hud_ready_timeout_sec=_parse_clamped_float(
                data.get("hud_ready_timeout_sec"), defaults.hud_ready_timeout_sec, 2.0, 120.0
            ),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            k: round(v, 4) if isinstance(v, float) else v
            for k, v in asdict(self).items()
        }


@dataclass
class AppSettings:
    """User-configurable ATO physics and runtime polling parameters."""

    # Physics & Braking
    a_service: float = ATOParams.a_service
    a_max_brake: float = ATOParams.a_max_brake
    a_max_tract: float = ATOParams.a_max_tract
    j_max: float = ATOParams.j_max
    t_delay: float = ATOParams.t_delay
    a_signal_approach: float = ATOParams.a_signal_approach
    hold_brake_pos: float = ATOParams.hold_brake_pos

    # Station & Platform Creep
    stop_margin_m: float = ATOParams.stop_margin_m
    plat_clear_margin_m: float = ATOParams.plat_clear_margin_m
    train_length_m: Optional[int] = None
    train_coaches: Optional[int] = None
    train_data_source: str = "none"
    train_data_label: str = ""
    train_data_locked: bool = False
    stop_mark_margin_m: float = ATOParams.stop_mark_margin_m
    stop_no_accel_dist_m: float = ATOParams.stop_no_accel_dist_m
    eoa_no_accel_dist_m: float = ATOParams.eoa_no_accel_dist_m
    eoa_max_accel_mph: float = ATOParams.eoa_max_accel_mph
    plat_entry_speed_mph: float = ATOParams.plat_entry_speed_mph
    plat_in_start_mph: float = ATOParams.plat_in_start_mph
    plat_creep_min_mph: float = ATOParams.plat_creep_min_mph
    plat_creep_decay_mph_per_s: float = ATOParams.plat_creep_decay_mph_per_s
    plat_creep_decay_mph_per_m: float = ATOParams.plat_creep_decay_mph_per_m

    # Cruise, Overspeed & PID
    speed_buffer_mph: float = ATOParams.speed_buffer_mph
    overspeed_brake_margin_mph: float = OVERSPEED_BRAKE_MARGIN_MPH
    cruise_grace_mph: float = ATOParams.cruise_grace_mph
    coast_reengage_drop_mph: float = ATOParams.coast_reengage_drop_mph
    coast_under_mps: float = ATOParams.coast_under_mps
    coast_over_mps: float = ATOParams.coast_over_mps
    kp: float = ATOParams.kp
    ki: float = ATOParams.ki
    kd: float = ATOParams.kd
    i_clamp: float = ATOParams.i_clamp

    # Polling & Timing
    adv_control_interval: float = ADV_CONTROL_INTERVAL
    read_interval: float = READ_INTERVAL
    speed_limit_read_interval: float = SPEED_LIMIT_READ_INTERVAL

    # Cab Display, Transparency & GoA
    display_mode: str = "classic"
    window_alpha: float = 0.95
    goa_mode: str = "GoA3"
    ato_start_hotkey: str = DEFAULT_ATO_START_HOTKEY
    goa4: GoA4Settings = field(default_factory=GoA4Settings)

    # Capture, Input, Focus & OCR
    capture_backend: str = "auto"
    input_backend: str = "auto"
    pointer_backend: str = "auto"
    target_window: str = ""
    auto_focus: bool = True
    restore_focus: bool = True
    focus_settle_ms: int = 50 if sys.platform == "win32" else 220
    restore_delay_ms: int = 35 if sys.platform == "win32" else 100
    ocr_backend: str = "auto"
    ocr_workers: int = 2

    @classmethod
    def from_dict(cls, data: dict) -> "AppSettings":
        defaults = cls()
        if not isinstance(data, dict):
            return defaults
        kwargs: dict[str, object] = {}
        for key, spec in SPECS_BY_KEY.items():
            if key in data:
                kwargs[key] = _parse_clamped_float(data[key], getattr(defaults, key), spec.min_val, spec.max_val)

        # Cross-field physics invariants
        kwargs["train_length_m"] = clamp_train_length(data.get("train_length_m"))
        kwargs["train_coaches"] = clamp_coaches(data.get("train_coaches"))
        source = str(data.get("train_data_source", defaults.train_data_source)).strip()
        kwargs["train_data_source"] = source if source in {"none", "consist_ocr", "preset", "manual"} else "none"
        kwargs["train_data_label"] = str(data.get("train_data_label", defaults.train_data_label) or "")
        kwargs["train_data_locked"] = _parse_bool_field(data.get("train_data_locked"), defaults.train_data_locked)

        a_max_brake = float(kwargs.get("a_max_brake", defaults.a_max_brake))
        a_service = float(kwargs.get("a_service", defaults.a_service))
        if a_service > a_max_brake:
            kwargs["a_service"] = a_max_brake

        plat_in_start = float(kwargs.get("plat_in_start_mph", defaults.plat_in_start_mph))
        plat_creep_min = float(kwargs.get("plat_creep_min_mph", defaults.plat_creep_min_mph))
        if plat_creep_min > plat_in_start:
            kwargs["plat_creep_min_mph"] = plat_in_start

        overspeed_margin = float(kwargs.get("overspeed_brake_margin_mph", defaults.overspeed_brake_margin_mph))
        cruise_grace = float(kwargs.get("cruise_grace_mph", defaults.cruise_grace_mph))
        if cruise_grace > overspeed_margin:
            kwargs["cruise_grace_mph"] = overspeed_margin

        raw_dm = data.get("display_mode")
        dm = str(raw_dm).strip().lower() if raw_dm is not None else defaults.display_mode
        kwargs["display_mode"] = dm if dm in VALID_DISPLAY_MODES else defaults.display_mode

        kwargs["window_alpha"] = _parse_clamped_float(
            data.get("window_alpha", defaults.window_alpha),
            defaults.window_alpha,
            MIN_WINDOW_ALPHA,
            MAX_WINDOW_ALPHA,
        )

        raw_gm = data.get("goa_mode")
        gm = str(raw_gm).strip() if raw_gm is not None else defaults.goa_mode
        kwargs["goa_mode"] = gm if gm in VALID_GOA_MODES else defaults.goa_mode

        raw_hk = data.get("ato_start_hotkey")
        hk = str(raw_hk).strip() if raw_hk is not None else ""
        kwargs["ato_start_hotkey"] = hk if hk else defaults.ato_start_hotkey

        kwargs["goa4"] = GoA4Settings.from_dict(data.get("goa4"))

        raw_cb = data.get("capture_backend")
        cb = str(raw_cb).strip().lower() if raw_cb is not None else defaults.capture_backend
        kwargs["capture_backend"] = cb if cb in VALID_CAPTURE_BACKENDS else defaults.capture_backend

        raw_ib = data.get("input_backend")
        ib = str(raw_ib).strip().lower() if raw_ib is not None else defaults.input_backend
        kwargs["input_backend"] = ib if ib in VALID_INPUT_BACKENDS else defaults.input_backend

        raw_pb = data.get("pointer_backend")
        pb = str(raw_pb).strip().lower() if raw_pb is not None else defaults.pointer_backend
        kwargs["pointer_backend"] = pb if pb in VALID_POINTER_BACKENDS else defaults.pointer_backend

        tw = data.get("target_window", defaults.target_window)
        kwargs["target_window"] = "" if tw is None else str(tw).strip()

        kwargs["auto_focus"] = _parse_bool_field(data.get("auto_focus"), defaults.auto_focus)
        kwargs["restore_focus"] = _parse_bool_field(data.get("restore_focus"), defaults.restore_focus)
        kwargs["focus_settle_ms"] = _parse_clamped_int(
            data.get("focus_settle_ms"),
            defaults.focus_settle_ms,
            MIN_FOCUS_SETTLE_MS,
            MAX_FOCUS_SETTLE_MS,
        )
        kwargs["restore_delay_ms"] = _parse_clamped_int(
            data.get("restore_delay_ms"),
            defaults.restore_delay_ms,
            MIN_RESTORE_DELAY_MS,
            MAX_RESTORE_DELAY_MS,
        )

        raw_ob = data.get("ocr_backend")
        ob = str(raw_ob).strip().lower() if raw_ob is not None else defaults.ocr_backend
        kwargs["ocr_backend"] = ob if ob in VALID_OCR_BACKENDS else defaults.ocr_backend
        kwargs["ocr_workers"] = _parse_clamped_int(
            data.get("ocr_workers"),
            defaults.ocr_workers,
            MIN_OCR_WORKERS,
            MAX_OCR_WORKERS,
        )

        return cls(**kwargs)

    def apply_runtime_env(self, *, preserve_existing: bool = False) -> None:
        """Synchronize Capture, Input, Focus, and OCR settings into process env vars.

        When ``preserve_existing=True`` (used at startup), existing shell environment
        overrides are preserved instead of being overwritten or cleared by ``"auto"``.
        """
        def _set_or_clear(name: str, value: str, clear_when: tuple[str, ...] = ("", "auto")) -> None:
            v = value.strip()
            if v.lower() in clear_when:
                if not preserve_existing:
                    os.environ.pop(name, None)
            elif not (preserve_existing and name in os.environ):
                os.environ[name] = v

        def _set_val(name: str, value: str) -> None:
            if preserve_existing:
                os.environ.setdefault(name, value)
            else:
                os.environ[name] = value

        _set_or_clear("BRAUTODRIVE_CAPTURE", self.capture_backend)
        _set_or_clear("BRAUTODRIVE_INPUT", self.input_backend)
        _set_or_clear("BRAUTODRIVE_POINTER", self.pointer_backend)
        _set_or_clear("BRAUTODRIVE_TARGET_WINDOW", self.target_window, clear_when=("",))
        _set_val("BRAUTODRIVE_AUTO_FOCUS", "1" if self.auto_focus else "0")
        _set_val("BRAUTODRIVE_RESTORE_FOCUS", "1" if self.restore_focus else "0")
        _set_val("BRAUTODRIVE_FOCUS_SETTLE_MS", str(int(self.focus_settle_ms)))
        _set_val("BRAUTODRIVE_RESTORE_DELAY_MS", str(int(self.restore_delay_ms)))
        _set_or_clear("BRAUTODRIVE_OCR_BACKEND", self.ocr_backend)
        _set_val("BRAUTODRIVE_OCR_WORKERS", str(int(self.ocr_workers)))

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {}
        for k, v in asdict(self).items():
            if k == "goa4":
                out[k] = self.goa4.to_dict()
            elif isinstance(v, float):
                out[k] = round(v, 4)
            else:
                out[k] = v
        return out

    def to_ato_params(self) -> ATOParams:
        """Build an ``ATOParams`` instance reflecting the current settings."""
        return ATOParams(
            a_service=self.a_service,
            a_max_brake=self.a_max_brake,
            a_max_tract=self.a_max_tract,
            j_max=self.j_max,
            t_delay=self.t_delay,
            stop_margin_m=self.stop_margin_m,
            train_length_m=float(self.train_length_m) if self.train_length_m is not None else None,
            plat_clear_margin_m=self.plat_clear_margin_m,
            stop_mark_margin_m=self.stop_mark_margin_m,
            stop_no_accel_dist_m=self.stop_no_accel_dist_m,
            eoa_no_accel_dist_m=self.eoa_no_accel_dist_m,
            eoa_max_accel_mph=self.eoa_max_accel_mph,
            speed_buffer_mph=self.speed_buffer_mph,
            plat_entry_speed_mph=self.plat_entry_speed_mph,
            plat_in_start_mph=self.plat_in_start_mph,
            plat_creep_min_mph=self.plat_creep_min_mph,
            plat_creep_decay_mph_per_s=self.plat_creep_decay_mph_per_s,
            plat_creep_decay_mph_per_m=self.plat_creep_decay_mph_per_m,
            a_signal_approach=self.a_signal_approach,
            kp=self.kp,
            ki=self.ki,
            kd=self.kd,
            i_clamp=self.i_clamp,
            coast_under_mps=self.coast_under_mps,
            coast_over_mps=self.coast_over_mps,
            overspeed_brake_margin_mph=self.overspeed_brake_margin_mph,
            cruise_grace_mph=self.cruise_grace_mph,
            coast_reengage_drop_mph=self.coast_reengage_drop_mph,
            hold_brake_pos=self.hold_brake_pos,
        )


def validate_setting_value(key: str, raw: str) -> tuple[Optional[float], Optional[str]]:
    """Parse and range-check a single setting string. Returns ``(value, error_msg)``."""
    spec = SPECS_BY_KEY.get(key)
    if spec is None:
        return None, f"未知參數：{key}"
    try:
        val = float(str(raw).strip())
    except (TypeError, ValueError, OverflowError):
        return None, f"{spec.label} 必須是數字"
    if not math.isfinite(val):
        return None, f"{spec.label} 必須是有限數字"
    if not (spec.min_val <= val <= spec.max_val):
        return None, f"{spec.label} 必須介於 {spec.min_val:g} 與 {spec.max_val:g} 之間"
    return val, None


def settings_json_path() -> str:
    return os.path.join(_profiles_dir(), "settings.json")


def load_app_settings(path: Optional[str] = None) -> AppSettings:
    """Load persisted settings from ``profiles/settings.json``, falling back to defaults."""
    p = path or settings_json_path()
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return AppSettings.from_dict(data)
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError) as exc:
        _log.warning("Failed to load settings from %s (%s); using defaults", p, exc)
    return AppSettings()


def save_app_settings(settings: AppSettings, path: Optional[str] = None) -> str:
    """Persist settings to ``profiles/settings.json`` and return the written path."""
    p = path or settings_json_path()
    return _atomic_write_json(p, settings.to_dict())
