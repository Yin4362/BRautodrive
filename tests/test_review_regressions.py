"""Regression tests covering fixes from the whole-project code review (C1-C9, H1-H33, M1-M23)."""

from __future__ import annotations

import json
import math
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image, ImageDraw

from brautodrive.ato import (
    ATOController,
    ATOParams,
    CautionSignalTracker,
    resolve_stop_mark_control,
)
from brautodrive.cab_display.goa import GoADepartureController
from brautodrive.cab_display.hotkey import parse_hotkey_chord
from brautodrive.cab_display.telemetry import CabTelemetry, GoAMode
from brautodrive.capture import MssCapturer
from brautodrive.controls import SpeedLimitDebouncer, press_t3
from brautodrive.digit_templates import extract_hud_digit_map
from brautodrive.goa4 import GoA4Controller, STATE_CHOOSE_DESTINATION, STATE_IDLE, _fuzzy_match_station
from brautodrive.goa4_vision import (
    RouteCard,
    RouteScreen,
    ScreenDetection,
    _select_consensus_int,
)
from brautodrive.input_backend import (
    NullKeySender,
    XdotoolKeySender,
    create_key_sender,
)
from brautodrive.ocr import classify_remind_ui, parse_arrsta_dist
from brautodrive.ocr_engine import RegionOCRCache, _CtypesTesseractPool
from brautodrive.platform_win import score_target_window
from brautodrive.pointer_backend import Win32PointerSender
from brautodrive.power_mode import (
    ElectrificationMap,
    PowerModeController,
    infer_power_capabilities,
)
from brautodrive.profiles import (
    RegionProfile,
    TrainProfile,
    load_train_profiles,
)
from brautodrive.region_editor import normalize_box
from brautodrive.settings import AppSettings, GoA4Settings
from brautodrive.status import StatusLogBuffer, StatusSnapshot, compute_status_badges, infer_log_level
from brautodrive.throttle import AdvancedThrottleController


class _RecordingKeySender:
    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    def key_down(self, key: str) -> None:
        self.events.append(("down", key))

    def key_up(self, key: str) -> None:
        self.events.append(("up", key))

    def target_window(self):
        from contextlib import nullcontext
        return nullcontext()

    def close(self) -> None:
        pass


class _FakePointer:
    def __init__(self, click_ok: bool = True, scroll_ok: bool = True) -> None:
        self.click_ok = click_ok
        self.scroll_ok = scroll_ok
        self.clicks: list[tuple[int, int]] = []
        self.scrolls: list[tuple[int, int, int]] = []

    def click(self, x: float, y: float, frame_size=None, **_kw) -> bool:
        self.clicks.append((int(x), int(y)))
        return self.click_ok

    def scroll(self, x: float, y: float, clicks: int, frame_size=None, **_kw) -> bool:
        self.scrolls.append((int(x), int(y), clicks))
        return self.scroll_ok


class TestATORegressions(unittest.TestCase):
    def test_missing_speed_preserves_eb_and_service_braking(self) -> None:
        ato_eb = ATOController(ATOParams())
        dec_eb = ato_eb.step(now_speed_mph=None, target_speed_mph=60, now_t=1.0, in_eb=True)
        self.assertTrue(dec_eb.emergency_brake)
        self.assertEqual(dec_eb.regime, "eb")
        self.assertEqual(dec_eb.handle, -1.0)

        ato_red = ATOController(ATOParams())
        dec_red = ato_red.step(now_speed_mph=None, target_speed_mph=60, now_t=2.0, red_dist_m=150.0)
        self.assertLessEqual(dec_red.handle, -0.35)
        self.assertEqual(dec_red.regime, "brake")

    def test_overspeed_hysteresis_does_not_bounce_into_open_line_cruise(self) -> None:
        params = ATOParams(cruise_grace_mph=3.5, overspeed_brake_margin_mph=2.0)
        ato = ATOController(params)
        # Enter overspeed braking at 48.0 mph for a 45 mph limit
        dec1 = ato.step(now_speed_mph=48.0, target_speed_mph=45, now_t=1.0)
        self.assertLess(dec1.handle, 0.0)
        # At 46.5 mph (still above 45.0, within cruise_grace 48.5), must keep braking and NOT apply traction
        dec2 = ato.step(now_speed_mph=46.5, target_speed_mph=45, now_t=1.5)
        self.assertLessEqual(dec2.handle, 0.0)
        self.assertNotEqual(dec2.regime, "tract")
        # Once back to <= 45.0 mph, overspeed latch clears
        dec3 = ato.step(now_speed_mph=44.5, target_speed_mph=45, now_t=2.0)
        self.assertGreaterEqual(dec3.handle, 0.0)

    def test_plat_start_dist_disables_open_line_cruise_grace(self) -> None:
        params = ATOParams(cruise_grace_mph=3.5, overspeed_brake_margin_mph=2.0)
        ato = ATOController(params)
        # Approaching a platform 250 m ahead at 48.0 mph under 45 mph limit must brake, not cruise
        dec = ato.step(
            now_speed_mph=48.0,
            target_speed_mph=45,
            now_t=1.0,
            plat_start_dist_m=250.0,
        )
        self.assertLess(dec.handle, 0.0)

    def test_eb_excluded_from_brake_curve_recorder(self) -> None:
        ato = ATOController(ATOParams())
        ato.step(now_speed_mph=60.0, target_speed_mph=60, now_t=1.0, actual_handle=-1.0, in_eb=True)
        ato.step(now_speed_mph=45.0, target_speed_mph=60, now_t=2.5, actual_handle=-1.0, in_eb=True)
        self.assertEqual(ato.brake_curve.total_samples, 0)

    def test_simultaneous_distant_red_and_close_stop_mark_triggers_eb(self) -> None:
        ato = ATOController(ATOParams())
        # Two consecutive frames confirm ATP EB for close stop mark despite distant red signal
        ato.step(
            now_speed_mph=40.0,
            target_speed_mph=45,
            now_t=1.0,
            red_dist_m=500.0,
            stop_dist_m=15.0,
            stop_mark=True,
        )
        dec = ato.step(
            now_speed_mph=40.0,
            target_speed_mph=45,
            now_t=1.2,
            red_dist_m=14.0 if False else 500.0,
            stop_dist_m=12.0,
            stop_mark=True,
        )
        self.assertTrue(dec.emergency_brake)
        self.assertEqual(dec.regime, "eb")

    def test_resolve_stop_mark_control_at_plat_without_creep_or_dist(self) -> None:
        stop_dist_m, mark_force_stop, eff_no_accel = resolve_stop_mark_control(
            stop_mark=False,
            dist_mi=None,
            at_plat=True,
            now=10.0,
            spd_mph=12.0,
            last_stop_mark_m=None,
            last_stop_mark_t=0.0,
            nodist_since=0.0,
            door_prompt_seen=False,
            creep_forward=False,
        )
        self.assertIsNone(stop_dist_m)
        self.assertFalse(mark_force_stop)
        self.assertFalse(eff_no_accel)

    def test_caution_tracker_does_not_latch_fallback_and_handles_block_jump(self) -> None:
        tr = CautionSignalTracker()
        # Single yellow at 0.25 mi -> computes envelope cap (>42 mph) and latches it
        cap1, _, _ = tr.update(
            now=1.0, eff_y=1, has_red=False, has_green=False, stop_mark=False,
            shunt_sig=False, dist_mi=0.25, spd_mph=65.0, civil_ref_mph=90,
            a_decel=0.55, t_delay=0.8, advanced_mode=True,
        )
        self.assertIsNotNone(cap1)
        assert cap1 is not None
        self.assertGreater(cap1, 45)
        latched_before = tr.min_cap_mph
        # Missing speed for 1 frame returns fallback 42 but must NOT collapse min_cap_mph to 42
        cap_none, _, _ = tr.update(
            now=1.5, eff_y=1, has_red=False, has_green=False, stop_mark=False,
            shunt_sig=False, dist_mi=0.23, spd_mph=None, civil_ref_mph=90,
            a_decel=0.55, t_delay=0.8, advanced_mode=True,
        )
        self.assertEqual(cap_none, 42)
        self.assertEqual(tr.min_cap_mph, latched_before)
        # Sudden upward distance jump on single yellow (passed into new block) releases ratchet
        cap2, _, _ = tr.update(
            now=2.0, eff_y=1, has_red=False, has_green=False, stop_mark=False,
            shunt_sig=False, dist_mi=0.60, spd_mph=55.0, civil_ref_mph=90,
            a_decel=0.55, t_delay=0.8, advanced_mode=True,
        )
        self.assertTrue(cap2 is None or cap2 > cap1)

    def test_zero_timestamp_accel_estimate(self) -> None:
        ato = ATOController(ATOParams())
        ato.step(now_speed_mph=20.0, target_speed_mph=60, now_t=0.0)
        dec = ato.step(now_speed_mph=30.0, target_speed_mph=60, now_t=1.0)
        self.assertGreater(dec.a_hat, 0.0)


class TestThrottleAndControlsRegressions(unittest.TestCase):
    def test_unnotched_combined_return_to_zero_no_oversend_and_bypasses_deadband(self) -> None:
        prof = TrainProfile(
            id="unnotched_comb",
            name="Unnotched Combined",
            control_mode="combined",
            notched_power=False,
            notched_brakes=False,
            power_full_range_ms=1000,
            brake_full_range_ms=1000,
        )
        sender = _RecordingKeySender()
        ctrl = AdvancedThrottleController(prof, sender=sender)
        ctrl.power_pos = 0.04  # below 0.05 deadband, above 0.02 return-to-zero threshold
        moved = ctrl.apply_target_position(0.0)
        self.assertTrue(moved)
        self.assertEqual(ctrl.power_pos, 0.0)
        self.assertEqual(ctrl.brake_pos, 0.0)
        # Must press power_down ('s') without dipping into brake_pos
        self.assertTrue(any(ev == ("down", "s") for ev in sender.events))

    def test_apply_target_position_blocked_when_eb_active(self) -> None:
        prof = TrainProfile(id="t1", name="Test Train", control_mode="combined")
        sender = _RecordingKeySender()
        ctrl = AdvancedThrottleController(prof, sender=sender)
        ctrl.eb_active = True
        self.assertFalse(ctrl.apply_target_position(0.5))
        self.assertEqual(sender.events, [])

    def test_aborted_eb_engage_does_not_latch_eb_active(self) -> None:
        prof = TrainProfile(id="t1", name="Test Train", control_mode="combined")
        sender = _RecordingKeySender()
        ctrl = AdvancedThrottleController(prof, sender=sender)
        stop = threading.Event()
        stop.set()
        res = ctrl.apply_emergency_brake(True, force=False, stop_ev=stop)
        self.assertFalse(res)
        self.assertFalse(ctrl.eb_active)

    def test_eb_animation_grace_prevents_double_engage_and_triple_release(self) -> None:
        prof = TrainProfile(
            id="class_43",
            name="Class 43",
            control_mode="two_handle",
            power_notches=5,
            brake_notches=6,
            brake_delay_ms=1,
        )
        sender = _RecordingKeySender()
        ctrl = AdvancedThrottleController(prof, sender=sender)
        # Simulate just completed EB engage -> lagging gauge still shows in_eb=False
        ctrl.eb_active = True
        ctrl._eb_cmd_time = time.monotonic()
        ctrl._eb_cmd_target = True
        ctrl.sync_from_two_handle_gauges(0.0, 1.0, in_eb=False)
        self.assertTrue(ctrl.eb_active)
        # Once gauge catches up to in_eb=True, grace ends
        ctrl.sync_from_two_handle_gauges(0.0, 1.0, in_eb=True)
        self.assertFalse(ctrl.eb_grace_active(True))

        # Now release EB -> lagging gauge still shows in_eb=True must NOT re-latch EB
        released = ctrl.apply_emergency_brake(False)
        self.assertTrue(released)
        self.assertFalse(ctrl.eb_active)
        ctrl.sync_from_two_handle_gauges(0.0, 1.0, in_eb=True)
        self.assertFalse(ctrl.eb_active)
        self.assertTrue(ctrl.eb_grace_active(True))

    def test_ohle_traction_curve_inherits_default_samples(self) -> None:
        prof = TrainProfile(
            id="t_bi",
            name="Class 800",
            control_mode="combined",
            tract_curve={"low": {"a_max": 0.72, "samples": 10}},
        )
        ctrl = AdvancedThrottleController(prof, sender=_RecordingKeySender())
        ctrl.set_power_mode("ohle")
        self.assertEqual(ctrl.ato.tract_curve.total_samples, 10)
        ctrl.set_power_mode("diesel")
        self.assertEqual(ctrl.ato.tract_curve.total_samples, 0)

    def test_speed_limit_debouncer_clears_pending_on_none_gap(self) -> None:
        db = SpeedLimitDebouncer()
        self.assertEqual(db.update(60, False), (60, False))
        # Candidate 75 once, then None gap clears pending, then 75 once -> must still stay at 60
        self.assertEqual(db.update(75, False), (60, False))
        self.assertEqual(db.update(None, False), (None, False))
        self.assertEqual(db.update(75, False), (60, False))
        # Second consecutive 75 confirms
        self.assertEqual(db.update(75, False), (75, False))

    def test_press_t3_cancelled_by_stop_ev(self) -> None:
        stop = threading.Event()
        stop.set()
        t0 = time.monotonic()
        with patch("brautodrive.controls.press_key") as mock_pk:
            press_t3(stop_ev=stop)
        elapsed = time.monotonic() - t0
        mock_pk.assert_not_called()
        self.assertLess(elapsed, 0.25)


class TestPowerModeRegressions(unittest.TestCase):
    def test_unelectrified_spawn_does_not_emit_start_engines(self) -> None:
        emap = ElectrificationMap({"branch_sta": "none", "main_sta": "ohle"})
        ctrl = PowerModeController(["ohle", "diesel"], elec_map=emap)
        act = ctrl.step(
            now=10.0,
            current_station="Branch Sta",
            then_station="Main Sta",
            dist_mi=0.5,
            at_plat=False,
            speed_mph=35.0,
            target_speed_mph=60.0,
            handle_pos=0.5,
            a_hat=0.4,
            force_stop=False,
            hold_busy=False,
            no_power_now=False,
        )
        self.assertIsNone(act)
        self.assertFalse(ctrl.pan_up)
        self.assertTrue(ctrl.engine_on)

    def test_starting_engines_single_frame_dropout_debounced(self) -> None:
        emap = ElectrificationMap({"main_sta": "ohle", "branch_sta": "none"})
        ctrl = PowerModeController(["ohle", "diesel"], elec_map=emap)
        ctrl.pan_up = True
        ctrl.engine_on = False
        ctrl._phase = "to_offwire_wait_engine"
        ctrl._engine_start_t = 10.0
        ctrl.on_remind_flags({"starting_engines": True}, 10.5)
        # 1-frame OCR dropout at t=12.0s (< ENGINE_SPOOL_MIN_S=6.0) must NOT finish spooling
        ctrl.on_remind_flags({"starting_engines": False}, 12.0)
        self.assertEqual(ctrl._phase, "to_offwire_wait_engine")
        self.assertFalse(ctrl.engine_on)

    def test_boundary_approach_requires_at_plat(self) -> None:
        emap = ElectrificationMap({"branch_sta": "none", "boundary_sta": "boundary", "main_sta": "ohle"})
        ctrl = PowerModeController(["ohle", "diesel"], elec_map=emap)
        ctrl.pan_up = False
        ctrl.engine_on = True
        # Moving approaching boundary_sta (not at_plat) -> must NOT raise pan yet
        act_approach = ctrl.step(
            now=10.0,
            current_station="Boundary Sta",
            then_station="Main Sta",
            dist_mi=0.2,
            at_plat=False,
            speed_mph=20.0,
            target_speed_mph=45.0,
            handle_pos=0.0,
            a_hat=0.0,
            force_stop=False,
            hold_busy=False,
            no_power_now=False,
        )
        self.assertIsNone(act_approach)

    def test_electrification_map_rejects_generic_substrings(self) -> None:
        emap = ElectrificationMap({"norrington_junction": "ohle", "freston_junction": "none"})
        self.assertIsNone(emap.lookup("Junction"))
        self.assertIsNone(emap.lookup("Street"))
        self.assertIsNone(emap.lookup("Green"))
        self.assertEqual(emap.lookup("Norrington Junction"), "ohle")

    def test_infer_power_capabilities_80x_and_composite_profiles(self) -> None:
        self.assertEqual(infer_power_capabilities("Class 180/80X"), {"ohle", "diesel"})
        self.assertEqual(infer_power_capabilities("Class 231/745/755/756"), set())
        self.assertEqual(infer_power_capabilities("Class 756"), {"ohle", "diesel", "battery"})

    def test_ohle_station_before_offwire_does_not_prestart_early(self) -> None:
        emap = ElectrificationMap({"bawtry road": "ohle", "leaton": "boundary", "meryon": "none"})
        ctrl = PowerModeController(["ohle", "diesel"], elec_map=emap)
        ctrl.pan_up = True
        # Approaching Bawtry Road (OHLE) even if then_station is unelectrified must NOT pre-start engines
        act_ohle = ctrl.step(
            now=10.0,
            current_station="Bawtry Road",
            then_station="Meryon",
            dist_mi=0.6,
            at_plat=False,
            speed_mph=50.0,
        )
        self.assertIsNone(act_ohle)
        # Approaching Leaton (boundary) heading to another OHLE station must NOT switch
        act_via_leaton_ohle = ctrl.step(
            now=20.0,
            current_station="Leaton",
            then_station="Bawtry Road",
            dist_mi=0.6,
            at_plat=False,
            speed_mph=50.0,
        )
        self.assertIsNone(act_via_leaton_ohle)
        # Approaching Leaton (boundary) heading to Meryon (none) pre-starts and names Meryon
        act_via_leaton_none = ctrl.step(
            now=30.0,
            current_station="Leaton",
            then_station="Meryon",
            dist_mi=0.6,
            at_plat=False,
            speed_mph=50.0,
        )
        self.assertIsNotNone(act_via_leaton_none)
        self.assertEqual(act_via_leaton_none.flag, "start_engines")
        self.assertIn("Meryon", act_via_leaton_none.reason)
        self.assertNotIn("Leaton", act_via_leaton_none.reason)


class TestOCRAndCaptureRegressions(unittest.TestCase):
    def test_parse_arrsta_dist_decimal_m_is_miles(self) -> None:
        mi, lbl = parse_arrsta_dist("in 0.46m")
        self.assertAlmostEqual(mi, 0.46, places=4)
        self.assertEqual(lbl, "in 0.46mi")

    def test_classify_remind_ui_past_tense_negative(self) -> None:
        for txt in ("Pantograph raised", "Battery enabled", "Engines started", "Pantograph lowered"):
            flags = classify_remind_ui(txt)
            self.assertFalse(flags["raise_pantograph"], txt)
            self.assertFalse(flags["lower_pantograph"], txt)
            self.assertFalse(flags["enable_battery"], txt)
            self.assertFalse(flags["start_engines"], txt)

    def test_extract_hud_digit_map_white_digits_with_red_glow(self) -> None:
        img = Image.new("RGB", (60, 28), (15, 18, 22))
        draw = ImageDraw.Draw(img)
        # Bright white digits in center
        draw.rectangle((14, 6, 24, 22), fill=(250, 250, 250))
        draw.rectangle((30, 6, 40, 22), fill=(250, 250, 250))
        # Small red bezel glow on edge
        draw.rectangle((2, 2, 7, 10), fill=(230, 30, 30))
        dmap, mode = extract_hud_digit_map(img)
        self.assertEqual(mode, "white")
        self.assertIsNotNone(dmap)
        assert dmap is not None
        self.assertTrue(any(dmap[14, x] > 0.8 for x in range(14, 25)))

    def test_ctypes_tesseract_pool_close_wakes_waiters_no_deadlock(self) -> None:
        pool = object.__new__(_CtypesTesseractPool)
        pool._max_workers = 1
        pool._cond = threading.Condition()
        pool._idle = []
        pool._all = [MagicMock()]
        pool._creating = 0
        pool._closed = False

        res_box: list[object] = []

        def waiter() -> None:
            res_box.append(pool._acquire())

        t = threading.Thread(target=waiter, daemon=True)
        t.start()
        time.sleep(0.05)
        pool.close()
        t.join(timeout=1.0)
        self.assertFalse(t.is_alive(), "Waiter thread deadlocked after pool.close()")
        self.assertEqual(res_box, [None])

    def test_region_ocr_cache_busts_on_small_4k_digit_change(self) -> None:
        cache = RegionOCRCache()
        img1 = Image.new("RGB", (200, 80), (20, 20, 20))
        img2 = img1.copy()
        # Change 25 pixels (> max_changed_px=16) — tiny fraction (<0.2%) of 16000 px crop
        draw = ImageDraw.Draw(img2)
        draw.rectangle((50, 30, 54, 34), fill=(250, 250, 250))
        calls = [0]

        def compute(_im):
            calls[0] += 1
            return calls[0]

        r1 = cache.get_or_compute("k", img1, compute, now=1.0)
        r2 = cache.get_or_compute("k", img2, compute, now=1.1)
        self.assertEqual(r1, 1)
        self.assertEqual(r2, 2)

    def test_mss_capturer_negative_monitor_offset(self) -> None:
        cap = MssCapturer(monitor_index=2)
        fake_sct = MagicMock()
        fake_sct.monitors = [
            {"left": -1920, "top": 0, "width": 3840, "height": 1080},
            {"left": 0, "top": 0, "width": 1920, "height": 1080},
            {"left": -1920, "top": 0, "width": 1920, "height": 1080},
        ]
        grabbed_boxes: list[dict] = []

        def fake_grab(box):
            grabbed_boxes.append(dict(box))
            raw = MagicMock()
            raw.size = (box["width"], box["height"])
            raw.bgra = bytes([10, 20, 30, 255] * (box["width"] * box["height"]))
            return raw

        fake_sct.grab.side_effect = fake_grab
        cap._sct = fake_sct
        cap._monitor = fake_sct.monitors[2]

        hud = cap.grab_hud_frame([{"left": 100, "top": 200, "width": 40, "height": 20}])
        self.assertIsNotNone(hud)
        self.assertEqual(grabbed_boxes[0]["left"], -1820)
        self.assertEqual(grabbed_boxes[0]["top"], 200)
        cropped = hud.crop((100, 200, 140, 220))
        self.assertEqual(cropped.getpixel((10, 10)), (30, 20, 10))


class TestGoA4AndCabDisplayRegressions(unittest.TestCase):
    def test_goa4_transient_none_preserves_state_until_3_polls(self) -> None:
        ptr = _FakePointer()
        none_det = ScreenDetection(screen=RouteScreen.NONE)
        ctrl = GoA4Controller(
            GoA4Settings(poll_interval_sec=0.1, click_cooldown_sec=0.1),
            ptr,
            detector=lambda _f, _r=None: none_det,
        )
        ctrl.state = STATE_CHOOSE_DESTINATION
        frame = Image.new("RGB", (200, 100), (0, 0, 0))
        ctrl.step(frame, hud_visible=False, now=1.0, active=True)
        self.assertEqual(ctrl.state, STATE_CHOOSE_DESTINATION)
        ctrl.step(frame, hud_visible=False, now=1.2, active=True)
        self.assertEqual(ctrl.state, STATE_CHOOSE_DESTINATION)
        ctrl.step(frame, hud_visible=False, now=1.4, active=True)
        self.assertEqual(ctrl.state, STATE_IDLE)

    def test_goa4_failed_click_does_not_record_visit(self) -> None:
        ptr = _FakePointer(click_ok=False)
        card = RouteCard(
            index=0,
            bbox=(10, 10, 200, 80),
            center=(100.0, 45.0),
            title="Cuffley",
            service_types=("Regional",),
            coins_min=100,
            coins_max=100,
            mins_min=10,
            mins_max=10,
            stops=3,
            raw_text="Cuffley Regional 10 mins 3 stops 100",
        )
        det = ScreenDetection(screen=RouteScreen.CHOOSE_DESTINATION, cards=[card], action_button=(300.0, 350.0))
        ctrl = GoA4Controller(
            GoA4Settings(poll_interval_sec=0.1, click_cooldown_sec=0.1, max_retries=3, max_scrolls=0),
            ptr,
            detector=lambda _f, _r=None: det,
        )
        ctrl.state = STATE_CHOOSE_DESTINATION
        frame = Image.new("RGB", (600, 400), (0, 0, 0))
        ctrl.step(frame, hud_visible=False, now=2.0, active=True)
        self.assertEqual(ctrl._state_retries, 1)
        self.assertEqual(ctrl.visit_counts.get("cuffley", 0), 0)

    def test_goa4_fuzzy_match_and_consensus_int(self) -> None:
        self.assertFalse(_fuzzy_match_station("Oxford", ("ox",)))
        self.assertTrue(_fuzzy_match_station("Norrington Junction", ("Norrington",)))
        self.assertEqual(_select_consensus_int(["60", "60", "160", "60"]), 60)
        self.assertEqual(_select_consensus_int(["25", "25", "125", "25"]), 125)

    def test_goa2_close_doors_ready_blocks_departure_and_confirm(self) -> None:
        ctrl = GoADepartureController(GoAMode.GOA2)
        ctrl.update(
            auto_drive=True, speed_mph=0.0, at_plat=True,
            doors_open=False, open_doors_ready=False, close_doors_ready=True,
            signal_bell_ready=False, has_red=False, red_hold=False,
        )
        self.assertTrue(ctrl.is_holding_departure)
        self.assertFalse(ctrl.ready_to_depart)
        self.assertFalse(ctrl.confirm_departure())

    def test_cab_telemetry_target_speed_capped_by_effective_limit(self) -> None:
        tel = CabTelemetry(civil_limit_mph=100, yellow_limit_mph=90, sig_cap_mph=45)
        self.assertEqual(tel.target_speed_mph, 45)

    def test_status_log_buffer_thread_safety_eb_badge_and_log_level(self) -> None:
        buf = StatusLogBuffer(max_entries=50, dedup_window_s=0.1)
        errors: list[Exception] = []

        def writer(tid: int) -> None:
            try:
                for i in range(40):
                    buf.append(f"t{tid}-m{i}", now=float(i))
            except Exception as exc:
                errors.append(exc)

        def reader() -> None:
            try:
                for _ in range(40):
                    _ = [e.format() for e in buf.entries]
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(k,)) for k in range(3)]
        threads.append(threading.Thread(target=reader))
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])

        badges = compute_status_badges(StatusSnapshot(eb_active=True))
        self.assertIn("eb", [b.key for b in badges])
        self.assertEqual(infer_log_level("動力切換：自動關閉柴油引擎"), "action")
        self.assertEqual(infer_log_level("動力切換：自動關閉柴油引擎失敗"), "error")

    def test_parse_hotkey_chord_rejects_unmappable_tokens(self) -> None:
        self.assertEqual(parse_hotkey_chord("InvalidKey+Bogus"), ("lalt", "ralt"))
        self.assertEqual(parse_hotkey_chord("LAlt+Bogus+G"), ("lalt", "g"))


class TestInputPointerSettingsProfilesRegressions(unittest.TestCase):
    def test_win32_pointer_refuses_primary_fallback_when_geometry_missing(self) -> None:
        fake_user32 = MagicMock()
        sender = Win32PointerSender(user32=fake_user32, geometry_provider=lambda: None)
        self.assertFalse(sender.click(100, 100, (1920, 1080)))
        fake_user32.SendInput.assert_not_called()

    def test_xdotool_key_sender_double_dash_and_keysym(self) -> None:
        sender = XdotoolKeySender()
        with patch("brautodrive.input_backend.subprocess.run") as mock_run:
            sender.key_down("-")
            sender.key_up("-")
        self.assertEqual(mock_run.call_count, 2)
        cmd_down = mock_run.call_args_list[0].args[0]
        self.assertIn("--", cmd_down)
        self.assertEqual(cmd_down[-1], "minus")

    def test_xdotool_key_sender_focuses_window_and_uses_xtest(self) -> None:
        sender = XdotoolKeySender(display=":1", window_id="2097200")
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            res = MagicMock()
            res.returncode = 0
            res.stdout = "1\n" if cmd[:2] == ["xdotool", "getwindowfocus"] else ""
            res.stderr = ""
            return res

        with patch("brautodrive.input_backend.subprocess.run", side_effect=fake_run):
            with sender.target_window():
                sender.key_down("w")
                sender.key_up("w")

        self.assertIn(["xdotool", "getwindowfocus"], calls)
        self.assertIn(["xdotool", "windowfocus", "2097200"], calls)
        self.assertIn(["xdotool", "keydown", "--", "w"], calls)
        self.assertIn(["xdotool", "keyup", "--", "w"], calls)
        for c in calls:
            if c[1] in ("keydown", "keyup"):
                self.assertNotIn("--window", c)

    def test_xdotool_key_sender_retries_and_releases_stuck_key(self) -> None:
        sender = XdotoolKeySender(display=":1")
        outcomes = [
            MagicMock(returncode=1, stderr="transient"),
            MagicMock(returncode=0, stderr=""),
            MagicMock(returncode=0, stderr=""),
            MagicMock(returncode=0, stderr=""),
        ]
        with patch("brautodrive.input_backend.subprocess.run", side_effect=outcomes) as mock_run:
            sender.key_down("w")
            sender.key_down("w")
        cmds = [c.args[0] for c in mock_run.call_args_list]
        self.assertEqual(
            cmds,
            [
                ["xdotool", "keydown", "--", "w"],
                ["xdotool", "keydown", "--", "w"],
                ["xdotool", "keyup", "--", "w"],
                ["xdotool", "keydown", "--", "w"],
            ],
        )

    def test_xdotool_key_sender_enforces_min_hold_for_unfocused_xwayland(self) -> None:
        with patch.dict(os.environ, {"BRAUTODRIVE_X11_MIN_HOLD_MS": "75"}, clear=False):
            sender = XdotoolKeySender(display=":1")
        with (
            patch("brautodrive.input_backend.subprocess.run", return_value=MagicMock(returncode=0, stdout="1\n", stderr="")),
            patch("brautodrive.input_backend.time.sleep") as mock_sleep,
        ):
            sender.press_key("w", hold=0.03)
        mock_sleep.assert_called_once_with(0.075)

    def test_create_key_sender_auto_headless_linux_fallback(self) -> None:
        with (
            patch("brautodrive.input_backend.sys.platform", "linux"),
            patch.dict(os.environ, {"DISPLAY": "", "WAYLAND_DISPLAY": ""}, clear=False),
            patch("brautodrive.input_backend.shutil.which", return_value=None),
            patch("brautodrive.input_backend.EvdevKeySender", side_effect=OSError("no uinput")),
        ):
            sender = create_key_sender("auto")
            self.assertIsInstance(sender, NullKeySender)

    def test_score_target_window_no_roblox_boost_for_custom_target(self) -> None:
        self.assertIsNone(score_target_window("Roblox", "RobloxPlayerBeta.exe", ["notepad"]))
        score = score_target_window("Roblox", "RobloxPlayerBeta.exe", ["roblox"])
        self.assertIsNotNone(score)

    def test_settings_preserve_existing_and_sanitization(self) -> None:
        s = AppSettings.from_dict(
            {
                "a_service": 1.8,
                "a_max_brake": 1.0,
                "a_max_tract": True,  # bool must be rejected
                "window_alpha": float("nan"),
                "auto_focus": "false",
                "target_window": None,
                "goa4": {"min_duration_mins": 20, "max_duration_mins": 10},
            }
        )
        self.assertLessEqual(s.a_service, s.a_max_brake)
        self.assertAlmostEqual(s.a_max_tract, AppSettings().a_max_tract)
        self.assertAlmostEqual(s.window_alpha, AppSettings().window_alpha)
        self.assertFalse(s.auto_focus)
        self.assertEqual(s.target_window, "")
        self.assertLessEqual(s.goa4.min_duration_mins, s.goa4.max_duration_mins)

        with patch.dict(os.environ, {"BRAUTODRIVE_OCR_BACKEND": "pytesseract"}, clear=False):
            s.ocr_backend = "ctypes"
            s.apply_runtime_env(preserve_existing=True)
            self.assertEqual(os.environ["BRAUTODRIVE_OCR_BACKEND"], "pytesseract")
            s.apply_runtime_env(preserve_existing=False)
            self.assertEqual(os.environ["BRAUTODRIVE_OCR_BACKEND"], "ctypes")

    def test_profiles_corrupt_json_fallback_and_non_aliasing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = os.path.join(tmp, "trains.json")
            with open(bad, "w", encoding="utf-8") as f:
                f.write("{corrupt json!!!")
            profs, default_id = load_train_profiles(bad)
            self.assertTrue(len(profs) >= 1)
            self.assertTrue(bool(default_id))

        rp = RegionProfile(
            name="r",
            description="r",
            reference_size=(1920, 1080),
            regions={"now_speed": {"left": 10, "top": 20, "width": 30, "height": 15}},
        )
        out = rp.regions_for_control_mode("combined")
        out["now_speed"]["left"] = 999
        self.assertEqual(rp.regions["now_speed"]["left"], 10)

    def test_normalize_box_rejects_out_of_bounds_drag(self) -> None:
        self.assertIsNone(normalize_box(-50, 10, -10, 50, img_w=1920, img_h=1080))
        self.assertIsNone(normalize_box(1950, 10, 2000, 50, img_w=1920, img_h=1080))


if __name__ == "__main__":
    unittest.main()
