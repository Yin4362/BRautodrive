"""Persistent application & ATO physics settings with validation metadata."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import math
import os
from typing import Optional

from .ato import ATOParams
from .config import (
    ADV_CONTROL_INTERVAL,
    OVERSPEED_BRAKE_MARGIN_MPH,
    READ_INTERVAL,
    SPEED_LIMIT_READ_INTERVAL,
)
from .profiles import _profiles_dir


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
    ("physics", "物理與煞車 (Physics)"),
    ("station", "進站與微調 (Station)"),
    ("cruise", "巡航與 PID (Cruise/PID)"),
    ("timing", "輪詢節奏 (Timing)"),
)

VALID_DISPLAY_MODES: tuple[str, ...] = ("classic", "etcs", "e233")
VALID_GOA_MODES: tuple[str, ...] = ("GoA2", "GoA3")
DEFAULT_ATO_START_HOTKEY = "LAlt+RAlt"
MIN_WINDOW_ALPHA = 0.35
MAX_WINDOW_ALPHA = 1.00

SETTING_SPECS: tuple[SettingSpec, ...] = (
    # Physics & Braking
    SettingSpec("physics", "a_service", "常用煞車減速度 (a_service)", "m/s²", 0.20, 1.50, "ATO 進站/停紅燈的標準減速度"),
    SettingSpec("physics", "a_max_brake", "最大常用煞車 (a_max_brake)", "m/s²", 0.40, 2.00, "滿煞車手柄 (-1.0) 的預設減速度"),
    SettingSpec("physics", "a_max_tract", "最大牽引加速度 (a_max_tract)", "m/s²", 0.20, 2.00, "滿油門手柄 (+1.0) 的預設加速度"),
    SettingSpec("physics", "j_max", "收尾加加速度限制 (j_max)", "m/s³", 0.05, 1.00, "停車前平順收尾 (flare-out) 的 jerk 上限"),
    SettingSpec("physics", "t_delay", "反應延遲補償 (t_delay)", "s", 0.10, 3.00, "OCR + 迴圈 + 煞車建立時間補償"),
    SettingSpec("physics", "a_signal_approach", "黃燈減速度 (a_signal_approach)", "m/s²", 0.20, 1.50, "遠距單黃/雙黃訊號的舒適減速度"),
    SettingSpec("physics", "hold_brake_pos", "停車保持煞車 (hold_brake_pos)", "handle", -1.00, -0.10, "停穩時保持的煞車手柄比例（負值）"),
    # Station & Platform Creep
    SettingSpec("station", "stop_margin_m", "一般停車安全餘量 (stop_margin_m)", "m", 0.0, 30.0, "未見停車標時的停車提前量"),
    SettingSpec("station", "stop_mark_margin_m", "停車標餘量 (stop_mark_margin_m)", "m", 0.0, 15.0, "偵測到停車標/月台末端時的停車餘量"),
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
    stop_mark_margin_m: float = ATOParams.stop_mark_margin_m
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

    @classmethod
    def from_dict(cls, data: dict) -> "AppSettings":
        defaults = cls()
        kwargs: dict[str, object] = {}
        for key, spec in SPECS_BY_KEY.items():
            if key in data:
                try:
                    val = float(data[key])
                    if not math.isfinite(val):
                        val = getattr(defaults, key)
                except (TypeError, ValueError):
                    val = getattr(defaults, key)
                val = max(spec.min_val, min(spec.max_val, val))
                kwargs[key] = val

        dm = str(data.get("display_mode", defaults.display_mode)).strip().lower()
        kwargs["display_mode"] = dm if dm in VALID_DISPLAY_MODES else defaults.display_mode

        try:
            alpha = float(data.get("window_alpha", defaults.window_alpha))
            if not math.isfinite(alpha):
                alpha = defaults.window_alpha
        except (TypeError, ValueError):
            alpha = defaults.window_alpha
        kwargs["window_alpha"] = max(MIN_WINDOW_ALPHA, min(MAX_WINDOW_ALPHA, alpha))

        gm = str(data.get("goa_mode", defaults.goa_mode)).strip()
        kwargs["goa_mode"] = gm if gm in VALID_GOA_MODES else defaults.goa_mode

        hk = str(data.get("ato_start_hotkey", defaults.ato_start_hotkey)).strip()
        kwargs["ato_start_hotkey"] = hk if hk else defaults.ato_start_hotkey

        return cls(**kwargs)

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {}
        for k, v in asdict(self).items():
            if isinstance(v, float):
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
            stop_mark_margin_m=self.stop_mark_margin_m,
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
    except (TypeError, ValueError):
        return None, f"{spec.label} 必須是數字"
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
    except (OSError, ValueError, TypeError):
        pass
    return AppSettings()


def save_app_settings(settings: AppSettings, path: Optional[str] = None) -> str:
    """Persist settings to ``profiles/settings.json`` and return the written path."""
    p = path or settings_json_path()
    parent = os.path.dirname(p)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(settings.to_dict(), f, indent=2, ensure_ascii=False)
        f.write("\n")
    return p
