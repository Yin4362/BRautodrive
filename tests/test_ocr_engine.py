"""Tests for in-process libtesseract engine, blank-crop fast-exit, and RegionOCRCache."""

import os
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

from brautodrive.ocr import ocr_dist_variants, ocr_img, ocr_speed_digits
from brautodrive.ocr_engine import RegionOCRCache, get_ocr_engine, ocr_recognize, reset_ocr_engine


class TestOCREngineAndCache(unittest.TestCase):
    def test_region_cache_hits_on_identical_and_tiny_jitter(self) -> None:
        cache = RegionOCRCache(max_age_s=2.0)
        calls = 0

        def compute(_im):
            nonlocal calls
            calls += 1
            return f"val-{calls}"

        img1 = Image.new("RGB", (40, 20), (20, 20, 20))
        img2 = img1.copy()
        # Subtle 1-level brightness jitter (e.g. compositor noise)
        img3 = Image.new("RGB", (40, 20), (21, 21, 21))

        self.assertEqual(cache.get_or_compute("spd", img1, compute, now=1.0), "val-1")
        self.assertEqual(cache.get_or_compute("spd", img2, compute, now=1.1), "val-1")
        self.assertEqual(cache.get_or_compute("spd", img3, compute, now=1.2), "val-1")
        self.assertEqual(calls, 1)
        self.assertEqual(cache.hits, 2)
        self.assertEqual(cache.misses, 1)

    def test_region_cache_busts_on_small_digit_change(self) -> None:
        cache = RegionOCRCache(max_age_s=5.0)
        calls = 0

        def compute(_im):
            nonlocal calls
            calls += 1
            return calls

        base = Image.new("RGB", (120, 24), (15, 15, 15))
        changed = base.copy()
        draw = ImageDraw.Draw(changed)
        # Draw a thin 2x12 stroke (simulating a single digit changing)
        draw.rectangle([10, 5, 11, 16], fill=(240, 240, 240))

        self.assertEqual(cache.get_or_compute("arrsta", base, compute, now=1.0), 1)
        self.assertEqual(cache.get_or_compute("arrsta", changed, compute, now=1.1), 2)
        self.assertEqual(calls, 2)

    def test_region_cache_respects_ttl_and_clear(self) -> None:
        cache = RegionOCRCache(max_age_s=1.0)
        calls = 0

        def compute(_im):
            nonlocal calls
            calls += 1
            return calls

        img = Image.new("RGB", (32, 16), (10, 10, 10))
        self.assertEqual(cache.get_or_compute("k", img, compute, now=10.0), 1)
        self.assertEqual(cache.get_or_compute("k", img, compute, now=10.5), 1)
        # Expired
        self.assertEqual(cache.get_or_compute("k", img, compute, now=11.5), 2)
        # Explicit clear
        cache.clear()
        self.assertEqual(cache.get_or_compute("k", img, compute, now=11.6), 3)

    def test_blank_crop_fast_exit_skips_ocr_completely(self) -> None:
        blank = Image.new("RGB", (73, 20), (18, 18, 18))
        with patch("brautodrive.ocr.ocr_recognize", side_effect=AssertionError("OCR should not run on blank crop")):
            self.assertEqual(ocr_img(blank, inv=True), "")
            self.assertEqual(ocr_dist_variants(blank), "")
            self.assertEqual(ocr_speed_digits(blank, inv=True), (None, ""))

    def test_pytesseract_fallback_when_env_forces_pytesseract(self) -> None:
        img = Image.new("L", (40, 20), 255)
        with patch.dict(os.environ, {"BRAUTODRIVE_OCR_BACKEND": "pytesseract"}):
            self.assertIsNone(get_ocr_engine())
            with patch("brautodrive.ocr_engine.pytesseract.image_to_string", return_value=" 45 \n") as mock_i2s:
                out = ocr_recognize(img, psm=7, whitelist="0123456789")
                self.assertEqual(out, "45")
                mock_i2s.assert_called_once()
        reset_ocr_engine()

    def test_region_cache_per_call_max_age_override(self) -> None:
        cache = RegionOCRCache(max_age_s=1.0)
        calls = 0

        def compute(_im):
            nonlocal calls
            calls += 1
            return calls

        img = Image.new("RGB", (32, 16), (10, 10, 10))
        self.assertEqual(cache.get_or_compute("lim", img, compute, now=1.0, max_age_s=8.0), 1)
        self.assertEqual(cache.get_or_compute("lim", img, compute, now=7.5, max_age_s=8.0), 1)
        self.assertEqual(cache.get_or_compute("lim", img, compute, now=10.0, max_age_s=8.0), 2)

    def test_win32_sendinput_key_sender_uses_scancodes(self) -> None:
        from brautodrive.input_backend import Win32SendInputKeySender

        recorded = []

        class _FakeUser32:
            def MapVirtualKeyW(self, vk, mode):
                return 0x11 if vk == ord("W") else 0x48

            def SendInput(self, count, ptr, size):
                inp = ptr._obj
                recorded.append((inp.type, inp.ii.ki.wVk, inp.ii.ki.wScan, inp.ii.ki.dwFlags))
                return count

        sender = Win32SendInputKeySender(user32=_FakeUser32())
        sender.key_down("w")
        sender.key_up("w")
        sender.key_down("up")
        self.assertEqual(recorded[0], (1, 0, 0x11, Win32SendInputKeySender.KEYEVENTF_SCANCODE))
        self.assertEqual(
            recorded[1],
            (1, 0, 0x11, Win32SendInputKeySender.KEYEVENTF_SCANCODE | Win32SendInputKeySender.KEYEVENTF_KEYUP),
        )
        self.assertEqual(
            recorded[2],
            (1, 0, 0x48, Win32SendInputKeySender.KEYEVENTF_SCANCODE | Win32SendInputKeySender.KEYEVENTF_EXTENDEDKEY),
        )

    def test_hud_strip_clustering_and_cropped_frame(self) -> None:
        from brautodrive.capture import _CroppedFrame, _cluster_region_strips

        # Bottom HUD boxes + top remindUI banner should cluster into 2 tight strips (<5% of 4K)
        boxes = [
            {"left": 97, "top": 2080, "width": 50, "height": 29},
            {"left": 97, "top": 2113, "width": 45, "height": 23},
            {"left": 243, "top": 1930, "width": 140, "height": 164},
            {"left": 1761, "top": 58, "width": 312, "height": 77},
        ]
        clusters = _cluster_region_strips(boxes, 3840, 2160)
        self.assertEqual(len(clusters), 2)
        total_area = sum((r - l) * (b - t) for l, t, r, b in clusters)
        self.assertLess(total_area / (3840 * 2160), 0.05)

        strip_img = Image.new("RGB", (300, 220), (10, 20, 30))
        ImageDraw.Draw(strip_img).rectangle((5, 5, 15, 15), fill=(200, 100, 50))
        cf = _CroppedFrame((3840, 2160), [(90, 1925, 390, 2145, strip_img)])
        cropped = cf.crop((95, 1930, 105, 1940))
        self.assertEqual(cropped.size, (10, 10))
        self.assertEqual(cropped.getpixel((2, 2)), (200, 100, 50))


if __name__ == "__main__":
    unittest.main()
