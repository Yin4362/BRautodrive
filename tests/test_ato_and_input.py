"""Tests for physics-based ATO control math, throttle batching, and evdev input."""

from __future__ import annotations

from contextlib import contextmanager
import glob
import math
import subprocess
import sys
import unittest

from brautodrive.ato import (
    ATOController,
    ATOParams,
    BrakeCurveRecorder,
    MPH_TO_MPS,
    MPS_TO_MPH,
    braking_envelope,
    davis_decel,
    flare_distance,
    flare_speed,
    speed_reduction_envelope_mph,
)
from brautodrive.input_backend import KeySender
from brautodrive.profiles import TrainProfile
from brautodrive.throttle import AdvancedThrottleController


class RecordingKeySender(KeySender):
    name = "recording"

    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []
        self.focus_entries = 0
        self.focus_exits = 0
        self._depth = 0

    @contextmanager
    def target_window(self):
        self._depth += 1
        if self._depth == 1:
            self.focus_entries += 1
        try:
            yield
        finally:
            self._depth -= 1
            if self._depth == 0:
                self.focus_exits += 1

    def key_down(self, key: str) -> None:
        self.events.append(("down", key))

    def key_up(self, key: str) -> None:
        self.events.append(("up", key))


class TestATOPhysics(unittest.TestCase):
    def test_davis_resistance_monotonic_and_realistic(self) -> None:
        p = ATOParams()
        r0 = davis_decel(0.0, p)
        r50 = davis_decel(50.0 * MPH_TO_MPS, p)
        r100 = davis_decel(100.0 * MPH_TO_MPS, p)
        self.assertGreater(r0, 0.0)
        self.assertLess(r0, r50)
        self.assertLess(r50, r100)
        # Typical UK EMU aerodynamic + rolling drag at 100 mph is ~0.06-0.12 m/s^2
        self.assertTrue(0.05 <= r100 <= 0.14, f"Unexpected 100mph drag: {r100}")

    def test_braking_envelope_c1_continuity_at_flare(self) -> None:
        p = ATOParams(t_delay=0.0, stop_margin_m=0.0)
        s_fl = flare_distance(p.a_service, p.j_max)
        v_fl = flare_speed(p.a_service, p.j_max)
        eps = 1e-4

        v_lo, a_lo, fl_lo = braking_envelope(s_fl - eps, 0.0, p, stop_margin_m=0.0)
        v_hi, a_hi, fl_hi = braking_envelope(s_fl + eps, 0.0, p, stop_margin_m=0.0)

        self.assertTrue(fl_lo)
        self.assertFalse(fl_hi)
        self.assertAlmostEqual(v_lo, v_fl, places=3)
        self.assertAlmostEqual(v_hi, v_fl, places=3)
        self.assertAlmostEqual(a_lo, -p.a_service, places=3)
        self.assertAlmostEqual(a_hi, -p.a_service, places=3)

        # Past stop margin -> 0 target speed and full brake feedforward
        v_zero, a_zero, fl_zero = braking_envelope(5.0, 10.0, ATOParams())
        self.assertEqual(v_zero, 0.0)
        self.assertEqual(a_zero, -ATOParams().a_max_brake)
        self.assertTrue(fl_zero)

    def _simulate_run(
        self,
        init_mph: float,
        limit_mph: float,
        duration_s: float,
        stop_dist_m: float | None = None,
        red_dist_m: float | None = None,
        dt_ctrl: float = 0.45,
        dt_sim: float = 0.05,
        actuator_tau: float = 0.45,
    ) -> dict:
        """Simulate a realistic EMU with Davis drag, actuator lag, and 1-mph OCR quantization."""
        p = ATOParams()
        ato = ATOController(p)
        v = init_mph * MPH_TO_MPS
        s_rem = stop_dist_m if stop_dist_m is not None else red_dist_m
        u_cmd = 0.0
        u_act = 0.0
        t = 0.0
        next_ctrl = 0.0
        max_v_mph = init_mph
        regimes: set[str] = set()

        while t < duration_s:
            if t >= next_ctrl - 1e-9:
                ocr_mph = int(round(v * MPS_TO_MPH))
                dec = ato.step(
                    now_speed_mph=ocr_mph,
                    target_speed_mph=limit_mph,
                    now_t=t,
                    stop_dist_m=s_rem if stop_dist_m is not None else None,
                    red_dist_m=s_rem if red_dist_m is not None else None,
                )
                u_cmd = dec.handle
                regimes.add(dec.regime)
                next_ctrl += dt_ctrl

            # First-order actuator lag
            u_act += (u_cmd - u_act) * min(1.0, dt_sim / actuator_tau)
            drag = davis_decel(v, p)
            if u_act >= 0.0:
                a = u_act * p.a_max_tract - drag
            else:
                a = u_act * p.a_max_brake - drag

            v = max(0.0, v + a * dt_sim)
            if s_rem is not None:
                s_rem -= v * dt_sim
            max_v_mph = max(max_v_mph, v * MPS_TO_MPH)
            t += dt_sim

        return {
            "final_mph": v * MPS_TO_MPH,
            "max_mph": max_v_mph,
            "s_rem": s_rem,
            "regimes": regimes,
        }

    def test_accel_and_cruise_speed_holding_no_overshoot(self) -> None:
        res = self._simulate_run(init_mph=0.0, limit_mph=75.0, duration_s=90.0)
        # Rides the +3.5 mph grace margin without exceeding the +5 mph overspeed limit
        self.assertLessEqual(res["max_mph"], 80.0, f"Oversped grace margin: {res}")
        self.assertTrue(73.0 <= res["final_mph"] <= 79.5, f"Failed to hold cruise speed: {res}")
        self.assertIn("tract", res["regimes"])
        self.assertIn("coast", res["regimes"])

    def test_coast_hysteresis_prevents_chatter(self) -> None:
        ato = ATOController()
        # Power up past 98 -> 103 (below 103.5 upper trigger): stays in power
        for idx, spd in enumerate((98, 100, 102, 103), start=1):
            dec = ato.step(now_speed_mph=spd, target_speed_mph=100, now_t=float(idx))
            self.assertGreater(dec.handle, 0.0, f"Should keep powering at {spd} mph: {dec}")
        # Reach 104 (>= 103.5): latches into coast
        dec_top = ato.step(now_speed_mph=104, target_speed_mph=100, now_t=5.0)
        self.assertEqual(dec_top.handle, 0.0)
        self.assertEqual(dec_top.regime, "coast")
        # Bleeds down 103 -> 100 -> 99: STAYS in coast (no 1-mph chatter!)
        for idx, spd in enumerate((103, 101, 100, 99), start=6):
            dec = ato.step(now_speed_mph=spd, target_speed_mph=100, now_t=float(idx))
            self.assertEqual(dec.handle, 0.0, f"Should stay coasting at {spd} mph: {dec}")
            self.assertEqual(dec.regime, "coast")
        # Drops below 99.0 (103.5 - 4.5) -> 98: smoothly re-engages power
        dec_re = ato.step(now_speed_mph=98, target_speed_mph=100, now_t=10.0)
        self.assertGreater(dec_re.handle, 0.0, f"Should re-engage power at 98 mph: {dec_re}")

    def test_precision_station_stop_from_90mph(self) -> None:
        res = self._simulate_run(init_mph=90.0, limit_mph=90.0, duration_s=110.0, stop_dist_m=1800.0)
        self.assertLessEqual(res["final_mph"], 0.5, f"Train did not stop: {res}")
        self.assertIsNotNone(res["s_rem"])
        # Must stop before EOA (s_rem >= 0) and reasonably close to the 10m stop margin
        self.assertGreaterEqual(res["s_rem"], 0.0, f"Overshot platform stop point: {res}")
        self.assertLessEqual(res["s_rem"], 45.0, f"Stopped too far short of platform: {res}")
        self.assertIn("brake", res["regimes"])
        self.assertIn("flare", res["regimes"])

    def test_red_signal_stop_from_60mph(self) -> None:
        res = self._simulate_run(init_mph=60.0, limit_mph=60.0, duration_s=90.0, red_dist_m=700.0)
        self.assertLessEqual(res["final_mph"], 0.5, f"Train did not stop for red: {res}")
        self.assertGreaterEqual(res["s_rem"], 0.0, f"Passed red signal (SPAD!): {res}")
        self.assertLessEqual(res["s_rem"], 55.0, f"Stopped too far before red signal: {res}")

    def test_speed_reduction_90_to_45(self) -> None:
        res = self._simulate_run(init_mph=90.0, limit_mph=45.0, duration_s=60.0)
        self.assertTrue(41.5 <= res["final_mph"] <= 50.0, f"Did not settle near 45 mph: {res}")
        self.assertIn("brake", res["regimes"])
        self.assertIn("coast", res["regimes"])

    def test_small_overspeed_within_5mph_coasts_without_braking(self) -> None:
        ato = ATOController()
        # Overspeed between cruise grace (78.5) and +5 mph tolerance (80) -> coast, no brake
        for idx, spd in enumerate((79, 80), start=1):
            dec = ato.step(now_speed_mph=spd, target_speed_mph=75, now_t=float(idx))
            self.assertEqual(dec.handle, 0.0, f"Should coast at {spd} mph (limit 75): {dec}")
            self.assertEqual(dec.regime, "coast")
        # Once latched in coast, stays coasting even as speed drops to 76..78
        for idx, spd in enumerate((78, 76), start=3):
            dec = ato.step(now_speed_mph=spd, target_speed_mph=75, now_t=float(idx))
            self.assertEqual(dec.handle, 0.0, f"Should stay coasting at {spd} mph: {dec}")
            self.assertEqual(dec.regime, "coast")
        # Overspeed > 5 mph above target (81 vs 75) -> apply brakes
        dec_over = ato.step(now_speed_mph=81, target_speed_mph=75, now_t=5.0)
        self.assertLess(dec_over.handle, 0.0, f"Should brake at 81 mph (limit 75): {dec_over}")
        self.assertEqual(dec_over.regime, "brake")
        # Active stopping curve (red signal / stop mark) still brakes normally
        dec_stop = ato.step(now_speed_mph=20, target_speed_mph=25, now_t=6.0, stop_dist_m=30.0, stop_mark=True)
        self.assertLess(dec_stop.handle, 0.0)

    def test_brake_curve_recorder_learns_and_serializes(self) -> None:
        rec = BrakeCurveRecorder()
        # Brief brake application (< 0.8s) must not record yet
        self.assertIsNone(rec.observe(60.0, -0.60, 0.05, -0.80, now_t=1.0))
        self.assertIsNone(rec.observe(58.0, -0.60, 0.05, -0.80, now_t=1.5))
        # Sustained braking (>= 0.8s) records net decel: (0.60 - 0.05) / 0.80 = 0.6875 m/s^2
        for i in range(6):
            est = rec.observe(55.0 - i, -0.60, 0.05, -0.80, now_t=2.0 + i * 0.5)
            self.assertIsNotNone(est)
        self.assertAlmostEqual(rec.effective_max_brake(50.0, default=1.05), 0.6875, places=3)
        self.assertLess(rec.effective_service_decel(50.0, 0.72, 1.05), 0.55)

        # Round-trip serialization into TrainProfile
        saved = rec.to_dict()
        rec2 = BrakeCurveRecorder(saved)
        self.assertAlmostEqual(rec2.effective_max_brake(50.0, default=1.05), 0.6875, places=3)
        prof = TrainProfile(id="test_curve", name="Test Curve", brake_curve=saved)
        prof2 = TrainProfile.from_dict(prof.to_dict())
        self.assertEqual(prof2.brake_curve, saved)

    def test_distant_yellow_signal_does_not_brake_prematurely(self) -> None:
        # Single yellow (45 mph) 1.5 miles (2414m) away while cruising at 90 mph -> plenty of room
        v_far_y = speed_reduction_envelope_mph(2414.0, 45.0, 90.0, a_decel=0.55)
        self.assertGreater(v_far_y, 100.0)
        # Double yellow (60 mph) 1.0 mile (1609m) away at 90 mph -> keep cruising
        v_far_yy = speed_reduction_envelope_mph(1609.0, 60.0, 90.0, a_decel=0.55)
        self.assertGreater(v_far_yy, 95.0)
        # Single yellow 0.25 miles (402m) away at 70 mph -> must start slowing below 70 toward 45
        v_near_y = speed_reduction_envelope_mph(402.0, 45.0, 70.0, a_decel=0.55)
        self.assertLess(v_near_y, 70.0)
        self.assertGreaterEqual(v_near_y, 45.0)

    def test_platform_start_enters_at_approach_speed_then_stops_at_stop_mark(self) -> None:
        # Phase 1: 50m before platform start (stop mark not yet visible) -> should enter platform ~25 mph, NOT stop at 0
        ato = ATOController()
        dec_entry = ato.step(
            now_speed_mph=22,
            target_speed_mph=75,
            now_t=1.0,
            plat_start_dist_m=50.0,
            stop_dist_m=None,
        )
        self.assertIsNotNone(dec_entry.v_ref_mph)
        self.assertGreaterEqual(dec_entry.v_ref_mph, 24.0)
        self.assertGreaterEqual(dec_entry.handle, 0.0)

        # Phase 2: Stop mark visible at 0.15 mi (241m) -> stops tightly near stop mark (within 8m)
        p = ATOParams()
        ato2 = ATOController(p)
        v = 35.0 * MPH_TO_MPS
        s = 241.0
        u_cmd = u_act = 0.0
        t = next_ctrl = 0.0
        while t < 90.0:
            if t >= next_ctrl - 1e-9:
                dec = ato2.step(int(round(v * MPS_TO_MPH)), 50, t, stop_dist_m=s, stop_mark=True)
                u_cmd = dec.handle
                next_ctrl += 0.45
            u_act += (u_cmd - u_act) * min(1.0, 0.05 / 0.45)
            drag = davis_decel(v, p)
            a = (u_act * p.a_max_tract if u_act >= 0 else u_act * p.a_max_brake) - drag
            v = max(0.0, v + a * 0.05)
            s -= v * 0.05
            t += 0.05
            if v < 0.05 and t > 5.0:
                break
        self.assertLessEqual(v * MPS_TO_MPH, 0.5)
        self.assertGreaterEqual(s, 0.0, f"Overshot stop mark: {s}")
        self.assertLessEqual(s, 8.0, f"Stopped too far from stop mark: {s}")

    def test_virtual_platform_stop_reports_distance_and_brakes_on_curve(self) -> None:
        ato = ATOController(ATOParams(train_length_m=100.0, plat_clear_margin_m=5.0))
        first = ato.step(20.0, 75.0, 1.0, at_plat=True)
        second = ato.step(20.0, 75.0, 2.0, at_plat=True)

        self.assertEqual(first.plat_dist_m, 0.0)
        self.assertAlmostEqual(first.virt_stop_m, 105.0)
        self.assertAlmostEqual(second.plat_dist_m, 8.9408, places=3)
        self.assertAlmostEqual(second.virt_stop_m, 96.0592, places=3)
        self.assertIsNotNone(second.v_env_mph)
        self.assertLess(second.v_env_mph, first.v_env_mph)

    def test_virtual_platform_stop_holds_at_end_and_disables_acceleration(self) -> None:
        ato = ATOController(ATOParams(train_length_m=20.0, plat_clear_margin_m=0.0))
        ato._plat_entered_t = 1.0
        ato._plat_dist_m = 20.0
        dec = ato.step(0.0, 75.0, 2.0, at_plat=True)
        self.assertEqual(dec.regime, "hold")
        self.assertLess(dec.handle, 0.0)
        self.assertEqual(dec.virt_stop_m, 0.0)

        near = ATOController(ATOParams(train_length_m=100.0, plat_clear_margin_m=0.0))
        near._plat_entered_t = 1.0
        near._plat_dist_m = 75.0
        dec_near = near.step(19.0, 75.0, 2.0, at_plat=True)
        self.assertAlmostEqual(dec_near.virt_stop_m, 21.177808, places=5)
        self.assertLessEqual(dec_near.handle, 0.0)

    def test_real_stop_mark_preempts_virtual_platform_stop(self) -> None:
        ato = ATOController(ATOParams(train_length_m=100.0))
        dec = ato.step(20.0, 75.0, 1.0, stop_dist_m=80.0, at_plat=True, stop_mark=True)
        self.assertIsNone(dec.virt_stop_m)
        self.assertEqual(dec.plat_dist_m, 0.0)
        self.assertIsNone(ato._plat_entered_t)

    def test_unknown_train_length_keeps_platform_creep(self) -> None:
        ato = ATOController()
        dec = ato.step(10.0, 75.0, 1.0, at_plat=True)
        self.assertIsNone(dec.virt_stop_m)
        self.assertEqual(dec.plat_dist_m, 0.0)
        self.assertAlmostEqual(dec.v_ref_mph, 20.0)


class TestThrottleFocusBatching(unittest.TestCase):
    def test_multi_notch_transition_batches_single_focus(self) -> None:
        prof = TrainProfile(
            id="test_800",
            name="Test 800",
            control_mode="combined",
            power_notches=4,
            brake_notches=4,
            notched_power=True,
            notched_brakes=True,
            power_delay_ms=1,
            brake_delay_ms=1,
        )
        sender = RecordingKeySender()
        ctrl = AdvancedThrottleController(prof, sender=sender)
        ctrl.reset_state(power_pos=1.0, brake_pos=0.0)

        moved = ctrl.apply_target_position(-0.75)
        self.assertTrue(moved)
        # Transition P4 -> OFF (4 taps) + OFF -> B3 (3 taps) must only enter target_window ONCE
        self.assertEqual(sender.focus_entries, 1)
        self.assertEqual(sender.focus_exits, 1)
        self.assertEqual(len([e for e in sender.events if e[0] == "down"]), 7)

    def test_two_handle_keys_sync_and_region_shift(self) -> None:
        from PIL import Image, ImageDraw
        from brautodrive.ocr import read_two_handle_brake_bar, read_two_handle_power_bar
        from brautodrive.profiles import load_region_profiles, load_train_profiles

        # Default two-handle keys: A applies brake, D releases brake
        prof = TrainProfile(
            id="test_321",
            name="Test 321",
            control_mode="two_handle",
            power_notches=4,
            brake_notches=3,
            notched_power=True,
            notched_brakes=True,
            power_delay_ms=1,
            brake_delay_ms=1,
        )
        self.assertEqual(prof.brake_apply_key, "a")
        self.assertEqual(prof.brake_release_key, "d")

        sender = RecordingKeySender()
        ctrl = AdvancedThrottleController(prof, sender=sender)
        ctrl.reset_state(power_pos=0.5, brake_pos=0.0)

        # P2 -> B2: release 2 power notches with S, then apply 2 brake notches with A
        self.assertTrue(ctrl.apply_target_position(-2 / 3))
        downs = [k for ev, k in sender.events if ev == "down"]
        self.assertEqual(downs, ["s", "s", "a", "a"])

        # B2 -> P1: release 2 brake notches with D, then apply 1 power notch with W
        sender.events.clear()
        self.assertTrue(ctrl.apply_target_position(0.25))
        downs2 = [k for ev, k in sender.events if ev == "down"]
        self.assertEqual(downs2, ["d", "d", "w"])

        # Independent two-handle gauge sync & formatting
        ctrl.sync_from_two_handle_gauges(0.25, 1 / 3)
        self.assertEqual(ctrl.format_handle(), "P1/4+B1/3")
        ctrl.sync_from_two_handle_gauges(0.0, 0.0)
        self.assertEqual(ctrl.format_handle(), "OFF")

        # Synthetic two-handle brake gauge (red handle + red 'E' label on left)
        def make_brake_img(cy: int) -> Image.Image:
            img = Image.new("RGB", (78, 115), (90, 92, 98))
            d = ImageDraw.Draw(img)
            d.rectangle((45, 8, 55, 108), fill=(20, 21, 22))
            # Red 'E' label on left side must NOT affect bar detection
            d.rectangle((26, 10, 34, 20), fill=(195, 40, 40))
            d.rectangle((18, cy - 6, 68, cy + 6), fill=(180, 30, 30))
            return img

        self.assertAlmostEqual(read_two_handle_brake_bar(make_brake_img(102), brake_notches=3), 0.0, delta=0.05)
        self.assertAlmostEqual(read_two_handle_brake_bar(make_brake_img(80), brake_notches=3), 1 / 3, delta=0.08)
        self.assertAlmostEqual(read_two_handle_brake_bar(make_brake_img(36), brake_notches=3), 1.0, delta=0.05)

        # Synthetic two-handle power gauge (grey handle over dark vertical track)
        def make_power_img(cy: int) -> Image.Image:
            img = Image.new("RGB", (78, 115), (90, 92, 98))
            d = ImageDraw.Draw(img)
            d.rectangle((46, 8, 56, 108), fill=(21, 22, 23))
            d.rectangle((18, cy - 6, 68, cy + 6), fill=(82, 82, 84))
            return img

        self.assertAlmostEqual(read_two_handle_power_bar(make_power_img(102)), 0.0, delta=0.05)
        self.assertAlmostEqual(read_two_handle_power_bar(make_power_img(58)), 0.5, delta=0.08)
        self.assertAlmostEqual(read_two_handle_power_bar(make_power_img(14)), 1.0, delta=0.05)

        # Region profile shift for two_handle mode leaves timetable intact and adds power_gauge
        rprofs, _ = load_region_profiles()
        rp = rprofs["sober_1080p_windowed"]
        self.assertEqual(rp.two_handle_hud_shift_x, -36)
        r_comb = rp.regions_for_control_mode("combined")
        r_two = rp.regions_for_control_mode("two_handle")
        self.assertEqual(r_two["now_speed"]["left"], r_comb["now_speed"]["left"] - 36)
        self.assertEqual(r_two["signal"]["left"], r_comb["signal"]["left"] - 36)
        self.assertEqual(r_two["depart"]["left"], r_comb["depart"]["left"])
        self.assertEqual(r_two["brake_gauge"]["left"], r_comb["throttle_gauge"]["left"] - 40)
        self.assertEqual(r_two["power_gauge"]["left"], r_two["brake_gauge"]["left"] + 91)

        # Built-in train profiles mark Class 321, Class 142/150/153, and Class 90 as two_handle
        tprofs, _ = load_train_profiles()
        by_id = {t.id: t for t in tprofs}
        self.assertEqual(by_id["class_321"].control_mode, "two_handle")
        self.assertEqual(by_id["class_153"].control_mode, "two_handle")
        self.assertEqual(by_id["class_90"].control_mode, "two_handle")
        self.assertEqual(by_id["class_800"].control_mode, "combined")


@unittest.skipUnless(sys.platform == "linux", "Linux uinput test")
class TestLinuxEvdevKeyboard(unittest.TestCase):
    def test_uinput_device_has_id_input_keyboard(self) -> None:
        from brautodrive.input_backend import EvdevKeySender

        try:
            sender = EvdevKeySender(auto_focus=False, init_settle_sec=0.4)
        except Exception as e:
            self.skipTest(f"/dev/uinput unavailable: {e}")

        try:
            matched_props = ""
            for p in sorted(glob.glob("/sys/class/input/event*/device/name")):
                with open(p, "r", encoding="utf-8") as f:
                    if "BRautodrive Virtual Keyboard" in f.read():
                        ev = p.split("/")[4]
                        out = subprocess.run(
                            ["udevadm", "info", "--query=property", f"--name=/dev/input/{ev}"],
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        matched_props = out.stdout
                        break
            self.assertIn("ID_INPUT_KEYBOARD=1", matched_props)
        finally:
            sender.close()

    def test_evdev_keymap_includes_power_keys(self) -> None:
        from unittest.mock import patch
        from evdev import ecodes
        from brautodrive.input_backend import EvdevKeySender

        with patch("evdev.UInput"):
            sender = EvdevKeySender(auto_focus=False, init_settle_sec=0.0)
        self.assertEqual(sender._keymap.get("o"), ecodes.KEY_O)
        self.assertEqual(sender._keymap.get("p"), ecodes.KEY_P)
        self.assertEqual(sender._keymap.get("9"), ecodes.KEY_9)


class TestOCRAndSignalDetection(unittest.TestCase):
    def test_count_dots_detects_sober_pastel_red_green_yellow(self) -> None:
        from PIL import Image, ImageDraw
        from brautodrive.ocr import count_dots

        # Red signal as rendered in British Railway (Sober): RGB(210, 97, 97)
        img_r = Image.new("RGB", (60, 60), (40, 42, 48))
        ImageDraw.Draw(img_r).ellipse((20, 20, 38, 38), fill=(210, 97, 97))
        self.assertEqual(count_dots(img_r, min_area=6), (0, 1, 0, 0))

        # Green signal: RGB(97, 210, 97)
        img_g = Image.new("RGB", (60, 60), (40, 42, 48))
        ImageDraw.Draw(img_g).ellipse((20, 20, 38, 38), fill=(97, 210, 97))
        self.assertEqual(count_dots(img_g, min_area=6), (0, 0, 0, 1))

        # Double yellow signal: RGB(217, 199, 98)
        img_yy = Image.new("RGB", (60, 80), (40, 42, 48))
        ImageDraw.Draw(img_yy).ellipse((20, 10, 38, 28), fill=(217, 199, 98))
        ImageDraw.Draw(img_yy).ellipse((20, 40, 38, 58), fill=(217, 199, 98))
        self.assertEqual(count_dots(img_yy, min_area=6), (2, 0, 0, 0))

    def test_parse_signal_distance_handles_glued_in_prefix(self) -> None:
        from brautodrive.ocr import parse_signal_distance

        mi, unit, _ = parse_signal_distance("in0.15mi")
        self.assertEqual(unit, "mi")
        self.assertAlmostEqual(mi, 0.15, places=4)

        mi2, unit2, _ = parse_signal_distance(".in0.18mi")
        self.assertEqual(unit2, "mi")
        self.assertAlmostEqual(mi2, 0.18, places=4)

        mi3, unit3, m3 = parse_signal_distance("in120m")
        self.assertEqual(unit3, "m")
        self.assertAlmostEqual(m3, 120.0, places=2)

    def test_parse_hm_and_expt_with_half_minute(self) -> None:
        from brautodrive.ocr import extract_expt_time, parse_hm_with_half

        self.assertEqual(parse_hm_with_half("11:05"), 11 * 3600 + 5 * 60)
        self.assertEqual(parse_hm_with_half("11:06 ½"), 11 * 3600 + 6 * 60 + 30)
        self.assertEqual(parse_hm_with_half("11:08 ¥2"), 11 * 3600 + 8 * 60 + 30)
        self.assertEqual(parse_hm_with_half("11:25 Ya"), 11 * 3600 + 25 * 60 + 30)
        self.assertEqual(extract_expt_time("Expt. 11:07"), 11 * 3600 + 7 * 60)
        self.assertEqual(extract_expt_time("Expt. 11:22 ¥2"), 11 * 3600 + 22 * 60 + 30)
        self.assertEqual(extract_expt_time("Expt. 11:26 %"), 11 * 3600 + 26 * 60 + 30)
        # Reject dropped leading digit (e.g. "1:22")
        self.assertIsNone(parse_hm_with_half("1:22"))

    def test_stop_mark_and_creep_forward_behavior(self) -> None:
        from PIL import Image, ImageDraw
        from brautodrive.ocr import has_stop_mark

        # Buffer stop icon: vivid red horizontal beam + white stripe (distinct from pastel red signal dot)
        img_buf = Image.new("RGB", (73, 70), (40, 42, 48))
        d = ImageDraw.Draw(img_buf)
        d.rectangle((6, 19, 68, 35), fill=(176, 0, 0))
        d.rectangle((6, 24, 68, 29), fill=(255, 255, 255))
        self.assertTrue(has_stop_mark(img_buf))

        # Class 80x purple car stop board with yellow/black border and white plaques
        img_purple = Image.new("RGB", (73, 70), (40, 42, 48))
        dp = ImageDraw.Draw(img_purple)
        dp.rectangle((22, 6, 50, 12), fill=(240, 240, 240))
        dp.rectangle((22, 14, 50, 40), fill=(155, 70, 165))
        dp.rectangle((22, 42, 50, 48), fill=(240, 240, 240))
        self.assertTrue(has_stop_mark(img_purple))

        # Standard white car stop sign (e.g. 'S' / '4') on pole
        img_white = Image.new("RGB", (73, 70), (40, 42, 48))
        dw = ImageDraw.Draw(img_white)
        dw.rectangle((22, 12, 50, 40), fill=(235, 235, 235))
        dw.rectangle((34, 40, 38, 68), fill=(130, 130, 135))
        self.assertTrue(has_stop_mark(img_white))

        # Blue car stop sign on pole
        img_blue = Image.new("RGB", (73, 70), (40, 42, 48))
        db = ImageDraw.Draw(img_blue)
        db.rectangle((22, 12, 50, 40), fill=(35, 95, 195))
        db.rectangle((34, 40, 38, 68), fill=(130, 130, 135))
        self.assertTrue(has_stop_mark(img_blue))

        # Pastel red, green, single-yellow, and double-yellow signals must NOT trigger stop mark
        img_red = Image.new("RGB", (73, 70), (40, 42, 48))
        ImageDraw.Draw(img_red).ellipse((26, 26, 46, 46), fill=(210, 97, 97))
        self.assertFalse(has_stop_mark(img_red))

        img_green = Image.new("RGB", (73, 70), (40, 42, 48))
        ImageDraw.Draw(img_green).ellipse((26, 26, 46, 46), fill=(97, 210, 97))
        self.assertFalse(has_stop_mark(img_green))

        img_yy = Image.new("RGB", (73, 70), (40, 42, 48))
        dyy = ImageDraw.Draw(img_yy)
        dyy.ellipse((28, 10, 44, 26), fill=(217, 199, 98))
        dyy.ellipse((28, 34, 44, 50), fill=(217, 199, 98))
        self.assertFalse(has_stop_mark(img_yy))

        # Creep forward gently applies traction when stopped and never creeps at a red signal
        ato = ATOController()
        dec_creep = ato.step(0, 45, 1.0, at_plat=True, no_accel=True, creep_forward=True)
        self.assertEqual(dec_creep.regime, "creep")
        self.assertGreater(dec_creep.handle, 0.0)

        dec_red = ato.step(0, 45, 2.0, red_dist_m=15.0, force_stop=True, creep_forward=True)
        self.assertEqual(dec_red.regime, "hold")
        self.assertLess(dec_red.handle, 0.0)

    def test_ocr_speed_digits_reads_red_and_yellow_limits_and_uk_time(self) -> None:
        from PIL import Image, ImageDraw, ImageFont
        from brautodrive.ocr import get_uk_time_hms, ocr_speed_digits, parse_sec

        try:
            font = ImageFont.truetype("/usr/share/fonts/TTF/DejaVuSans-Bold.ttf", 13)
        except Exception:
            font = ImageFont.load_default()

        # Red "15" speed limit with bright dial line above (previously dropped "1" -> "5" or "")
        img_red15 = Image.new("RGB", (44, 17), (40, 42, 48))
        dr = ImageDraw.Draw(img_red15)
        dr.line((0, 0, 43, 0), fill=(190, 190, 195))
        dr.text((13, 2), "15", fill=(205, 70, 70), font=font)
        val, _ = ocr_speed_digits(img_red15, inv=True, scale=4, border=16, multiples_of_5=True)
        self.assertEqual(val, 15)

        # Yellow "45" speed limit
        img_yel45 = Image.new("RGB", (44, 17), (40, 42, 48))
        ImageDraw.Draw(img_yel45).text((13, 2), "45", fill=(225, 200, 80), font=font)
        val_y, _ = ocr_speed_digits(img_yel45, inv=True, scale=4, border=16, multiples_of_5=True)
        self.assertEqual(val_y, 45)

        # Red "110" speed limit (must not drop leading '1' to '10')
        img_red110 = Image.new("RGB", (32, 16), (40, 42, 48))
        ImageDraw.Draw(img_red110).text((4, 2), "110", fill=(205, 70, 70), font=font)
        val_110, _ = ocr_speed_digits(img_red110, inv=True, scale=4, border=16, multiples_of_5=True)
        self.assertEqual(val_110, 110)

        # Digit-group counter distinguishes 1, 2, and 3 digit crops (guards against 110->10, 15->5)
        from brautodrive.ocr import count_digit_groups

        img_5 = Image.new("RGB", (32, 16), (40, 42, 48))
        ImageDraw.Draw(img_5).text((11, 2), "5", fill=(205, 70, 70), font=font)
        self.assertEqual(count_digit_groups(img_5), 1)
        self.assertEqual(count_digit_groups(img_yel45), 2)
        self.assertEqual(count_digit_groups(img_red110), 3)

        # Real-time British clock returns valid HH:MM:SS
        uk_hms = get_uk_time_hms()
        self.assertIsNotNone(uk_hms)
        self.assertIsNotNone(parse_sec(uk_hms, has_s=True))

    def test_speed_limit_debouncer_rejects_intermittent_glitches(self) -> None:
        from brautodrive.controls import SpeedLimitDebouncer

        deb = SpeedLimitDebouncer()
        # Initial read accepted immediately
        self.assertEqual(deb.update(110, False), (110, False))
        # Single-frame and 2-frame "110 -> 10" OCR glitch rejected
        self.assertEqual(deb.update(10, False), (110, False))
        self.assertEqual(deb.update(10, False), (110, False))
        # Recovery to 110 resets pending glitch
        self.assertEqual(deb.update(110, False), (110, False))
        self.assertEqual(deb.update(10, False), (110, False))
        # Normal change (110 -> 90) confirms on 2nd consecutive read
        self.assertEqual(deb.update(90, False), (110, False))
        self.assertEqual(deb.update(90, False), (90, False))
        # Genuine large drop (90 -> 15) confirms on 3rd consecutive read
        self.assertEqual(deb.update(15, False), (90, False))
        self.assertEqual(deb.update(15, False), (90, False))
        self.assertEqual(deb.update(15, False), (15, False))

    def test_stop_mark_detects_yellow_board_and_thin_white_border_board(self) -> None:
        from PIL import Image, ImageDraw, ImageFont
        from brautodrive.ocr import has_stop_mark

        try:
            font = ImageFont.truetype("/usr/share/fonts/TTF/DejaVuSans-Bold.ttf", 13)
        except Exception:
            font = ImageFont.load_default()

        # Yellow square car stop board with black numeral "4"
        img_y_board = Image.new("RGB", (73, 70), (40, 42, 48))
        dy = ImageDraw.Draw(img_y_board)
        dy.rectangle((22, 16, 50, 44), fill=(235, 205, 40), outline=(15, 15, 18), width=2)
        dy.text((31, 23), "4", fill=(15, 15, 18), font=font)
        self.assertTrue(has_stop_mark(img_y_board))

        # Black square with thin 1px white border and white "S" (standard UK car stop board)
        img_blk_s = Image.new("RGB", (73, 70), (40, 42, 48))
        db = ImageDraw.Draw(img_blk_s)
        db.rectangle((24, 18, 48, 42), fill=(15, 15, 18), outline=(225, 225, 225), width=1)
        db.text((31, 23), "S", fill=(225, 225, 225), font=font)
        self.assertTrue(has_stop_mark(img_blk_s))

        # Single yellow circular signal must still NOT trigger stop mark
        img_single_y = Image.new("RGB", (73, 70), (40, 42, 48))
        ImageDraw.Draw(img_single_y).ellipse((26, 26, 46, 46), fill=(217, 199, 98))
        self.assertFalse(has_stop_mark(img_single_y))

    def test_shunt_signal_separated_from_stop_mark(self) -> None:
        from PIL import Image, ImageDraw
        from brautodrive.ocr import count_dots, has_shunt_signal, has_stop_mark

        # Cleared UK Position Light Shunt Signal: 2 diagonal white circular lamps + unlit 3rd lamp + plate line
        img_shunt = Image.new("RGB", (69, 108), (44, 52, 70))
        d = ImageDraw.Draw(img_shunt)
        d.ellipse((15, 13, 34, 32), fill=(220, 220, 218), outline=(120, 120, 120), width=2)
        d.ellipse((45, 45, 64, 64), fill=(220, 220, 218), outline=(120, 120, 120), width=2)
        d.ellipse((5, 45, 24, 64), fill=(25, 28, 34), outline=(180, 180, 180), width=1)
        d.line((3, 81, 66, 81), fill=(215, 215, 215), width=1)

        for scale in (0.7, 1.0, 2.0):
            s_img = img_shunt if scale == 1.0 else img_shunt.resize(
                (int(img_shunt.width * scale), int(img_shunt.height * scale)),
                Image.Resampling.LANCZOS,
            )
            dots = count_dots(s_img, min_area=6)
            self.assertTrue(has_shunt_signal(s_img, dots=dots, min_area=6), f"Missed shunt at {scale}x")
            self.assertFalse(has_stop_mark(s_img, dots=dots), f"Misclassified shunt as stop_mark at {scale}x")

        # Red shunt signal (2 horizontal red dots) -> NOT cleared shunt, NOT stop_mark, red detected
        img_red_shunt = Image.new("RGB", (69, 108), (44, 52, 70))
        dr = ImageDraw.Draw(img_red_shunt)
        dr.ellipse((8, 45, 27, 64), fill=(210, 97, 97))
        dr.ellipse((42, 45, 61, 64), fill=(210, 97, 97))
        r_dots = count_dots(img_red_shunt, min_area=6)
        self.assertEqual(r_dots[1], 2)
        self.assertFalse(has_shunt_signal(img_red_shunt, dots=r_dots, min_area=6))
        self.assertFalse(has_stop_mark(img_red_shunt, dots=r_dots))

        # Standard white-bordered car stop board -> stop_mark=True, shunt=False
        img_blk_s = Image.new("RGB", (73, 70), (40, 42, 48))
        db = ImageDraw.Draw(img_blk_s)
        db.rectangle((24, 18, 48, 42), fill=(15, 15, 18), outline=(225, 225, 225), width=1)
        self.assertFalse(has_shunt_signal(img_blk_s, min_area=6))
        self.assertTrue(has_stop_mark(img_blk_s))

    def test_parse_signal_distance_short_range_units_and_ocr_slips(self) -> None:
        from PIL import Image, ImageDraw, ImageFont
        from brautodrive.ocr import ocr_dist_variants, parse_signal_distance

        # Yards and feet support
        mi_yd, unit_yd, m_yd = parse_signal_distance("25 yds")
        self.assertEqual(unit_yd, "m")
        self.assertAlmostEqual(m_yd, 25 * 0.9144, places=2)
        self.assertAlmostEqual(mi_yd, (25 * 0.9144) / 1609.344, places=4)

        _, unit_yd2, m_yd2 = parse_signal_distance("in 10 yd")
        self.assertEqual(unit_yd2, "m")
        self.assertAlmostEqual(m_yd2, 10 * 0.9144, places=2)

        # Leading-dot decimal miles and OCR slips ('ml' -> 'mi', 'rn' -> 'm')
        mi_dot, unit_dot, _ = parse_signal_distance(".05 mi")
        self.assertEqual(unit_dot, "mi")
        self.assertAlmostEqual(mi_dot, 0.05, places=4)

        mi_ml, unit_ml, _ = parse_signal_distance("0.02ml")
        self.assertEqual(unit_ml, "mi")
        self.assertAlmostEqual(mi_ml, 0.02, places=4)

        _, unit_rn, m_rn = parse_signal_distance("15rn")
        self.assertEqual(unit_rn, "m")
        self.assertAlmostEqual(m_rn, 15.0, places=2)

        # Bare integer without unit must NOT be misparsed as miles when allow_plain_meters=False
        self.assertEqual(parse_signal_distance("15", allow_plain_meters=False), (None, None, None))
        _, unit_pm, m_pm = parse_signal_distance("15", allow_plain_meters=True)
        self.assertEqual(unit_pm, "m")
        self.assertAlmostEqual(m_pm, 15.0, places=2)

        # OCR on "0 m" and "25 yds" in 73x20 dark box
        try:
            font = ImageFont.truetype("/usr/share/fonts/TTF/DejaVuSans-Bold.ttf", 12)
        except Exception:
            font = ImageFont.load_default()
        wl = "0123456789.inmlesydftOoYDMILES"
        for txt, exp_m in (("0 m", 0.0), ("5 m", 5.0), ("25 yds", 25 * 0.9144)):
            im = Image.new("RGB", (73, 20), (40, 42, 48))
            ImageDraw.Draw(im).text((8, 3), txt, fill=(235, 235, 240), font=font)
            raw = ocr_dist_variants(
                im,
                validator=lambda t: parse_signal_distance(t, allow_plain_meters=True)[0] is not None,
                whitelist=wl,
            )
            _, _, got_m = parse_signal_distance(raw, allow_plain_meters=True)
            self.assertIsNotNone(got_m, f"Failed to OCR/parse {txt!r} -> {raw!r}")
            self.assertAlmostEqual(got_m, exp_m, delta=1.5)

    def test_no_accel_never_commands_positive_handle_and_close_stop_mark_never_accelerates(self) -> None:
        from brautodrive.ato import resolve_stop_mark_control

        # High speed + no_accel=True must never return positive throttle (even with drag)
        ato = ATOController()
        dec = ato.step(now_speed_mph=90, target_speed_mph=100, now_t=1.0, no_accel=True)
        self.assertLessEqual(dec.handle, 0.0)

        # Scenario 1: Stop mark was at 12m 0.5s ago, train moving 6 mph, distance OCR drops out ->
        # must dead-reckon (~10.7m), block acceleration, and NOT accelerate to 15 mph!
        stop_dist_m, force_stop, eff_no_accel = resolve_stop_mark_control(
            stop_mark=True,
            dist_mi=None,
            at_plat=True,
            now=10.5,
            spd_mph=6.0,
            last_stop_mark_m=12.0,
            last_stop_mark_t=10.0,
            nodist_since=10.3,
        )
        self.assertIsNotNone(stop_dist_m)
        self.assertLess(stop_dist_m, 12.0)
        self.assertTrue(eff_no_accel)
        dec2 = ato.step(
            now_speed_mph=6,
            target_speed_mph=15,
            now_t=10.5,
            force_stop=force_stop,
            no_accel=eff_no_accel,
            stop_dist_m=stop_dist_m,
            at_plat=True,
            stop_mark=True,
        )
        self.assertLessEqual(dec2.handle, 0.0, f"Accelerated near stop board: {dec2}")

        # Scenario 2: Stop mark was at 8m 2.5s ago at 8 mph -> dead-reckoned distance <= 0 -> force_stop!
        stop_dist_m3, force_stop3, eff_no_accel3 = resolve_stop_mark_control(
            stop_mark=False,
            dist_mi=None,
            at_plat=True,
            now=12.5,
            spd_mph=8.0,
            last_stop_mark_m=8.0,
            last_stop_mark_t=10.0,
            nodist_since=0.0,
        )
        self.assertTrue(force_stop3)
        self.assertTrue(eff_no_accel3)

        # Scenario 3: Stop mark visible with unknown distance and no prior reading -> never accelerate!
        stop_dist_m4, force_stop4, eff_no_accel4 = resolve_stop_mark_control(
            stop_mark=True,
            dist_mi=None,
            at_plat=False,
            now=10.2,
            spd_mph=10.0,
            last_stop_mark_m=None,
            last_stop_mark_t=0.0,
            nodist_since=10.0,
        )
        self.assertIsNone(stop_dist_m4)
        self.assertTrue(eff_no_accel4)

    def test_ocr_red_15_with_glow_bridge_not_misread_as_5(self) -> None:
        from PIL import Image, ImageDraw, ImageFilter, ImageFont
        from brautodrive.ocr import count_digit_groups, ocr_speed_digits

        try:
            font = ImageFont.truetype("/usr/share/fonts/TTF/DejaVuSans-Bold.ttf", 12)
        except Exception:
            font = ImageFont.load_default()

        # Reproduce British Railway's soft anti-aliased red '15' speed limit on dark dial
        # where a faint glow bridge (~35% contrast) spans the 1px gap between '1' and '5'
        im = Image.new("RGB", (32, 16), (57, 56, 62))
        d = ImageDraw.Draw(im)
        d.text((8, 1), "15", fill=(199, 105, 105), font=font)
        # Add realistic 1-2px anti-alias glow bridge in the valley between '1' and '5'
        v_ch = im.convert("HSV").getchannel("V")
        px_v = v_ch.load()
        gap_x = next(
            (x for x in range(10, 22) if max(px_v[x, y] for y in range(2, 14)) < 90
             and max(px_v[x - 1, y] for y in range(2, 14)) > 120
             and max(px_v[x + 1, y] for y in range(2, 14)) > 120),
            None,
        )
        if gap_x is not None:
            for y in (5, 6):
                im.putpixel((gap_x, y), (108, 68, 70))
        im_soft = im.filter(ImageFilter.GaussianBlur(radius=0.5))

        self.assertEqual(count_digit_groups(im_soft), 2)
        val, raw = ocr_speed_digits(
            im_soft,
            inv=True,
            scale=4,
            border=16,
            median_filter=False,
            min_val=5,
            max_val=250,
            multiples_of_5=True,
        )
        self.assertEqual(val, 15, f"Expected 15, got {val} (raw={raw!r})")

    def test_integral_resets_on_error_sign_flip(self) -> None:
        ato = ATOController()
        # Simulate braking from 26 mph down to 4 mph while already at_plat=True
        t = 0.0
        for spd in (26, 20, 14, 9, 6, 4):
            ato.step(now_speed_mph=spd, target_speed_mph=15, now_t=t, at_plat=True)
            t += 2.0

        # Once speed drops below target (err_v > 0), integral windup must reset >= 0
        dec = ato.step(now_speed_mph=2, target_speed_mph=5, now_t=t, at_plat=True)
        self.assertGreater(dec.handle, 0.0)
        self.assertGreaterEqual(ato._integral, 0.0)

    def test_creep_targets_ocr_stop_mark_or_signal_and_nonsense_is_0cm(self) -> None:
        from brautodrive.ato import resolve_stop_mark_control
        from brautodrive.ocr import parse_signal_distance

        # 1. cm unit parsing
        mi_cm, unit_cm, m_cm = parse_signal_distance("in 50cm")
        self.assertEqual(unit_cm, "m")
        self.assertAlmostEqual(m_cm, 0.5, places=3)
        self.assertAlmostEqual(mi_cm, 0.5 / 1609.344, places=6)

        # 2. Signal distance at platform (even when stop_mark=False) resolves as stop_dist_m
        stop_m, force_stop, _ = resolve_stop_mark_control(
            stop_mark=False,
            dist_mi=25.0 / 1609.344,
            at_plat=True,
            now=10.0,
            spd_mph=5.0,
            last_stop_mark_m=None,
            last_stop_mark_t=0.0,
            nodist_since=0.0,
        )
        self.assertIsNotNone(stop_m)
        self.assertAlmostEqual(stop_m, 25.0, places=2)
        self.assertFalse(force_stop)

        # 3. Nonsense distance OCR (dist_mi=None) while at_plat or creeping -> treated as 0 cm (0.0 m) & force_stop
        stop_m0, force_stop0, no_acc0 = resolve_stop_mark_control(
            stop_mark=False,
            dist_mi=None,
            at_plat=True,
            now=10.0,
            spd_mph=4.0,
            last_stop_mark_m=None,
            last_stop_mark_t=0.0,
            nodist_since=0.0,
            creep_forward=True,
        )
        self.assertEqual(stop_m0, 0.0)
        self.assertTrue(force_stop0)
        self.assertTrue(no_acc0)

        # 4. Creep forward with positive OCR distance creeps gently, and stops/holds at 0 cm
        ato = ATOController()
        dec_far = ato.step(0, 15, 1.0, at_plat=True, stop_dist_m=18.0, creep_forward=True)
        self.assertEqual(dec_far.regime, "creep")
        self.assertGreater(dec_far.handle, 0.0)
        self.assertLessEqual(dec_far.handle, 0.25)

        dec_zero_stopped = ato.step(0, 15, 2.0, at_plat=True, stop_dist_m=0.0, creep_forward=True)
        self.assertEqual(dec_zero_stopped.regime, "hold")
        self.assertLess(dec_zero_stopped.handle, 0.0)

        dec_zero_moving = ato.step(3, 15, 3.0, at_plat=True, stop_dist_m=0.0, creep_forward=True)
        self.assertEqual(dec_zero_moving.regime, "brake")
        self.assertLess(dec_zero_moving.handle, 0.0)

    def test_classify_remind_ui_doors_open_and_close_doors_loading_complete(self) -> None:
        from PIL import Image, ImageDraw, ImageFont
        from brautodrive.ocr import classify_remind_ui, ocr_img

        f_open_btn = classify_remind_ui("Open doors")
        self.assertTrue(f_open_btn["open_doors"])
        self.assertFalse(f_open_btn["doors_open"])
        self.assertFalse(f_open_btn["close_doors"])
        self.assertTrue(f_open_btn["door_prompt"])

        f_unlock_btn = classify_remind_ui("T Unlock Doors")
        self.assertTrue(f_unlock_btn["open_doors"])
        self.assertFalse(f_unlock_btn["doors_open"])
        self.assertFalse(f_unlock_btn["close_doors"])
        self.assertTrue(f_unlock_btn["door_prompt"])

        f_open = classify_remind_ui("Doors open")
        self.assertFalse(f_open["open_doors"])
        self.assertTrue(f_open["doors_open"])
        self.assertFalse(f_open["close_doors"])
        self.assertFalse(f_open["door_closed"])
        self.assertTrue(f_open["door_prompt"])

        f_close = classify_remind_ui("Close doors\nloading complete _")
        self.assertFalse(f_close["doors_open"])
        self.assertTrue(f_close["close_doors"])
        self.assertFalse(f_close["door_closed"])
        self.assertTrue(f_close["door_prompt"])

        f_closed = classify_remind_ui("Doors closed")
        self.assertTrue(f_closed["door_closed"])
        self.assertFalse(f_closed["close_doors"])
        self.assertFalse(f_closed["doors_open"])
        self.assertFalse(f_closed["signal_bell"])

        f_bell = classify_remind_ui("T Signal Bell\nBuzz to signal departure")
        self.assertTrue(f_bell["signal_bell"])
        self.assertTrue(f_bell["door_prompt"])
        self.assertFalse(f_bell["open_doors"])
        self.assertFalse(f_bell["doors_open"])
        self.assertFalse(f_bell["close_doors"])
        self.assertFalse(f_bell["door_closed"])
        self.assertFalse(f_bell["cancel_aws"])

        # Partial OCR fallback on subtitle only
        self.assertTrue(classify_remind_ui("Buzz to signal departure")["signal_bell"])

        # Synthetic dark rounded pill OCR round-trip
        try:
            font = ImageFont.truetype("/usr/share/fonts/TTF/DejaVuSans-Bold.ttf", 18)
            font_sm = ImageFont.truetype("/usr/share/fonts/TTF/DejaVuSans-Bold.ttf", 14)
        except Exception:
            font = font_sm = ImageFont.load_default()

        im_open = Image.new("RGB", (220, 73), (32, 33, 42))
        ImageDraw.Draw(im_open).text((52, 18), "Doors open", fill=(245, 245, 248), font=font)
        raw_open = ocr_img(im_open, psm=6, inv=True, scale=4, border=16, median_filter=False)
        self.assertTrue(classify_remind_ui(raw_open)["doors_open"], f"raw={raw_open!r}")

        im_close = Image.new("RGB", (212, 90), (32, 33, 42))
        d = ImageDraw.Draw(im_close)
        d.text((68, 20), "Close doors", fill=(245, 245, 248), font=font)
        d.text((38, 56), "loading complete", fill=(240, 240, 245), font=font_sm)
        raw_close = ocr_img(im_close, psm=6, inv=True, scale=4, border=16, median_filter=False)
        self.assertTrue(classify_remind_ui(raw_close)["close_doors"], f"raw={raw_close!r}")

        im_bell = Image.new("RGB", (220, 92), (32, 33, 42))
        db = ImageDraw.Draw(im_bell)
        db.text((74, 22), "Signal Bell", fill=(245, 245, 248), font=font)
        db.text((16, 62), "Buzz to signal departure", fill=(240, 240, 245), font=font_sm)
        raw_bell = ocr_img(im_bell, psm=6, inv=True, scale=4, border=16, median_filter=False)
        self.assertTrue(classify_remind_ui(raw_bell)["signal_bell"], f"raw={raw_bell!r}")

    def test_classify_remind_ui_power_prompts(self) -> None:
        from brautodrive.ocr import classify_remind_ui

        eng = classify_remind_ui("O Start Engines No power - start engines to drive")
        self.assertTrue(eng["start_engines"])
        self.assertFalse(eng["raise_pantograph"])
        self.assertFalse(eng["enable_battery"])
        self.assertFalse(eng["door_prompt"])

        panto = classify_remind_ui("[P] Raise Pantograph No power")
        self.assertTrue(panto["raise_pantograph"])
        self.assertFalse(panto["start_engines"])

        batt = classify_remind_ui("[9] Enable Battery No power")
        self.assertTrue(batt["enable_battery"])
        self.assertFalse(batt["start_engines"])

    def test_read_power_prompt_progress_and_hold_key_until(self) -> None:
        from PIL import Image, ImageDraw
        from brautodrive.input_backend import KeySender
        from brautodrive.ocr import read_power_prompt_progress

        class _RecordingSender(KeySender):
            def __init__(self) -> None:
                self.events: list[tuple[str, str]] = []

            def key_down(self, key: str) -> None:
                self.events.append(("down", key))

            def key_up(self, key: str) -> None:
                self.events.append(("up", key))

        def _make_prompt(fill_frac: float | None) -> Image.Image:
            im = Image.new("RGB", (200, 110), (36, 37, 44))
            d = ImageDraw.Draw(im)
            d.rounded_rectangle((10, 10, 190, 100), radius=10, fill=(36, 37, 44), outline=(72, 74, 82), width=1)
            if fill_frac is not None:
                x1, y1, x2, y2 = 68, 61, 172, 65
                d.rectangle((x1, y1, x2, y2), fill=(120, 120, 122))
                if fill_frac > 0.0:
                    fx = x1 + int(round((x2 - x1) * fill_frac))
                    d.rectangle((x1, y1, max(x1, fx), y2), fill=(255, 255, 255))
            return im

        self.assertIsNone(read_power_prompt_progress(_make_prompt(None)))
        p0 = read_power_prompt_progress(_make_prompt(0.0))
        self.assertIsNotNone(p0)
        self.assertLessEqual(p0, 0.05)

        p50 = read_power_prompt_progress(_make_prompt(0.5))
        self.assertIsNotNone(p50)
        self.assertAlmostEqual(p50, 0.5, delta=0.06)

        p100 = read_power_prompt_progress(_make_prompt(1.0))
        self.assertIsNotNone(p100)
        self.assertGreaterEqual(p100, 0.96)

        # hold_key_until releases once predicate turns True
        sender = _RecordingSender()
        checks = [0]

        def _should_release() -> bool:
            checks[0] += 1
            return checks[0] >= 2

        held = sender.hold_key_until("o", _should_release, min_hold=0.02, max_hold=1.0, poll_interval=0.01)
        self.assertGreaterEqual(held, 0.02)
        self.assertLess(held, 0.5)
        self.assertEqual(sender.events, [("down", "o"), ("up", "o")])

        # hold_key_until respects max_hold cap and always releases key
        sender2 = _RecordingSender()
        held2 = sender2.hold_key_until("p", lambda: False, min_hold=0.01, max_hold=0.06, poll_interval=0.01)
        self.assertGreaterEqual(held2, 0.05)
        self.assertEqual(sender2.events, [("down", "p"), ("up", "p")])

    def test_at_platform_with_distant_stop_mark_does_not_brake_early(self) -> None:
        ato = ATOController()
        # Even after 20 seconds at_plat=True, with stop mark still 0.16 mi (257m) ahead
        # and a 15 mph speed limit, target must stay near line speed (~13.5 mph), NOT 5 mph
        for i in range(20):
            dec = ato.step(
                now_speed_mph=12,
                target_speed_mph=15,
                now_t=float(i),
                stop_dist_m=257.0 - i * 4.0,
                at_plat=True,
                stop_mark=True,
            )
        self.assertIsNotNone(dec.v_ref_mph)
        self.assertGreaterEqual(dec.v_ref_mph, 13.0, f"Braked too early at 0.16 mi: {dec}")
        self.assertGreaterEqual(dec.handle, 0.0, f"Should not brake at 12 mph with >180m left: {dec}")

        # Once close to the stop mark (e.g. 15 m), braking envelope takes over smoothly
        dec_near = ato.step(
            now_speed_mph=12,
            target_speed_mph=15,
            now_t=25.0,
            stop_dist_m=15.0,
            at_plat=True,
            stop_mark=True,
        )
        self.assertLess(dec_near.v_ref_mph, 10.0)
        self.assertLess(dec_near.handle, 0.0)

    def test_traction_curve_recorder_and_per_train_wiki_priors(self) -> None:
        from brautodrive.ato import TractionCurveRecorder
        from brautodrive.profiles import load_train_profiles

        rec = TractionCurveRecorder()
        # Brief traction (< 0.8s) must not record yet
        self.assertIsNone(rec.observe(15.0, 0.50, 0.02, 0.80, now_t=1.0))
        # Sustained traction (>= 0.8s): (0.50 + 0.02) / 0.80 = 0.65 m/s^2
        for i in range(5):
            est = rec.observe(15.0 + i, 0.50, 0.02, 0.80, now_t=2.0 + i * 0.5)
            self.assertIsNotNone(est)
        self.assertAlmostEqual(rec.effective_max_tract(20.0, default=1.3), 0.65, places=3)

        # Switching to a heavier consist (0.35 m/s^2) adapts rapidly within 3 samples
        for i in range(3):
            rec.observe(20.0, 0.26, 0.02, 0.80, now_t=5.0 + i * 0.5)
        self.assertLess(rec.effective_max_tract(20.0, default=1.3), 0.45)

        # Built-in train profiles carry Fandom wiki priors and apply to AdvancedThrottleController
        trains, _ = load_train_profiles()
        by_id = {t.id: t for t in trains}
        self.assertAlmostEqual(by_id["class_43"].a_max_tract, 1.3)
        self.assertAlmostEqual(by_id["class_43"].a_max_brake, 1.2)
        self.assertAlmostEqual(by_id["class_90"].a_max_tract, 2.1)
        self.assertAlmostEqual(by_id["class_800"].a_max_tract, 0.7)

        ctrl = AdvancedThrottleController(by_id["class_43"])
        self.assertAlmostEqual(ctrl.ato.params.a_max_tract, 1.3)
        self.assertAlmostEqual(ctrl.ato.params.a_max_brake, 1.2)

        ctrl.set_profile(by_id["class_800"])
        self.assertAlmostEqual(ctrl.ato.params.a_max_tract, 0.7)
        self.assertAlmostEqual(ctrl.ato.params.a_max_brake, 1.2)

        ctrl.reset_learned_dynamics()
        self.assertIsNone(ctrl.export_brake_curve())
        self.assertIsNone(ctrl.export_tract_curve())

    def test_close_red_signal_never_accelerates_and_missing_dist_forces_stop(self) -> None:
        ato = ATOController()
        # Within 45m of a red signal at 7 mph -> must NEVER accelerate (no P5/5!)
        dec_close = ato.step(now_speed_mph=7, target_speed_mph=100, now_t=1.0, red_dist_m=35.0)
        self.assertLessEqual(dec_close.handle, 0.0, f"Accelerated close to red signal: {dec_close}")

        # Red signal with missing/unreadable distance (force_stop=True, red_dist_m=None) ->
        # must brake to 0, NEVER accelerate to 100 mph!
        dec_nodist = ato.step(now_speed_mph=7, target_speed_mph=100, now_t=3.0, force_stop=True, red_dist_m=None)
        self.assertLess(dec_nodist.handle, 0.0)
        self.assertEqual(dec_nodist.v_ref_mph, 0.0)

    def test_eoa_no_accel_balance(self) -> None:
        # 1. Close-to-EOA zone (<= 65 m): never accelerate at any speed
        for spd, dist in ((5, 40.0), (10, 60.0), (3, 65.0)):
            ato = ATOController()
            dec = ato.step(now_speed_mph=spd, target_speed_mph=90, now_t=1.0, red_dist_m=dist)
            self.assertLessEqual(dec.handle, 0.0, f"Accelerated close to EOA ({spd} mph, {dist} m): {dec}")

        # 2. Medium range (65-200 m): do not surge above 15 mph, but draw forward if crawling slowly
        ato_med_fast = ATOController()
        dec_med_fast = ato_med_fast.step(now_speed_mph=16, target_speed_mph=90, now_t=1.0, red_dist_m=150.0)
        self.assertLessEqual(dec_med_fast.handle, 0.0, f"Surged above 15 mph inside 200 m: {dec_med_fast}")

        ato_med_crawl = ATOController()
        dec_med_crawl = ato_med_crawl.step(now_speed_mph=5, target_speed_mph=90, now_t=1.0, red_dist_m=150.0)
        self.assertGreater(dec_med_crawl.handle, 0.0, f"Crawled too slowly at 150 m: {dec_med_crawl}")
        self.assertIsNotNone(dec_med_crawl.v_ref_mph)
        self.assertLessEqual(dec_med_crawl.v_ref_mph, 15.0)

        # 3. Far EOA (> 200 m) at/above eoa_max_accel_mph: coast smoothly instead of surging
        for spd, dist in ((45, 600.0), (45, 1000.0), (30, 400.0), (35, 3000.0)):
            ato = ATOController()
            dec = ato.step(now_speed_mph=spd, target_speed_mph=100, now_t=1.0, red_dist_m=dist)
            self.assertLessEqual(dec.handle, 0.0, f"Surged toward EOA ({spd} mph, {dist} m): {dec}")

        # 4. Far EOA (> 200 m) below eoa_max_accel_mph (e.g. 15 mph at 1175 m):
        #    accelerates briskly up to eoa_max_accel_mph (30 mph) so train does not crawl & get ghosted
        ato_far = ATOController()
        dec_far = ato_far.step(now_speed_mph=15, target_speed_mph=90, now_t=1.0, red_dist_m=1175.0)
        self.assertGreater(dec_far.handle, 0.0, f"Should pick up speed far from EOA: {dec_far}")
        self.assertIsNotNone(dec_far.v_ref_mph)
        self.assertAlmostEqual(dec_far.v_ref_mph, 30.0, places=1)

        # 5. Stop mark EOA with enough speed to coast (12 mph, 150 m): coast, do not accelerate
        ato_sm = ATOController()
        dec_sm = ato_sm.step(
            now_speed_mph=12, target_speed_mph=40, now_t=1.0, stop_dist_m=150.0, stop_mark=True
        )
        self.assertLessEqual(dec_sm.handle, 0.0, f"Accelerated toward stop mark EOA: {dec_sm}")

    def test_regression_fixes_round_step_remind_margin_and_abort(self) -> None:
        import math
        import threading
        from brautodrive.controls import round_step
        from brautodrive.ocr import classify_remind_ui
        from brautodrive.settings import AppSettings

        # 1. round_step rounds to nearest 5-mph step instead of flooring everything != 1
        self.assertEqual(round_step(0), (0, 0))
        self.assertEqual(round_step(1), (5, 1))
        self.assertEqual(round_step(4), (5, 1))
        self.assertEqual(round_step(9), (10, 2))
        self.assertEqual(round_step(-45), (45, 9))

        # 2. classify_remind_ui does not false-positive on arbitrary 'press ... t'
        self.assertFalse(classify_remind_ui("Press button to continue")["door_prompt"])
        self.assertTrue(classify_remind_ui("Press [T] to open")["door_prompt"])

        # 3. Red signal with larger margin (25m - 18m = 7m) beats stop mark (20m - 1.5m = 18.5m)
        ato = ATOController()
        dec_both = ato.step(
            now_speed_mph=20,
            target_speed_mph=40,
            now_t=1.0,
            red_dist_m=25.0,
            stop_dist_m=20.0,
            stop_mark=True,
        )
        dec_red_only = ato.step(
            now_speed_mph=20,
            target_speed_mph=40,
            now_t=1.5,
            red_dist_m=25.0,
        )
        self.assertAlmostEqual(dec_both.v_env_mph, dec_red_only.v_env_mph, places=2)

        # 4. Aborting a notched throttle move records only the notches actually sent
        stop_ev = threading.Event()
        sent_keys: list[str] = []

        class _AbortAfterTwoSender(KeySender):
            def press_key(self, key: str, hold: float = 0.06) -> None:
                sent_keys.append(key)
                if len(sent_keys) >= 2:
                    stop_ev.set()

        prof = TrainProfile(
            id="test_abort",
            name="Test Abort",
            power_notches=4,
            notched_power=True,
            power_delay_ms=1,
        )
        ctrl = AdvancedThrottleController(prof, sender=_AbortAfterTwoSender())
        ctrl.apply_target_position(1.0, stop_ev=stop_ev)
        self.assertEqual(len(sent_keys), 2)
        self.assertAlmostEqual(ctrl.power_pos, 0.5, places=3)

        # 5. AppSettings.from_dict rejects NaN/Inf cleanly back to defaults
        s = AppSettings.from_dict({"a_service": float("nan"), "kp": math.inf})
        defaults = AppSettings()
        self.assertEqual(s.a_service, defaults.a_service)
        self.assertEqual(s.kp, defaults.kp)

    def test_kwin_focuser_serializes_threads_and_waits_settle_on_journal_miss(self) -> None:
        import threading
        import time
        from brautodrive.input_backend import KWinWindowFocuser

        focuser = KWinWindowFocuser(restore_focus=True, settle_sec=0.06, restore_delay_sec=0.01)
        focuser._available = True

        events: list[str] = []
        focus_started = threading.Event()

        def fake_focus():
            events.append("focus_start")
            focus_started.set()
            time.sleep(0.06)
            events.append("focus_done")
            focuser._switched = True
            return "prev-win", "desk-1"

        def fake_restore(prev_id, prev_desk=None):
            events.append(f"restore:{prev_id}:{prev_desk}")

        focuser._focus_target_and_capture_prev = fake_focus  # type: ignore[method-assign]
        focuser._restore_window = fake_restore  # type: ignore[method-assign]

        def worker(tag: str) -> None:
            with focuser.focused():
                # Nested same-thread re-entry must not re-focus or deadlock
                with focuser.focused():
                    events.append(f"send:{tag}")

        t1 = threading.Thread(target=worker, args=("A",))
        t2 = threading.Thread(target=worker, args=("B",))
        t1.start()
        focus_started.wait(timeout=1.0)
        t2.start()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)

        # Both threads must send strictly after focus_done and before restore, sharing
        # the active focus session without blocking urgent concurrent inputs (e.g. AWS/EB).
        self.assertEqual(events[:2], ["focus_start", "focus_done"])
        self.assertEqual(events[-1], "restore:prev-win:desk-1")
        self.assertEqual(set(events[2:-1]), {"send:A", "send:B"})
        self.assertEqual(events.count("focus_start"), 1)
        self.assertEqual(events.count("restore:prev-win:desk-1"), 1)

        # If journalctl misses the nonce, settle_sec must still be awaited
        focuser2 = KWinWindowFocuser(restore_focus=True, settle_sec=0.06, restore_delay_sec=0.01)
        focuser2._run_kwin_js = lambda js, wait_sec=0.015: True  # type: ignore[method-assign]
        focuser2._poll_journal_for_nonce = lambda nonce, max_wait_sec=0.12: None  # type: ignore[method-assign]
        t0 = time.monotonic()
        focuser2._focus_target_and_capture_prev()
        self.assertGreaterEqual(time.monotonic() - t0, 0.05)


if __name__ == "__main__":
    unittest.main()
