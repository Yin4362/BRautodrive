"""Unit tests for GoA4 vision: screen detection, card segmentation, badges, and Consist Stats."""

import random
import unittest

from PIL import Image, ImageDraw, ImageFont

from brautodrive.goa4 import GoA4Action, GoA4Controller, _cards_match, select_route_card
from brautodrive.goa4_vision import (
    ConsistStats,
    ConsistLength,
    RouteCard,
    RouteScreen,
    ScreenDetection,
    _classify_badges,
    _select_consensus_int,
    detect_consist_stats,
    detect_screen,
    find_guard_request_accept_button,
    parse_card_text,
    parse_consist_length_text,
    parse_consist_stats_text,
)
from brautodrive.pointer_backend import NullPointerSender
from brautodrive.settings import GoA4Settings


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

    def test_partial_consist_length_parsing_keeps_stats_api_strict(self):
        raw = "Consist Stats\nLength 126 m\nCoaches 6\nAcceleration 0.7 m/s²"
        self.assertEqual(parse_consist_length_text(raw), ConsistLength(126, 6))
        self.assertIsNone(parse_consist_stats_text(raw))
        self.assertEqual(parse_consist_length_text("Length 54 m"), ConsistLength(54, None))
        self.assertIsNone(parse_consist_length_text("Length 0 m\\nCoaches 0"))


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


def _make_card(
    index: int,
    title: str,
    service_types: tuple[str, ...] = ("Intercity",),
    coins: tuple[int | None, int | None] = (300, 300),
    mins: tuple[int | None, int | None] = (30, 30),
    stops: int | None = None,
    center: tuple[float, float] | None = None,
) -> RouteCard:
    y1 = 220 + index * 110
    y2 = y1 + 95
    cx, cy = center if center is not None else (150.0, (y1 + y2) / 2.0)
    return RouteCard(
        index=index,
        bbox=(20, y1, 280, y2),
        center=(cx, cy),
        title=title,
        service_types=service_types,
        coins_min=coins[0],
        coins_max=coins[1],
        mins_min=mins[0],
        mins_max=mins[1],
        stops=stops,
        raw_text=title,
    )


class TestSelectRouteCard(unittest.TestCase):
    def test_scoring_policies_coins_per_min_highest_coins_shortest_random(self):
        cards = [
            _make_card(0, "Alpha", coins=(200, 200), mins=(10, 10)),   # 20 cpm, 200 coins, 10 min
            _make_card(1, "Beta", coins=(600, 640), mins=(60, 60)),    # 10.3 cpm, 640 coins, 60 min
            _make_card(2, "Gamma", coins=(150, 150), mins=(8, 8)),     # 18.75 cpm, 150 coins, 8 min
            _make_card(3, "Unparsed", coins=(None, None), mins=(None, None)),
        ]

        c_cpm, _ = select_route_card(
            cards, GoA4Settings(policy="coins_per_min"), stage="destination", visit_counts={}, visit_order=[]
        )
        self.assertIsNotNone(c_cpm)
        assert c_cpm is not None
        self.assertEqual(c_cpm.title, "Alpha")

        c_high, _ = select_route_card(
            cards, GoA4Settings(policy="highest_coins"), stage="destination", visit_counts={}, visit_order=[]
        )
        assert c_high is not None
        self.assertEqual(c_high.title, "Beta")

        c_short, _ = select_route_card(
            cards, GoA4Settings(policy="shortest"), stage="destination", visit_counts={}, visit_order=[]
        )
        assert c_short is not None
        self.assertEqual(c_short.title, "Gamma")

        c_rand_a, _ = select_route_card(
            cards,
            GoA4Settings(policy="random"),
            stage="destination",
            visit_counts={},
            visit_order=[],
            rng=random.Random(7),
        )
        c_rand_b, _ = select_route_card(
            cards,
            GoA4Settings(policy="random"),
            stage="destination",
            visit_counts={},
            visit_order=[],
            rng=random.Random(7),
        )
        self.assertIsNotNone(c_rand_a)
        self.assertEqual(c_rand_a, c_rand_b)

    def test_service_types_filter(self):
        cards = [
            _make_card(0, "A", service_types=("Intercity",), coins=(500, 500), mins=(50, 50)),
            _make_card(1, "B", service_types=("Regional",), coins=(400, 400), mins=(45, 45)),
            _make_card(2, "C", service_types=("Shuttle",), coins=(120, 120), mins=(12, 12)),
            _make_card(3, "D", service_types=("ECS",), coins=(60, 60), mins=(8, 8)),
        ]
        for stype, expected_title in (
            ("Intercity", "A"),
            ("Regional", "B"),
            ("Shuttle", "C"),
            ("ECS", "D"),
        ):
            with self.subTest(service_type=stype):
                chosen, _ = select_route_card(
                    cards,
                    GoA4Settings(policy="highest_coins", service_types=[stype]),
                    stage="destination",
                    visit_counts={},
                    visit_order=[],
                )
                assert chosen is not None
                self.assertEqual(chosen.title, expected_title)

    def test_two_destination_shuttle_with_fuzzy_match(self):
        cards = [
            _make_card(0, "Norrington", coins=(900, 900), mins=(30, 30)),
            _make_card(1, "Cuffiey", coins=(400, 400), mins=(20, 20)),  # OCR typo for Cuffley
            _make_card(2, "Pencarn", coins=(300, 300), mins=(20, 20)),
        ]
        settings = GoA4Settings(
            policy="highest_coins",
            allowed_destinations=["Pencarn", "Cuffley"],
        )
        chosen, _ = select_route_card(cards, settings, stage="destination", visit_counts={}, visit_order=[])
        assert chosen is not None
        self.assertEqual(chosen.title, "Cuffiey")

    def test_excluded_destinations_blacklist(self):
        cards = [
            _make_card(0, "Cuffley", coins=(800, 800), mins=(20, 20)),
            _make_card(1, "Pencarn", coins=(300, 300), mins=(20, 20)),
        ]
        settings = GoA4Settings(policy="highest_coins", excluded_destinations=["Cuffley"])
        chosen, _ = select_route_card(cards, settings, stage="destination", visit_counts={}, visit_order=[])
        assert chosen is not None
        self.assertEqual(chosen.title, "Pencarn")

    def test_spread_mode_prefers_least_visited_then_least_recently_visited(self):
        cards = [
            _make_card(0, "Cuffley", coins=(900, 900), mins=(20, 20)),
            _make_card(1, "Pencarn", coins=(300, 300), mins=(20, 20)),
            _make_card(2, "Norrington", coins=(200, 200), mins=(20, 20)),
        ]
        settings = GoA4Settings(policy="highest_coins", spread_mode=True)

        # Norrington has 0 visits -> wins despite lowest coins
        chosen, _ = select_route_card(
            cards,
            settings,
            stage="destination",
            visit_counts={"Cuffley": 2, "Pencarn": 1},
            visit_order=["Cuffley", "Pencarn", "Cuffley"],
        )
        assert chosen is not None
        self.assertEqual(chosen.title, "Norrington")

        # All visited once -> least-recently-visited (Pencarn) wins
        chosen2, _ = select_route_card(
            cards,
            settings,
            stage="destination",
            visit_counts={"Cuffley": 1, "Pencarn": 1, "Norrington": 1},
            visit_order=["Pencarn", "Norrington", "Cuffley"],
        )
        assert chosen2 is not None
        self.assertEqual(chosen2.title, "Pencarn")

    def test_duration_and_stops_filters(self):
        dest_cards = [
            _make_card(0, "Short", coins=(300, 300), mins=(10, 10)),
            _make_card(1, "Medium", coins=(300, 300), mins=(25, 35)),
            _make_card(2, "Long", coins=(900, 900), mins=(70, 70)),
        ]
        chosen_dur, _ = select_route_card(
            dest_cards,
            GoA4Settings(policy="highest_coins", min_duration_mins=20, max_duration_mins=45),
            stage="destination",
            visit_counts={},
            visit_order=[],
        )
        assert chosen_dur is not None
        self.assertEqual(chosen_dur.title, "Medium")

        pattern_cards = [
            _make_card(0, "Intercity (3 stops)", coins=(500, 500), mins=(25, 25), stops=3),
            _make_card(1, "Semifast (7 stops)", coins=(400, 400), mins=(35, 35), stops=7),
            _make_card(2, "Regional (14 stops)", coins=(600, 600), mins=(55, 55), stops=14),
        ]
        chosen_stops, _ = select_route_card(
            pattern_cards,
            GoA4Settings(policy="highest_coins", min_stops=5, max_stops=10),
            stage="pattern",
            visit_counts={},
            visit_order=[],
        )
        assert chosen_stops is not None
        self.assertEqual(chosen_stops.title, "Semifast (7 stops)")

    def test_filter_fallback_relax_vs_stop(self):
        cards = [
            _make_card(0, "Pencarn", service_types=("Regional",), coins=(250, 250), mins=(60, 60)),
            _make_card(1, "Cuffley", service_types=("Intercity",), coins=(500, 500), mins=(60, 60)),
        ]
        # Strict filters match nothing because max_duration_mins=15
        stop_settings = GoA4Settings(
            policy="highest_coins",
            service_types=["Intercity"],
            max_duration_mins=15,
            filter_fallback="stop",
        )
        chosen_stop, reason_stop = select_route_card(
            cards, stop_settings, stage="destination", visit_counts={}, visit_order=[]
        )
        self.assertIsNone(chosen_stop)
        self.assertIn("stop", reason_stop.lower())

        # With relax, duration filter is relaxed first while preserving service_types=["Intercity"]
        relax_settings = GoA4Settings(
            policy="highest_coins",
            service_types=["Intercity"],
            max_duration_mins=15,
            filter_fallback="relax",
        )
        chosen_relax, reason_relax = select_route_card(
            cards, relax_settings, stage="destination", visit_counts={}, visit_order=[]
        )
        assert chosen_relax is not None
        self.assertEqual(chosen_relax.title, "Cuffley")
        self.assertIn("relax", reason_relax.lower())

        # If all cards are excluded, relax falls back to first card
        all_excl = GoA4Settings(
            excluded_destinations=["Pencarn", "Cuffley"],
            filter_fallback="relax",
        )
        chosen_first, _ = select_route_card(
            cards, all_excl, stage="destination", visit_counts={}, visit_order=[]
        )
        assert chosen_first is not None
        self.assertEqual(chosen_first.index, 0)


class TestGoA4Controller(unittest.TestCase):
    def _dummy_frame(self, size: tuple[int, int] = (1920, 1046)) -> Image.Image:
        return Image.new("RGB", size, (16, 20, 24))

    def test_full_happy_path_and_visit_recording(self):
        frame = self._dummy_frame()
        pointer = NullPointerSender()
        settings = GoA4Settings(
            policy="coins_per_min",
            max_scrolls=0,
            poll_interval_sec=0.5,
            click_cooldown_sec=1.0,
            hud_missing_grace_sec=1.0,
        )

        detections = [
            ScreenDetection(screen=RouteScreen.NONE),
            ScreenDetection(screen=RouteScreen.ROUTE_COMPLETED, action_button=(960.0, 620.0)),
            ScreenDetection(
                screen=RouteScreen.CHOOSE_DESTINATION,
                cards=(
                    _make_card(0, "Pencarn", coins=(200, 200), mins=(40, 40), center=(150.0, 280.0)),
                    _make_card(1, "Cuffley", coins=(500, 500), mins=(25, 25), center=(150.0, 390.0)),
                ),
                sidebar_center=(150.0, 500.0),
            ),
            ScreenDetection(
                screen=RouteScreen.CHOOSE_PATTERN,
                cards=(
                    _make_card(0, "Intercity (6 stops)", coins=(500, 500), mins=(25, 25), stops=6, center=(150.0, 280.0)),
                ),
                sidebar_center=(150.0, 500.0),
            ),
            ScreenDetection(screen=RouteScreen.CONFIRM_START, action_button=(1100.0, 990.0)),
        ]
        det_iter = iter(detections)
        ctrl = GoA4Controller(
            settings=settings,
            pointer=pointer,
            detector=lambda _f: next(det_iter, ScreenDetection(screen=RouteScreen.NONE)),
            consist_detector=lambda _f: None,
        )

        # Normal driving (HUD visible, screen=NONE) -> stays idle, no clicks
        act = ctrl.step(frame, hud_visible=True, now=0.0, active=True)
        self.assertIsInstance(act, GoA4Action)
        self.assertEqual(act.state, "idle")
        self.assertFalse(act.pause_ato)
        self.assertEqual(len(pointer.events), 0)

        # 1) ROUTE_COMPLETED -> pause ATO + click Choose Next Route immediately (no HUD grace gate)
        act1 = ctrl.step(frame, hud_visible=False, now=0.6, active=True)
        self.assertEqual(act1.state, "route_completed")
        self.assertTrue(act1.pause_ato)
        self.assertTrue(act1.reset_route_state)
        self.assertEqual(len(pointer.events), 1)
        self.assertEqual((pointer.events[0]["x"], pointer.events[0]["y"]), (960.0, 620.0))

        # 2) CHOOSE_DESTINATION -> pick Cuffley (20 cpm vs 5 cpm)
        act2 = ctrl.step(frame, hud_visible=False, now=2.0, active=True)
        self.assertEqual(act2.state, "choose_destination")
        self.assertTrue(act2.pause_ato)
        self.assertEqual(len(pointer.events), 2)
        self.assertEqual((pointer.events[1]["x"], pointer.events[1]["y"]), (150.0, 390.0))

        # 3) CHOOSE_PATTERN -> pick Intercity (6 stops)
        act3 = ctrl.step(frame, hud_visible=False, now=3.5, active=True)
        self.assertEqual(act3.state, "choose_pattern")
        self.assertEqual(len(pointer.events), 3)
        self.assertEqual((pointer.events[2]["x"], pointer.events[2]["y"]), (150.0, 280.0))

        # 4) CONFIRM_START -> click Start Route, enter wait_hud_ready (visit deferred until HUD ready)
        act4 = ctrl.step(frame, hud_visible=False, now=5.0, active=True)
        self.assertEqual(act4.state, "wait_hud_ready")
        self.assertTrue(act4.pause_ato)
        self.assertEqual(len(pointer.events), 5)
        self.assertEqual((pointer.events[3]["x"], pointer.events[3]["y"]), (1100.0, 990.0))
        self.assertEqual((pointer.events[3]["action"], pointer.events[4]["action"]), ("click", "move"))
        self.assertEqual((pointer.events[4]["x"], pointer.events[4]["y"]), (frame.width * 0.12, frame.height * 0.28))
        self.assertEqual(ctrl.visit_counts, {})

        # 5) WAIT_HUD_READY -> needs 2 consecutive hud_visible=True ticks (with screen=NONE) to resume ATO & record visit
        act5 = ctrl.step(frame, hud_visible=True, now=6.0, active=True)
        self.assertEqual(act5.state, "wait_hud_ready")
        self.assertFalse(act5.resume_ato)

        act6 = ctrl.step(frame, hud_visible=True, now=6.5, active=True)
        self.assertEqual(act6.state, "idle")
        self.assertTrue(act6.resume_ato)
        self.assertFalse(act6.pause_ato)
        self.assertEqual(ctrl.visit_counts.get("Cuffley"), 1)
        self.assertEqual(ctrl.visit_order, ["Cuffley"])

    def test_inactive_mode_pauses_ato_without_clicking(self):
        frame = self._dummy_frame()
        pointer = NullPointerSender()
        ctrl = GoA4Controller(
            settings=GoA4Settings(poll_interval_sec=0.5),
            pointer=pointer,
            detector=lambda _f: ScreenDetection(
                screen=RouteScreen.ROUTE_COMPLETED, action_button=(960.0, 620.0)
            ),
            consist_detector=lambda _f: None,
        )

        act = ctrl.step(frame, hud_visible=False, now=2.0, active=False)
        self.assertTrue(act.pause_ato)
        self.assertTrue(act.reset_route_state)
        self.assertEqual(act.state, "route_completed")
        self.assertEqual(len(pointer.events), 0)

    def test_esc_menu_or_map_does_not_click_or_enter_route_completed(self):
        frame = self._dummy_frame()
        pointer = NullPointerSender()
        ctrl = GoA4Controller(
            settings=GoA4Settings(poll_interval_sec=0.5),
            pointer=pointer,
            detector=lambda _f: ScreenDetection(screen=RouteScreen.NONE),
            consist_detector=lambda _f: None,
        )

        act = ctrl.step(frame, hud_visible=False, now=2.0, active=True)
        self.assertEqual(act.state, "idle")
        self.assertFalse(act.pause_ato)
        self.assertFalse(act.reset_route_state)
        self.assertEqual(len(pointer.events), 0)

    def test_partial_consist_length_is_emitted_when_full_stats_are_unavailable(self):
        frame = self._dummy_frame()
        length = ConsistLength(126, 6)
        ctrl = GoA4Controller(
            settings=GoA4Settings(poll_interval_sec=0.5),
            pointer=NullPointerSender(),
            detector=lambda _f: ScreenDetection(screen=RouteScreen.NONE),
            consist_detector=lambda _f: None,
            consist_length_detector=lambda _f: length,
        )

        action = ctrl.step(frame, hud_visible=False, now=1.0, active=False)

        self.assertIsNone(action.consist_stats)
        self.assertEqual(action.consist_length, length)

    def test_passive_consist_stats_emitted_once_per_unique_consist(self):
        frame = self._dummy_frame()
        pointer = NullPointerSender()
        stats_a = ConsistStats(
            top_speed_mph=125,
            acceleration_mps2=0.7,
            braking_mps2=1.0,
            length_m=126,
            coaches=6,
            power_modes=("Diesel",),
            service_types=("Intercity",),
        )
        stats_b = ConsistStats(
            top_speed_mph=60,
            acceleration_mps2=0.8,
            braking_mps2=1.1,
            length_m=54,
            coaches=3,
            power_modes=("Electric (Battery)",),
            service_types=("Regional",),
        )
        current_stats = [stats_a]
        ctrl = GoA4Controller(
            settings=GoA4Settings(poll_interval_sec=0.5),
            pointer=pointer,
            detector=lambda _f: ScreenDetection(screen=RouteScreen.NONE),
            consist_detector=lambda _f: current_stats[0],
        )

        act1 = ctrl.step(frame, hud_visible=False, now=1.0, active=False)
        self.assertEqual(act1.consist_stats, stats_a)

        # Same consist on subsequent poll -> must not re-emit
        act2 = ctrl.step(frame, hud_visible=False, now=2.0, active=False)
        self.assertIsNone(act2.consist_stats)

        # Different consist -> emits once
        current_stats[0] = stats_b
        act3 = ctrl.step(frame, hud_visible=False, now=3.0, active=False)
        self.assertEqual(act3.consist_stats, stats_b)

    def test_retry_cap_triggers_backoff_without_spam_clicking(self):
        frame = self._dummy_frame()
        pointer = NullPointerSender()
        settings = GoA4Settings(
            poll_interval_sec=0.5,
            click_cooldown_sec=1.0,
            max_retries=2,
        )
        ctrl = GoA4Controller(
            settings=settings,
            pointer=pointer,
            detector=lambda _f: ScreenDetection(
                screen=RouteScreen.ROUTE_COMPLETED, action_button=(960.0, 620.0)
            ),
            consist_detector=lambda _f: None,
        )

        # 2 retries succeed in clicking
        ctrl.step(frame, hud_visible=False, now=1.0, active=True)
        ctrl.step(frame, hud_visible=False, now=2.5, active=True)
        self.assertEqual(len(pointer.events), 2)

        # 3rd attempt hits max_retries -> enters 10s backoff, no click
        act_backoff = ctrl.step(frame, hud_visible=False, now=4.0, active=True)
        self.assertEqual(len(pointer.events), 2)
        self.assertIsNotNone(act_backoff.log_message)

        # Still inside 10s backoff at t=10.0 -> no click
        ctrl.step(frame, hud_visible=False, now=10.0, active=True)
        self.assertEqual(len(pointer.events), 2)

        # After 10s backoff expires at t=14.5 -> allowed to retry again
        ctrl.step(frame, hud_visible=False, now=14.5, active=True)
        self.assertEqual(len(pointer.events), 3)

    def test_scroll_scan_and_scroll_back_to_best_card(self):
        frame = self._dummy_frame()
        pointer = NullPointerSender()
        settings = GoA4Settings(
            policy="highest_coins",
            max_scrolls=1,
            poll_interval_sec=0.5,
            click_cooldown_sec=1.0,
        )
        page0 = ScreenDetection(
            screen=RouteScreen.CHOOSE_DESTINATION,
            cards=(
                _make_card(0, "Cuffley", coins=(800, 800), mins=(40, 40), center=(150.0, 280.0)),
                _make_card(1, "Pencarn", coins=(300, 300), mins=(25, 25), center=(150.0, 390.0)),
            ),
            sidebar_center=(150.0, 500.0),
        )
        page1 = ScreenDetection(
            screen=RouteScreen.CHOOSE_DESTINATION,
            cards=(
                _make_card(0, "Pencarn", coins=(300, 300), mins=(25, 25), center=(150.0, 280.0)),
                _make_card(1, "Stonebrook", coins=(450, 450), mins=(30, 30), center=(150.0, 390.0)),
            ),
            sidebar_center=(150.0, 500.0),
        )
        scroll_pos = [0]

        class ScrollingNullPointer(NullPointerSender):
            def scroll(self, frame_x, frame_y, delta, frame_size, step_delay=0.03):
                ok = super().scroll(frame_x, frame_y, delta, frame_size, step_delay=step_delay)
                if delta < 0:
                    scroll_pos[0] = min(1, scroll_pos[0] + 1)
                elif delta > 0:
                    scroll_pos[0] = max(0, scroll_pos[0] - 1)
                return ok

        sp = ScrollingNullPointer()
        ctrl = GoA4Controller(
            settings=settings,
            pointer=sp,
            detector=lambda _f: page0 if scroll_pos[0] == 0 else page1,
            consist_detector=lambda _f: None,
        )

        # Tick 1: scans page 0, scrolls down
        ctrl.step(frame, hud_visible=False, now=1.0, active=True)
        # Tick 2: scans page 1 (max_scrolls=1 reached), winner is Cuffley (not visible on page 1) -> scrolls up
        ctrl.step(frame, hud_visible=False, now=2.0, active=True)
        # Tick 3: back on page 0 -> Cuffley visible -> clicks Cuffley at (150.0, 280.0)
        ctrl.step(frame, hud_visible=False, now=3.0, active=True)

        clicks = [e for e in sp.events if e["action"] == "click"]
        scrolls = [e for e in sp.events if e["action"] == "scroll"]
        self.assertEqual(len(scrolls), 2)
        self.assertLess(scrolls[0]["delta"], 0)
        self.assertGreater(scrolls[1]["delta"], 0)
        self.assertEqual(len(clicks), 1)
        self.assertEqual((clicks[0]["x"], clicks[0]["y"]), (150.0, 280.0))

    def test_scroll_back_exhaustion_clicks_visible_card_without_infinite_loop(self):
        frame = self._dummy_frame()
        settings = GoA4Settings(
            policy="highest_coins",
            max_scrolls=1,
            poll_interval_sec=0.5,
            click_cooldown_sec=1.0,
        )
        # Page 0 initially shows a high-coin card "Cuffley", then after scroll-down/scroll-up
        # OCR flickers / no longer matches "Cuffley" and only shows "Stonebrook" & "Pencarn".
        page0_initial = ScreenDetection(
            screen=RouteScreen.CHOOSE_DESTINATION,
            cards=(
                _make_card(0, "Cuffley", coins=(800, 800), mins=(40, 40), center=(150.0, 280.0)),
                _make_card(1, "Pencarn", coins=(300, 300), mins=(25, 25), center=(150.0, 390.0)),
            ),
            sidebar_center=(150.0, 500.0),
        )
        page_other = ScreenDetection(
            screen=RouteScreen.CHOOSE_DESTINATION,
            cards=(
                _make_card(0, "Pencarn", coins=(300, 300), mins=(25, 25), center=(150.0, 280.0)),
                _make_card(1, "Stonebrook", coins=(450, 450), mins=(30, 30), center=(150.0, 390.0)),
            ),
            sidebar_center=(150.0, 500.0),
        )
        tick = [0]

        def flaky_detector(_f):
            tick[0] += 1
            return page0_initial if tick[0] == 1 else page_other

        sp = NullPointerSender()
        ctrl = GoA4Controller(
            settings=settings,
            pointer=sp,
            detector=flaky_detector,
            consist_detector=lambda _f: None,
        )

        # Tick 1: scans page 0 (sees Cuffley 800), scrolls down
        ctrl.step(frame, hud_visible=False, now=1.0, active=True)
        # Tick 2: sees page_other (max_scrolls=1 reached), winner Cuffley not visible -> scrolls up (step 1)
        ctrl.step(frame, hud_visible=False, now=2.0, active=True)
        # Tick 3: still page_other, scroll-back step 2 (<= scrolls_done=1 -> scrolls up once more)
        ctrl.step(frame, hud_visible=False, now=3.0, active=True)
        # Tick 4: scroll-back exhausted -> must select & click visible Stonebrook (450) instead of re-scrolling
        ctrl.step(frame, hud_visible=False, now=4.0, active=True)

        clicks = [e for e in sp.events if e["action"] == "click"]
        self.assertEqual(len(clicks), 1)
        self.assertEqual((clicks[0]["x"], clicks[0]["y"]), (150.0, 390.0))

    def test_wait_hud_ready_timeout_rechecks_screen(self):
        frame = self._dummy_frame()
        pointer = NullPointerSender()
        settings = GoA4Settings(
            poll_interval_sec=0.5,
            click_cooldown_sec=1.0,
            hud_ready_timeout_sec=5.0,
        )
        screen_state = [ScreenDetection(screen=RouteScreen.CONFIRM_START, action_button=(1100.0, 990.0))]
        ctrl = GoA4Controller(
            settings=settings,
            pointer=pointer,
            detector=lambda _f: screen_state[0],
            consist_detector=lambda _f: None,
        )

        # Click Start Route -> enters wait_hud_ready
        act1 = ctrl.step(frame, hud_visible=False, now=1.0, active=True)
        self.assertEqual(act1.state, "wait_hud_ready")

        # Timeout expires while screen is NONE -> returns to idle with warning
        screen_state[0] = ScreenDetection(screen=RouteScreen.NONE)
        act_timeout = ctrl.step(frame, hud_visible=False, now=7.0, active=True)
        self.assertEqual(act_timeout.state, "idle")
        self.assertFalse(act_timeout.resume_ato)
        self.assertIsNotNone(act_timeout.log_message)

    def test_wait_hud_ready_deactivated_returns_idle_without_resuming_ato(self):
        frame = self._dummy_frame()
        pointer = NullPointerSender()
        settings = GoA4Settings(
            poll_interval_sec=0.5,
            click_cooldown_sec=1.0,
            hud_ready_timeout_sec=10.0,
        )
        screen_state = [
            ScreenDetection(screen=RouteScreen.CONFIRM_START, action_button=(1100.0, 990.0))
        ]
        ctrl = GoA4Controller(
            settings=settings,
            pointer=pointer,
            detector=lambda _f: screen_state[0],
            consist_detector=lambda _f: None,
        )

        # Click Start Route in GoA4 -> enters wait_hud_ready
        act1 = ctrl.step(frame, hud_visible=False, now=1.0, active=True)
        self.assertEqual(act1.state, "wait_hud_ready")

        # User switches to GoA2/GoA3 (active=False) mid-load while HUD becomes visible
        screen_state[0] = ScreenDetection(screen=RouteScreen.NONE)
        act2 = ctrl.step(frame, hud_visible=True, now=2.0, active=False)
        self.assertEqual(act2.state, "idle")
        self.assertFalse(act2.resume_ato)
        self.assertFalse(act2.pause_ato)
        self.assertIsNotNone(act2.log_message)

        # Subsequent HUD-visible tick stays idle and never auto-resumes ATO
        act3 = ctrl.step(frame, hud_visible=True, now=2.5, active=False)
        self.assertEqual(act3.state, "idle")
        self.assertFalse(act3.resume_ato)

    def test_cards_match_distinguishes_different_stop_counts(self):
        card_7 = _make_card(0, "Intercity (7 stops)", coins=(500, 500), mins=(50, 50), stops=7)
        card_8 = _make_card(1, "Intercity (8 stops)", coins=(500, 500), mins=(50, 50), stops=8)
        card_7_dup = _make_card(2, "Intercity (7 stops)", coins=(500, 500), mins=(50, 50), stops=7)
        card_none = _make_card(3, "Intercity (7 stops)", coins=(500, 500), mins=(50, 50), stops=None)

        self.assertFalse(_cards_match(card_7, card_8))
        self.assertTrue(_cards_match(card_7, card_7_dup))
        self.assertTrue(_cards_match(card_7, card_none))

    def test_transition_to_idle_or_route_completed_clears_pending_destination(self):
        frame = self._dummy_frame()
        pointer = NullPointerSender()
        settings = GoA4Settings(
            policy="highest_coins",
            max_scrolls=0,
            poll_interval_sec=0.5,
            click_cooldown_sec=1.0,
        )
        screen_state = [
            ScreenDetection(
                screen=RouteScreen.CHOOSE_DESTINATION,
                cards=(_make_card(0, "Cuffley", coins=(500, 500), mins=(25, 25)),),
                sidebar_center=(150.0, 500.0),
            )
        ]
        ctrl = GoA4Controller(
            settings=settings,
            pointer=pointer,
            detector=lambda _f: screen_state[0],
            consist_detector=lambda _f: None,
        )

        # Click Cuffley -> sets _pending_destination = "Cuffley"
        ctrl.step(frame, hud_visible=False, now=1.0, active=True)
        self.assertEqual(ctrl._pending_destination, "Cuffley")

        # Transition to STATE_IDLE (route screen closes and HUD reappears) -> clears _pending_destination
        screen_state[0] = ScreenDetection(screen=RouteScreen.NONE)
        ctrl.step(frame, hud_visible=True, now=2.0, active=True)
        self.assertEqual(ctrl.state, "idle")
        self.assertIsNone(ctrl._pending_destination)

        # Click Cuffley again, then transition to ROUTE_COMPLETED -> clears _pending_destination
        screen_state[0] = ScreenDetection(
            screen=RouteScreen.CHOOSE_DESTINATION,
            cards=(_make_card(0, "Cuffley", coins=(500, 500), mins=(25, 25)),),
            sidebar_center=(150.0, 500.0),
        )
        ctrl.step(frame, hud_visible=False, now=5.0, active=True)
        self.assertEqual(ctrl._pending_destination, "Cuffley")

        screen_state[0] = ScreenDetection(
            screen=RouteScreen.ROUTE_COMPLETED, action_button=(960.0, 620.0)
        )
        ctrl.step(frame, hud_visible=False, now=7.0, active=True)
        self.assertEqual(ctrl.state, "route_completed")
        self.assertIsNone(ctrl._pending_destination)

        # Later CONFIRM_START without a new destination click must NOT falsely record Cuffley
        screen_state[0] = ScreenDetection(
            screen=RouteScreen.CONFIRM_START, action_button=(1100.0, 990.0)
        )
        ctrl.step(frame, hud_visible=False, now=9.0, active=True)
        self.assertEqual(ctrl.visit_counts, {})
        self.assertEqual(ctrl.visit_order, [])

    def test_ungated_detects_screen_even_when_hud_visible(self):
        frame = self._dummy_frame()
        pointer = NullPointerSender()
        settings = GoA4Settings(
            poll_interval_sec=0.5,
            click_cooldown_sec=1.0,
            hud_missing_grace_sec=5.0,
        )
        ctrl = GoA4Controller(
            settings=settings,
            pointer=pointer,
            detector=lambda _f: ScreenDetection(
                screen=RouteScreen.ROUTE_COMPLETED, action_button=(960.0, 620.0)
            ),
            consist_detector=lambda _f: None,
        )

        # Even with hud_visible=True (e.g. Route Completed overlay over HUD), acts immediately
        act = ctrl.step(frame, hud_visible=True, now=0.0, active=True)
        self.assertEqual(act.state, "route_completed")
        self.assertTrue(act.pause_ato)
        self.assertTrue(act.reset_route_state)
        self.assertEqual(len(pointer.events), 1)
        self.assertEqual((pointer.events[0]["x"], pointer.events[0]["y"]), (960.0, 620.0))

    def test_ungated_wait_hud_ready_keeps_checking_screen_and_retries_with_backoff(self):
        frame = self._dummy_frame()
        pointer = NullPointerSender()
        settings = GoA4Settings(
            max_scrolls=0,
            poll_interval_sec=0.5,
            click_cooldown_sec=1.0,
            max_retries=2,
            hud_ready_timeout_sec=15.0,
        )
        screen_state = [
            ScreenDetection(screen=RouteScreen.CONFIRM_START, action_button=(1100.0, 990.0))
        ]
        ctrl = GoA4Controller(
            settings=settings,
            pointer=pointer,
            detector=lambda _f: screen_state[0],
            consist_detector=lambda _f: None,
        )

        # First click on Start Route -> enters wait_hud_ready
        act1 = ctrl.step(frame, hud_visible=False, now=1.0, active=True)
        self.assertEqual(act1.state, "wait_hud_ready")
        self.assertEqual(len(pointer.events), 2)
        self.assertEqual([event["action"] for event in pointer.events], ["click", "move"])

        # Within click_cooldown_sec while CONFIRM_START is still visible -> waits without double-clicking
        act2 = ctrl.step(frame, hud_visible=False, now=1.5, active=True)
        self.assertEqual(act2.state, "wait_hud_ready")
        self.assertEqual(len(pointer.events), 2)

        # Past click_cooldown_sec and CONFIRM_START is still on screen -> immediately retries without waiting 15s
        act3 = ctrl.step(frame, hud_visible=False, now=2.2, active=True)
        self.assertEqual(act3.state, "wait_hud_ready")
        self.assertEqual(len(pointer.events), 4)

        # Next attempt hits max_retries=2 -> backs off instead of spam clicking
        act4 = ctrl.step(frame, hud_visible=False, now=3.5, active=True)
        self.assertEqual(act4.state, "confirm_start")
        self.assertEqual(len(pointer.events), 4)
        self.assertIsNotNone(act4.log_message)

        # If screen changes to CHOOSE_DESTINATION, immediately handles it
        screen_state[0] = ScreenDetection(
            screen=RouteScreen.CHOOSE_DESTINATION,
            cards=(_make_card(0, "Cuffley", coins=(500, 500), mins=(25, 25), center=(150.0, 280.0)),),
            sidebar_center=(150.0, 500.0),
        )
        act5 = ctrl.step(frame, hud_visible=False, now=4.1, active=True)
        self.assertEqual(act5.state, "choose_destination")
        self.assertEqual(len(pointer.events), 5)
        self.assertEqual((pointer.events[4]["x"], pointer.events[4]["y"]), (150.0, 280.0))

    def test_hud_flicker_does_not_abort_active_route_screen(self):
        frame = self._dummy_frame()
        pointer = NullPointerSender()
        settings = GoA4Settings(
            max_scrolls=0,
            poll_interval_sec=0.5,
            click_cooldown_sec=1.0,
        )
        ctrl = GoA4Controller(
            settings=settings,
            pointer=pointer,
            detector=lambda _f: ScreenDetection(
                screen=RouteScreen.CHOOSE_DESTINATION,
                cards=(_make_card(0, "Cuffley", coins=(500, 500), mins=(25, 25), center=(150.0, 280.0)),),
                sidebar_center=(150.0, 500.0),
            ),
            consist_detector=lambda _f: None,
        )

        # Enter CHOOSE_DESTINATION and click
        act1 = ctrl.step(frame, hud_visible=False, now=1.0, active=True)
        self.assertEqual(act1.state, "choose_destination")
        self.assertEqual(len(pointer.events), 1)

        # Transient hud_visible=True while CHOOSE_DESTINATION is still on screen must NOT reset to idle
        act2 = ctrl.step(frame, hud_visible=True, now=1.6, active=True)
        self.assertEqual(act2.state, "choose_destination")
        self.assertTrue(act2.pause_ato)


class TestGoA4VisionRegressions(unittest.TestCase):
    """Regression tests for edge cases uncovered against real British Railway screenshots."""

    def test_route_completed_tightly_cropped_square_modal(self):
        # Mirrors a tightly cropped ~409x406 Route Completed modal where pills span ~64% of width
        w, h = 410, 406
        img = Image.new("RGB", (w, h), (22, 24, 28))
        draw = ImageDraw.Draw(img)
        title_font = _load_font(18)
        btn_font = _load_font(15)
        draw.rounded_rectangle((66, 78, 348, 322), radius=14, fill=(36, 40, 46), outline=(85, 90, 98), width=1)
        _draw_centered_text(draw, (76, 84, 338, 114), "Route Completed", title_font)
        draw.rounded_rectangle((76, 256, 338, 282), radius=12, fill=(84, 158, 86))
        _draw_centered_text(draw, (76, 256, 338, 282), "Choose Next Route", btn_font)
        draw.rounded_rectangle((76, 288, 338, 314), radius=12, fill=(172, 92, 92))
        _draw_centered_text(draw, (76, 288, 338, 314), "Despawn", btn_font)

        det = detect_screen(img)
        self.assertEqual(det.screen, RouteScreen.ROUTE_COMPLETED)
        self.assertIsNotNone(det.action_button)
        assert det.action_button is not None
        ax, ay = det.action_button
        self.assertTrue(76 <= ax <= 338 and 256 <= ay <= 282)

    def test_dark_sidebar_cards_over_brighter_map_background(self):
        # Mirrors real British Railway sidebar: dark translucent cards with thin brighter borders
        # sitting over a lighter green/grey map background (where percentile(10) contrast fails).
        w, h = 1024, 576
        img = Image.new("RGB", (w, h), (96, 118, 72))  # Brighter map terrain background
        draw = ImageDraw.Draw(img)
        hdr_font = _load_font(13)
        title_font = _load_font(11)
        body_font = _load_font(9)

        # Dark sidebar container
        draw.rounded_rectangle((4, 50, 150, 260), radius=8, fill=(46, 48, 52), outline=(80, 84, 90), width=1)
        draw.text((10, 56), "From Pencarn", fill=(235, 238, 242), font=body_font)
        draw.text((10, 72), "Choose Destination", fill=(245, 248, 252), font=hdr_font)

        card_specs = [
            (93, 130, "Avonhill", "425 - 445", "42 - 54 mins"),
            (134, 171, "Cuffley", "506 - 536", "50 - 65 mins"),
            (175, 212, "Leaton", "248 - 288", "27 - 35 mins"),
        ]
        for y1, y2, title, coins, mins in card_specs:
            draw.rounded_rectangle((6, y1, 146, y2), radius=5, fill=(46, 48, 52), outline=(74, 78, 84), width=1)
            # Yellow Intercity badge with dark 'I' inside
            draw.ellipse((12, y1 + 3, 21, y1 + 12), fill=(225, 198, 72))
            draw.line((16, y1 + 5, 16, y1 + 10), fill=(30, 30, 30), width=1)
            draw.text((48, y1 + 13), title, fill=(240, 242, 245), font=title_font)
            draw.text((22, y1 + 25), coins, fill=(220, 224, 230), font=body_font)
            draw.text((88, y1 + 25), mins, fill=(220, 224, 230), font=body_font)

        det = detect_screen(img)
        self.assertEqual(det.screen, RouteScreen.CHOOSE_DESTINATION)
        self.assertEqual(len(det.cards), 3)
        self.assertIn("Intercity", det.cards[0].service_types)
        self.assertIsNone(det.action_button)

    def test_four_badges_wide_strip_and_shuttle_purple_color(self):
        # Verifies widened x2f=0.55 strip does not clip 4th badge and detects real Shuttle purple
        badge_font = _load_font(16)
        card = Image.new("RGB", (260, 100), (44, 46, 52))
        draw = ImageDraw.Draw(card)
        specs = [
            (10, (175, 178, 182), "E", (30, 30, 30)),
            (42, (228, 200, 74), "I", (30, 30, 30)),
            (74, (66, 158, 214), "S", (255, 255, 255)),
            (106, (147, 114, 198), "S", (255, 255, 255)),
        ]
        for bx, bg, letter, fg in specs:
            draw.ellipse((bx, 8, bx + 24, 32), fill=bg)
            _draw_centered_text(draw, (bx, 8, bx + 24, 32), letter, badge_font, fill=fg)
        badges = _classify_badges(card)
        self.assertEqual(badges, ("ECS", "Intercity", "Semifast", "Shuttle"))

    def test_parse_card_text_ocr_bracket_variants(self):
        p1 = parse_card_text("intercity [7 stops)", "425 | 42 mins", ("Intercity",))
        self.assertEqual(p1["stops"], 7)
        self.assertEqual(p1["service_types"], ("Intercity",))
        p2 = parse_card_text("Semifast (15 stops}", "445 | 54 mins", ("Semifast",))
        self.assertEqual(p2["stops"], 15)
        self.assertEqual(p2["service_types"], ("Semifast",))

    def test_parse_consist_stats_ocr_tolerant_power_modes(self):
        raw = (
            "Consist Stats\n"
            "Diezet\n"
            "Electric (Battery)\n"
            "Top Speed 125 mph\n"
            "Acceleration 0.8 m/s2\n"
            "Braking 1.2 m/s2\n"
            "Length 132 m\n"
            "Coaches 5\n"
        )
        stats = parse_consist_stats_text(raw)
        self.assertIsNotNone(stats)
        assert stats is not None
        self.assertEqual(stats.power_modes, ("Diesel", "Electric (Battery)"))

    def test_consist_stats_panel_with_colored_pills_and_progress_bars(self):
        w, h = 1920, 1080
        img = Image.new("RGB", (w, h), (30, 32, 38))
        draw = ImageDraw.Draw(img)
        hdr_font = _load_font(20)
        pill_font = _load_font(14)
        row_font = _load_font(18)
        px1, py1, px2, py2 = int(w * 0.858), int(h * 0.09), int(w * 0.990), int(h * 0.41)
        draw.rectangle((px1, py1, px2, py2), fill=(36, 38, 46), outline=(75, 78, 88), width=2)
        draw.text((px1 + 12, py1 + 10), "Consist Stats", fill=(245, 245, 250), font=hdr_font)

        # Colored service pills with DARK text (mirrors real BR Consist Stats UI)
        draw.rounded_rectangle((px1 + 16, py1 + 44, px1 + 116, py1 + 68), radius=8, fill=(238, 211, 86))
        _draw_centered_text(draw, (px1 + 16, py1 + 44, px1 + 116, py1 + 68), "INTERCITY", pill_font, fill=(25, 25, 25))
        draw.rounded_rectangle((px1 + 126, py1 + 44, px1 + 226, py1 + 68), radius=8, fill=(66, 161, 216))
        _draw_centered_text(draw, (px1 + 126, py1 + 44, px1 + 226, py1 + 68), "SEMIFAST", pill_font, fill=(25, 25, 25))

        draw.text((px1 + 80, py1 + 80), "Diesel", fill=(235, 238, 245), font=row_font)
        rows = [
            ("Top Speed", "125 mph"),
            ("Acceleration", "0.7 m/s2"),
            ("Braking", "1.0 m/s2"),
            ("Length", "126 m"),
            ("Coaches", "6"),
        ]
        y = py1 + 115
        for label, val in rows:
            draw.text((px1 + 10, y), label, fill=(235, 238, 245), font=row_font)
            draw.text((px1 + 150, y), val, fill=(250, 250, 255), font=row_font)
            # Thin horizontal progress bar directly underneath
            draw.line((px1 + 10, y + 25, px2 - 10, y + 25), fill=(195, 200, 210), width=2)
            y += 38

        stats = detect_consist_stats(img)
        self.assertIsNotNone(stats)
        assert stats is not None
        self.assertEqual(stats.top_speed_mph, 125)
        self.assertAlmostEqual(stats.acceleration_mps2, 0.7, places=2)
        self.assertAlmostEqual(stats.braking_mps2, 1.0, places=2)
        self.assertEqual(stats.length_m, 126)
        self.assertEqual(stats.coaches, 6)
        self.assertEqual(stats.power_modes, ("Diesel",))
        self.assertEqual(stats.service_types, ("Intercity", "Semifast"))

    def test_choose_depot_and_spawn_train_return_none(self):
        w, h = 1920, 1080
        font = _load_font(22)

        # "Choose a Depot" must NOT match CHOOSE_DESTINATION or CHOOSE_PATTERN
        depot_img = Image.new("RGB", (w, h), (70, 95, 55))
        d1 = ImageDraw.Draw(depot_img)
        d1.rectangle((10, 80, 280, 920), fill=(40, 42, 48))
        d1.text((20, 120), "Choose a Depot", fill=(250, 250, 250), font=font)
        det_depot = detect_screen(depot_img)
        self.assertEqual(det_depot.screen, RouteScreen.NONE)
        self.assertIsNone(det_depot.action_button)

        # Green "Spawn Train" at bottom center must NOT match CONFIRM_START ("Start Route")
        spawn_img = Image.new("RGB", (w, h), (70, 95, 55))
        d2 = ImageDraw.Draw(spawn_img)
        d2.rounded_rectangle((840, 995, 1080, 1045), radius=12, fill=(75, 165, 80))
        _draw_centered_text(d2, (840, 995, 1080, 1045), "Spawn Train", font)
        det_spawn = detect_screen(spawn_img)
        self.assertEqual(det_spawn.screen, RouteScreen.NONE)
        self.assertIsNone(det_spawn.action_button)

    def test_consist_stats_multi_blue_pills_semifast_and_regional(self):
        # Consist supporting BOTH Semifast and Regional renders two blue pills side-by-side
        w, h = 1920, 1080
        img = Image.new("RGB", (w, h), (30, 32, 38))
        draw = ImageDraw.Draw(img)
        hdr_font = _load_font(20)
        pill_font = _load_font(14)
        row_font = _load_font(18)
        px1, py1, px2, py2 = int(w * 0.858), int(h * 0.09), int(w * 0.990), int(h * 0.41)
        draw.rectangle((px1, py1, px2, py2), fill=(36, 38, 46), outline=(75, 78, 88), width=2)
        draw.text((px1 + 12, py1 + 10), "Consist Stats", fill=(245, 245, 250), font=hdr_font)

        # Two separate blue pills: SEMIFAST and REGIONAL
        draw.rounded_rectangle((px1 + 14, py1 + 44, px1 + 118, py1 + 68), radius=8, fill=(66, 161, 216))
        _draw_centered_text(draw, (px1 + 14, py1 + 44, px1 + 118, py1 + 68), "SEMIFAST", pill_font, fill=(25, 25, 25))
        draw.rounded_rectangle((px1 + 128, py1 + 44, px1 + 232, py1 + 68), radius=8, fill=(66, 161, 216))
        _draw_centered_text(draw, (px1 + 128, py1 + 44, px1 + 232, py1 + 68), "REGIONAL", pill_font, fill=(25, 25, 25))

        draw.text((px1 + 80, py1 + 80), "Diesel", fill=(235, 238, 245), font=row_font)
        rows = [
            ("Top Speed", "90 mph"),
            ("Acceleration", "0.8 m/s2"),
            ("Braking", "1.0 m/s2"),
            ("Length", "70 m"),
            ("Coaches", "3"),
        ]
        y = py1 + 115
        for label, val in rows:
            draw.text((px1 + 10, y), label, fill=(235, 238, 245), font=row_font)
            draw.text((px1 + 150, y), val, fill=(250, 250, 255), font=row_font)
            draw.line((px1 + 10, y + 25, px2 - 10, y + 25), fill=(195, 200, 210), width=2)
            y += 38

        stats = detect_consist_stats(img)
        self.assertIsNotNone(stats)
        assert stats is not None
        self.assertEqual(stats.service_types, ("Semifast", "Regional"))

    def test_select_consensus_int_rejects_outliers_and_recovers_leading_one(self):
        # Single hallucinated extra-digit outlier must NOT override consensus
        self.assertEqual(_select_consensus_int(["60", "60", "60", "600"], max_val=250), 60)
        self.assertEqual(_select_consensus_int(["60", "60", "60", "600"], max_val=999), 60)
        self.assertEqual(_select_consensus_int(["54", "54", "541"], max_val=500), 54)
        # Dropped thin leading "1" recovery still works
        self.assertEqual(_select_consensus_int(["25", "25", "125", "25"], max_val=250), 125)
        self.assertEqual(_select_consensus_int(["26", "26", "126"], max_val=500), 126)
        self.assertEqual(_select_consensus_int(["32", "32", "132", "132"], max_val=500), 132)
        # Bounds & empty guard
        self.assertIsNone(_select_consensus_int(["0", "999"], min_val=1, max_val=250))
        self.assertIsNone(_select_consensus_int([]))

    def test_find_guard_request_accept_button(self):
        img = Image.new("RGB", (1280, 720), (14, 16, 20))
        # Negative: blank HUD frame without modal
        self.assertIsNone(find_guard_request_accept_button(img))

        draw = ImageDraw.Draw(img)
        cx, cy = 640, 360
        mx1, my1, mx2, my2 = cx - 125, cy - 115, cx + 125, cy + 115
        draw.rounded_rectangle((mx1, my1, mx2, my2), radius=18, fill=(42, 44, 52), outline=(120, 124, 134), width=2)

        title_font = _load_font(22)
        body_font = _load_font(16)
        btn_font = _load_font(18)
        _draw_centered_text(draw, (mx1, my1 + 8, mx2, my1 + 36), "Guard Request", title_font)
        draw.text((mx1 + 18, my1 + 46), "From rester146", fill=(240, 242, 248), font=body_font)
        draw.text((mx1 + 18, my1 + 70), "Having a guard will give", fill=(240, 242, 248), font=body_font)
        draw.text((mx1 + 18, my1 + 92), "you 2 extra score per", fill=(240, 242, 248), font=body_font)
        draw.text((mx1 + 18, my1 + 114), "stop.", fill=(240, 242, 248), font=body_font)

        acc_box = (mx1 + 18, my1 + 146, mx2 - 18, my1 + 176)
        dec_box = (mx1 + 18, my1 + 186, mx2 - 18, my1 + 216)
        draw.rounded_rectangle(acc_box, radius=14, fill=(76, 175, 108))
        draw.rounded_rectangle(dec_box, radius=14, fill=(182, 98, 98))
        _draw_centered_text(draw, acc_box, "Accept", btn_font)
        _draw_centered_text(draw, dec_box, "Decline", btn_font)

        pos = find_guard_request_accept_button(img)
        self.assertIsNotNone(pos)
        assert pos is not None
        self.assertTrue(acc_box[0] <= pos[0] <= acc_box[2])
        self.assertTrue(acc_box[1] <= pos[1] <= acc_box[3])


if __name__ == "__main__":
    unittest.main()
