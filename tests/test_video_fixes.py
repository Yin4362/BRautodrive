"""Regression tests for gameplay-footage fixes: digit templates, OCR, caution tracker, ATP EB, AWS latch."""

import unittest

import numpy as np
from PIL import Image, ImageDraw

from brautodrive.ato import ATOController, ATOParams, CautionSignalTracker, resolve_stop_mark_control
from brautodrive.cab_display.etcs_dmi import _compact_dmi_log
from brautodrive.cab_display.telemetry import CabTelemetry
from brautodrive.digit_templates import _RAW_TEMPLATES_HEX, TMPL_H, TMPL_W, match_speed_digits
from brautodrive.ocr import has_stop_mark, parse_signal_distance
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


class TestDigitTemplatesAndOCR(unittest.TestCase):
    def _compose_digits_image(self, text: str, color=(255, 255, 255), bg=(40, 40, 48)) -> Image.Image:
        # Render digits from the stored templates onto a realistic dark HUD background
        glyph_w, glyph_h = 8, 12
        gap = 2
        pad_x, pad_y = 6, 3
        w = pad_x * 2 + len(text) * glyph_w + max(0, len(text) - 1) * gap
        h = pad_y * 2 + glyph_h
        arr = np.zeros((h, w, 3), dtype=np.float32)
        arr[:, :] = bg
        x = pad_x
        for ch in text:
            t = np.frombuffer(_RAW_TEMPLATES_HEX[ch], dtype=np.uint8).reshape(TMPL_H, TMPL_W)
            pil = Image.fromarray(t, mode="L").resize((glyph_w, glyph_h), Image.Resampling.BILINEAR)
            alpha = np.asarray(pil, dtype=np.float32) / 255.0
            for c in range(3):
                arr[pad_y : pad_y + glyph_h, x : x + glyph_w, c] = (
                    bg[c] * (1.0 - alpha) + color[c] * alpha
                )
            x += glyph_w + gap
        return Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), mode="RGB")

    def test_template_matcher_white_and_red_digits(self):
        for s in ("0", "4", "15", "41", "65", "80", "125"):
            img = self._compose_digits_image(s, color=(250, 250, 250))
            val, raw, score = match_speed_digits(img)
            self.assertEqual(val, int(s), f"Failed white digit match for {s}")
            self.assertEqual(raw, s)
            self.assertGreater(score, 0.90)

        # Red speed limit '125' with multiples_of_5=True
        red_img = self._compose_digits_image("125", color=(225, 110, 120))
        val, raw, _ = match_speed_digits(red_img, multiples_of_5=True)
        self.assertEqual(val, 125)
        self.assertEqual(raw, "125")

    def test_template_matcher_rejects_blank(self):
        blank = Image.new("RGB", (32, 16), (40, 40, 48))
        val, raw, score = match_speed_digits(blank)
        self.assertIsNone(val)
        self.assertEqual(raw, "")
        self.assertEqual(score, 0.0)

    def test_parse_signal_distance_footage_edge_cases(self):
        _, u1, m1 = parse_signal_distance("inl40m")
        self.assertEqual(u1, "m")
        self.assertAlmostEqual(m1, 140.0)

        _, u2, m2 = parse_signal_distance("inIm")
        self.assertEqual(u2, "m")
        self.assertAlmostEqual(m2, 1.0)

        mi3, u3, _ = parse_signal_distance("ind0.25mi")
        self.assertEqual(u3, "mi")
        self.assertAlmostEqual(mi3, 0.25)

        mi4, u4, _ = parse_signal_distance("ind014mi1")
        self.assertEqual(u4, "mi")
        self.assertAlmostEqual(mi4, 0.14)

    def test_has_stop_mark_black_plaque_car_stop(self):
        # Black square plaque in upper half with white '5-6' strokes on dark grey card
        img = Image.new("RGB", (73, 70), (52, 52, 60))
        d = ImageDraw.Draw(img)
        d.rectangle([20, 4, 54, 34], fill=(8, 8, 10))
        # Draw white strokes resembling '5-6'
        d.rectangle([24, 10, 31, 12], fill=(235, 235, 235))
        d.rectangle([24, 15, 31, 17], fill=(235, 235, 235))
        d.rectangle([24, 20, 31, 22], fill=(235, 235, 235))
        d.rectangle([35, 15, 38, 17], fill=(235, 235, 235))
        d.rectangle([42, 10, 49, 12], fill=(235, 235, 235))
        d.rectangle([42, 15, 49, 17], fill=(235, 235, 235))
        d.rectangle([42, 20, 49, 22], fill=(235, 235, 235))
        self.assertTrue(has_stop_mark(img))

        # Plain dark signal housing with no white glyphs must remain False
        dark_sig = Image.new("RGB", (73, 70), (52, 52, 60))
        dd = ImageDraw.Draw(dark_sig)
        dd.rectangle([20, 4, 54, 34], fill=(8, 8, 10))
        self.assertFalse(has_stop_mark(dark_sig))


class TestCautionSignalTracker(unittest.TestCase):
    def test_monotonic_ratchet_and_dropout_dead_reckoning(self):
        tr = CautionSignalTracker()
        # Approaching Single Yellow at 0.30 mi doing 65 mph
        cap1, _, _ = tr.update(
            now=10.0, eff_y=1, has_red=False, has_green=False, stop_mark=False, shunt_sig=False,
            dist_mi=0.30, spd_mph=65.0, civil_ref_mph=125.0, a_decel=0.55, advanced_mode=True,
        )
        self.assertIsNotNone(cap1)
        # Brief 1.0s distance OCR dropout should dead-reckon smoothly (not jump to 42 and then back up!)
        cap_drop, _, _ = tr.update(
            now=11.0, eff_y=1, has_red=False, has_green=False, stop_mark=False, shunt_sig=False,
            dist_mi=None, spd_mph=62.0, civil_ref_mph=125.0, a_decel=0.55, advanced_mode=True,
        )
        self.assertIsNotNone(cap_drop)
        self.assertLessEqual(cap_drop, cap1)
        self.assertGreater(cap_drop, 42)  # Dead-reckoned, not snapped straight to 42

        # Even if distance parses slightly higher due to jitter on same signal, ratchet never climbs
        cap_jitter, _, _ = tr.update(
            now=11.5, eff_y=1, has_red=False, has_green=False, stop_mark=False, shunt_sig=False,
            dist_mi=0.35, spd_mph=60.0, civil_ref_mph=125.0, a_decel=0.55, advanced_mode=True,
        )
        self.assertLessEqual(cap_jitter, cap_drop)

    def test_releases_on_aspect_upgrade_and_new_block(self):
        tr = CautionSignalTracker()
        # Close Single Yellow -> capped near 42
        cap_y, f45, _ = tr.update(
            now=20.0, eff_y=1, has_red=False, has_green=False, stop_mark=False, shunt_sig=False,
            dist_mi=0.05, spd_mph=45.0, civil_ref_mph=125.0, a_decel=0.55, advanced_mode=True,
        )
        self.assertLessEqual(cap_y, 45)
        self.assertTrue(f45)

        # Signal upgrades Single Yellow -> Double Yellow: must immediately allow > 65 mph envelope
        cap_yy, f45_yy, _ = tr.update(
            now=21.0, eff_y=2, has_red=False, has_green=False, stop_mark=False, shunt_sig=False,
            dist_mi=0.45, spd_mph=45.0, civil_ref_mph=125.0, a_decel=0.55, advanced_mode=True,
        )
        self.assertFalse(f45_yy)
        self.assertGreater(cap_yy, 65)

        # Now pass a Single Yellow (0.04 mi) into a NEW long block (0.50 mi Single Yellow)
        tr.update(
            now=30.0, eff_y=1, has_red=False, has_green=False, stop_mark=False, shunt_sig=False,
            dist_mi=0.04, spd_mph=43.0, civil_ref_mph=125.0, a_decel=0.55, advanced_mode=True,
        )
        cap_next, _, _ = tr.update(
            now=32.0, eff_y=1, has_red=False, has_green=False, stop_mark=False, shunt_sig=False,
            dist_mi=0.50, spd_mph=43.0, civil_ref_mph=125.0, a_decel=0.55, advanced_mode=True,
        )
        self.assertGreater(cap_next, 60)  # Released for the new 0.50 mi block

        # Green resets completely
        cap_g, _, _ = tr.update(
            now=33.0, eff_y=0, has_red=False, has_green=True, stop_mark=False, shunt_sig=False,
            dist_mi=0.40, spd_mph=60.0, civil_ref_mph=125.0, a_decel=0.55, advanced_mode=True,
        )
        self.assertIsNone(cap_g)


class TestATPEmergencyBrakeAndDMI(unittest.TestCase):
    def test_atp_eb_triggers_on_imminent_spad_and_releases(self):
        ctrl = ATOController(ATOParams(a_service=0.72, a_max_brake=1.05))
        # L031 scenario: 18 mph with 32 m to Red signal -> a_req > a_max_brake -> EB!
        dec = ctrl.step(
            now_speed_mph=18.0,
            target_speed_mph=80.0,
            now_t=10.0,
            red_dist_m=32.0,
        )
        self.assertTrue(dec.emergency_brake)
        self.assertEqual(dec.regime, "eb")
        self.assertEqual(dec.handle, -1.0)

        # Comes to a standstill -> EB releases to hold
        dec_stop = ctrl.step(
            now_speed_mph=0.0,
            target_speed_mph=0.0,
            now_t=13.0,
            force_stop=True,
            red_dist_m=5.0,
        )
        self.assertFalse(dec_stop.emergency_brake)
        self.assertEqual(dec_stop.regime, "hold")

    def test_throttle_apply_emergency_brake_sends_e_and_releases(self):
        sender = _RecordingSender()
        prof = TrainProfile(
            id="class_43", name="Class 43", control_mode="two_handle",
            notched_power=True, power_notches=5, notched_brakes=True, brake_notches=6,
            brake_apply_key="a", brake_release_key="d",
        )
        tc = AdvancedThrottleController(prof, sender=sender)
        self.assertTrue(tc.apply_emergency_brake(True))
        self.assertTrue(tc.eb_active)
        self.assertEqual(tc.format_handle(), "EB")
        self.assertEqual(sender.keys[-2:], [("down", "e"), ("up", "e")])

        self.assertTrue(tc.apply_emergency_brake(False))
        self.assertFalse(tc.eb_active)
        self.assertEqual(sender.keys[-1], ("press", "d"))

    def test_compact_dmi_log_and_aws_caution_telemetry(self):
        raw = "[04:33:14] 進階油門（Class 43） [brake]：現速 125 -> 目標 70，手柄調整至 B6/6"
        compact = _compact_dmi_log(raw, max_cols=38)
        self.assertIn("125→70", compact)
        self.assertIn("B6/6", compact)
        self.assertLessEqual(len(compact), 38)

        tel = CabTelemetry(aws_trig=False, aws_caution=True)
        self.assertTrue(tel.aws_caution)
        self.assertFalse(tel.aws_trig)

    def test_no_eb_on_distant_station_stop_mark_and_caution_brakes_tightly(self):
        ctrl = ATOController(ATOParams(a_service=0.72, a_max_brake=1.05, overspeed_brake_margin_mph=5.0))
        # Rosebury Park 13:10 scenario: 32 mph at 104 m stop mark must use service brake, NOT EB
        dec = ctrl.step(
            now_speed_mph=32.0,
            target_speed_mph=60.0,
            now_t=10.0,
            stop_mark=True,
            stop_dist_m=104.0,
        )
        self.assertFalse(dec.emergency_brake)
        self.assertNotEqual(dec.regime, "eb")
        self.assertLess(dec.handle, 0.0)

        # Single Yellow 09:15 scenario: 50 mph with 45 mph caution target must brake (not coast!)
        ctrl2 = ATOController(ATOParams(overspeed_brake_margin_mph=5.0))
        dec_y = ctrl2.step(
            now_speed_mph=50.0,
            target_speed_mph=45.0,
            now_t=20.0,
            caution_active=True,
        )
        self.assertEqual(dec_y.regime, "brake")
        self.assertLess(dec_y.handle, 0.0)

        # Brief 1-frame stop_mark flicker at 145 m must hold/dead-reckon stop_dist_m (not drop to None)
        sd, _, _ = resolve_stop_mark_control(
            stop_mark=False,
            dist_mi=None,
            at_plat=False,
            now=101.0,
            spd_mph=42.0,
            last_stop_mark_m=153.0,
            last_stop_mark_t=100.0,
            nodist_since=100.5,
        )
        self.assertIsNotNone(sd)
        self.assertGreater(sd, 100.0)

    def test_decimal_m_treated_as_miles_and_inlOm_as_10m(self):
        # Truncated 'mi' -> 'm' on decimals must NEVER parse as sub-meter distance
        for raw, expected_mi in [
            ("in 0.46m", 0.46),
            ("in0.44m", 0.44),
            ("in 0.08m", 0.08),
            ("in 0.04m", 0.04),
            ("in 0.0Imi", 0.01),
            ("ind.4Imi", 0.41),
            ("indO.27mi", 0.27),
        ]:
            mi, unit, m = parse_signal_distance(raw)
            self.assertEqual(unit, "mi", raw)
            self.assertAlmostEqual(mi, expected_mi, places=3, msg=raw)
            self.assertGreater(m, 10.0, msg=raw)

        # 'inlOm' -> 'in 10 m'
        mi, unit, m = parse_signal_distance("inlOm")
        self.assertEqual(unit, "m")
        self.assertAlmostEqual(m, 10.0, places=2)

    def test_brake_curve_recorder_ignores_partial_release_lag_and_caps_service(self):
        from brautodrive.ato import BrakeCurveRecorder

        rec = BrakeCurveRecorder()
        # Steady full brake builds a realistic estimate (~0.75 m/s^2)
        rec.observe(45.0, -0.78, 0.03, -1.0, 10.0)
        self.assertIsNone(rec.observe(43.0, -0.78, 0.03, -1.0, 10.5))
        ema1 = rec.observe(41.0, -0.78, 0.03, -1.0, 11.2)
        self.assertIsNotNone(ema1)
        self.assertAlmostEqual(ema1, 0.75, places=2)

        # Partial release to B30% with stale -0.75 m/s^2 decel must be ignored
        # (both because handle changed and because brake_mag < 0.40)
        self.assertIsNone(rec.observe(38.0, -0.75, 0.03, -0.30, 11.6))
        self.assertIsNone(rec.observe(36.0, -0.75, 0.03, -0.45, 11.8))
        # Even if high brake estimates are loaded, effective_service_decel never exceeds default_service
        rec_hi = BrakeCurveRecorder({"low": {"a_max": 1.60, "samples": 10}})
        eff_svc = rec_hi.effective_service_decel(25.0, default_service=0.72, default_max=1.05)
        self.assertLessEqual(eff_svc, 0.72)

    def test_shunt_and_low_speed_never_accelerate_above_limit(self):
        ctrl = ATOController(ATOParams(cruise_grace_mph=3.5, overspeed_brake_margin_mph=5.0, speed_buffer_mph=0.5))
        # 15 mph shunt zone at 15 mph: must NOT accelerate to 18 mph
        dec = ctrl.step(now_speed_mph=15.0, target_speed_mph=15.0, now_t=10.0, shunt_sig=True)
        self.assertLessEqual(dec.handle, 0.0)
        self.assertLessEqual(dec.v_ref_mph, 15.0)

        # 18 mph in a 15 mph shunt zone: must brake (not coast!)
        dec_over = ctrl.step(now_speed_mph=18.0, target_speed_mph=15.0, now_t=11.0, shunt_sig=True)
        self.assertLess(dec_over.handle, 0.0)
        self.assertEqual(dec_over.regime, "brake")

    def test_eb_cuts_power_first_and_gauge_sync_clears_stale_eb(self):
        sender = _RecordingSender()
        prof = TrainProfile(
            id="class_800", name="Class 800", control_mode="combined",
            notched_power=True, power_notches=4, notched_brakes=False,
            power_delay_ms=10, brake_delay_ms=10,
        )
        tc = AdvancedThrottleController(prof, sender=sender)
        tc.power_pos = 0.5  # P2/4
        self.assertTrue(tc.apply_emergency_brake(True))
        self.assertTrue(tc.eb_active)
        # Must unwind power ('s') BEFORE holding 'e'
        down_e_idx = sender.keys.index(("down", "e"))
        self.assertIn(("press", "s"), sender.keys[:down_e_idx])

        # If real HUD gauge shows handle is only at B40%, stale eb_active clears
        tc.sync_from_gauge(-0.40)
        self.assertFalse(tc.eb_active)

    def test_xdotool_sender_has_thread_lock(self):
        from brautodrive.input_backend import XdotoolKeySender

        s = XdotoolKeySender(display=":99")
        with s.target_window():
            self.assertTrue(hasattr(s, "_lock"))

    def test_standstill_hold_keeps_firm_brake_without_micro_nudging(self):
        ctrl = ATOController(ATOParams(hold_brake_pos=-0.55))
        # Already at B50% (within 12% of B55%): keep -0.50 instead of nudging to -0.55
        dec_ok = ctrl.step(
            now_speed_mph=0.0,
            target_speed_mph=45.0,
            now_t=10.0,
            force_stop=True,
            actual_handle=-0.50,
        )
        self.assertEqual(dec_ok.regime, "hold")
        self.assertAlmostEqual(dec_ok.handle, -0.50, places=2)

        # Too light (B20%): firm up to hold_brake_pos (-0.55)
        dec_weak = ctrl.step(
            now_speed_mph=0.0,
            target_speed_mph=45.0,
            now_t=11.0,
            force_stop=True,
            actual_handle=-0.20,
        )
        self.assertEqual(dec_weak.regime, "hold")
        self.assertAlmostEqual(dec_weak.handle, -0.55, places=2)

    def test_red_light_approach_does_not_crawl_slowly_far_from_signal(self):
        # Clip D (N406 at 0.73 mi / 1175 m, 90 mph limit, 15 mph): must accelerate to 30 mph, not coast
        ctrl = ATOController()
        dec_far = ctrl.step(now_speed_mph=15.0, target_speed_mph=90.0, now_t=10.0, red_dist_m=1175.0)
        self.assertGreater(dec_far.handle, 0.0)
        self.assertIsNotNone(dec_far.v_ref_mph)
        self.assertAlmostEqual(dec_far.v_ref_mph, 30.0, places=1)

        # Clip E (red_beyond_plat: L335 at 740 m, Freston Jct platform start at 306 m, 12 mph):
        # must accelerate up to min(plat_entry_speed_mph, eoa_max_accel_mph) instead of coasting at 12 mph
        ctrl2 = ATOController()
        dec_plat = ctrl2.step(
            now_speed_mph=12.0,
            target_speed_mph=125.0,
            now_t=20.0,
            red_dist_m=740.0,
            plat_start_dist_m=306.0,
        )
        self.assertGreater(dec_plat.handle, 0.0)
        self.assertIsNotNone(dec_plat.v_ref_mph)
        self.assertGreaterEqual(dec_plat.v_ref_mph, 24.0)

    def test_freston_junction_ocr_slips_and_post_dropout_teleport_guard(self):
        from brautodrive.hud_pipeline import HudLoopState, update_distance_state

        # 'linism' (actual 'in 115m') must NEVER misparse as 15m
        self.assertEqual(parse_signal_distance("linism", allow_plain_meters=True), (None, None, None))

        # 3-digit 1xx m OCR slips from Freston Junction platform approach must parse accurately
        for raw, expected_m in [
            ("inll6m", 116.0),
            ("inll3m", 113.0),
            ("inllim", 111.0),
            ("inl0Sm.", 105.0),
            ("inlo3m", 103.0),
            ("inlOIm", 101.0),
        ]:
            _, unit, meters = parse_signal_distance(raw, allow_plain_meters=True)
            self.assertEqual(unit, "m", raw)
            self.assertAlmostEqual(meters, expected_m, places=1, msg=raw)

        # Even after a > 1.5 s OCR dropout clears last_dist_mi, a single-frame teleport
        # from 120 m -> 15 m must still be rejected using last_valid_dist_m
        st = HudLoopState()
        d0, _ = update_distance_state(
            st, now=100.0, dist_read="in120m", p_mi=120.0 / 1609.344, p_unit="m", p_m=120.0,
            spd=21, has_red_sig=False, at_plat=True, stop_mark=True, creep_active=False,
        )
        self.assertAlmostEqual(d0 * 1609.344, 120.0, places=1)
        # 1.8 s dropout clears last_dist_mi to None
        d_drop, _ = update_distance_state(
            st, now=101.8, dist_read="inloom", p_mi=None, p_unit=None, p_m=None,
            spd=21, has_red_sig=False, at_plat=True, stop_mark=True, creep_active=False,
        )
        self.assertIsNone(d_drop)
        # Single-frame bogus 15 m right after dropout must be rejected (still None)
        d_glitch, _ = update_distance_state(
            st, now=102.0, dist_read="in15m", p_mi=15.0 / 1609.344, p_unit="m", p_m=15.0,
            spd=21, has_red_sig=False, at_plat=True, stop_mark=True, creep_active=False,
        )
        self.assertIsNone(d_glitch)

        # Non-live (dead-reckoned) stop_dist_m must never confirm stop-mark EB
        ato = ATOController()
        for t in (10.0, 10.3, 10.6):
            dec = ato.step(
                now_speed_mph=21.0, target_speed_mph=125.0, now_t=t,
                stop_mark=True, stop_dist_m=12.0, stop_dist_live=False,
            )
            self.assertFalse(dec.emergency_brake)

    def test_post_red_signal_close_to_station_accelerates_to_proper_pace(self):
        from brautodrive.ato import resolve_stop_mark_control

        # 1. Stopped at 0 mph close to station (plat_start_dist_m=150m <= 0.20mi, so caller passes no_accel=True)
        #    after red signal clears (red_dist_m=None): must accelerate briskly toward plat_entry_speed_mph (25 mph)
        ctrl = ATOController()
        dec_zero = ctrl.step(
            now_speed_mph=0.0,
            target_speed_mph=60.0,
            now_t=10.0,
            no_accel=True,
            plat_start_dist_m=150.0,
            at_plat=False,
        )
        self.assertGreater(dec_zero.handle, 0.5, f"Stayed stationary after red cleared near station: {dec_zero}")
        self.assertIsNotNone(dec_zero.v_ref_mph)
        self.assertAlmostEqual(dec_zero.v_ref_mph, 25.0, places=1)

        # Still accelerates at 10 mph, but does NOT surge when already fast (35 mph)
        dec_slow = ctrl.step(
            now_speed_mph=10.0,
            target_speed_mph=60.0,
            now_t=11.0,
            no_accel=True,
            plat_start_dist_m=140.0,
            at_plat=False,
        )
        self.assertGreater(dec_slow.handle, 0.3, f"Failed to accelerate from 10 mph near station: {dec_slow}")
        dec_fast = ATOController().step(
            now_speed_mph=35.0,
            target_speed_mph=60.0,
            now_t=10.0,
            no_accel=True,
            plat_start_dist_m=150.0,
            at_plat=False,
        )
        self.assertLessEqual(dec_fast.handle, 0.0, f"Surged at high speed near station: {dec_fast}")

        # 2. red_beyond_plat with no_accel=True at 12 mph must still accelerate up to 25 mph (not stall at 12 mph)
        dec_rbp = ATOController().step(
            now_speed_mph=12.0,
            target_speed_mph=90.0,
            now_t=10.0,
            no_accel=True,
            red_dist_m=400.0,
            plat_start_dist_m=180.0,
            at_plat=False,
        )
        self.assertGreater(dec_rbp.handle, 0.3, f"Stalled at 12 mph with red_beyond_plat: {dec_rbp}")
        self.assertAlmostEqual(dec_rbp.v_ref_mph, 25.0, places=1)

        # 3. Stop mark visible after red clears (e.g. 150 m or 80 m ahead) at 5 mph:
        #    must NOT cut power at 4-5 mph due to Davis s_coast_m; must accelerate up to 12 mph
        for dist_m in (150.0, 80.0):
            dec_sm = ATOController().step(
                now_speed_mph=5.0,
                target_speed_mph=45.0,
                now_t=10.0,
                no_accel=True,
                stop_dist_m=dist_m,
                plat_start_dist_m=max(0.0, dist_m - 60.0),
                stop_mark=True,
                at_plat=False,
            )
            self.assertGreater(dec_sm.handle, 0.2, f"Cut power at 5 mph with stop mark at {dist_m}m: {dec_sm}")
            self.assertAlmostEqual(dec_sm.v_ref_mph, 12.0, places=1)

        # 4. Live stop mark <= 45 m (e.g. 30 m) before platform at 0 mph after red clears:
        #    must draw forward cleanly (up to 8 mph) instead of staying stationary
        sm_dist, sm_force, sm_no_accel = resolve_stop_mark_control(
            stop_mark=True,
            dist_mi=30.0 / 1609.344,
            at_plat=False,
            now=10.0,
            spd_mph=0.0,
            last_stop_mark_m=None,
            last_stop_mark_t=0.0,
            nodist_since=0.0,
        )
        self.assertFalse(sm_force)
        self.assertFalse(sm_no_accel)
        dec_close_sm = ATOController().step(
            now_speed_mph=0.0,
            target_speed_mph=45.0,
            now_t=10.0,
            no_accel=True,
            stop_dist_m=sm_dist,
            plat_start_dist_m=15.0,
            stop_mark=True,
            at_plat=False,
            stop_dist_live=True,
        )
        self.assertGreater(dec_close_sm.handle, 0.2, f"Stayed stationary 30m from stop mark: {dec_close_sm}")
        self.assertAlmostEqual(dec_close_sm.v_ref_mph, 8.0, places=1)

        # 5. Safety invariants must still hold:
        #    - Red signal before platform -> never accelerate
        dec_red_before = ATOController().step(
            now_speed_mph=0.0, target_speed_mph=60.0, now_t=10.0,
            no_accel=True, red_dist_m=50.0, plat_start_dist_m=150.0, at_plat=False,
        )
        self.assertLessEqual(dec_red_before.handle, 0.0)
        #    - Stop mark with unreadable distance -> never accelerate even with plat_start_dist_m
        dec_sm_nodist = ATOController().step(
            now_speed_mph=0.0, target_speed_mph=60.0, now_t=10.0,
            no_accel=True, stop_dist_m=None, plat_start_dist_m=150.0, stop_mark=True, at_plat=False,
        )
        self.assertLessEqual(dec_sm_nodist.handle, 0.0)
        #    - Stop mark <= 45 m while already at_plat -> never accelerate
        dec_at_plat_sm = ATOController().step(
            now_speed_mph=5.0, target_speed_mph=45.0, now_t=10.0,
            no_accel=True, stop_dist_m=30.0, stop_mark=True, at_plat=True, stop_dist_live=True,
        )
        self.assertLessEqual(dec_at_plat_sm.handle, 0.0)


if __name__ == "__main__":
    unittest.main()
