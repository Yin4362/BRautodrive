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


if __name__ == "__main__":
    unittest.main()
