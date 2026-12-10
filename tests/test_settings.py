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


if __name__ == "__main__":
    unittest.main()
