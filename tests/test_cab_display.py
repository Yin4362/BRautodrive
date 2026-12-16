"""Unit tests for ETCS DMI / E233 TIMS telemetry, GoA2 controller, hotkey chord, and settings."""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from brautodrive.cab_display import (
    CabTelemetry,
    ChordEdgeDetector,
    ETCS_PLANNING_HORIZONS,
    GoADepartureController,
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
    parse_hotkey_chord,
)
from brautodrive.cab_display.telemetry import (
    ETCS_BLACK,
    ETCS_DARK_BLUE,
    ETCS_DARK_GREY,
    ETCS_GREY,
    ETCS_ORANGE,
    ETCS_PASP_DARK,
    ETCS_PASP_LIGHT,
    ETCS_RED,
    ETCS_WHITE,
    ETCS_YELLOW,
)
from brautodrive.settings import AppSettings, load_app_settings, save_app_settings


class TestCabTelemetryAndMath(unittest.TestCase):
    def test_train_data_and_virtual_stop_telemetry_defaults_and_values(self) -> None:
        self.assertEqual(CabTelemetry().train_data_source, "none")
        self.assertIsNone(CabTelemetry().virt_stop_m)
        tel = CabTelemetry(
            train_length_m=130,
            train_coaches=5,
            train_data_source="preset",
            train_data_label="80X 5c",
            train_data_validated=True,
            train_data_locked=True,
            ocr_length_m=128,
            ocr_coaches=5,
            plat_dist_m=42.0,
            virt_stop_m=93.0,
            train_profile_id="class_800",
        )
        self.assertEqual(tel.train_length_m, 130)
        self.assertEqual(tel.train_coaches, 5)
        self.assertTrue(tel.train_data_validated and tel.train_data_locked)
        self.assertEqual(tel.virt_stop_m, 93.0)

    def test_cab_actions_train_data_callbacks_are_optional(self) -> None:
        from brautodrive.cab_display.telemetry import CabActions

        noop = lambda: None
        actions = CabActions(noop, noop, noop, noop, noop, noop, noop, noop, lambda _: None, lambda _: None, noop)
        self.assertIsNone(actions.apply_train_data)
        self.assertIsNone(actions.open_train_data)

    def test_etcs_supervision_states_and_era_colors(self) -> None:
        normal = CabTelemetry(now_speed_mph=70, civil_limit_mph=90)
        self.assertEqual(etcs_supervision_state(normal), "normal")
        self.assertEqual(etcs_supervision_colors("normal"), (ETCS_GREY, ETCS_BLACK, ETCS_DARK_BLUE))

        ind = CabTelemetry(now_speed_mph=55, civil_limit_mph=90, v_env_mph=65)
        self.assertEqual(etcs_supervision_state(ind), "indication")
        self.assertEqual(etcs_supervision_colors("indication"), (ETCS_YELLOW, ETCS_BLACK, ETCS_YELLOW))

        warn = CabTelemetry(now_speed_mph=68, civil_limit_mph=90, v_env_mph=64)
        self.assertEqual(etcs_supervision_state(warn), "warning")
        self.assertEqual(etcs_supervision_colors("warning"), (ETCS_ORANGE, ETCS_BLACK, ETCS_YELLOW))

        ovs = CabTelemetry(now_speed_mph=93, civil_limit_mph=90)
        self.assertEqual(etcs_supervision_state(ovs), "overspeed")
        self.assertEqual(etcs_supervision_colors("overspeed"), (ETCS_ORANGE, ETCS_BLACK, ETCS_ORANGE))

        intv = CabTelemetry(now_speed_mph=22, civil_limit_mph=45, v_env_mph=12, signal_aspect="RED")
        self.assertEqual(etcs_supervision_state(intv), "intervention")
        self.assertEqual(etcs_supervision_colors("intervention"), (ETCS_RED, ETCS_WHITE, ETCS_RED))

    def test_log_distance_ratio_bounds(self) -> None:
        # ERA_ERTMS_015560 Table 12 piecewise linear (0-100m) + log (100-1000m)
        self.assertEqual(log_distance_ratio(None, 1000.0), 0.0)
        self.assertEqual(log_distance_ratio(0.0, 1000.0), 0.0)
        self.assertEqual(log_distance_ratio(-10.0, 1000.0), 0.0)
        self.assertAlmostEqual(log_distance_ratio(50.0, 1000.0), 16.5 / 186.0, places=4)
        self.assertAlmostEqual(log_distance_ratio(100.0, 1000.0), 33.0 / 186.0, places=4)
        # 500 m -> Table 12 y=45 out of 186 cells => ratio ~0.7524
        self.assertAlmostEqual(log_distance_ratio(500.0, 1000.0), 0.7524, places=3)
        self.assertEqual(log_distance_ratio(1000.0, 1000.0), 1.0)
        self.assertEqual(log_distance_ratio(5000.0, 1000.0), 1.0)

    def test_era_table4_pasp_colors_and_helpers(self) -> None:
        self.assertEqual(ETCS_PASP_DARK, "#21314a")
        self.assertEqual(ETCS_PASP_LIGHT, "#294a6b")

        # Section 8.2.2.2.6: A2 distance rounded to nearest 10 m
        self.assertIsNone(etcs_round_target_distance(None))
        self.assertEqual(etcs_round_target_distance(-5.0), 0)
        self.assertEqual(etcs_round_target_distance(4.0), 0)
        self.assertEqual(etcs_round_target_distance(434.0), 430)
        self.assertEqual(etcs_round_target_distance(437.0), 440)

        # Section 8.3.4: 4-step quantized PASP widths
        self.assertEqual(etcs_pasp_width_ratio(0, 100), 0.0)
        self.assertEqual(etcs_pasp_width_ratio(20, 100), 0.25)
        self.assertEqual(etcs_pasp_width_ratio(50, 100), 0.50)
        self.assertEqual(etcs_pasp_width_ratio(75, 100), 0.75)
        self.assertEqual(etcs_pasp_width_ratio(100, 100), 1.0)
        self.assertEqual(etcs_pasp_width_ratio(125, 100), 1.0)

    def test_etcs_csg_state_regimes_and_colors(self) -> None:
        # CSM Normal: Dark Grey hook, no target arc, no overspeed arc
        csm = etcs_csg_state(CabTelemetry(now_speed_mph=70, civil_limit_mph=90))
        self.assertEqual(csm.regime, "CSM")
        self.assertIsNone(csm.target_arc_color)
        self.assertEqual(csm.hook_color, ETCS_DARK_GREY)
        self.assertIsNone(csm.overspeed_arc_color)
        self.assertIsNone(csm.v_release_mph)

        # TSM Normal (lower yellow target ahead, before braking curve): White target arc & hook
        tsm_nos = etcs_csg_state(CabTelemetry(now_speed_mph=70, civil_limit_mph=90, yellow_limit_mph=50))
        self.assertEqual(tsm_nos.regime, "TSM")
        self.assertEqual(tsm_nos.supervision, "normal")
        self.assertEqual(tsm_nos.target_arc_color, ETCS_WHITE)
        self.assertEqual(tsm_nos.hook_color, ETCS_WHITE)
        self.assertIsNone(tsm_nos.overspeed_arc_color)

        # TSM Indication (on braking curve v_env < civil_limit): Yellow target arc & hook, v_perm = v_env
        tsm_ind = etcs_csg_state(
            CabTelemetry(now_speed_mph=55, civil_limit_mph=90, yellow_limit_mph=40, v_env_mph=65)
        )
        self.assertEqual(tsm_ind.regime, "TSM")
        self.assertEqual(tsm_ind.supervision, "indication")
        self.assertEqual(tsm_ind.v_perm_mph, 65.0)
        self.assertEqual(tsm_ind.target_arc_color, ETCS_YELLOW)
        self.assertEqual(tsm_ind.hook_color, ETCS_YELLOW)
        self.assertIsNone(tsm_ind.overspeed_arc_color)

        # TSM Warning/Overspeed: Orange overspeed arc
        tsm_warn = etcs_csg_state(
            CabTelemetry(now_speed_mph=68, civil_limit_mph=90, yellow_limit_mph=40, v_env_mph=64)
        )
        self.assertEqual(tsm_warn.overspeed_arc_color, ETCS_ORANGE)

        # RSM approaching Red EoA at short distance: Release Speed populated
        rsm = etcs_csg_state(
            CabTelemetry(now_speed_mph=12, civil_limit_mph=45, v_env_mph=14, target_dist_m=120, signal_aspect="RED")
        )
        self.assertEqual(rsm.regime, "RSM")
        self.assertEqual(rsm.v_release_mph, 15.0)
        self.assertEqual(rsm.target_arc_color, ETCS_YELLOW)

    def test_etcs_planning_horizons_and_9_scale_lines(self) -> None:
        self.assertEqual(ETCS_PLANNING_HORIZONS, (1000, 2000, 4000, 8000, 16000, 32000))
        self.assertEqual(
            etcs_planning_scale_lines(4000),
            (0, 100, 200, 300, 400, 500, 1000, 2000, 4000),
        )
        for h in ETCS_PLANNING_HORIZONS:
            lines = etcs_planning_scale_lines(h)
            self.assertEqual(len(lines), 9)
            self.assertEqual(lines[0], 0)
            self.assertEqual(lines[-1], h)
            ratios = [etcs_planning_distance_ratio(m, h) for m in lines]
            self.assertEqual(ratios[0], 0.0)
            self.assertEqual(ratios[-1], 1.0)
            self.assertTrue(all(ratios[i] < ratios[i + 1] for i in range(len(ratios) - 1)))

    def test_etcs_approx_mode_guardrails(self) -> None:
        self.assertEqual(etcs_approx_mode(CabTelemetry(monitoring=False, auto_drive=False)), "SB")
        self.assertEqual(etcs_approx_mode(CabTelemetry(monitoring=True, auto_drive=False)), "FS")
        self.assertEqual(etcs_approx_mode(CabTelemetry(monitoring=True, auto_drive=True)), "AD")
        self.assertEqual(etcs_approx_mode(CabTelemetry(monitoring=True, signal_aspect="SHUNT")), "SH")
        # Ordinary warning/overspeed must NOT emit TR
        self.assertEqual(
            etcs_approx_mode(CabTelemetry(now_speed_mph=93, civil_limit_mph=90, monitoring=True)),
            "FS",
        )
        # TR only on active EB or supervision intervention
        self.assertEqual(etcs_approx_mode(CabTelemetry(handle_label="EB", monitoring=True)), "TR")
        self.assertEqual(
            etcs_approx_mode(CabTelemetry(now_speed_mph=98, civil_limit_mph=90, monitoring=True)),
            "TR",
        )

    def test_etcs_dmi_uses_only_era_table4_colors(self) -> None:
        import re
        from pathlib import Path

        era_table4 = {
            "#ffffff", "#000000", "#c3c3c3", "#969696", "#555555", "#031122",
            "#081839", "#dfdf00", "#ea9100", "#bf0002", "#21314a", "#294a6b",
        }
        dmi_src = Path(__file__).resolve().parents[1] / "src" / "brautodrive" / "cab_display" / "etcs_dmi.py"
        non_era = [h for h in re.findall(r"#[0-9a-fA-F]{6}\b", dmi_src.read_text(encoding="utf-8")) if h.lower() not in era_table4]
        self.assertEqual(non_era, [], f"Found non-Table-4 hex literals in etcs_dmi.py: {non_era}")

    def test_e233_bc_kpa_and_low_bc_standstill_warning(self) -> None:
        self.assertEqual(e233_bc_kpa(0.5), 0)
        self.assertEqual(e233_bc_kpa(0.0), 0)
        self.assertEqual(e233_bc_kpa(-1.0), 450)
        self.assertEqual(e233_bc_kpa(-0.5), 225)
        self.assertEqual(e233_bc_kpa(0.0, is_eb=True), 560)
        self.assertTrue(e233_low_bc_standstill_warning(0.0, 120))
        self.assertFalse(e233_low_bc_standstill_warning(0.0, 225))
        self.assertFalse(e233_low_bc_standstill_warning(15.0, 0))


class TestGoADepartureController(unittest.TestCase):
    def test_goa2_disables_auto_doors_and_holds_until_ato_start(self) -> None:
        ctrl = GoADepartureController(GoAMode.GOA2)
        self.assertFalse(ctrl.auto_doors_enabled)

        # Train stops at platform with doors open -> holding, NOT ready to depart yet
        ctrl.update(
            auto_drive=True,
            speed_mph=0.0,
            at_plat=True,
            doors_open=True,
            open_doors_ready=False,
            close_doors_ready=False,
            signal_bell_ready=False,
            has_red=False,
            red_hold=False,
        )
        self.assertTrue(ctrl.is_holding_departure)
        self.assertFalse(ctrl.ready_to_depart)

        # Driver closes doors -> still holding, now READY to depart!
        ctrl.on_doors_closed_detected()
        ctrl.update(
            auto_drive=True,
            speed_mph=0.0,
            at_plat=True,
            doors_open=False,
            open_doors_ready=False,
            close_doors_ready=False,
            signal_bell_ready=False,
            has_red=False,
            red_hold=False,
        )
        self.assertTrue(ctrl.is_holding_departure)
        self.assertTrue(ctrl.ready_to_depart)

        # Red signal suppresses ready_to_depart
        ctrl.update(
            auto_drive=True,
            speed_mph=0.0,
            at_plat=True,
            doors_open=False,
            open_doors_ready=False,
            close_doors_ready=False,
            signal_bell_ready=False,
            has_red=True,
            red_hold=True,
        )
        self.assertTrue(ctrl.is_holding_departure)
        self.assertFalse(ctrl.ready_to_depart)

        # Signal clears -> ready again; pressing ATO START releases hold
        ctrl.update(
            auto_drive=True,
            speed_mph=0.0,
            at_plat=True,
            doors_open=False,
            open_doors_ready=False,
            close_doors_ready=False,
            signal_bell_ready=False,
            has_red=False,
            red_hold=False,
        )
        self.assertTrue(ctrl.ready_to_depart)
        self.assertTrue(ctrl.confirm_departure())
        self.assertFalse(ctrl.is_holding_departure)
        self.assertFalse(ctrl.ready_to_depart)
        self.assertTrue(ctrl.is_departing)
        # Second press does not re-trigger
        self.assertFalse(ctrl.confirm_departure())

        # Still departing at 0 mph right after release must NOT immediately re-arm hold
        ctrl.update(
            auto_drive=True,
            speed_mph=0.0,
            at_plat=True,
            doors_open=False,
            open_doors_ready=False,
            close_doors_ready=False,
            signal_bell_ready=False,
            has_red=False,
            red_hold=False,
        )
        self.assertFalse(ctrl.is_holding_departure)
        self.assertTrue(ctrl.is_departing)

        # Once moving >= 3 mph, latch resets so next station will arm hold again
        ctrl.update(
            auto_drive=True,
            speed_mph=5.0,
            at_plat=False,
            doors_open=False,
            open_doors_ready=False,
            close_doors_ready=False,
            signal_bell_ready=False,
            has_red=False,
            red_hold=False,
        )
        self.assertFalse(ctrl.is_departing)
        ctrl.update(
            auto_drive=True,
            speed_mph=0.0,
            at_plat=True,
            doors_open=False,
            open_doors_ready=False,
            close_doors_ready=False,
            signal_bell_ready=False,
            has_red=False,
            red_hold=False,
        )
        self.assertTrue(ctrl.is_holding_departure)

    def test_goa3_enables_auto_doors_and_never_holds(self) -> None:
        ctrl = GoADepartureController(GoAMode.GOA3)
        self.assertTrue(ctrl.auto_doors_enabled)
        ctrl.update(
            auto_drive=True,
            speed_mph=0.0,
            at_plat=True,
            doors_open=False,
            open_doors_ready=False,
            close_doors_ready=False,
            signal_bell_ready=False,
            has_red=False,
            red_hold=False,
        )
        self.assertFalse(ctrl.is_holding_departure)
        self.assertFalse(ctrl.ready_to_depart)

    def test_goa4_mode_parsing_and_auto_doors(self) -> None:
        self.assertEqual(GoAMode.parse("GoA4"), GoAMode.GOA4)
        self.assertEqual(GoAMode.parse("goa4"), GoAMode.GOA4)
        ctrl = GoADepartureController(GoAMode.GOA4)
        self.assertTrue(ctrl.auto_doors_enabled)
        self.assertFalse(ctrl.is_holding_departure)
        tel = CabTelemetry(goa_mode=GoAMode.GOA4, goa4_state="choose_destination")
        self.assertEqual(tel.goa4_state, "choose_destination")
        self.assertEqual(goa_standby_hint(tel), "GoA4: CHOOSE_DESTINATION")
        self.assertEqual(goa_standby_hint(CabTelemetry(goa_mode=GoAMode.GOA4)), "AUTO (GoA4)")
        self.assertEqual(goa_standby_hint(CabTelemetry(goa_mode=GoAMode.GOA3)), "AUTO (GoA3)")
        self.assertEqual(goa_standby_hint(CabTelemetry(goa_mode=GoAMode.GOA2)), "STANDBY")


class TestChordHotkey(unittest.TestCase):
    def test_parse_and_edge_trigger_lalt_ralt(self) -> None:
        tokens = parse_hotkey_chord("LAlt+RAlt")
        self.assertEqual(tokens, ("lalt", "ralt"))

        det = ChordEdgeDetector(tokens)
        self.assertFalse(det.on_key_event("lalt", True))
        # Second key completes chord -> fires once
        self.assertTrue(det.on_key_event("ralt", True))
        # Holding does not re-fire
        self.assertFalse(det.update_pressed_set({"lalt", "ralt"}))
        # Releasing one key re-arms
        self.assertFalse(det.on_key_event("ralt", False))
        # Pressing again fires once more
        self.assertTrue(det.on_key_event("ralt", True))


class TestDisplaySettingsPersistence(unittest.TestCase):
    def test_display_goa_hotkey_roundtrip_and_clamping(self) -> None:
        s = AppSettings.from_dict(
            {
                "display_mode": "e233",
                "window_alpha": 0.10,  # below min 0.35 -> clamped
                "goa_mode": "GoA2",
                "ato_start_hotkey": "LAlt+RAlt",
            }
        )
        self.assertEqual(s.display_mode, "e233")
        self.assertAlmostEqual(s.window_alpha, 0.35, places=3)
        self.assertEqual(s.goa_mode, "GoA2")
        self.assertEqual(s.ato_start_hotkey, "LAlt+RAlt")

        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "settings.json")
            save_app_settings(s, path=p)
            loaded = load_app_settings(path=p)
            self.assertEqual(loaded.display_mode, "e233")
            self.assertAlmostEqual(loaded.window_alpha, 0.35, places=3)
            self.assertEqual(loaded.goa_mode, "GoA2")
            self.assertEqual(loaded.ato_start_hotkey, "LAlt+RAlt")

            # Legacy file without new keys loads safely with defaults
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"a_service": 0.8}, f)
            legacy = load_app_settings(path=p)
            self.assertEqual(legacy.display_mode, "classic")
            self.assertEqual(legacy.goa_mode, "GoA3")
            self.assertEqual(legacy.ato_start_hotkey, "LAlt+RAlt")


if __name__ == "__main__":
    unittest.main()
