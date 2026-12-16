"""Cab telemetry snapshot, GoA mode enum, and pure gauge math helpers."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import math
from typing import Callable, Literal, Optional

from ..train_data import TrainData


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
MonitoringRegime = Literal["CSM", "TSM", "RSM"]

# Official ERA_ERTMS_015560 (Table 4) 24-bit RGB hex colors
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
ETCS_PASP_DARK = "#21314a"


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
    apply_train_data: Optional[Callable[[TrainData], None]] = None
    open_train_data: Optional[Callable[[], None]] = None


@dataclass(frozen=True)
class CabTelemetry:
    """Immutable snapshot of live train & ATO telemetry pushed to cab displays."""

    now_speed_mph: Optional[float] = None
    civil_limit_mph: Optional[int] = None
    yellow_limit_mph: Optional[int] = None
    upcoming_limit_mph: Optional[int] = None  # Any OCR yellow limit (reduction or increase) for advisory preview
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
    train_length_m: Optional[int] = None
    train_coaches: Optional[int] = None
    train_data_source: str = "none"
    train_data_label: str = ""
    train_data_validated: bool = False
    train_data_locked: bool = False
    ocr_length_m: Optional[int] = None
    ocr_coaches: Optional[int] = None
    plat_dist_m: float = 0.0
    virt_stop_m: Optional[float] = None
    train_profile_id: str = "class_800"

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


@dataclass(frozen=True)
class ETCSCSGState:
    """Resolved ERA_ERTMS_015560 Tables 8 & 9 CSG geometry and color state."""

    regime: MonitoringRegime
    supervision: SupervisionState
    v_perm_mph: Optional[float]
    v_target_mph: Optional[float]
    v_release_mph: Optional[float]
    target_arc_color: Optional[str]
    hook_color: str
    overspeed_arc_color: Optional[str]


def etcs_csg_state(tel: CabTelemetry) -> ETCSCSGState:
    """Resolve ERA_ERTMS_015560 monitoring regime (CSM/TSM/RSM) and CSG colors."""
    sup = etcs_supervision_state(tel)
    eff_lim = float(tel.effective_limit_mph) if tel.effective_limit_mph is not None else None
    v_env = float(tel.v_env_mph) if (tel.v_env_mph is not None and math.isfinite(tel.v_env_mph)) else None
    v_target = float(tel.target_speed_mph) if tel.target_speed_mph is not None else eff_lim
    tgt_dist = float(tel.target_dist_m) if (tel.target_dist_m is not None and math.isfinite(tel.target_dist_m)) else None

    if eff_lim is not None and v_env is not None:
        v_perm: Optional[float] = min(eff_lim, max(0.0, v_env))
    elif eff_lim is not None:
        v_perm = eff_lim
    else:
        v_perm = max(0.0, v_env) if v_env is not None else None

    has_eoa = (v_target is not None and v_target <= 0.0) and (tel.signal_aspect == "RED" or tel.stop_mark)
    has_lower_target = v_target is not None and v_perm is not None and v_target < v_perm

    # RSM when approaching EoA/Stop Mark at low permitted speed or short distance
    v_release: Optional[float] = None
    if has_eoa and ((v_perm is not None and v_perm <= 15.0) or (tgt_dist is not None and tgt_dist <= 200.0)):
        regime: MonitoringRegime = "RSM"
        v_release = 15.0 if eff_lim is None else min(15.0, eff_lim)
    elif has_lower_target or (v_env is not None and eff_lim is not None and v_env < eff_lim):
        regime = "TSM"
    else:
        regime = "CSM"

    if regime == "CSM":
        target_arc_color: Optional[str] = None
        hook_color = ETCS_DARK_GREY
    elif regime == "TSM":
        if sup == "normal":
            target_arc_color = ETCS_WHITE
            hook_color = ETCS_WHITE
        else:
            target_arc_color = ETCS_YELLOW
            hook_color = ETCS_YELLOW
    else:
        target_arc_color = ETCS_YELLOW
        hook_color = ETCS_YELLOW

    if sup == "intervention":
        overspeed_arc_color: Optional[str] = ETCS_RED
    elif sup in ("overspeed", "warning"):
        overspeed_arc_color = ETCS_ORANGE
    else:
        overspeed_arc_color = None

    return ETCSCSGState(
        regime=regime,
        supervision=sup,
        v_perm_mph=v_perm,
        v_target_mph=v_target,
        v_release_mph=v_release,
        target_arc_color=target_arc_color,
        hook_color=hook_color,
        overspeed_arc_color=overspeed_arc_color,
    )


def etcs_round_target_distance(dist_m: Optional[float]) -> Optional[int]:
    """Round target distance to the nearest 10 m per ERA_ERTMS_015560 Section 8.2.2.2.6."""
    if dist_m is None or not math.isfinite(dist_m):
        return None
    clamped = max(0.0, float(dist_m))
    return int(round(clamped / 10.0)) * 10


def etcs_pasp_width_ratio(target_speed_mph: Optional[float], current_limit_mph: Optional[float]) -> float:
    """Quantize PASP bar width to 0%, 25%, 50%, 75%, or 100% per ERA_ERTMS_015560 Section 8.3.4."""
    if target_speed_mph is None or not math.isfinite(target_speed_mph) or target_speed_mph <= 0.0:
        return 0.0
    if current_limit_mph is None or not math.isfinite(current_limit_mph) or current_limit_mph <= 0.0:
        return 1.0
    ratio = float(target_speed_mph) / float(current_limit_mph)
    if ratio >= 1.0:
        return 1.0
    if ratio >= 0.75:
        return 0.75
    if ratio >= 0.50:
        return 0.50
    return 0.25


ETCS_PLANNING_HORIZONS: tuple[int, ...] = (1000, 2000, 4000, 8000, 16000, 32000)


def etcs_planning_scale_lines(horizon_m: int) -> tuple[int, ...]:
    """Return the 9 ERA_ERTMS_015560 Table 17 distance scale lines for a planning horizon."""
    h = horizon_m if horizon_m in ETCS_PLANNING_HORIZONS else 2000
    step = h // 40
    return (0, step, step * 2, step * 3, step * 4, step * 5, h // 4, h // 2, h)


def etcs_planning_distance_ratio(dist_m: Optional[float], horizon_m: int = 2000) -> float:
    """Map distance in meters to ``[0.0, 1.0]`` for Area D (linear 1st→2nd line, log 2nd→9th line)."""
    if dist_m is None or not math.isfinite(dist_m) or dist_m <= 0.0:
        return 0.0
    h = float(horizon_m if horizon_m in ETCS_PLANNING_HORIZONS else 2000)
    if dist_m >= h:
        return 1.0
    knee = h / 40.0
    lin_frac = 1.0 / 8.0
    if dist_m <= knee:
        return lin_frac * (dist_m / knee)
    log_frac = 7.0 / 8.0
    return max(0.0, min(1.0, lin_frac + log_frac * (math.log10(dist_m / knee) / math.log10(40.0))))


def etcs_approx_mode(tel: CabTelemetry) -> str:
    """Return a project-approximated ETCS mode symbol for Area B7.

    NOTE: BRautodrive does not interface with a real ETCS EVC. This symbol is a
    project approximation derived from app telemetry, not a certified ETCS mode state.
    ``TR`` is emitted only when telemetry indicates an active emergency brake or
    supervision intervention.
    """
    if tel.handle_label == "EB" or etcs_supervision_state(tel) == "intervention":
        return "TR"
    if tel.signal_aspect == "SHUNT":
        return "SH"
    if tel.auto_drive:
        return "AD"
    if tel.monitoring:
        return "FS"
    return "SB"


def log_distance_ratio(dist_m: Optional[float], max_m: float = 1000.0) -> float:
    """Map distance in meters to ``[0.0, 1.0]`` using ERA_ERTMS_015560 linear-log scale.

    Matches ERA_ERTMS_015560 Table 12 for ``max_m = 1000.0``:
    - ``0..100 m`` is linear across ``33 / 186`` of total height.
    - ``100..1000 m`` is logarithmic across ``153 / 186`` of total height.
    For other ``max_m`` horizons (e.g. ``2000 m`` in Area D), scales proportionally with
    a linear segment from ``0`` to ``max_m / 10`` and a logarithmic segment above it.
    """
    if dist_m is None or not math.isfinite(dist_m) or dist_m <= 0.0 or not math.isfinite(max_m) or max_m <= 1.0:
        return 0.0
    if dist_m >= max_m:
        return 1.0
    knee = max_m / 10.0
    lin_frac = 33.0 / 186.0
    if dist_m <= knee:
        return lin_frac * (dist_m / knee)
    log_frac = 153.0 / 186.0
    return max(0.0, min(1.0, lin_frac + log_frac * math.log10(dist_m / knee)))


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
