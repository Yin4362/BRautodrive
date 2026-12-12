"""Headless unit tests for region profile persistence and RegionEditor geometry/preview logic."""

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from brautodrive.profiles import (
    RegionProfile,
    delete_region_profile,
    load_region_profiles,
    save_region_profiles,
    slugify_profile_name,
    upsert_region_profile,
)
from brautodrive.region_editor import (
    CanvasViewport,
    REGION_SPEC_MAP,
    REQUIRED_REGION_KEYS,
    apply_move,
    apply_resize,
    evaluate_region_preview,
    hit_test_box,
    normalize_box,
    scale_regions_to_size,
    validate_profile_regions,
)


def _sample_regions() -> dict[str, dict[str, int]]:
    return {
        key: {"left": 10 + i * 20, "top": 20, "width": 50, "height": 25}
        for i, key in enumerate(REQUIRED_REGION_KEYS)
    }


class TestRegionProfilePersistence(unittest.TestCase):
    def test_roundtrip_save_upsert_and_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "regions.json")
            p1 = RegionProfile(
                name="test_1080p",
                description="Test 1080p",
                reference_size=(1920, 1080),
                regions=_sample_regions(),
                min_dot_area=6,
                ocr_scale=4,
                ocr_border=16,
                ocr_median_filter=False,
            )
            save_region_profiles({"test_1080p": p1}, default_linux="test_1080p", default_win32="test_1080p", path=path)

            loaded, default_name = load_region_profiles(path)
            self.assertEqual(default_name, "test_1080p")
            self.assertIn("test_1080p", loaded)
            self.assertEqual(loaded["test_1080p"].reference_size, (1920, 1080))
            self.assertEqual(loaded["test_1080p"].regions["now_speed"], p1.regions["now_speed"])
            self.assertEqual(loaded["test_1080p"].ocr_border, 16)
            self.assertFalse(loaded["test_1080p"].ocr_median_filter)

            # Upsert a second profile and set as default
            p2 = RegionProfile(
                name="test_1440p",
                description="Test 1440p",
                reference_size=(2560, 1440),
                regions=_sample_regions(),
            )
            profiles, new_default = upsert_region_profile(p2, set_as_default=True, path=path)
            self.assertEqual(set(profiles.keys()), {"test_1080p", "test_1440p"})
            self.assertEqual(new_default, "test_1440p")

            # Verify JSON uses [x1, y1, x2, y2] format
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            box = p2.regions["depart"]
            self.assertEqual(
                raw["profiles"]["test_1440p"]["regions"]["depart"],
                [box["left"], box["top"], box["left"] + box["width"], box["top"] + box["height"]],
            )

            # Delete default profile -> default falls back to remaining profile
            profiles_after, fallback_default = delete_region_profile("test_1440p", path=path)
            self.assertEqual(list(profiles_after.keys()), ["test_1080p"])
            self.assertEqual(fallback_default, "test_1080p")

            # Refuses to delete last profile
            with self.assertRaises(ValueError):
                delete_region_profile("test_1080p", path=path)

    def test_slugify_profile_name(self):
        self.assertEqual(slugify_profile_name("Win 1440p (Borderless)"), "win_1440p_borderless")
        self.assertEqual(slugify_profile_name("   "), "custom_region")


class TestRegionEditorGeometry(unittest.TestCase):
    def test_viewport_roundtrip_and_zoom_at_cursor(self):
        vp = CanvasViewport(1920, 1080)
        vp.fit_to_canvas(960, 540, margin=0)
        self.assertAlmostEqual(vp.zoom, 0.5)
        cx, cy = vp.image_to_canvas(400, 300)
        ix, iy = vp.canvas_to_image(cx, cy)
        self.assertAlmostEqual(ix, 400.0)
        self.assertAlmostEqual(iy, 300.0)

        # Zooming at (200, 150) keeps the image coordinate under (200, 150) fixed
        before = vp.canvas_to_image(200, 150)
        vp.zoom_at(200, 150, 2.5)
        after = vp.canvas_to_image(200, 150)
        self.assertAlmostEqual(before[0], after[0], places=6)
        self.assertAlmostEqual(before[1], after[1], places=6)

    def test_normalize_box_clamping_and_min_size(self):
        # Inverted drag
        box = normalize_box(200, 150, 100, 50, img_w=1920, img_h=1080)
        self.assertEqual(box, {"left": 100, "top": 50, "width": 100, "height": 100})

        # Out-of-bounds clamping
        clamped = normalize_box(-20, -10, 2000, 1200, img_w=1920, img_h=1080)
        self.assertEqual(clamped, {"left": 0, "top": 0, "width": 1920, "height": 1080})

        # Too small -> None
        self.assertIsNone(normalize_box(50, 50, 51, 51, img_w=1920, img_h=1080, min_size=2))

    def test_scale_regions_to_size(self):
        src_regs = {"now_speed": {"left": 100, "top": 200, "width": 50, "height": 20}}
        scaled = scale_regions_to_size(src_regs, (1920, 1080), (3840, 2160))
        self.assertEqual(scaled["now_speed"], {"left": 200, "top": 400, "width": 100, "height": 40})

    def test_hit_test_handles_move_and_draw(self):
        boxes = {
            "outer": (10.0, 10.0, 200.0, 200.0),
            "inner": (50.0, 50.0, 90.0, 90.0),
        }
        # Handle on selected box
        act, key, handle = hit_test_box(50.0, 50.0, boxes, selected_key="inner")
        self.assertEqual((act, key, handle), ("resize", "inner", "nw"))

        # Interior prefers smaller box when neither is selected
        act, key, handle = hit_test_box(70.0, 70.0, boxes, selected_key=None)
        self.assertEqual((act, key, handle), ("move", "inner", None))

        # Empty space -> draw
        act, key, handle = hit_test_box(300.0, 300.0, boxes, selected_key="inner")
        self.assertEqual((act, key, handle), ("draw", None, None))

    def test_hit_test_small_box_allows_center_move_and_exterior_resize(self):
        # 16x8 canvas-pixel box (typical now_speed at ~50% fit zoom)
        boxes = {"now_speed": (100.0, 100.0, 116.0, 108.0)}
        # Center of tiny box must be draggable (move), not trapped by handles
        act, key, handle = hit_test_box(108.0, 104.0, boxes, selected_key="now_speed")
        self.assertEqual((act, key, handle), ("move", "now_speed", None))
        # Exact corner still resizes
        act, key, handle = hit_test_box(100.0, 100.0, boxes, selected_key="now_speed")
        self.assertEqual((act, key, handle), ("resize", "now_speed", "nw"))
        # Slightly outside corner/edge still resizes using full handle_px
        act, key, handle = hit_test_box(96.0, 96.0, boxes, selected_key="now_speed")
        self.assertEqual((act, key, handle), ("resize", "now_speed", "nw"))
        act, key, handle = hit_test_box(108.0, 96.0, boxes, selected_key="now_speed")
        self.assertEqual((act, key, handle), ("resize", "now_speed", "n"))

    def test_apply_move_and_resize(self):
        orig = {"left": 100, "top": 100, "width": 40, "height": 20}
        moved = apply_move(orig, -150, 50, img_w=200, img_h=200)
        self.assertEqual(moved, {"left": 0, "top": 150, "width": 40, "height": 20})

        resized_se = apply_resize(orig, "se", 15, 10, img_w=200, img_h=200)
        self.assertEqual(resized_se, {"left": 100, "top": 100, "width": 55, "height": 30})

        resized_nw = apply_resize(orig, "nw", 10, 5, img_w=200, img_h=200)
        self.assertEqual(resized_nw, {"left": 110, "top": 105, "width": 30, "height": 15})


class TestRegionValidationAndPreview(unittest.TestCase):
    def test_validate_profile_regions(self):
        regs = _sample_regions()
        self.assertEqual(validate_profile_regions(regs), [])
        del regs["now_speed"]
        self.assertEqual(validate_profile_regions(regs), ["now_speed"])

    def test_evaluate_signal_and_throttle_preview(self):
        prof = RegionProfile(
            name="p",
            description="p",
            reference_size=(1920, 1080),
            regions=_sample_regions(),
            min_dot_area=6,
        )

        # Synthetic green signal dot
        sig_img = Image.new("RGB", (70, 70), (20, 20, 20))
        ImageDraw.Draw(sig_img).ellipse((25, 25, 40, 40), fill=(40, 220, 60))
        sig_res = evaluate_region_preview("signal", sig_img, prof)
        self.assertIn("G:1", sig_res)
        self.assertIn("StopMark: False", sig_res)

        # Synthetic throttle bar near top (high power)
        thr_img = Image.new("RGB", (70, 115), (30, 30, 30))
        ImageDraw.Draw(thr_img).rectangle((56, 15, 68, 22), fill=(220, 30, 30))
        thr_res = evaluate_region_preview("throttle_gauge", thr_img, prof)
        self.assertIn("Throttle: +", thr_res)

        # Two-handle optional specs exist and are non-required
        self.assertIn("brake_gauge", REGION_SPEC_MAP)
        self.assertIn("power_gauge", REGION_SPEC_MAP)
        self.assertNotIn("brake_gauge", REQUIRED_REGION_KEYS)
        self.assertNotIn("power_gauge", REQUIRED_REGION_KEYS)

        # Synthetic two-handle brake bar (red bar in right half near middle)
        brk_img = Image.new("RGB", (70, 115), (30, 30, 30))
        ImageDraw.Draw(brk_img).rectangle((42, 55, 62, 62), fill=(220, 30, 30))
        brk_res = evaluate_region_preview("brake_gauge", brk_img, prof)
        self.assertIn("Brake:", brk_res)
        self.assertNotIn("未偵測到", brk_res)

        # Synthetic two-handle power bar (dark vertical track with grey knob)
        pwr_img = Image.new("RGB", (70, 115), (60, 60, 60))
        draw_pwr = ImageDraw.Draw(pwr_img)
        draw_pwr.rectangle((38, 10, 52, 108), fill=(18, 18, 18))
        draw_pwr.rectangle((36, 40, 54, 48), fill=(160, 160, 160))
        pwr_res = evaluate_region_preview("power_gauge", pwr_img, prof)
        self.assertIn("Power:", pwr_res)
        self.assertNotIn("未偵測到", pwr_res)

    def test_evaluate_remind_and_clock_preview(self):
        prof = RegionProfile(name="p", description="p", reference_size=(1920, 1080), regions=_sample_regions())
        img = Image.new("RGB", (120, 40), (0, 0, 0))
        with patch("brautodrive.region_editor.ocr_img", return_value="[Q] Cancel AWS"):
            res = evaluate_region_preview("remindUI", img, prof)
        self.assertIn("Remind:", res)
        self.assertIn("cancel_aws", res)

        with patch("brautodrive.region_editor.ocr_img", return_value="12:34:56") as mock_ocr:
            clk = evaluate_region_preview("current_hms", img, prof)
        self.assertIn("Clock: '12:34:56'", clk)
        self.assertEqual(mock_ocr.call_args.args[1], "0123456789:")

    def test_window_defaults_to_toplevel_and_does_not_destroy_master_on_close(self):
        from unittest.mock import MagicMock
        from brautodrive.region_editor import RegionEditorWindow

        fake_root = MagicMock()
        fake_toplevel = MagicMock()
        with (
            patch("brautodrive.region_editor.tk.Toplevel", return_value=fake_toplevel) as mock_tl,
            patch.object(RegionEditorWindow, "_build_ui"),
            patch.object(RegionEditorWindow, "_load_profile_into_ui"),
            patch.object(RegionEditorWindow, "_bind_events"),
        ):
            ed = RegionEditorWindow(fake_root)
            self.assertFalse(ed.is_standalone)
            self.assertIs(ed.win, fake_toplevel)
            mock_tl.assert_called_once_with(fake_root)

            ed._on_close()
            fake_toplevel.destroy.assert_called_once()
            fake_root.destroy.assert_not_called()

    def test_evaluate_ocr_handles_exception_gracefully(self):
        prof = RegionProfile(name="p", description="p", reference_size=(1920, 1080), regions=_sample_regions())
        img = Image.new("RGB", (60, 20), (0, 0, 0))
        with patch("brautodrive.region_editor.ocr_img", side_effect=RuntimeError("tesseract missing")):
            res = evaluate_region_preview("depart", img, prof)
        self.assertIn("OCR 錯誤", res)
        self.assertIn("tesseract missing", res)

    def test_goa4_regions_present_in_profiles_and_specs_and_respected_by_vision(self):
        from brautodrive.goa4_vision import RouteScreen, detect_consist_stats, detect_screen
        from brautodrive.profiles import GOA4_REGION_KEYS

        profiles, _ = load_region_profiles()
        for key in GOA4_REGION_KEYS:
            self.assertIn(key, REGION_SPEC_MAP)
        for name, prof in profiles.items():
            for key in GOA4_REGION_KEYS:
                self.assertIn(key, prof.regions, f"Missing {key} in profile {name}")

        # Verify detect_screen respects custom goa4_start_btn outside default bottom bar
        img = Image.new("RGB", (1000, 600), (15, 18, 22))
        draw = ImageDraw.Draw(img)
        # Put green pill in top-left (outside default bottom bar 0.30..0.70, 0.88..1.00)
        draw.rectangle((40, 40, 220, 90), fill=(38, 178, 86))
        with patch("brautodrive.goa4_vision._ocr_crop", return_value="Start Route"):
            det_default = detect_screen(img)
            self.assertEqual(det_default.screen, RouteScreen.NONE)
            det_custom = detect_screen(
                img,
                regions={"goa4_start_btn": {"left": 20, "top": 20, "width": 240, "height": 100}},
            )
            self.assertEqual(det_custom.screen, RouteScreen.CONFIRM_START)
            self.assertIsNotNone(det_custom.action_button)
            self.assertAlmostEqual(det_custom.action_button[0], 130.0, delta=2.0)

        # Verify detect_consist_stats respects custom consist_stats region
        panel_text = (
            "Consist Stats\n"
            "Top Speed 125 mph\n"
            "Acceleration 0.75 m/s2\n"
            "Braking 1.00 m/s2\n"
            "Length 130 m\n"
            "Coaches 5\n"
        )
        with patch("brautodrive.goa4_vision._ocr_crop", return_value=panel_text) as mock_ocr:
            stats = detect_consist_stats(
                img,
                regions={"consist_stats": {"left": 10, "top": 10, "width": 200, "height": 180}},
            )
            self.assertIsNotNone(stats)
            self.assertEqual(stats.top_speed_mph, 125)
            cropped = mock_ocr.call_args.args[0]
            self.assertEqual(cropped.size, (200, 180))


if __name__ == "__main__":
    unittest.main()
