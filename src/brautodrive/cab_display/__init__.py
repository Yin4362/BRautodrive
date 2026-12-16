"""ETCS DMI & JR East E233 TIMS cab display components for BRautodrive."""

from .e233_tims import E233TIMSPanel
from .etcs_dmi import ETCSDMIPanel
from .goa import GoADepartureController
from .hotkey import ChordEdgeDetector, GlobalHotkeyListener, parse_hotkey_chord
from .popout import CabDisplayWindow
from .train_data_panel import ETCSDataEntryView, open_train_data_dialog
from .telemetry import (
    CabActions,
    CabTelemetry,
    ETCS_PLANNING_HORIZONS,
    ETCSCSGState,
    GoAMode,
    e233_bc_kpa,
    e233_low_bc_standstill_warning,
    etcs_approx_mode,
    etcs_csg_state,
    etcs_pasp_width_ratio,
    etcs_planning_distance_ratio,
    etcs_planning_scale_lines,
    etcs_round_target_distance,
    etcs_supervision_colors,
    etcs_supervision_state,
    goa_standby_hint,
    log_distance_ratio,
)

__all__ = [
    "CabActions",
    "CabDisplayWindow",
    "CabTelemetry",
    "ChordEdgeDetector",
    "E233TIMSPanel",
    "ETCSDataEntryView",
    "ETCS_PLANNING_HORIZONS",
    "ETCSCSGState",
    "ETCSDMIPanel",
    "GlobalHotkeyListener",
    "GoADepartureController",
    "GoAMode",
    "e233_bc_kpa",
    "e233_low_bc_standstill_warning",
    "etcs_approx_mode",
    "etcs_csg_state",
    "etcs_pasp_width_ratio",
    "etcs_planning_distance_ratio",
    "etcs_planning_scale_lines",
    "etcs_round_target_distance",
    "etcs_supervision_colors",
    "etcs_supervision_state",
    "goa_standby_hint",
    "log_distance_ratio",
    "open_train_data_dialog",
    "parse_hotkey_chord",
]
