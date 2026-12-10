"""Unit tests for GoA4 vision: screen detection, card segmentation, badges, and Consist Stats."""

import unittest

from PIL import Image, ImageDraw, ImageFont

from brautodrive.goa4_vision import (
    ConsistStats,
    RouteCard,
    RouteScreen,
    ScreenDetection,
    _classify_badges,
    detect_consist_stats,
    detect_screen,
    parse_card_text,
    parse_consist_stats_text,
)


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in (
        "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/TTF/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/noto/NotoSans-Bold.ttf",
    ):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _draw_centered_text(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: tuple[int, int, int] = (255, 255, 255),
) -> None:
    x1, y1, x2, y2 = box
    tb = draw.textbbox((0, 0), text, font=font)
    tw = tb[2] - tb[0]
    th = tb[3] - tb[1]
    tx = x1 + (x2 - x1 - tw) // 2
    ty = y1 + (y2 - y1 - th) // 2
    draw.text((tx, ty), text, fill=fill, font=font)


class TestParseCardText(unittest.TestCase):
    def test_destination_card_with_ranges_and_badges(self):
        parsed = parse_card_text(
            "Cuffley",
            "506 - 536   50 - 65 mins",
            ("Intercity", "Semifast"),
        )
        self.assertEqual(parsed["title"], "Cuffley")
        self.assertEqual(parsed["service_types"], ("Intercity", "Semifast"))
        self.assertEqual(parsed["coins_min"], 506)
        self.assertEqual(parsed["coins_max"], 536)
        self.assertEqual(parsed["mins_min"], 50)
        self.assertEqual(parsed["mins_max"], 65)
        self.assertIsNone(parsed["stops"])

    def test_destination_card_single_values(self):
        parsed = parse_card_text("Stonebrook Town", "552  67 mins", ("Regional",))
        self.assertEqual(parsed["title"], "Stonebrook Town")
        self.assertEqual(parsed["service_types"], ("Regional",))
        self.assertEqual(parsed["coins_min"], 552)
        self.assertEqual(parsed["coins_max"], 552)
        self.assertEqual(parsed["mins_min"], 67)
        self.assertEqual(parsed["mins_max"], 67)
        self.assertIsNone(parsed["stops"])

    def test_stopping_pattern_intercity(self):
        parsed = parse_card_text("Intercity (8 stops)", "506  50 mins", ())
        self.assertEqual(parsed["title"], "Intercity (8 stops)")
        self.assertEqual(parsed["service_types"], ("Intercity",))
        self.assertEqual(parsed["coins_min"], 506)
        self.assertEqual(parsed["coins_max"], 506)
        self.assertEqual(parsed["mins_min"], 50)
        self.assertEqual(parsed["mins_max"], 50)
        self.assertEqual(parsed["stops"], 8)

    def test_stopping_pattern_regional_overrides_ambiguous_blue_badge(self):
        parsed = parse_card_text("Regional (12 stops)", "410  48 mins", ("Semifast",))
        self.assertEqual(parsed["service_types"], ("Regional",))
        self.assertEqual(parsed["stops"], 12)

    def test_stopping_pattern_shuttle(self):
        parsed = parse_card_text("Shuttle (4 stops)", "120  15 mins", ())
        self.assertEqual(parsed["service_types"], ("Shuttle",))
        self.assertEqual(parsed["stops"], 4)

    def test_stopping_pattern_ecs_from_empty_title(self):
        parsed = parse_card_text("Empty (1 stop)", "45  8 mins", ())
        self.assertEqual(parsed["service_types"], ("ECS",))
        self.assertEqual(parsed["stops"], 1)

    def test_missing_numbers_handled_gracefully(self):
        parsed = parse_card_text("Pencarn", "67 mins", ("Intercity",))
        self.assertIsNone(parsed["coins_min"])
        self.assertIsNone(parsed["coins_max"])
        self.assertEqual(parsed["mins_min"], 67)
        self.assertEqual(parsed["mins_max"], 67)


class TestParseConsistStatsText(unittest.TestCase):
    def test_class_43_consist(self):
        raw = (
            "Consist Stats\n"
            "Top Speed 125 mph\n"
            "Acceleration 0.7 m/s²\n"
            "Braking 1.0 m/s²\n"
            "Length 126 m\n"
            "Coaches 6\n"
            "Diesel\n"
            "INTERCITY  SEMIFAST\n"
        )
        stats = parse_consist_stats_text(raw)
        self.assertIsInstance(stats, ConsistStats)
        assert stats is not None
        self.assertEqual(stats.top_speed_mph, 125)
        self.assertAlmostEqual(stats.acceleration_mps2, 0.7, places=2)
        self.assertAlmostEqual(stats.braking_mps2, 1.0, places=2)
        self.assertEqual(stats.length_m, 126)
        self.assertEqual(stats.coaches, 6)
        self.assertEqual(stats.power_modes, ("Diesel",))
        self.assertEqual(stats.service_types, ("Intercity", "Semifast"))

    def test_class_230_consist(self):
        raw = (
            "Consist Stats\n"
            "Top Speed 60 mph\n"
            "Acceleration 0.8 m/s2\n"
            "Braking 1.1 m/s2\n"
            "Length 54 m\n"
            "Coaches 3\n"
            "Electric (Battery)\n"
            "REGIONAL  SHUTTLE\n"
        )
        stats = parse_consist_stats_text(raw)
        assert stats is not None
        self.assertEqual(stats.top_speed_mph, 60)
        self.assertAlmostEqual(stats.acceleration_mps2, 0.8, places=2)
        self.assertAlmostEqual(stats.braking_mps2, 1.1, places=2)
        self.assertEqual(stats.length_m, 54)
        self.assertEqual(stats.coaches, 3)
        self.assertEqual(stats.power_modes, ("Electric (Battery)",))
        self.assertEqual(stats.service_types, ("Regional", "Shuttle"))

    def test_empty_consist_returns_none(self):
        raw = (
            "Consist Stats\n"
            "Top Speed 0 mph\n"
            "Acceleration 0.0 m/s²\n"
            "Braking 0.0 m/s²\n"
            "Length 0 m\n"
            "Coaches 0\n"
        )
        self.assertIsNone(parse_consist_stats_text(raw))


class TestDetectScreenSynthetic(unittest.TestCase):
    def _make_route_completed_frame(self, size: tuple[int, int] = (1920, 1046)) -> tuple[Image.Image, tuple[int, int, int, int]]:
        w, h = size
        img = Image.new("RGB", (w, h), (18, 22, 28))
        draw = ImageDraw.Draw(img)
        # Modal backdrop
        mx1, my1, mx2, my2 = int(w * 0.34), int(h * 0.24), int(w * 0.66), int(h * 0.76)
        draw.rounded_rectangle((mx1, my1, mx2, my2), radius=16, fill=(28, 32, 38), outline=(70, 75, 85), width=2)
        title_font = _load_font(max(18, int(h * 0.036)))
        btn_font = _load_font(max(14, int(h * 0.024)))
        _draw_centered_text(draw, (mx1, int(h * 0.27), mx2, int(h * 0.36)), "Route Completed", title_font)

        # Green "Choose Next Route" pill
        gx1, gy1, gx2, gy2 = int(w * 0.38), int(h * 0.56), int(w * 0.62), int(h * 0.625)
        draw.rounded_rectangle((gx1, gy1, gx2, gy2), radius=10, fill=(46, 160, 67))
        _draw_centered_text(draw, (gx1, gy1, gx2, gy2), "Choose Next Route", btn_font)

        # Red "Despawn" pill directly below
        rx1, ry1, rx2, ry2 = int(w * 0.38), int(h * 0.645), int(w * 0.62), int(h * 0.71)
        draw.rounded_rectangle((rx1, ry1, rx2, ry2), radius=10, fill=(195, 65, 65))
        _draw_centered_text(draw, (rx1, ry1, rx2, ry2), "Despawn", btn_font)
        return img, (gx1, gy1, gx2, gy2)

    def test_detect_route_completed_1080p(self):
        frame, (gx1, gy1, gx2, gy2) = self._make_route_completed_frame((1920, 1046))
        det = detect_screen(frame)
        self.assertIsInstance(det, ScreenDetection)
        self.assertEqual(det.screen, RouteScreen.ROUTE_COMPLETED)
        self.assertIsNotNone(det.action_button)
        assert det.action_button is not None
        ax, ay = det.action_button
        self.assertGreaterEqual(ax, gx1)
        self.assertLessEqual(ax, gx2)
        self.assertGreaterEqual(ay, gy1)
        self.assertLessEqual(ay, gy2)

    def test_detect_route_completed_4k(self):
        frame, (gx1, gy1, gx2, gy2) = self._make_route_completed_frame((3840, 2160))
        det = detect_screen(frame)
        self.assertEqual(det.screen, RouteScreen.ROUTE_COMPLETED)
        assert det.action_button is not None
        ax, ay = det.action_button
        self.assertTrue(gx1 <= ax <= gx2 and gy1 <= ay <= gy2)

    def test_detect_confirm_start(self):
        w, h = 1920, 1046
        img = Image.new("RGB", (w, h), (22, 26, 32))
        draw = ImageDraw.Draw(img)
        btn_font = _load_font(22)

        # Red "Cancel and Despawn" on the left side of bottom bar
        rx1, ry1, rx2, ry2 = int(w * 0.35), int(h * 0.92), int(w * 0.49), int(h * 0.975)
        draw.rounded_rectangle((rx1, ry1, rx2, ry2), radius=10, fill=(185, 60, 60))
        _draw_centered_text(draw, (rx1, ry1, rx2, ry2), "Cancel and Despawn", btn_font)

        # Green "Start Route" on the right side of bottom bar
        gx1, gy1, gx2, gy2 = int(w * 0.51), int(h * 0.92), int(w * 0.65), int(h * 0.975)
        draw.rounded_rectangle((gx1, gy1, gx2, gy2), radius=10, fill=(46, 165, 70))
        _draw_centered_text(draw, (gx1, gy1, gx2, gy2), "Start Route", btn_font)

        det = detect_screen(img)
        self.assertEqual(det.screen, RouteScreen.CONFIRM_START)
        assert det.action_button is not None
        ax, ay = det.action_button
        self.assertTrue(gx1 <= ax <= gx2 and gy1 <= ay <= gy2)

    def test_negative_plain_dark_and_esc_like_frames(self):
        dark = Image.new("RGB", (1920, 1046), (15, 18, 22))
        det_dark = detect_screen(dark)
        self.assertEqual(det_dark.screen, RouteScreen.NONE)
        self.assertIsNone(det_dark.action_button)

        # Esc-like menu: dark overlay with neutral grey/white buttons
        esc = Image.new("RGB", (1920, 1046), (20, 22, 26))
        draw = ImageDraw.Draw(esc)
        font = _load_font(26)
        draw.rectangle((480, 180, 1440, 860), fill=(35, 38, 44), outline=(80, 85, 95), width=2)
        _draw_centered_text(draw, (600, 220, 1320, 290), "Settings", font)
        draw.rounded_rectangle((700, 420, 1220, 490), radius=8, fill=(65, 70, 80))
        _draw_centered_text(draw, (700, 420, 1220, 490), "Resume", font)
        draw.rounded_rectangle((700, 520, 1220, 590), radius=8, fill=(65, 70, 80))
        _draw_centered_text(draw, (700, 520, 1220, 590), "Leave", font)

        det_esc = detect_screen(esc)
        self.assertEqual(det_esc.screen, RouteScreen.NONE)
        self.assertIsNone(det_esc.action_button)

    def test_detect_choose_destination_sidebar_and_cards(self):
        w, h = 1920, 1046
        img = Image.new("RGB", (w, h), (16, 19, 24))
        draw = ImageDraw.Draw(img)
        hdr_font = _load_font(22)
        title_font = _load_font(20)
        body_font = _load_font(16)
        badge_font = _load_font(14)

        # Left sidebar header
        draw.text((22, int(h * 0.06)), "From Norrington", fill=(220, 225, 235), font=body_font)
        draw.text((22, int(h * 0.13)), "Choose Destination", fill=(255, 255, 255), font=hdr_font)

        # Two dark rounded cards with lighter borders
        cards_spec = [
            (int(h * 0.24), int(h * 0.34), "Cuffley", "506 - 536   50 - 65 mins", [(220, 180, 40, "I")]),
            (int(h * 0.36), int(h * 0.46), "Pencarn", "320   35 mins", [(160, 80, 210, "S")]),
        ]
        for y1, y2, title, body, badges in cards_spec:
            x1, x2 = int(w * 0.01), int(w * 0.15)
            draw.rounded_rectangle((x1, y1, x2, y2), radius=8, fill=(36, 40, 48), outline=(78, 84, 96), width=2)
            bx = x1 + 10
            for r, g, b, letter in badges:
                draw.ellipse((bx, y1 + 8, bx + 22, y1 + 30), fill=(r, g, b))
                _draw_centered_text(draw, (bx, y1 + 8, bx + 22, y1 + 30), letter, badge_font)
                bx += 28
            draw.text((x1 + 10, y1 + 36), title, fill=(245, 245, 245), font=title_font)
            draw.text((x1 + 10, y1 + 68), body, fill=(210, 215, 225), font=body_font)

        det = detect_screen(img)
        self.assertEqual(det.screen, RouteScreen.CHOOSE_DESTINATION)
        self.assertIsNone(det.action_button)
        self.assertIsNotNone(det.sidebar_center)
        self.assertGreaterEqual(len(det.cards), 2)
        self.assertIsInstance(det.cards[0], RouteCard)
        self.assertIn("Intercity", det.cards[0].service_types)
        self.assertIn("Shuttle", det.cards[1].service_types)

    def test_detect_consist_stats_synthetic(self):
        w, h = 1920, 1046
        img = Image.new("RGB", (w, h), (16, 19, 24))
        draw = ImageDraw.Draw(img)
        font = _load_font(18)
        px1, py1, px2, py2 = int(w * 0.855), int(h * 0.09), int(w * 0.995), int(h * 0.41)
        draw.rectangle((px1, py1, px2, py2), fill=(26, 30, 36), outline=(70, 75, 85), width=2)
        lines = [
            "Consist Stats",
            "Top Speed 125 mph",
            "Acceleration 0.7 m/s2",
            "Braking 1.0 m/s2",
            "Length 126 m",
            "Coaches 6",
            "Diesel",
            "INTERCITY SEMIFAST",
        ]
        y = py1 + 12
        for line in lines:
            draw.text((px1 + 10, y), line, fill=(240, 245, 250), font=font)
            y += 34

        stats = detect_consist_stats(img)
        self.assertIsNotNone(stats)
        assert stats is not None
        self.assertEqual(stats.top_speed_mph, 125)
        self.assertAlmostEqual(stats.acceleration_mps2, 0.7, places=2)
        self.assertAlmostEqual(stats.braking_mps2, 1.0, places=2)
        self.assertEqual(stats.length_m, 126)
        self.assertEqual(stats.coaches, 6)
        self.assertIn("Diesel", stats.power_modes)
        self.assertIn("Intercity", stats.service_types)

        # Negative test on dark frame
        self.assertIsNone(detect_consist_stats(Image.new("RGB", (w, h), (15, 18, 22))))

    def test_detect_choose_pattern_and_blue_grey_badges(self):
        w, h = 1920, 1046
        img = Image.new("RGB", (w, h), (16, 19, 24))
        draw = ImageDraw.Draw(img)
        hdr_font = _load_font(20)
        title_font = _load_font(18)
        body_font = _load_font(15)
        badge_font = _load_font(16)

        draw.text((18, int(h * 0.13)), "Choose Stopping Pattern", fill=(255, 255, 255), font=hdr_font)

        cards_spec = [
            (int(h * 0.24), int(h * 0.34), "Semifast (5 stops)", "310   30 mins", [(40, 125, 220, "S")]),
            (int(h * 0.36), int(h * 0.46), "Regional (12 stops)", "420   48 mins", [(40, 125, 220, "R")]),
            (int(h * 0.48), int(h * 0.58), "Empty (1 stop)", "45   8 mins", [(175, 178, 182, "E")]),
        ]
        for y1, y2, title, body, badges in cards_spec:
            x1, x2 = int(w * 0.01), int(w * 0.15)
            draw.rounded_rectangle((x1, y1, x2, y2), radius=8, fill=(36, 40, 48), outline=(78, 84, 96), width=2)
            bx = x1 + 10
            for r, g, b, letter in badges:
                draw.ellipse((bx, y1 + 8, bx + 26, y1 + 34), fill=(r, g, b))
                _draw_centered_text(draw, (bx, y1 + 8, bx + 26, y1 + 34), letter, badge_font)
                bx += 32
            draw.text((x1 + 10, y1 + 38), title, fill=(245, 245, 245), font=title_font)
            draw.text((x1 + 10, y1 + 70), body, fill=(210, 215, 225), font=body_font)

        det = detect_screen(img)
        self.assertEqual(det.screen, RouteScreen.CHOOSE_PATTERN)
        self.assertIsNone(det.action_button)
        self.assertGreaterEqual(len(det.cards), 3)
        self.assertEqual(det.cards[0].service_types, ("Semifast",))
        self.assertEqual(det.cards[1].service_types, ("Regional",))
        self.assertEqual(det.cards[2].service_types, ("ECS",))

    def test_red_despawn_only_and_map_like_frames_return_none(self):
        w, h = 1920, 1046
        # Red-only Despawn / Cancel and Despawn frame must never return an action_button
        red_only = Image.new("RGB", (w, h), (20, 24, 30))
        draw = ImageDraw.Draw(red_only)
        font = _load_font(22)
        draw.rounded_rectangle((720, 620, 1200, 690), radius=10, fill=(195, 60, 60))
        _draw_centered_text(draw, (720, 620, 1200, 690), "Despawn", font)
        draw.rounded_rectangle((660, 955, 960, 1015), radius=10, fill=(195, 60, 60))
        _draw_centered_text(draw, (660, 955, 960, 1015), "Cancel and Despawn", font)
        det_red = detect_screen(red_only)
        self.assertEqual(det_red.screen, RouteScreen.NONE)
        self.assertIsNone(det_red.action_button)

        # Map-like frame with large green terrain patches and no valid OCR
        map_img = Image.new("RGB", (w, h), (34, 92, 42))
        mdraw = ImageDraw.Draw(map_img)
        mdraw.rectangle((500, 200, 1400, 800), fill=(52, 145, 64))
        mdraw.line((200, 100, 1700, 950), fill=(210, 210, 210), width=4)
        det_map = detect_screen(map_img)
        self.assertEqual(det_map.screen, RouteScreen.NONE)
        self.assertIsNone(det_map.action_button)

    def test_classify_all_five_service_badges(self):
        badge_font = _load_font(18)
        cases = [
            ((220, 180, 40), "I", "Intercity"),
            ((160, 80, 210), "S", "Shuttle"),
            ((175, 178, 182), "E", "ECS"),
            ((40, 125, 220), "S", "Semifast"),
            ((40, 125, 220), "R", "Regional"),
        ]
        for color, letter, expected in cases:
            with self.subTest(expected=expected):
                card = Image.new("RGB", (260, 100), (36, 40, 48))
                draw = ImageDraw.Draw(card)
                draw.ellipse((10, 8, 38, 36), fill=color)
                _draw_centered_text(draw, (10, 8, 38, 36), letter, badge_font)
                self.assertEqual(_classify_badges(card), (expected,))


if __name__ == "__main__":
    unittest.main()
