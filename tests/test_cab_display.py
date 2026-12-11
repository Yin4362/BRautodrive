"""Unit tests for ETCS DMI / E233 TIMS telemetry, GoA2 controller, hotkey chord, and settings."""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from brautodrive.cab_display import (
    CabTelemetry,
    ChordEdgeDetector,
    GoADepartureController,
    GoAMode,
    e233_bc_kpa,
    e233_low_bc_standstill_warning,
    etcs_supervision_colors,
    etcs_supervision_state,
    goa_standby_hint,
    log_distance_ratio,
    parse_hotkey_chord,
)
from brautodrive.cab_display.telemetry import (
    ETCS_BLACK,
    ETCS_DARK_BLUE,
    ETCS_GREY,
    ETCS_ORANGE,
    ETCS_RED,
    ETCS_WHITE,
    ETCS_YELLOW,
)
from brautodrive.settings import AppSettings, load_app_settings, save_app_settings


class TestCabTelemetryAndMath(unittest.TestCase):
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
        self.assertEqual(log_distance_ratio(None, 1000.0), 0.0)
        self.assertEqual(log_distance_ratio(0.0, 1000.0), 0.0)
        self.assertEqual(log_distance_ratio(-10.0, 1000.0), 0.0)
        self.assertAlmostEqual(log_distance_ratio(100.0, 1000.0), 2.0 / 3.0, places=4)
        self.assertEqual(log_distance_ratio(1000.0, 1000.0), 1.0)
        self.assertEqual(log_distance_ratio(5000.0, 1000.0), 1.0)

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
