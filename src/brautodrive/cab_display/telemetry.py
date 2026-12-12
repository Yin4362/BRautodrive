"""Cab telemetry snapshot, GoA mode enum, and pure gauge math helpers."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import math
from typing import Callable, Literal, Optional


class GoAMode(str, Enum):
    """Grade of Automation mode for BRautodrive."""

    GOA2 = "GoA2"  # Semi-automatic (STO): driver operates doors & presses ATO START to depart
    GOA3 = "GoA3"  # Driverless (DTO): automatic door open/close & automatic departure
    GOA4 = "GoA4"  # Unattended (UTO): automatic route selection, continuation, and departure

    @classmethod
    def parse(cls, raw: str | "GoAMode") -> "GoAMode":
        if isinstance(raw, cls):
            return raw
        norm = str(raw).strip().upper()
        if norm == "GOA2":
            return cls.GOA2
        if norm == "GOA4":
            return cls.GOA4
        return cls.GOA3


SupervisionState = Literal["normal", "indication", "warning", "overspeed", "intervention"]

# Official ERA_ERTMS_015560 RGB hex colors
ETCS_DARK_BLUE = "#031122"
ETCS_SHADOW = "#081839"
ETCS_BLACK = "#000000"
ETCS_WHITE = "#ffffff"
ETCS_GREY = "#c3c3c3"
ETCS_MEDIUM_GREY = "#969696"
ETCS_DARK_GREY = "#555555"
ETCS_YELLOW = "#dfdf00"
ETCS_ORANGE = "#ea9100"
ETCS_RED = "#bf0002"
ETCS_PASP_LIGHT = "#294a6b"
ETCS_PASP_DARK = "#1a3352"


@dataclass(frozen=True)
class CabActions:
    """Callback bundle shared by embedded and pop-out cab displays."""

    toggle_auto_drive: Callable[[], None]
    toggle_monitoring: Callable[[], None]
    toggle_throttle_mode: Callable[[], None]
    test_door_aws: Callable[[], None]
    open_settings: Callable[[], None]
    set_display_mode: Callable[[str], None]
    cycle_display_mode: Callable[[], None]
    toggle_popout: Callable[[], None]
    set_goa_mode: Callable[[str], None]
    set_alpha: Callable[[float], None]
    trigger_ato_start: Callable[[], None]


@dataclass(frozen=True)
class CabTelemetry:
    """Immutable snapshot of live train & ATO telemetry pushed to cab displays."""

    now_speed_mph: Optional[float] = None
    civil_limit_mph: Optional[int] = None
    yellow_limit_mph: Optional[int] = None
    sig_cap_mph: Optional[int] = None
    v_ref_mph: Optional[float] = None
    v_env_mph: Optional[float] = None
    a_hat_mps2: float = 0.0
    a_cmd_mps2: float = 0.0
    regime: str = "coast"
    handle_pos: float = 0.0
    handle_label: str = "--"
    signal_aspect: str = "UNKNOWN"  # "GREEN", "YY", "Y", "RED", "SHUNT", "UNKNOWN"
    target_dist_m: Optional[float] = None
    arr_mi: Optional[float] = None
    at_plat: bool = False
    stop_mark: bool = False
    is_pass_station: bool = False
    doors_closed: bool = True
    door_state: str = "closed"  # "closed", "open_ready", "open", "close_ready", "bell"
    aws_trig: bool = False
    aws_caution: bool = False
    monitoring: bool = True
    auto_drive: bool = False
    auto_limit: bool = True
    throttle_mode: str = "arcade"
    goa_mode: GoAMode = GoAMode.GOA3
    goa4_state: str = "idle"
    ready_to_depart: bool = False
    ato_start_hotkey: str = "LAlt+RAlt"
    depart_hm: str = "--:--"
    current_hms: str = "--:--:--"
    train_name: str = "Train"
    power_notches: int = 4
    brake_notches: int = 7
    recent_logs: tuple[str, ...] = ()

    @property
    def effective_limit_mph(self) -> Optional[int]:
        cands = [v for v in (self.civil_limit_mph, self.sig_cap_mph) if v is not None]
        return min(cands) if cands else None

    @property
    def target_speed_mph(self) -> Optional[int]:
        if self.signal_aspect == "RED" or self.stop_mark:
            return 0
        eff = self.effective_limit_mph
        if self.yellow_limit_mph is not None:
            return min(self.yellow_limit_mph, eff) if eff is not None else self.yellow_limit_mph
        return eff


def etcs_supervision_state(tel: CabTelemetry) -> SupervisionState:
    """Classify current ETCS supervision status per ERA_ERTMS_015560."""
    spd = tel.now_speed_mph
    if spd is None or not math.isfinite(spd):
        return "normal"

    eff_lim = tel.effective_limit_mph
    v_env = tel.v_env_mph if (tel.v_env_mph is not None and math.isfinite(tel.v_env_mph)) else None

    if tel.signal_aspect == "RED" and v_env is not None and spd > v_env + 3.0:
        return "intervention"
    if eff_lim is not None and spd > eff_lim + 6.0:
        return "intervention"
    if eff_lim is not None and spd > eff_lim + 2.0:
        return "overspeed"
    if v_env is not None and spd > v_env + 1.5:
        return "warning"
    if v_env is not None and (eff_lim is None or v_env < eff_lim):
        return "indication"
    return "normal"


def etcs_supervision_colors(state: SupervisionState) -> tuple[str, str, str]:
    """Return ``(hub_bg, hub_text, a1_bg)`` hex colors for an ETCS supervision state."""
    if state == "intervention":
        return ETCS_RED, ETCS_WHITE, ETCS_RED
    if state == "overspeed":
        return ETCS_ORANGE, ETCS_BLACK, ETCS_ORANGE
    if state == "warning":
        return ETCS_ORANGE, ETCS_BLACK, ETCS_YELLOW
    if state == "indication":
        return ETCS_YELLOW, ETCS_BLACK, ETCS_YELLOW
    return ETCS_GREY, ETCS_BLACK, ETCS_DARK_BLUE


def log_distance_ratio(dist_m: Optional[float], max_m: float = 1000.0) -> float:
    """Map distance in meters to ``[0.0, 1.0]`` using an ETCS-style logarithmic scale."""
    if dist_m is None or not math.isfinite(dist_m) or dist_m <= 0.0 or not math.isfinite(max_m) or max_m <= 1.0:
        return 0.0
    if dist_m >= max_m:
        return 1.0
    return max(0.0, min(1.0, math.log10(max(1.0, dist_m)) / math.log10(max_m)))


def e233_bc_kpa(
    handle_pos: float,
    *,
    is_eb: bool = False,
    red_intervention: bool = False,
) -> int:
    """Estimate E233 Brake Cylinder pressure (0..600 kPa) from normalized handle position."""
    if is_eb or red_intervention:
        return 560
    if not math.isfinite(handle_pos) or handle_pos >= -0.02:
        return 0
    mag = min(1.0, max(0.0, -float(handle_pos)))
    return int(round(mag * 450.0))


def e233_low_bc_standstill_warning(speed_mph: Optional[float], bc_kpa: int) -> bool:
    """Return True when stopped with BC pressure below E233's 200 kPa rollback threshold."""
    return speed_mph is not None and math.isfinite(speed_mph) and speed_mph <= 0.5 and bc_kpa < 200


def goa_standby_hint(tel: CabTelemetry) -> str:
    """Return the ATO status hint string when not holding for manual departure."""
    if tel.goa_mode == GoAMode.GOA4 and tel.goa4_state != "idle":
        return f"GoA4: {tel.goa4_state.upper()}"
    if tel.goa_mode in (GoAMode.GOA3, GoAMode.GOA4):
        return f"AUTO ({tel.goa_mode.value})"
    return "STANDBY"
