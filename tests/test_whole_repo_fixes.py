"""Regression tests for the whole-repo review fixes and headless HUD pipeline."""

from __future__ import annotations

import math
import os
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image

from brautodrive.ato import (
    ATOController,
    ATOParams,
    BrakeCurveRecorder,
    TractionCurveRecorder,
    resolve_stop_mark_control,
)
from brautodrive.controls import press_t3
from brautodrive.goa4_vision import detect_consist_stats
from brautodrive.hud_pipeline import (
    HudLoopState,
    default_live_flags,
    filter_speed_reading,
    is_hud_occluded,
    update_distance_state,
)
from brautodrive.input_backend import (
    KWinWindowFocuser,
    Win32PostMessageKeySender,
    Win32SendInputKeySender,
    Win32WindowFocuser,
    XdotoolKeySender,
)
from brautodrive.ocr import count_dots, has_bright
from brautodrive.pointer_backend import Win32PointerSender, XdotoolPointerSender
from brautodrive.power_mode import ElectrificationMap, PowerModeController
from brautodrive.profiles import TrainProfile
from brautodrive.throttle import AdvancedThrottleController


class _DummySender:
    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    def target_window(self):
        from contextlib import nullcontext

        return nullcontext()

    def key_down(self, key: str) -> None:
        self.events.append(("down", key))

    def key_up(self, key: str) -> None:
        self.events.append(("up", key))

    def press_key(self, key: str, hold: float = 0.06) -> None:
        self.events.append(("press", key))


class TestWholeRepoFixes(unittest.TestCase):
    def test_press_t3_accepts_positional_stop_ev_and_taps_3_times(self) -> None:
        stop = threading.Event()
        taps: list[str] = []
        with patch("brautodrive.controls.press_key", side_effect=lambda k, *a, **kw: taps.append(k)), patch(
            "brautodrive.controls.get_key_sender", return_value=_DummySender()
        ):
            press_t3(stop, interval=0.0, delay=0.0)
        self.assertEqual(taps, ["t", "t", "t"])

    def test_resolve_stop_mark_control_ignores_distant_starter_signal_when_at_plat(self) -> None:
        # Distant colour-light signal (350 m) beyond platform with stop_mark=False must NOT
        # become stop_dist_m (so in-platform creep decay still runs).
        stop_m, force_stop, _ = resolve_stop_mark_control(
            stop_mark=False,
            dist_mi=350.0 / 1609.344,
            at_plat=True,
            now=10.0,
            spd_mph=18.0,
            last_stop_mark_m=None,
            last_stop_mark_t=0.0,
            nodist_since=0.0,
        )
        self.assertIsNone(stop_m)
        self.assertFalse(force_stop)

    def test_apply_emergency_brake_persists_unwound_power_pos_on_cancel(self) -> None:
        sender = _DummySender()
        prof = TrainProfile(
            id="test_comb",
            name="Test Combined",
            control_mode="combined",
            notched_power=True,
            power_notches=4,
            power_delay_ms=10,
            notched_brakes=True,
            brake_notches=3,
            brake_delay_ms=10,
        )
        ctrl = AdvancedThrottleController(prof, sender=sender)
        ctrl.reset_state(power_pos=1.0, brake_pos=0.0)
        stop = threading.Event()

        def _press_and_cancel(key: str, hold: float = 0.06) -> None:
            sender.events.append(("press", key))
            if len(sender.events) >= 4:
                stop.set()

        sender.press_key = _press_and_cancel  # type: ignore[method-assign]
        res = ctrl.apply_emergency_brake(True, stop_ev=stop)
        self.assertFalse(res)
        self.assertAlmostEqual(ctrl.power_pos, 0.0, places=3)

    def test_throttle_hold_and_two_segment_respect_stop_ev(self) -> None:
        sender = _DummySender()
        prof = TrainProfile(
            id="test_cont",
            name="Test Continuous",
            control_mode="combined",
            notched_power=False,
            notched_brakes=False,
            power_full_range_ms=500,
            brake_full_range_ms=500,
        )
        ctrl = AdvancedThrottleController(prof, sender=sender)
        stop = threading.Event()
        stop.set()
        self.assertEqual(ctrl._hold("w", 0.5, stop), 0.0)
        self.assertEqual(sender.events, [])

        # Two-segment transition interrupted during 1st segment must skip 2nd segment
        ctrl.reset_state(power_pos=1.0, brake_pos=0.0)
        stop2 = threading.Event()

        def _down_and_stop(key: str) -> None:
            sender.events.append(("down", key))
            stop2.set()

        sender.key_down = _down_and_stop  # type: ignore[method-assign]
        ctrl.apply_target_position(-0.8, stop_ev=stop2)
        # Only power-down segment ran; brake_pos must still be 0.0
        self.assertEqual(ctrl.brake_pos, 0.0)

    def test_export_tract_curve_does_not_overwrite_ohle_with_diesel(self) -> None:
        prof = TrainProfile(
            id="class_800",
            name="Class 180/80X",
            control_mode="combined",
            tract_curve={"low": {"a_max": 0.95, "samples": 10}},
        )
        ctrl = AdvancedThrottleController(prof, sender=_DummySender())
        ctrl.set_power_mode("diesel")
        # Record a much weaker diesel traction curve
        ctrl.ato.tract_curve.load_dict({"low": {"a_max": 0.45, "samples": 10}})
        exported = ctrl.export_tract_curve()
        self.assertIsNotNone(exported)
        self.assertAlmostEqual(exported["low"]["a_max"], 0.95, places=3)

    def test_ato_standstill_in_eb_holds_and_on_brake_curve_never_tracts(self) -> None:
        ato = ATOController(ATOParams(kd=2.0))
        dec = ato.step(now_speed_mph=0.0, target_speed_mph=60.0, now_t=1.0, in_eb=True)
        self.assertFalse(dec.emergency_brake)
        self.assertEqual(dec.regime, "hold")
        self.assertLessEqual(dec.handle, 0.0)

        # On a braking curve with strong negative acceleration (a_hat < 0), -kd*a_hat > 0
        # must NOT leak positive traction.
        ato2 = ATOController(ATOParams(kd=3.0))
        ato2.step(now_speed_mph=40.0, target_speed_mph=60.0, now_t=1.0, stop_dist_m=150.0, stop_mark=True)
        dec2 = ato2.step(now_speed_mph=28.0, target_speed_mph=60.0, now_t=2.0, stop_dist_m=130.0, stop_mark=True)
        self.assertLessEqual(dec2.handle, 0.0)

    def test_curve_load_dict_rejects_non_finite_values(self) -> None:
        bc = BrakeCurveRecorder()
        bc.load_dict({"low": {"a_max": float("inf"), "samples": float("inf")}})
        self.assertEqual(bc.to_dict(), {})

        tc = TractionCurveRecorder()
        tc.load_dict({"mid": {"a_max": float("nan"), "samples": 5}})
        self.assertEqual(tc.to_dict(), {})

    def test_power_mode_edge_cases(self) -> None:
        emap = ElectrificationMap({"cuffley": "ohle", "leaton": "boundary", "meryon": "none"})

        # 1. to_offwire_lower_pan aborts when confirmed back under OHLE
        pm = PowerModeController({"ohle", "diesel"}, elec_map=emap)
        pm.pan_up = True
        pm.engine_on = True
        pm._phase = "to_offwire_lower_pan"
        act = pm.step(
            now=10.0,
            current_station="Cuffley",
            then_station="Leaton",
            dist_mi=0.20,
            at_plat=False,
            speed_mph=40.0,
        )
        # Must NOT lower pantograph under OHLE
        self.assertTrue(act is None or act.flag != "lower_pantograph")

        # 2. Layer-3 backup start works when pan_up is False and no backup is on
        pm2 = PowerModeController({"ohle", "diesel"}, elec_map=emap)
        pm2.pan_up = False
        pm2.engine_on = False
        act2 = pm2.step(now=20.0, speed_mph=10.0, no_power_now=True)
        self.assertIsNotNone(act2)
        self.assertEqual(act2.flag, "start_engines")

        # 3. Tri-mode to_ohle_stop_backup stays active until BOTH engine and battery are off
        pm3 = PowerModeController({"ohle", "diesel", "battery"}, elec_map=emap)
        pm3.pan_up = True
        pm3.engine_on = True
        pm3.battery_on = True
        pm3._phase = "to_ohle_stop_backup"
        pm3.on_hold_completed("stop_engines", now=30.0)
        self.assertEqual(pm3._phase, "to_ohle_stop_backup")
        pm3.on_hold_completed("disable_battery", now=35.0)
        self.assertEqual(pm3._phase, "idle")

    def test_focuser_depth_resets_on_exception(self) -> None:
        kwin = KWinWindowFocuser()
        with patch.object(kwin, "is_available", return_value=True), patch.object(
            kwin, "_focus_target_and_capture_prev", side_effect=RuntimeError("dbus boom")
        ):
            with self.assertRaises(RuntimeError):
                with kwin.focused():
                    pass
        self.assertEqual(kwin._depth, 0)

        fake_u32 = MagicMock()
        fake_u32.IsWindow.return_value = True
        fake_u32.IsWindowVisible.return_value = True
        fake_u32.GetForegroundWindow.side_effect = RuntimeError("win32 boom")
        w32 = Win32WindowFocuser(user32=fake_u32, kernel32=MagicMock(), window_finder=lambda: 1234)
        with self.assertRaises(RuntimeError):
            with w32.focused():
                pass
        self.assertEqual(w32._depth, 0)

    def test_senders_block_post_close_calls_and_release_held(self) -> None:
        fake_u32 = MagicMock()
        fake_u32.MapVirtualKeyW.return_value = 0x11
        fake_u32.SendInput.return_value = 1
        ks = Win32SendInputKeySender(user32=fake_u32, auto_focus=False)
        ks.key_down("w")
        ks.close()
        calls_after_close = fake_u32.SendInput.call_count
        self.assertEqual(calls_after_close, 2)  # down + close's up
        ks.key_down("w")
        self.assertEqual(fake_u32.SendInput.call_count, calls_after_close)

        fake_u32_pm = MagicMock()
        fake_u32_pm.MapVirtualKeyW.return_value = 0x11
        fake_u32_pm.IsWindow.return_value = True
        fake_u32_pm.IsWindowVisible.return_value = True
        pms = Win32PostMessageKeySender(user32=fake_u32_pm, window_finder=lambda: 99, spoof_activate=False)
        pms.key_down("w")
        pms.close()
        pm_calls = fake_u32_pm.PostMessageW.call_count
        self.assertEqual(pm_calls, 2)
        pms.key_down("w")
        self.assertEqual(fake_u32_pm.PostMessageW.call_count, pm_calls)

        with patch("brautodrive.input_backend.subprocess.run") as mock_run:
            xks = XdotoolKeySender(display=":99")
            xks.key_down("w")
            xks.close()
            cnt = mock_run.call_count
            self.assertEqual(cnt, 2)
            xks.key_down("w")
            self.assertEqual(mock_run.call_count, cnt)

        fake_u32_ptr = MagicMock()
        fake_u32_ptr.GetSystemMetrics.return_value = 1920
        fake_u32_ptr.SendInput.return_value = 1
        wptr = Win32PointerSender(user32=fake_u32_ptr, auto_focus=False)
        wptr.close()
        self.assertFalse(wptr.move(100, 100, (1920, 1080)))
        self.assertEqual(fake_u32_ptr.SendInput.call_count, 0)

        with patch("brautodrive.pointer_backend.subprocess.run") as mock_prun:
            xptr = XdotoolPointerSender(display=":99", target_size_provider=lambda: (1920, 1080))
            xptr.close()
            self.assertFalse(xptr.move(100, 100, (1920, 1080)))
            self.assertEqual(mock_prun.call_count, 0)

    def test_ocr_none_guards_and_consist_panel_precheck(self) -> None:
        self.assertFalse(has_bright(None))
        self.assertEqual(count_dots(None), (0, 0, 0, 0))
        bright_sky = Image.new("RGB", (1000, 600), (200, 220, 245))
        with patch("brautodrive.goa4_vision._ocr_crop") as mock_ocr:
            self.assertIsNone(detect_consist_stats(bright_sky))
            mock_ocr.assert_not_called()

    def test_hud_pipeline_speed_distance_occlusion_and_reset(self) -> None:
        # Speed jump / truncation filter
        v1, c1, s1 = filter_speed_reading(4, 41, None, 0)
        self.assertIsNone(v1)
        self.assertEqual(c1, 4)
        self.assertEqual(s1, 1)
        # 3 more confirmations accept it
        v2, c2, s2 = filter_speed_reading(4, 41, c1, s1)
        v3, c3, s3 = filter_speed_reading(4, 41, c2, s2)
        v4, c4, s4 = filter_speed_reading(4, 41, c3, s3)
        self.assertIsNone(v2)
        self.assertIsNone(v3)
        self.assertEqual(v4, 4)
        self.assertIsNone(c4)
        self.assertEqual(s4, 0)

        # Distance teleport guard rejects single-frame 19m -> 1m glitch
        st = HudLoopState()
        d1, _ = update_distance_state(
            st,
            now=10.0,
            dist_read="in 19 m",
            p_mi=19.0 / 1609.344,
            p_unit="m",
            p_m=19.0,
            spd=10,
            has_red_sig=False,
            at_plat=True,
            stop_mark=True,
            creep_active=False,
        )
        self.assertAlmostEqual(d1 * 1609.344, 19.0, places=2)
        d2, _ = update_distance_state(
            st,
            now=10.2,
            dist_read="in 1 m",
            p_mi=1.0 / 1609.344,
            p_unit="m",
            p_m=1.0,
            spd=10,
            has_red_sig=False,
            at_plat=True,
            stop_mark=True,
            creep_active=False,
        )
        self.assertAlmostEqual(d2 * 1609.344, 19.0, places=2)

        # Reset clears all loop HUD state
        st.reset()
        self.assertIsNone(st.last_dist_mi)
        self.assertEqual(st.last_dots, (0, 0, 0, 0))
        self.assertFalse(st.last_stop_mark)
        self.assertEqual(default_live_flags()["at_plat"], False)

        # HUD occlusion check
        self.assertTrue(
            is_hud_occluded(has_gauge_box=True, live_gauge_ok=False, probe_spd=None, probe_lim=None)
        )
        self.assertFalse(
            is_hud_occluded(has_gauge_box=True, live_gauge_ok=False, probe_spd=45, probe_lim=None)
        )
        self.assertFalse(
            is_hud_occluded(has_gauge_box=True, live_gauge_ok=True, probe_spd=None, probe_lim=None)
        )

    def test_app_help_runs_without_tkinter(self) -> None:
        res = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; sys.modules['tkinter'] = None; "
                "from brautodrive.app import main; main(['--help'])",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("BRautodrive", res.stdout)


if __name__ == "__main__":
    unittest.main()
