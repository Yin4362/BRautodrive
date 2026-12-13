"""Tests for EB fixes, gauge FULL-/E- calibration, remindUI red bars/prompts, overspeed hysteresis, and bi-mode/tri-mode switching."""

import unittest

from PIL import Image, ImageDraw

from brautodrive.ato import ATOController, ATOParams
from brautodrive.hud_pipeline import (
    should_release_eb_at_standstill,
    should_send_depart_close_doors,
    should_send_remind_close_doors,
)
from brautodrive.ocr import (
    classify_remind_ui,
    parse_signal_distance,
    parse_timetable_stations,
    read_power_prompt_progress,
    read_throttle_bar_state,
    read_two_handle_brake_state,
)
from brautodrive.power_mode import ElectrificationMap, PowerModeController, infer_power_capabilities
from brautodrive.profiles import TrainProfile
from brautodrive.throttle import AdvancedThrottleController


class _RecordingSender:
    def __init__(self):
        self.keys = []

    def target_window(self):
        from contextlib import nullcontext
        return nullcontext()

    def press_key(self, key, hold=0.05):
        self.keys.append(("press", key))

    def key_down(self, key):
        self.keys.append(("down", key))

    def key_up(self, key):
        self.keys.append(("up", key))


class TestGaugeCalibrationAndOCR(unittest.TestCase):
    def _make_combined_gauge(self, bar_y_ratio: float, w: int = 78, h: int = 115) -> Image.Image:
        img = Image.new("RGB", (w, h), (35, 38, 44))
        d = ImageDraw.Draw(img)
        y = int(round(bar_y_ratio * h))
        d.rectangle([w - 14, max(0, y - 3), w - 1, min(h - 1, y + 3)], fill=(195, 35, 35))
        return img

    def _make_two_handle_brake_gauge(self, bar_y_ratio: float, w: int = 73, h: int = 115) -> Image.Image:
        img = Image.new("RGB", (w, h), (35, 38, 44))
        d = ImageDraw.Draw(img)
        y = int(round(bar_y_ratio * h))
        d.rectangle([int(w * 0.55), max(0, y - 3), w - 2, min(h - 1, y + 3)], fill=(195, 35, 35))
        return img

    def test_combined_gauge_separates_full_service_brake_from_eb(self):
        full_img = self._make_combined_gauge(0.804)
        pos_full, eb_full = read_throttle_bar_state(full_img)
        self.assertIsNotNone(pos_full)
        self.assertLessEqual(pos_full, -0.98)
        self.assertFalse(eb_full)

        eb_img = self._make_combined_gauge(0.883)
        pos_eb, eb_eb = read_throttle_bar_state(eb_img)
        self.assertAlmostEqual(pos_eb, -1.0, places=2)
        self.assertTrue(eb_eb)

        off_img = self._make_combined_gauge(0.49)
        pos_off, eb_off = read_throttle_bar_state(off_img)
        self.assertAlmostEqual(pos_off, 0.0, delta=0.02)
        self.assertFalse(eb_off)

    def test_two_handle_brake_gauge_detects_eb_at_top(self):
        eb_img = self._make_two_handle_brake_gauge(0.12)
        mag_eb, in_eb = read_two_handle_brake_state(eb_img, brake_notches=3)
        self.assertAlmostEqual(mag_eb, 1.0, places=2)
        self.assertTrue(in_eb)

        svc_img = self._make_two_handle_brake_gauge(0.32)
        mag_svc, in_svc_eb = read_two_handle_brake_state(svc_img, brake_notches=3)
        self.assertGreater(mag_svc, 0.90)
        self.assertFalse(in_svc_eb)

    def test_close_range_meter_ocr_slips(self):
        for raw, expected_m in [
            ("iniSm", 15.0),
            ("inlim", 11.0),
            ("inlé6m", 16.0),
            ("inIm", 1.0),
        ]:
            _, unit, meters = parse_signal_distance(raw, allow_plain_meters=True)
            self.assertEqual(unit, "m", raw)
            self.assertAlmostEqual(meters, expected_m, places=2, msg=raw)

    def test_classify_remind_ui_new_prompts(self):
        lp = classify_remind_ui("[P] Lower Pantograph")
        self.assertTrue(lp["lower_pantograph"])
        self.assertFalse(lp["raise_pantograph"])

        rp = classify_remind_ui("[P] Raise Pantograph")
        self.assertTrue(rp["raise_pantograph"])
        self.assertFalse(rp["lower_pantograph"])

        se = classify_remind_ui("Starting Engines")
        self.assertTrue(se["starting_engines"])
        self.assertFalse(se["start_engines"])
        self.assertFalse(se["stop_engines"])

        stop_e = classify_remind_ui("[O] Stop Engines")
        self.assertTrue(stop_e["stop_engines"])
        self.assertFalse(stop_e["start_engines"])

        eb = classify_remind_ui("[E] Emergency Brake")
        self.assertTrue(eb["emergency_brake"])
        self.assertFalse(eb["emergency_brake_released"])

        eb_rel = classify_remind_ui("Emergency brake released you may proceed.")
        self.assertTrue(eb_rel["emergency_brake_released"])
        self.assertFalse(eb_rel["emergency_brake"])

        spd = classify_remind_ui("You are speeding! Slow down or your score will decrease.")
        self.assertTrue(spd["speeding"])

        wait = classify_remind_ui("Waiting at N019 2 trains ahead")
        self.assertTrue(wait["waiting_signal"])
        clr = classify_remind_ui("Signal N019 cleared")
        self.assertTrue(clr["signal_cleared"])

    def test_read_power_prompt_progress_supports_red_and_white_bars(self):
        # Red bar filled to 60% over grey track on dark card
        img_red = Image.new("RGB", (220, 80), (24, 24, 28))
        d = ImageDraw.Draw(img_red)
        d.rectangle([40, 56, 180, 61], fill=(115, 115, 118))  # 140px track
        d.rectangle([40, 56, 124, 61], fill=(215, 42, 42))    # 84px red fill = 60%
        prog_red = read_power_prompt_progress(img_red)
        self.assertIsNotNone(prog_red)
        self.assertAlmostEqual(prog_red, 0.60, delta=0.05)

        # White bar filled to 80%
        img_w = Image.new("RGB", (220, 80), (24, 24, 28))
        dw = ImageDraw.Draw(img_w)
        dw.rectangle([40, 56, 180, 61], fill=(115, 115, 118))
        dw.rectangle([40, 56, 152, 61], fill=(245, 245, 245))
        prog_w = read_power_prompt_progress(img_w)
        self.assertIsNotNone(prog_w)
        self.assertAlmostEqual(prog_w, 0.80, delta=0.05)

    def test_parse_timetable_stations(self):
        self.assertEqual(
            parse_timetable_stations("Pass\nMeryon\nFast Line\nThen pass\nWhetstone - P1"),
            ("Meryon", "Whetstone"),
        )
        self.assertEqual(
            parse_timetable_stations("Stop at\nLeaton\nPlatform 5\nThen depart\nLeaton - P5"),
            ("Leaton", "Leaton"),
        )
        self.assertEqual(
            parse_timetable_stations("Terminate at\nVictoria Docks\nPlatform 3"),
            ("Victoria Docks", None),
        )


class TestEBHardeningAndOverspeed(unittest.TestCase):
    def test_no_false_eb_on_normal_low_speed_stop_mark_or_single_frame_glitch(self):
        ctrl = ATOController(ATOParams(a_service=0.72, a_max_brake=1.05))
        # Normal 8 mph at 16 m stop mark (or even 1 m single-frame OCR glitch at 8 mph)
        dec1 = ctrl.step(now_speed_mph=8.0, target_speed_mph=45.0, now_t=10.0, stop_mark=True, stop_dist_m=1.0)
        self.assertFalse(dec1.emergency_brake)
        self.assertNotEqual(dec1.regime, "eb")

        # High speed (18 mph) at 15 m stop mark requires 2 consecutive ticks to confirm EB
        dec_fast_1 = ctrl.step(now_speed_mph=18.0, target_speed_mph=45.0, now_t=11.0, stop_mark=True, stop_dist_m=15.0)
        self.assertFalse(dec_fast_1.emergency_brake)
        dec_fast_2 = ctrl.step(now_speed_mph=18.0, target_speed_mph=45.0, now_t=11.3, stop_mark=True, stop_dist_m=13.0)
        self.assertTrue(dec_fast_2.emergency_brake)
        self.assertEqual(dec_fast_2.regime, "eb")

    def test_eb_latches_until_standstill_and_external_in_eb_respected(self):
        ctrl = ATOController(ATOParams(a_service=0.72, a_max_brake=1.05))
        # Imminent SPAD triggers EB
        dec1 = ctrl.step(now_speed_mph=18.0, target_speed_mph=60.0, now_t=10.0, red_dist_m=30.0)
        self.assertTrue(dec1.emergency_brake)

        # Even if red_dist_m recovers while moving at 6 mph, EB MUST stay latched until standstill
        dec_moving = ctrl.step(now_speed_mph=6.0, target_speed_mph=60.0, now_t=11.0, red_dist_m=80.0)
        self.assertTrue(dec_moving.emergency_brake)
        self.assertEqual(dec_moving.regime, "eb")

        # Reaches standstill (0 mph) -> EB releases to hold
        dec_stop = ctrl.step(now_speed_mph=0.0, target_speed_mph=0.0, now_t=13.0, force_stop=True)
        self.assertFalse(dec_stop.emergency_brake)
        self.assertEqual(dec_stop.regime, "hold")

        # External in-game EB (e.g. TPWS) while moving keeps regime="eb" until 0 mph
        ctrl2 = ATOController()
        dec_ext = ctrl2.step(now_speed_mph=20.0, target_speed_mph=60.0, now_t=20.0, in_eb=True)
        self.assertTrue(dec_ext.emergency_brake)
        self.assertEqual(dec_ext.regime, "eb")

    def test_unnotched_eb_release_holds_w_and_gauge_sync_respects_in_eb(self):
        sender = _RecordingSender()
        prof = TrainProfile(
            id="class_805", name="Class 805/0", control_mode="combined",
            notched_power=True, power_notches=4, notched_brakes=False,
            power_delay_ms=10, brake_delay_ms=10,
        )
        tc = AdvancedThrottleController(prof, sender=sender)
        # Visual gauge sync can detect external E- and distinguish it from FULL-
        tc.sync_from_gauge(-1.0, in_eb=True)
        self.assertTrue(tc.eb_active)
        self.assertEqual(tc.format_handle(), "EB")

        # Release on unnotched brakes must hold 'w' (down/up), not a tiny tap
        self.assertTrue(tc.apply_emergency_brake(False))
        self.assertFalse(tc.eb_active)
        self.assertEqual(sender.keys[-2:], [("down", "w"), ("up", "w")])
        self.assertLess(tc.brake_pos, 0.95)

        # FULL- service brake with in_eb=False must NOT set eb_active
        tc.sync_from_gauge(-1.0, in_eb=False)
        self.assertFalse(tc.eb_active)
        self.assertAlmostEqual(tc.brake_pos, 1.0, places=2)

    def test_speeding_warning_override_and_overspeed_hysteresis(self):
        ctrl = ATOController(ATOParams(overspeed_brake_margin_mph=5.0, cruise_grace_mph=2.0))
        # Active "You are speeding!" overrides grace margin immediately even at limit + 2
        dec_warn = ctrl.step(now_speed_mph=47.0, target_speed_mph=45.0, now_t=10.0, speeding_warning=True)
        self.assertEqual(dec_warn.regime, "brake")
        self.assertLess(dec_warn.handle, 0.0)

        # Without warning, exceeding limit + 5 (51 in 45) latches overspeed braking down to <= 46.5
        ctrl2 = ATOController(ATOParams(overspeed_brake_margin_mph=5.0, cruise_grace_mph=2.0))
        dec_51 = ctrl2.step(now_speed_mph=51.0, target_speed_mph=45.0, now_t=20.0)
        self.assertEqual(dec_51.regime, "brake")
        # Dropping to 50 mph must KEEP braking (no 51<->50 sawtooth!)
        dec_50 = ctrl2.step(now_speed_mph=50.0, target_speed_mph=45.0, now_t=21.0)
        self.assertEqual(dec_50.regime, "brake")
        # Once down to 46 mph (<= 45 + 1.5), overspeed braking releases to coast
        dec_46 = ctrl2.step(now_speed_mph=46.0, target_speed_mph=45.0, now_t=23.0)
        self.assertEqual(dec_46.regime, "coast")

    def test_red_signal_beyond_platform_start_rolls_into_platform(self):
        ctrl = ATOController(ATOParams(a_service=0.72, a_max_brake=1.05))
        # Red starter signal at 160 m > platform start at 60 m, train stopped (0 mph) -> roll in!
        dec_roll = ctrl.step(
            now_speed_mph=0.0,
            target_speed_mph=45.0,
            now_t=10.0,
            no_accel=True,
            red_dist_m=160.0,
            plat_start_dist_m=60.0,
            at_plat=False,
        )
        self.assertGreater(dec_roll.handle, 0.0, f"Should roll into platform instead of standing still: {dec_roll}")

        # Red signal BEFORE platform start (60 m <= 160 m) -> MUST NOT accelerate!
        dec_before = ctrl.step(
            now_speed_mph=0.0,
            target_speed_mph=45.0,
            now_t=11.0,
            red_dist_m=60.0,
            plat_start_dist_m=160.0,
            at_plat=False,
        )
        self.assertLessEqual(dec_before.handle, 0.0, f"Must not accelerate toward a red signal before platform: {dec_before}")

        # Even when red > platform start, if already too fast for the red braking envelope -> brake!
        dec_fast = ctrl.step(
            now_speed_mph=35.0,
            target_speed_mph=45.0,
            now_t=12.0,
            red_dist_m=120.0,
            plat_start_dist_m=60.0,
            at_plat=False,
        )
        self.assertLess(dec_fast.handle, 0.0, f"Must still obey red braking envelope when fast: {dec_fast}")


class TestBiModeAndTriModeSwitching(unittest.TestCase):
    def test_infer_power_capabilities(self):
        self.assertEqual(infer_power_capabilities("Class 805/0"), {"ohle", "diesel"})
        self.assertEqual(infer_power_capabilities("Class 756"), {"ohle", "diesel", "battery"})
        self.assertEqual(infer_power_capabilities("Class 230"), {"ohle", "battery"})
        self.assertEqual(
            infer_power_capabilities("Custom", ["Electric (OHLE)", "Diesel", "Battery"]),
            {"ohle", "diesel", "battery"},
        )

    def test_flying_changeover_ohle_to_unelectrified_and_back(self):
        elec_map = ElectrificationMap({
            "leaton": "boundary",
            "meryon": "none",
            "whetstone": "none",
            "norrington": "ohle",
            "stirling street": "ohle",
        })
        ctrl = PowerModeController(capabilities={"ohle", "diesel"}, elec_map=elec_map)
        ctrl.pan_up = True

        # 1. Departing Leaton toward Meryon (unelectrified) -> pre-start diesel engines
        act1 = ctrl.step(now=10.0, current_station="Meryon", then_station="Whetstone", dist_mi=0.9, speed_mph=45.0)
        self.assertIsNotNone(act1)
        self.assertEqual(act1.flag, "start_engines")
        self.assertEqual(act1.key, "o")
        ctrl.on_hold_completed("start_engines", 11.5)

        # 2. While "Starting Engines" banner is visible -> must wait, do NOT lower pan yet
        ctrl.on_remind_flags({"starting_engines": True}, 13.0)
        self.assertIsNone(ctrl.step(now=15.0, current_station="Meryon", then_station="Whetstone", dist_mi=0.7, speed_mph=45.0))

        # 3. "Starting Engines" banner clears -> engines ready -> lower pantograph!
        ctrl.on_remind_flags({"starting_engines": False}, 22.0)
        act2 = ctrl.step(now=22.5, current_station="Meryon", then_station="Whetstone", dist_mi=0.5, speed_mph=45.0)
        self.assertIsNotNone(act2)
        self.assertEqual(act2.flag, "lower_pantograph")
        self.assertEqual(act2.key, "p")
        mode = ctrl.on_hold_completed("lower_pantograph", 24.0)
        self.assertEqual(mode, "diesel")
        self.assertFalse(ctrl.pan_up)
        self.assertTrue(ctrl.engine_on)

        # 4. Later, confirmed inside Norrington (OHLE) heading to Stirling Street (OHLE) -> raise pan
        act3 = ctrl.step(now=100.0, current_station="Norrington", then_station="Stirling Street", dist_mi=0.20, at_plat=True, speed_mph=0.0)
        self.assertIsNotNone(act3)
        self.assertEqual(act3.flag, "raise_pantograph")
        self.assertEqual(act3.key, "p")
        ctrl.on_hold_completed("raise_pantograph", 101.5)

        # 5. After settle delay -> shut down diesel engines
        self.assertIsNone(ctrl.step(now=102.5, current_station="Norrington", then_station="Stirling Street", at_plat=True))
        act4 = ctrl.step(now=105.0, current_station="Norrington", then_station="Stirling Street", at_plat=True)
        self.assertIsNotNone(act4)
        self.assertEqual(act4.flag, "stop_engines")
        self.assertEqual(act4.key, "o")
        mode2 = ctrl.on_hold_completed("stop_engines", 106.5)
        self.assertEqual(mode2, "ohle")
        self.assertTrue(ctrl.pan_up)
        self.assertFalse(ctrl.engine_on)

    def test_trimode_class_756_and_unmapped_reactive_fallback(self):
        # Class 756 tri-mode on an unmapped route loses traction -> falls back to diesel ('o')
        ctrl = PowerModeController(capabilities=infer_power_capabilities("Class 756"), elec_map=ElectrificationMap({}))
        ctrl.pan_up = True
        self.assertIsNone(
            ctrl.step(now=10.0, current_station="Unknown Branch", speed_mph=30.0, target_speed_mph=60.0, handle_pos=0.75, a_hat=0.0)
        )
        act = ctrl.step(now=14.0, current_station="Unknown Branch", speed_mph=30.0, target_speed_mph=60.0, handle_pos=0.75, a_hat=0.0)
        self.assertIsNotNone(act)
        self.assertEqual(act.flag, "start_engines")
        self.assertEqual(act.key, "o")

    def test_battery_bimode_switches_with_key_9(self):
        elec_map = ElectrificationMap({"branch": "none", "main": "ohle"})
        ctrl = PowerModeController(capabilities={"ohle", "battery"}, elec_map=elec_map)
        ctrl.pan_up = True
        act1 = ctrl.step(now=10.0, current_station="Branch", dist_mi=0.5, speed_mph=30.0)
        self.assertIsNotNone(act1)
        self.assertEqual(act1.flag, "enable_battery")
        self.assertEqual(act1.key, "9")
        ctrl.on_hold_completed("enable_battery", 11.5)

        act2 = ctrl.step(now=15.0, current_station="Branch", dist_mi=0.4, speed_mph=30.0)
        self.assertIsNotNone(act2)
        self.assertEqual(act2.flag, "lower_pantograph")
        self.assertEqual(act2.key, "p")

    def test_throttle_controller_isolates_traction_curves_by_power_mode(self):
        prof = TrainProfile(id="class_805", name="Class 805/0")
        tc = AdvancedThrottleController(prof)
        tc.set_power_mode("ohle")
        tc.ato.tract_curve.observe(20.0, 1.1, 0.02, 1.0, 10.0)
        tc.ato.tract_curve.observe(25.0, 1.1, 0.02, 1.0, 11.0)
        ohle_samples = tc.ato.tract_curve.total_samples
        self.assertGreater(ohle_samples, 0)

        tc.set_power_mode("diesel")
        self.assertEqual(tc.ato.tract_curve.total_samples, 0)

        tc.set_power_mode("ohle")
        self.assertEqual(tc.ato.tract_curve.total_samples, ohle_samples)


class TestStandstillEBAndLateDoorCloseGuards(unittest.TestCase):
    def test_eb_release_does_not_loop_while_holding_at_platform_or_doors_open(self):
        # Never release while still moving
        self.assertFalse(
            should_release_eb_at_standstill(
                spd=5.0,
                force_stop=True,
                doors_blocking_eb=False,
                eb_released_this_stop=False,
                now=100.0,
                last_eb_release_t=0.0,
            )
        )
        # First standstill before doors open: allow one release
        self.assertTrue(
            should_release_eb_at_standstill(
                spd=0.0,
                force_stop=True,
                doors_blocking_eb=False,
                eb_released_this_stop=False,
                now=100.0,
                last_eb_release_t=0.0,
            )
        )
        # Once released during this stop, gauge re-entering EB while holding must NOT spam release
        self.assertFalse(
            should_release_eb_at_standstill(
                spd=0.0,
                force_stop=True,
                doors_blocking_eb=False,
                eb_released_this_stop=True,
                now=102.0,
                last_eb_release_t=100.0,
            )
        )
        # While doors are open (door-interlock brake), never release EB during hold
        self.assertFalse(
            should_release_eb_at_standstill(
                spd=0.0,
                force_stop=True,
                doors_blocking_eb=True,
                eb_released_this_stop=False,
                now=105.0,
                last_eb_release_t=0.0,
            )
        )
        # Once doors close (force_stop=False), allow EB release after retry cooldown
        self.assertFalse(
            should_release_eb_at_standstill(
                spd=0.0,
                force_stop=False,
                doors_blocking_eb=False,
                eb_released_this_stop=True,
                now=101.0,
                last_eb_release_t=100.0,
            )
        )
        self.assertTrue(
            should_release_eb_at_standstill(
                spd=0.0,
                force_stop=False,
                doors_blocking_eb=False,
                eb_released_this_stop=True,
                now=102.5,
                last_eb_release_t=100.0,
            )
        )

    def test_late_train_does_not_fire_depart_close_right_after_opening_doors(self):
        # Train arrived 3 min late (diff_s=213), pressed T to open doors at t=100.0,
        # and at t=101.0 'Emergency brake released' temporarily hid 'Open doors' before
        # 'Doors open' appeared -> must NOT fire press_t3 yet!
        self.assertFalse(
            should_send_depart_close_doors(
                auto_doors_enabled=True,
                diff_s=213,
                already_notified=False,
                spd=0,
                doors_open=False,
                open_doors_ready=False,
                close_doors_ready=False,
                now=101.0,
                last_open_doors_t=100.0,
            )
        )
        # Still blocked while moving or while Open doors / Doors open is shown
        self.assertFalse(
            should_send_depart_close_doors(
                auto_doors_enabled=True,
                diff_s=213,
                already_notified=False,
                spd=3,
                doors_open=False,
                open_doors_ready=False,
                close_doors_ready=False,
                now=120.0,
                last_open_doors_t=0.0,
            )
        )
        self.assertFalse(
            should_send_depart_close_doors(
                auto_doors_enabled=True,
                diff_s=213,
                already_notified=False,
                spd=0,
                doors_open=True,
                open_doors_ready=False,
                close_doors_ready=False,
                now=115.0,
                last_open_doors_t=100.0,
            )
        )
        # Once 'Close doors / loading complete' appears, fire immediately even if < 8s
        self.assertTrue(
            should_send_depart_close_doors(
                auto_doors_enabled=True,
                diff_s=213,
                already_notified=False,
                spd=0,
                doors_open=False,
                open_doors_ready=False,
                close_doors_ready=True,
                now=105.0,
                last_open_doors_t=100.0,
            )
        )

    def test_remind_close_doors_retries_after_depart_clock_missed_keypress(self):
        # Before departure time on a scheduled stop -> wait for Depart clock
        self.assertFalse(
            should_send_remind_close_doors(
                auto_doors_enabled=True,
                can_retry_close=True,
                has_depart=True,
                depart_notified=False,
                now=120.0,
                depart_t3_sent_t=0.0,
            )
        )
        # Depart clock already fired at t=120, still showing Close doors at t=124 -> retry!
        self.assertTrue(
            should_send_remind_close_doors(
                auto_doors_enabled=True,
                can_retry_close=True,
                has_depart=True,
                depart_notified=True,
                now=124.0,
                depart_t3_sent_t=120.0,
            )
        )
        # Unscheduled stop (no Depart) -> press immediately
        self.assertTrue(
            should_send_remind_close_doors(
                auto_doors_enabled=True,
                can_retry_close=True,
                has_depart=False,
                depart_notified=False,
                now=120.0,
                depart_t3_sent_t=0.0,
            )
        )


if __name__ == "__main__":
    unittest.main()
