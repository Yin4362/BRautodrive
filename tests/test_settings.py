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

    def test_train_data_and_platform_margin_roundtrip(self) -> None:
        settings = AppSettings.from_dict({
            "plat_clear_margin_m": 8.5,
            "train_length_m": 130,
            "train_coaches": 5,
            "train_data_source": "manual",
            "train_data_label": "80X 5c",
            "train_data_locked": True,
        })
        self.assertEqual(settings.plat_clear_margin_m, 8.5)
        self.assertEqual(settings.train_length_m, 130)
        self.assertEqual(settings.train_coaches, 5)
        self.assertEqual(settings.train_data_source, "manual")
        self.assertEqual(settings.train_data_label, "80X 5c")
        self.assertTrue(settings.train_data_locked)
        self.assertEqual(AppSettings.from_dict(settings.to_dict()), settings)
        self.assertEqual(AppSettings.from_dict({"plat_clear_margin_m": 90}).plat_clear_margin_m, 30.0)
        self.assertEqual(AppSettings.from_dict({"train_length_m": 900}).train_length_m, 600)
        self.assertEqual(AppSettings.from_dict({"train_coaches": 0}).train_coaches, 1)
        self.assertIsNotNone(next(s for s in SETTING_SPECS if s.key == "plat_clear_margin_m" and s.group == "station"))

    def test_to_ato_params_includes_train_length_and_clearance(self) -> None:
        params = AppSettings(train_length_m=130, plat_clear_margin_m=8.0).to_ato_params()
        self.assertEqual(params.train_length_m, 130.0)
        self.assertEqual(params.plat_clear_margin_m, 8.0)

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

    def test_capture_input_focus_ocr_settings_roundtrip_and_env_sync(self) -> None:
        raw = {
            "capture_backend": "roblox",
            "input_backend": "postmessage",
            "pointer_backend": "win32",
            "target_window": "RobloxPlayerBeta",
            "auto_focus": False,
            "restore_focus": False,
            "focus_settle_ms": 80,
            "restore_delay_ms": 60,
            "ocr_backend": "pytesseract",
            "ocr_workers": 4,
            "stop_no_accel_dist_m": 60.0,
            "eoa_no_accel_dist_m": 250.0,
            "eoa_max_accel_mph": 35.0,
        }
        s = AppSettings.from_dict(raw)
        self.assertEqual(s.capture_backend, "roblox")
        self.assertEqual(s.input_backend, "postmessage")
        self.assertEqual(s.pointer_backend, "win32")
        self.assertEqual(s.target_window, "RobloxPlayerBeta")
        self.assertFalse(s.auto_focus)
        self.assertFalse(s.restore_focus)
        self.assertEqual(s.focus_settle_ms, 80)
        self.assertEqual(s.restore_delay_ms, 60)
        self.assertEqual(s.ocr_backend, "pytesseract")
        self.assertEqual(s.ocr_workers, 4)
        p = s.to_ato_params()
        self.assertAlmostEqual(p.stop_no_accel_dist_m, 60.0)
        self.assertAlmostEqual(p.eoa_no_accel_dist_m, 250.0)
        self.assertAlmostEqual(p.eoa_max_accel_mph, 35.0)

        # Roundtrip via to_dict
        self.assertEqual(AppSettings.from_dict(s.to_dict()), s)

        # Sanitization of invalid values
        bad = AppSettings.from_dict(
            {
                "capture_backend": "bogus",
                "input_backend": "bogus",
                "pointer_backend": "bogus",
                "ocr_backend": "bogus",
                "focus_settle_ms": 5,
                "restore_delay_ms": 9999,
                "ocr_workers": 99,
            }
        )
        self.assertEqual(bad.capture_backend, "auto")
        self.assertEqual(bad.input_backend, "auto")
        self.assertEqual(bad.pointer_backend, "auto")
        self.assertEqual(bad.ocr_backend, "auto")
        self.assertEqual(bad.focus_settle_ms, 10)
        self.assertEqual(bad.restore_delay_ms, 1000)
        self.assertEqual(bad.ocr_workers, 4)

        # apply_runtime_env sets and clears env vars cleanly
        env_keys = (
            "BRAUTODRIVE_CAPTURE",
            "BRAUTODRIVE_INPUT",
            "BRAUTODRIVE_POINTER",
            "BRAUTODRIVE_TARGET_WINDOW",
            "BRAUTODRIVE_AUTO_FOCUS",
            "BRAUTODRIVE_RESTORE_FOCUS",
            "BRAUTODRIVE_FOCUS_SETTLE_MS",
            "BRAUTODRIVE_RESTORE_DELAY_MS",
            "BRAUTODRIVE_OCR_BACKEND",
            "BRAUTODRIVE_OCR_WORKERS",
        )
        saved_env = {k: os.environ.get(k) for k in env_keys}
        try:
            s.apply_runtime_env()
            self.assertEqual(os.environ.get("BRAUTODRIVE_CAPTURE"), "roblox")
            self.assertEqual(os.environ.get("BRAUTODRIVE_INPUT"), "postmessage")
            self.assertEqual(os.environ.get("BRAUTODRIVE_POINTER"), "win32")
            self.assertEqual(os.environ.get("BRAUTODRIVE_TARGET_WINDOW"), "RobloxPlayerBeta")
            self.assertEqual(os.environ.get("BRAUTODRIVE_AUTO_FOCUS"), "0")
            self.assertEqual(os.environ.get("BRAUTODRIVE_RESTORE_FOCUS"), "0")
            self.assertEqual(os.environ.get("BRAUTODRIVE_FOCUS_SETTLE_MS"), "80")
            self.assertEqual(os.environ.get("BRAUTODRIVE_RESTORE_DELAY_MS"), "60")
            self.assertEqual(os.environ.get("BRAUTODRIVE_OCR_BACKEND"), "pytesseract")
            self.assertEqual(os.environ.get("BRAUTODRIVE_OCR_WORKERS"), "4")

            AppSettings().apply_runtime_env()
            self.assertNotIn("BRAUTODRIVE_CAPTURE", os.environ)
            self.assertNotIn("BRAUTODRIVE_INPUT", os.environ)
            self.assertNotIn("BRAUTODRIVE_POINTER", os.environ)
            self.assertNotIn("BRAUTODRIVE_TARGET_WINDOW", os.environ)
            self.assertEqual(os.environ.get("BRAUTODRIVE_AUTO_FOCUS"), "1")
            self.assertEqual(os.environ.get("BRAUTODRIVE_RESTORE_FOCUS"), "1")
            self.assertNotIn("BRAUTODRIVE_OCR_BACKEND", os.environ)
        finally:
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_every_setting_field_is_exposed_in_settings_dialog(self) -> None:
        from dataclasses import fields
        import inspect
        from brautodrive.settings import GoA4Settings, SPECS_BY_KEY
        from brautodrive.ui import BRMonitorApp

        src = inspect.getsource(BRMonitorApp._open_settings_dialog)
        for f in fields(AppSettings):
            if f.name == "goa4" or f.name in SPECS_BY_KEY:
                continue
            self.assertIn(
                f'"{f.name}"',
                src,
                f"AppSettings.{f.name} is missing from BRMonitorApp._open_settings_dialog",
            )
        for f in fields(GoA4Settings):
            self.assertIn(
                f'"{f.name}"',
                src,
                f"GoA4Settings.{f.name} is missing from BRMonitorApp._open_settings_dialog",
            )


if __name__ == "__main__":
    unittest.main()
