"""Unit tests for AppSettings persistence, validation, and ATOParams conversion."""

from __future__ import annotations

import os
import tempfile
import unittest

from brautodrive.settings import (
    AppSettings,
    SETTING_GROUPS,
    SETTING_SPECS,
    load_app_settings,
    save_app_settings,
    validate_setting_value,
)


class TestAppSettings(unittest.TestCase):
    def test_all_specs_match_fields_and_groups(self) -> None:
        group_ids = {gid for gid, _ in SETTING_GROUPS}
        defaults = AppSettings()
        for spec in SETTING_SPECS:
            self.assertIn(spec.group, group_ids)
            self.assertTrue(hasattr(defaults, spec.key), f"Missing field {spec.key}")
            val = getattr(defaults, spec.key)
            self.assertGreaterEqual(val, spec.min_val)
            self.assertLessEqual(val, spec.max_val)

    def test_to_ato_params_propagates_custom_values(self) -> None:
        s = AppSettings(
            a_service=0.60,
            stop_mark_margin_m=0.5,
            plat_creep_min_mph=3.5,
            overspeed_brake_margin_mph=3.0,
            kp=0.40,
            hold_brake_pos=-0.70,
        )
        p = s.to_ato_params()
        self.assertAlmostEqual(p.a_service, 0.60)
        self.assertAlmostEqual(p.stop_mark_margin_m, 0.5)
        self.assertAlmostEqual(p.plat_creep_min_mph, 3.5)
        self.assertAlmostEqual(p.overspeed_brake_margin_mph, 3.0)
        self.assertAlmostEqual(p.kp, 0.40)
        self.assertAlmostEqual(p.hold_brake_pos, -0.70)

    def test_save_and_load_roundtrip_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "settings.json")
            # Missing file -> defaults
            self.assertEqual(load_app_settings(path), AppSettings())

            custom = AppSettings(
                a_service=0.58,
                plat_entry_speed_mph=22.0,
                adv_control_interval=0.35,
                read_interval=0.20,
            )
            save_app_settings(custom, path)
            loaded = load_app_settings(path)
            self.assertAlmostEqual(loaded.a_service, 0.58)
            self.assertAlmostEqual(loaded.plat_entry_speed_mph, 22.0)
            self.assertAlmostEqual(loaded.adv_control_interval, 0.35)
            self.assertAlmostEqual(loaded.read_interval, 0.20)

            # Corrupt JSON -> defaults
            with open(path, "w", encoding="utf-8") as f:
                f.write("{not-valid-json")
            self.assertEqual(load_app_settings(path), AppSettings())

    def test_validate_setting_value_checks_type_and_bounds(self) -> None:
        val, err = validate_setting_value("a_service", "0.85")
        self.assertIsNone(err)
        self.assertAlmostEqual(val, 0.85)

        val_bad, err_bad = validate_setting_value("a_service", "abc")
        self.assertIsNone(val_bad)
        self.assertIsNotNone(err_bad)

        val_oob, err_oob = validate_setting_value("a_service", "9.99")
        self.assertIsNone(val_oob)
        self.assertIsNotNone(err_oob)

        val_unk, err_unk = validate_setting_value("nonexistent_param", "1.0")
        self.assertIsNone(val_unk)
        self.assertIsNotNone(err_unk)

    def test_goa4_settings_roundtrip_and_sanitization(self) -> None:
        from brautodrive.settings import AppSettings, GoA4Settings

        raw = {
            "goa_mode": "GoA4",
            "goa4": {
                "policy": "highest_coins",
                "service_types": ["Intercity", "Shuttle", "invalid", "regional"],
                "allowed_destinations": ["Pencarn", "Cuffley"],
                "excluded_destinations": ["Brynmouth"],
                "spread_mode": True,
                "min_duration_mins": 15,
                "max_duration_mins": 60,
                "min_stops": 2,
                "max_stops": 12,
                "filter_fallback": "stop",
                "max_scrolls": 4,
            },
        }
        s = AppSettings.from_dict(raw)
        self.assertEqual(s.goa_mode, "GoA4")
        self.assertEqual(s.goa4.policy, "highest_coins")
        self.assertEqual(s.goa4.service_types, ["Intercity", "Shuttle", "Regional"])
        self.assertEqual(s.goa4.allowed_destinations, ["Pencarn", "Cuffley"])
        self.assertEqual(s.goa4.excluded_destinations, ["Brynmouth"])
        self.assertTrue(s.goa4.spread_mode)
        self.assertEqual(s.goa4.min_duration_mins, 15)
        self.assertEqual(s.goa4.max_duration_mins, 60)
        self.assertEqual(s.goa4.min_stops, 2)
        self.assertEqual(s.goa4.max_stops, 12)
        self.assertEqual(s.goa4.filter_fallback, "stop")
        self.assertEqual(s.goa4.max_scrolls, 4)

        d = s.to_dict()
        s2 = AppSettings.from_dict(d)
        self.assertEqual(s2.goa4, s.goa4)

        bad = AppSettings.from_dict({"goa4": {"policy": "bogus", "filter_fallback": "nope", "max_scrolls": -5}})
        self.assertEqual(bad.goa4.policy, GoA4Settings().policy)
        self.assertEqual(bad.goa4.filter_fallback, "relax")
        self.assertEqual(bad.goa4.max_scrolls, 0)

        edge = AppSettings.from_dict(
            {
                "goa4": {
                    "service_types": ["ecs", "ECS", "semifast"],
                    "max_scrolls": 99,
                    "max_retries": 0,
                    "poll_interval_sec": 0.01,
                    "click_cooldown_sec": float("nan"),
                    "hud_missing_grace_sec": -1.0,
                    "hud_ready_timeout_sec": 999.0,
                    "min_duration_mins": -3,
                    "max_stops": True,
                }
            }
        )
        self.assertEqual(edge.goa4.service_types, ["ECS", "Semifast"])
        self.assertEqual(edge.goa4.max_scrolls, 10)
        self.assertEqual(edge.goa4.max_retries, 1)
        self.assertAlmostEqual(edge.goa4.poll_interval_sec, 0.1)
        self.assertAlmostEqual(edge.goa4.click_cooldown_sec, GoA4Settings().click_cooldown_sec)
        self.assertAlmostEqual(edge.goa4.hud_missing_grace_sec, 0.0)
        self.assertAlmostEqual(edge.goa4.hud_ready_timeout_sec, 120.0)
        self.assertEqual(edge.goa4.min_duration_mins, 0)
        self.assertIsNone(edge.goa4.max_stops)

        non_dict = AppSettings.from_dict({"goa4": "not-a-dict"})
        self.assertEqual(non_dict.goa4, GoA4Settings())


if __name__ == "__main__":
    unittest.main()
