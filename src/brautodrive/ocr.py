"""Screen capture, color/blob analysis, OCR helpers, and text parsers."""

from collections import deque
from datetime import datetime
import re
from typing import Optional
from zoneinfo import ZoneInfo

import numpy as np
from PIL import Image, ImageFilter, ImageOps

from .config import METERS_PER_MILE
from .digit_templates import extract_hud_digit_map, match_speed_digits, segment_hud_digits
from .ocr_engine import ocr_recognize, ocr_recognize_with_conf


def _val_bg_hi(v_img):
    """Fast C-level histogram lookup of (33rd-percentile bg, max hi) on an 'L' Value image."""
    hist = v_img.histogram()
    total = v_img.width * v_img.height
    if total <= 0:
        return 0, 0
    target = total // 3
    acc = 0
    bg = 0
    for i, c in enumerate(hist):
        acc += c
        if acc > target:
            bg = i
            break
    hi = 0
    for i in range(255, -1, -1):
        if hist[i]:
            hi = i
            break
    return bg, hi


def _is_blank_crop(img, min_range=22):
    """Fast C-level extrema check to skip OCR on flat/blank regions (~0.03 ms)."""
    if img is None or img.width < 2 or img.height < 2:
        return True
    lo, hi = img.convert("HSV").getchannel("V").getextrema()
    return (hi - lo) < min_range


def has_bright(img, th=110, ratio=0.01):
    g = img if img.mode == "L" else ImageOps.grayscale(img)
    total = g.width * g.height
    if total <= 0:
        return False
    hist = g.histogram()
    return (sum(hist[int(th) :]) / total) >= ratio


def grab_rgb(sct, box, frame=None):
    if frame is not None:
        x1 = max(0, int(box["left"]))
        y1 = max(0, int(box["top"]))
        x2 = min(frame.width, x1 + int(box["width"]))
        y2 = min(frame.height, y1 + int(box["height"]))
        if x2 <= x1 or y2 <= y1:
            return Image.new("RGB", (1, 1))
        return frame.crop((x1, y1, x2, y2))
    if hasattr(sct, "grab_region"):
        img = sct.grab_region(box)
        return img if img is not None else Image.new("RGB", (1, 1))
    raw = sct.grab(box)
    return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")


def read_throttle_bar(img):
    """Detect the red handle bar inside the British Railway throttle gauge.

    Returns a normalized signed position in [-1.0, +1.0] (+1.0 = FULL power,
    0.0 = OFF, -1.0 = Full Brake / EB), or None if no red bar is visible.
    """
    if img is None or img.width < 10 or img.height < 20:
        return None
    rgb = img.convert("RGB")
    px = rgb.load()
    x_start = max(0, rgb.width - 16)
    ys = []
    for y in range(rgb.height):
        for x in range(x_start, rgb.width):
            r, g, b = px[x, y]
            if r >= 150 and g <= 80 and b <= 80 and (r - g) >= 75 and (r - b) >= 75:
                ys.append(y)
    if len(ys) < 6:
        return None
    cy = sum(ys) / len(ys)
    # In the 1080p gauge (~115px tall): FULL ~8%, OFF ~49%, Full Brake/EB ~82-90%
    off_y = rgb.height * 0.49
    top_y = rgb.height * 0.08
    bot_y = rgb.height * 0.84
    if cy <= off_y:
        return max(0.0, min(1.0, (off_y - cy) / max(1.0, off_y - top_y)))
    return -max(0.0, min(1.0, (cy - off_y) / max(1.0, bot_y - off_y)))


def read_two_handle_brake_bar(img, brake_notches=3):
    """Detect the red brake handle bar on a two-handle British Railway HUD gauge.

    On two-handle trains the left gauge is the brake handle: OFF is at the bottom
    (~89% height), service notches 1..FULL progress upward, and E-brake is at the
    top (~12%). Returns brake magnitude in [0.0, 1.0], or None if not visible.
    """
    if img is None or img.width < 10 or img.height < 20:
        return None
    rgb = img.convert("RGB")
    w, h = rgb.size
    px = rgb.load()
    # Scan the track half (right 50%) so the red 'E' label on the left is excluded.
    x_start = int(w * 0.50)
    ys = []
    for y in range(h):
        for x in range(x_start, w):
            r, g, b = px[x, y]
            if r >= 145 and g <= 75 and b <= 75 and (r - g) >= 75 and (r - b) >= 75:
                ys.append(y)
    if len(ys) < 6:
        return None
    cy = sum(ys) / len(ys)
    off_y = h * 0.89
    e_y = h * 0.12
    full_y = e_y + (off_y - e_y) / (max(1, int(brake_notches)) + 1)
    return max(0.0, min(1.0, (off_y - cy) / max(1.0, off_y - full_y)))


def read_two_handle_power_bar(img):
    """Detect the grey power handle bar on a two-handle British Railway HUD gauge.

    On two-handle trains the right gauge is the power handle: OFF is at the bottom
    (~89% height) and FULL power is at the top (~12%). Locates the dark vertical
    track and finds the grey handle knob interrupting it. Returns [0.0, 1.0] or None.
    """
    if img is None or img.width < 10 or img.height < 20:
        return None
    rgb = img.convert("RGB")
    w, h = rgb.size
    px = rgb.load()

    y_scan0 = int(h * 0.10)
    y_scan1 = max(y_scan0 + 1, int(h * 0.88))
    x_lo = int(w * 0.45)
    x_hi = min(w, int(w * 0.85))
    track_cols = []
    for x in range(x_lo, x_hi):
        col_lums = sorted((px[x, y][0] + px[x, y][1] + px[x, y][2]) / 3.0 for y in range(y_scan0, y_scan1))
        if col_lums and col_lums[int(len(col_lums) * 0.35)] < 42.0:
            track_cols.append(x)
    if len(track_cols) < 3:
        return None

    y_lo = int(h * 0.06)
    y_hi = min(h, int(h * 0.96))
    row_lums = []
    for y in range(y_lo, y_hi):
        avg = sum((px[x, y][0] + px[x, y][1] + px[x, y][2]) / 3.0 for x in track_cols) / len(track_cols)
        row_lums.append((y, avg))
    if not row_lums:
        return None

    sorted_vals = sorted(v for _, v in row_lums)
    track_base = sorted_vals[int(len(sorted_vals) * 0.25)]
    thresh = track_base + 22.0

    best_score = 0.0
    best_cy = None
    run_ys = []
    run_score = 0.0
    for y, lum in row_lums:
        if lum >= thresh:
            run_ys.append(y)
            run_score += lum - track_base
        else:
            if len(run_ys) >= 4 and run_score > best_score:
                best_score = run_score
                best_cy = sum(run_ys) / len(run_ys)
            run_ys = []
            run_score = 0.0
    if len(run_ys) >= 4 and run_score > best_score:
        best_cy = sum(run_ys) / len(run_ys)

    if best_cy is None:
        return None
    off_y = h * 0.89
    full_y = h * 0.12
    return max(0.0, min(1.0, (off_y - best_cy) / max(1.0, off_y - full_y)))


def has_color(img, mode="red", ratio=0.015):
    px = list(img.convert("RGB").getdata())
    if not px:
        return False
    if mode == "red":
        cnt = sum(r >= 150 and r - g >= 55 and r - b >= 55 for r, g, b in px)
    else:
        cnt = sum(r >= 165 and g >= 130 and b <= 135 and r - b >= 65 and g - b >= 40 for r, g, b in px)
    return (cnt / len(px)) >= ratio


def count_dots(img, min_area=16):
    """Count yellow, red, white/light, and green signal blobs in a cropped signal image."""
    rgb = img.convert("RGB")
    w, h = rgb.size
    px = rgb.load()
    ym = [[False] * w for _ in range(h)]
    rm = [[False] * w for _ in range(h)]
    lm = [[False] * w for _ in range(h)]
    gm = [[False] * w for _ in range(h)]
    for y in range(h):
        for x in range(w):
            r, g, b = px[x, y]
            if r >= 165 and g >= 130 and b <= 135 and r - b >= 65 and g - b >= 40:
                ym[y][x] = True
            elif r >= 165 and g <= 125 and b <= 125 and r - g >= 65 and r - b >= 65:
                rm[y][x] = True
            elif g >= 150 and r <= 120 and g - r >= 45 and g - b >= 45:
                gm[y][x] = True
            elif r >= 170 and g >= 165 and b >= 160 and abs(r - g) <= 20 and abs(g - b) <= 20:
                lm[y][x] = True

    def blobs(mask):
        vis = [[False] * w for _ in range(h)]
        n = 0
        for y in range(h):
            for x in range(w):
                if mask[y][x] and not vis[y][x]:
                    q = deque([(x, y)])
                    vis[y][x] = True
                    area = 0
                    x0 = x1 = x
                    y0 = y1 = y
                    while q:
                        cx, cy = q.popleft()
                        area += 1
                        if cx < x0:
                            x0 = cx
                        elif cx > x1:
                            x1 = cx
                        if cy < y0:
                            y0 = cy
                        elif cy > y1:
                            y1 = cy
                        for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
                            if 0 <= nx < w and 0 <= ny < h and mask[ny][nx] and not vis[ny][nx]:
                                vis[ny][nx] = True
                                q.append((nx, ny))
                    if area >= min_area and 0.5 <= ((x1 - x0 + 1) / max(1, y1 - y0 + 1)) <= 2.0:
                        n += 1
        return n

    return blobs(ym), blobs(rm), blobs(lm), blobs(gm)


def has_shunt_signal(img, dots=None, min_area=16):
    """Detect a cleared UK Position Light Shunt Signal (2 diagonal white circular lamps).

    Distinct from white car stop boards (rectangular/bordered plaques or single-blob signs)
    and from red/yellow/green colour-light signals.
    """
    if img is None or img.width < 20 or img.height < 20:
        return False
    rgb = img.convert("RGB")
    y_dots, r_dots, _, g_dots = dots if dots is not None else count_dots(rgb, min_area=min_area)
    if y_dots > 0 or r_dots > 0 or g_dots > 0:
        return False

    w, h = rgb.size
    upper_h = max(1, int(h * 0.82))
    px = rgb.load()
    lm = [[False] * w for _ in range(upper_h)]
    for y in range(upper_h):
        for x in range(w):
            r, g, b = px[x, y]
            if r >= 170 and g >= 165 and b >= 160 and abs(r - g) <= 20 and abs(g - b) <= 20:
                lm[y][x] = True

    vis = [[False] * w for _ in range(upper_h)]
    lamps = []
    eff_min = max(6, int(min_area))
    for y in range(upper_h):
        for x in range(w):
            if lm[y][x] and not vis[y][x]:
                q = deque([(x, y)])
                vis[y][x] = True
                area = 0
                sx = sy = 0
                x0 = x1 = x
                y0 = y1 = y
                while q:
                    cx, cy = q.popleft()
                    area += 1
                    sx += cx
                    sy += cy
                    if cx < x0:
                        x0 = cx
                    elif cx > x1:
                        x1 = cx
                    if cy < y0:
                        y0 = cy
                    elif cy > y1:
                        y1 = cy
                    for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
                        if 0 <= nx < w and 0 <= ny < upper_h and lm[ny][nx] and not vis[ny][nx]:
                            vis[ny][nx] = True
                            q.append((nx, ny))
                bw = x1 - x0 + 1
                bh = y1 - y0 + 1
                if area < eff_min:
                    continue
                aspect = bw / max(1, bh)
                fill = area / max(1, bw * bh)
                if (
                    0.70 <= aspect <= 1.43
                    and 0.58 <= fill <= 0.90
                    and bw >= max(5, int(w * 0.12))
                    and bh >= max(5, int(h * 0.10))
                    and bw <= int(w * 0.55)
                    and bh <= int(h * 0.55)
                ):
                    lamps.append((area, bw, bh, sx / area, sy / area))

    if len(lamps) < 2:
        return False
    lamps.sort(key=lambda b: b[0], reverse=True)
    if len(lamps) > 2 and lamps[2][0] >= 0.30 * lamps[1][0]:
        return False

    (a1, bw1, bh1, cx1, cy1), (a2, bw2, bh2, cx2, cy2) = lamps[0], lamps[1]
    if min(a1, a2) / max(1, max(a1, a2)) < 0.55:
        return False

    avg_d = 0.25 * (bw1 + bh1 + bw2 + bh2)
    dx = abs(cx1 - cx2)
    dy = abs(cy1 - cy2)
    if dx < 0.5 * avg_d or dy < 0.5 * avg_d:
        return False
    diag_ratio = dx / max(1e-6, dy)
    return 0.40 <= diag_ratio <= 2.50


def has_stop_mark(img, dots=None):
    """Detect British Railway stop marks (car stop boards and buffer stops) in the signal box.

    Covers:
      - Red-and-white buffer stops (wide vivid red horizontal beam + white stripe).
      - Purple/magenta or blue car stop boards (e.g. Class 80x purple '5', blue 'S'/car boards).
      - Yellow/black hazard-bordered car stop boards (3+ yellow blobs; signals have at most 2).
      - White or white-plaque car stop signs (solid horizontal white bands in upper 82% of box,
        absent on standard dark colour-light signal heads).
    Standard colour-light red/green/yellow signal dots return ``False``.
    """
    if img is None or img.width < 20 or img.height < 20:
        return False
    rgb = img.convert("RGB")
    if has_shunt_signal(rgb, dots=dots):
        return False
    w, h = rgb.size
    px = rgb.load()
    total = max(1, w * h)

    red_xs = []
    white_cnt = 0
    upper_white_cnt = 0
    upper_black_cnt = 0
    w_x0, w_x1, w_y0, w_y1 = w, -1, h, -1
    y_x0, y_x1, y_y0, y_y1 = w, -1, h, -1
    purple_cnt = 0
    blue_cnt = 0
    white_wide_rows = 0
    wide_thresh = max(8, int(w * 0.22))
    upper_h = int(h * 0.85)
    plaque_h = max(1, int(h * 0.62))

    for y in range(h):
        run = 0
        max_run = 0
        for x in range(w):
            r, g, b = px[x, y]
            # Buffer stop uses vivid pure red (e.g. RGB(176, 0, 0)), distinct from pastel red signal (210, 97, 97)
            if r >= 145 and g <= 45 and b <= 45 and r - g >= 110:
                red_xs.append(x)
            if y < plaque_h and r <= 28 and g <= 28 and b <= 28:
                upper_black_cnt += 1
            if r >= 175 and g >= 175 and b >= 175 and (max(r, g, b) - min(r, g, b)) <= 25:
                white_cnt += 1
                if y < upper_h:
                    upper_white_cnt += 1
                    if x < w_x0:
                        w_x0 = x
                    if x > w_x1:
                        w_x1 = x
                    if y < w_y0:
                        w_y0 = y
                    if y > w_y1:
                        w_y1 = y
                run += 1
                if run > max_run:
                    max_run = run
            else:
                run = 0
            if r >= 165 and g >= 130 and b <= 135 and r - b >= 65 and g - b >= 40:
                if x < y_x0:
                    y_x0 = x
                if x > y_x1:
                    y_x1 = x
                if y < y_y0:
                    y_y0 = y
                if y > y_y1:
                    y_y1 = y
            # Purple / magenta car stop board (e.g. Class 80x purple square)
            if r >= 110 and b >= 110 and g <= min(r, b) - 25:
                purple_cnt += 1
            # Sign-blue car stop board
            elif b >= 120 and r <= 95 and b - r >= 45:
                blue_cnt += 1
        if y < upper_h and max_run >= wide_thresh:
            white_wide_rows += 1

    # 1. Red-and-white buffer stop
    if len(red_xs) >= 120 and white_cnt >= 40:
        span = (max(red_xs) - min(red_xs) + 1) / max(1, w)
        if span >= 0.55:
            return True

    # 2. Purple/magenta or blue car stop sign (never present in colour-light signals)
    if (purple_cnt / total) >= 0.03 or (blue_cnt / total) >= 0.04:
        return True

    y_dots, r_dots, _, g_dots = dots if dots is not None else count_dots(rgb, min_area=6)

    # 3. Yellow/black car stop sign:
    #    - Hazard-bordered (3+ yellow blobs; signals have at most 2)
    #    - Single yellow square board with dark glyph/text in its inner 50% core
    #      (a circular yellow signal dot is solid bright yellow throughout its inner 50% core).
    if r_dots == 0 and g_dots == 0:
        if y_dots >= 3:
            return True
        if y_dots == 1 and y_x1 > y_x0 and y_y1 > y_y0:
            yw = y_x1 - y_x0 + 1
            yh = y_y1 - y_y0 + 1
            if yw >= max(18, int(w * 0.26)) and yh >= max(18, int(h * 0.26)):
                cx0, cx1 = y_x0 + yw // 4, y_x1 - yw // 4
                cy0, cy1 = y_y0 + yh // 4, y_y1 - yh // 4
                core_tot = max(1, (cx1 - cx0 + 1) * (cy1 - cy0 + 1))
                core_dark = 0
                for cy in range(cy0, cy1 + 1):
                    for cx in range(cx0, cx1 + 1):
                        cr, cg, cb = px[cx, cy]
                        if max(cr, cg, cb) <= 95:
                            core_dark += 1
                if (core_dark / core_tot) >= 0.05:
                    return True

    # 4. White / white-bordered car stop sign (e.g. 'S', '4', '6', '8', 'CLASS 80x', 'PLATFORM X')
    if r_dots == 0 and g_dots == 0:
        if white_wide_rows >= 2:
            return True
        if (
            y_dots == 0
            and upper_white_cnt >= max(35, int(total * 0.025))
            and (w_x1 - w_x0 + 1) >= max(12, int(w * 0.22))
            and (w_y1 - w_y0 + 1) >= max(12, int(h * 0.22))
        ):
            return True
        # 5. Black-background car stop plaque with white digits (e.g. '1-6', '5-6', '6' Car Stop)
        if (
            y_dots == 0
            and upper_black_cnt >= max(80, int(w * plaque_h * 0.16))
            and upper_white_cnt >= 16
            and (w_x1 - w_x0 + 1) >= max(6, int(w * 0.10))
            and (w_y1 - w_y0 + 1) >= max(6, int(h * 0.10))
        ):
            return True

    return False


def ocr_dist_variants(img, border=12, validator=None, whitelist=""):
    """多組前處理嘗試辨識距離/站點區域，優先回傳通過 validator 的字串"""
    if _is_blank_crop(img):
        return ""
    scale = 4
    first_nonempty = ""

    def _try_variant(g, need_border=False):
        nonlocal first_nonempty
        if need_border:
            g = ImageOps.expand(g, border=border, fill=255)
        for psm in (7, 6):
            txt = ocr_recognize(g, psm=psm, whitelist=whitelist)
            cleaned = " ".join(txt.split()).strip()
            if not cleaned:
                continue
            if not first_nonempty:
                first_nonempty = cleaned
            if validator is None or validator(cleaned):
                return cleaned
        return None

    # Fast path: try soft anti-aliased HSV Value first before building binary fallbacks
    soft_im = _prep_soft_value(img, scale=scale, border=max(16, border))
    if soft_im is not None:
        hit = _try_variant(soft_im, need_border=False)
        if hit is not None:
            return hit

    # Lazy fallback variants only when soft_im did not satisfy validator
    base = ImageOps.grayscale(img).resize((img.width * scale, img.height * scale), Image.Resampling.LANCZOS)
    base = ImageOps.autocontrast(base, cutoff=1)
    inv_base = ImageOps.invert(base)
    need_b = border > 0
    for v_im in (
        inv_base.point(lambda x: 255 if x > 135 else 0),
        inv_base.point(lambda x: 255 if x > 115 else 0),
        base.point(lambda x: 255 if x > 105 else 0),
        base.point(lambda x: 255 if x > 80 else 0),
    ):
        hit = _try_variant(v_im, need_border=need_b)
        if hit is not None:
            return hit
    return first_nonempty


def grab_dist_ocr(sct, box, frame=None, validator=None, whitelist=""):
    return ocr_dist_variants(grab_rgb(sct, box, frame=frame), validator=validator, whitelist=whitelist)


def parse_signal_distance(txt, allow_plain_meters=False):
    """
    擷取 Signal distance 數字與單位（m / yd / ft / mi）。
    若無合法數字或為亂碼，回傳 (None, None, None)。
    """
    if not txt:
        return None, None, None
    s = " ".join(txt.lower().replace(",", ".").replace("。", ".").split()).strip()
    if not s or s in {"--", "-", "ee", "na", "n/a", "none", "null"}:
        return None, None, None
    # Handle OCR merging 'in' with digits (e.g. 'in0.15mi', '.in0.18mi', 'in l.5mi', 'ind.3lmi', 'ind0.25mi', 'indO.27mi', 'ind014mi1', 'inl40m', 'inIm')
    s = re.sub(r"in\s*[do]\s*[0o]\.(\d+)", r"in 0.\1", s)
    s = re.sub(r"in\s*[do]\s*(0\.\d+)", r"in \1", s)
    s = re.sub(r"in\s*[do]\.(\d)", r"in 0.\1", s)
    s = re.sub(r"in\s*[do]?\s*0(\d{2})\s*m[il1|]", r"in 0.\1 mi", s)
    s = re.sub(r"in\s*[li|](\.\d+)", r"in 1\1", s)
    s = re.sub(r"in\s*[li|](\d+(?:\.\d+)?\s*(?:m(?![a-z])|mi\b|miles?\b|yds?\b|yards?\b|ft\b))", r"in 1\1", s)
    s = re.sub(r"in\s*[li|]o\s*m(?![a-z])", "in 10 m", s)
    s = re.sub(r"in\s*[li|]\s*m(?![a-z])", "in 1 m", s)
    s = re.sub(r"in(?=\d)", "in ", s)
    # Normalize 'l'/'|'/upper-'I' misread for '1' inside decimal/number before distance units (e.g. '0.3lmi', '0.4Imi')
    s = re.sub(r"(?<=\d)[li|](?=\d|\.|(?:\s*(?:m(?![a-z])|mi\b|miles?\b|m[lt1|]\b|yds?\b|yards?\b|ft\b)))", "1", s)
    s = re.sub(r"(?<=\.)[li|](?=\d|\s*(?:m(?![a-z])|mi\b|miles?\b|m[lt1|]\b|yds?\b|yards?\b|ft\b))", "1", s)
    # Normalize 'o' misread for '0' adjacent to digits, decimal point, or distance units (e.g. 'Om' -> '0m', '1Om' -> '10m', 'O.02mi' -> '0.02mi')
    s = re.sub(r"(?<![a-z])o(?=\s*(?:\.\d|\d|m(?![a-z])|mi\b|miles?\b|m[lt1|]\b|yds?\b|yards?\b|ft\b))", "0", s)
    s = re.sub(r"(?<=\d)o(?=\d|\.|(?:\s*(?:m(?![a-z])|mi\b|miles?\b|m[lt1|]\b|yds?\b|yards?\b|ft\b))|\b)", "0", s)
    # Normalize leading-dot decimals (e.g. '.05 mi' -> '0.05 mi')
    s = re.sub(r"(?<![0-9a-z])\.(\d+)", r"0.\1", s)
    # Common OCR slips on units: 'rn' -> 'm', 'ml'/'m1'/'m|'/'mt'/'mi1' -> 'mi'
    s = re.sub(r"(\d+(?:\.\d+)?)\s*rn(?![a-z])", r"\1 m", s)
    s = re.sub(r"(\d+(?:\.\d+)?)\s*mi[1l|](?![a-z])", r"\1 mi", s)
    s = re.sub(r"(\d+(?:\.\d+)?)\s*m[l1|t](?![a-z])", r"\1 mi", s)
    # British Railway NEVER displays decimal meters (meters are always integers, e.g. '140m');
    # a decimal distance followed by 'm' (e.g. '0.46m', '0.08m', '1.25m') is ALWAYS truncated 'mi'!
    s = re.sub(r"(?<![a-z0-9.])(\d+\.\d+)\s*m(?![a-z])", r"\1 mi", s)

    m_yd = re.search(r"(?<![a-z0-9.])(\d+(?:\.\d+)?)\s*(?:yards?|yds?)(?![a-z])", s)
    if m_yd:
        val_m = float(m_yd.group(1)) * 0.9144
        if 0.0 <= val_m <= 5000.0:
            return val_m / METERS_PER_MILE, "m", val_m
        return None, None, None

    m_ft = re.search(r"(?<![a-z0-9.])(\d+(?:\.\d+)?)\s*(?:feet|ft)(?![a-z])", s)
    if m_ft:
        val_m = float(m_ft.group(1)) * 0.3048
        if 0.0 <= val_m <= 5000.0:
            return val_m / METERS_PER_MILE, "m", val_m
        return None, None, None

    m_cm = re.search(r"(?<![a-z0-9.])(\d+(?:\.\d+)?)\s*cm(?![a-z])", s)
    if m_cm:
        val_m = float(m_cm.group(1)) / 100.0
        if 0.0 <= val_m <= 5000.0:
            return val_m / METERS_PER_MILE, "m", val_m
        return None, None, None

    m_m = re.search(r"(?<![a-z0-9.])(\d+(?:\.\d+)?)\s*m(?![a-z])", s)
    if m_m:
        val_m = float(m_m.group(1))
        if 0.0 <= val_m <= 5000.0:
            return val_m / METERS_PER_MILE, "m", val_m
        return None, None, None

    m_mi = re.search(r"(?<![a-z0-9.])(\d+(?:\.\d+)?)\s*(?:miles?|mi)\b", s)
    if m_mi:
        val_mi = float(m_mi.group(1))
        if 0.0 <= val_mi <= 50.0:
            return val_mi, "mi", val_mi * METERS_PER_MILE
        return None, None, None

    m_flt = re.search(r"(?<![a-z0-9.])(\d+\.\d+)(?![a-z0-9.])", s)
    if m_flt:
        val_mi = float(m_flt.group(1))
        if 0.0 <= val_mi <= 50.0:
            return val_mi, "mi", val_mi * METERS_PER_MILE
        return None, None, None

    m_int = re.search(r"(?<![a-z0-9.])(\d{1,4})(?![a-z0-9.])", s)
    if m_int:
        num = float(m_int.group(1))
        if num == 0.0:
            return 0.0, "m", 0.0
        if allow_plain_meters and 0.0 <= num <= 2000.0:
            return num / METERS_PER_MILE, "m", num
        return None, None, None

    return None, None, None


def parse_arrsta_dist(norm_txt):
    """僅在出現明確進站距離格式（in X.Xmi / in X.X miles / in XXm / in XXyd）時擷取距離，避免雜訊誤觸發"""
    # Fix common OCR slip where 'in 1.57' becomes 'inl.57' or 'in l.57'
    cleaned = re.sub(r"\bin\s*[li|](\.\d+)", r"in 1\1", norm_txt)
    m_yd = re.search(r"\bin\s*(\d+(?:\.\d+)?)\s*(?:yards?|yds?)(?![a-z])", cleaned)
    if m_yd:
        val_yd = float(m_yd.group(1))
        val_m = val_yd * 0.9144
        if 0.0 < val_m <= 2000.0:
            return val_m / METERS_PER_MILE, f"in {val_yd:g}yd"

    m_m = re.search(r"\bin\s*(\d+(?:\.\d+)?)\s*m(?![a-z])", cleaned)
    if m_m:
        val_m = float(m_m.group(1))
        if 0.0 < val_m <= 2000.0:
            return val_m / METERS_PER_MILE, f"in {val_m:g}m"

    m_mi = re.search(r"\bin\s*(\d+(?:\.\d+)?)\s*(?:miles?|mi)\b", cleaned)
    if m_mi:
        val_mi = float(m_mi.group(1))
        if 0.0 < val_mi <= 5.0:
            return val_mi, f"in {val_mi:g}mi"

    return None, None


def norm_ocr(txt):
    s = " ".join((txt or "").split()).strip()
    return "--" if not s or s.lower() in {"ee", "--", "-"} else s


def ocr_img(
    img,
    wl="",
    psm=7,
    inv=False,
    scale=None,
    border=0,
    median_filter=True,
    use_value=False,
    threshold=125,
):
    if _is_blank_crop(img):
        return ""
    sc = scale if scale is not None else (3 if min(img.size) <= 45 else 2)
    base = img.convert("HSV").getchannel("V") if use_value else ImageOps.grayscale(img)
    g = base.resize((img.width * sc, img.height * sc), Image.Resampling.LANCZOS)
    g = ImageOps.autocontrast(g, cutoff=1)
    if median_filter:
        g = g.filter(ImageFilter.MedianFilter(size=3))
    if inv:
        g = ImageOps.invert(g).point(lambda x, th=threshold: 255 if x > th else 0)
    else:
        g = g.point(lambda x, th=threshold: 255 if x > th else 0)
    if border > 0:
        g = ImageOps.expand(g, border=border, fill=255)
    return ocr_recognize(g, psm=psm, whitelist=wl)


def _find_digit_spans(img):
    """Return horizontal ``(x0, x1)`` spans of real digit-height ink groups in a dark-bg speed crop."""
    if img is None or img.width < 4 or img.height < 6:
        return []
    v = img.convert("HSV").getchannel("V")
    w, h = v.size
    bg, hi = _val_bg_hi(v)
    if hi - bg < 30:
        return []
    px = v.load()
    th = bg + max(18, int((hi - bg) * 0.45))
    # Ignore 1px outer top/bottom border if tall enough, to avoid dial bezel edge specks
    y_lo = 1 if h >= 12 else 0
    y_hi = h - 1 if h >= 12 else h
    min_h = max(4, int((y_hi - y_lo) * 0.35))

    spans = []
    in_grp = False
    g_x0 = 0
    g_ymin = h
    g_ymax = -1
    for x in range(w):
        col_ys = [y for y in range(y_lo, y_hi) if px[x, y] >= th]
        if col_ys:
            if not in_grp:
                in_grp = True
                g_x0 = x
                g_ymin = col_ys[0]
                g_ymax = col_ys[-1]
            else:
                if col_ys[0] < g_ymin:
                    g_ymin = col_ys[0]
                if col_ys[-1] > g_ymax:
                    g_ymax = col_ys[-1]
        elif in_grp:
            if (g_ymax - g_ymin + 1) >= min_h:
                spans.append((g_x0, x - 1))
            in_grp = False
    if in_grp and (g_ymax - g_ymin + 1) >= min_h:
        spans.append((g_x0, w - 1))
    return spans


def count_digit_groups(img):
    """Count distinct horizontal ink groups of real digit height in a dark-bg speed crop.

    Used to structurally reject dropped-digit OCR slips (e.g. '110' -> '10' when 3 groups exist).
    """
    return len(_find_digit_spans(img))


def _prep_soft_value(img, scale=6, border=24):
    """Prepare an anti-aliased black-on-white HSV Value image for Tesseract 5 LSTM."""
    v = img.convert("HSV").getchannel("V")
    w, h = v.size
    bg, hi = _val_bg_hi(v)
    if hi - bg < 25:
        return None
    lo = bg + max(12, int((hi - bg) * 0.16))
    scale_f = 255.0 / max(1, hi - lo)
    lut = [0 if p <= lo else min(255, int((p - lo) * scale_f)) for p in range(256)]
    v_norm = v.point(lut)
    v_up = v_norm.resize((w * scale, h * scale), Image.Resampling.BICUBIC)
    inv = ImageOps.invert(v_up)
    return ImageOps.expand(inv, border=border, fill=255)


def ocr_speed_digits(
    img,
    inv=True,
    scale=None,
    border=0,
    median_filter=False,
    min_val=0,
    max_val=250,
    multiples_of_5=False,
):
    """Read speedometer or speed-limit digits using anti-aliased HSV Value + digit-count guard.

    Preserves full contrast for red/yellow/white digits, avoids harsh binarization erosion
    on thin '1' strokes, and rejects readings with fewer digits than the visually detected
    digit groups (preventing '110' -> '10' and '15' -> '5').
    Returns ``(parsed_int_or_None, raw_text)``.
    """
    if _is_blank_crop(img):
        return None, ""
    if inv:
        t_val, t_raw, _ = match_speed_digits(
            img,
            min_val=min_val,
            max_val=max_val,
            multiples_of_5=multiples_of_5,
        )
        if t_val is not None:
            return t_val, t_raw
    first_raw = ""
    votes: dict[int, int] = {}
    raw_by_val: dict[int, str] = {}
    digit_spans = _find_digit_spans(img) if inv else []
    seg_cnt = 0
    if inv:
        norm_map, _ = extract_hud_digit_map(img)
        seg_patches = segment_hud_digits(norm_map)
        seg_cnt = len(seg_patches)
        # Wide merged pair (e.g. touching '15' with w=14, h=14) counts as >= 2 digits
        if norm_map is not None and seg_patches:
            ys = np.where(norm_map.max(axis=1) >= 0.35)[0]
            gh = (int(ys[-1]) - int(ys[0]) + 1) if len(ys) >= 4 else 0
            if gh > 0:
                est_cnt = 0
                for sx0, sx1, _ in seg_patches:
                    sw = sx1 - sx0
                    est_cnt += 2 if (sw >= max(10, int(gh * 0.88))) else 1
                seg_cnt = max(seg_cnt, est_cnt)
    min_digits = min(max(len(digit_spans), seg_cnt), 3) if inv else 0

    def _record(raw: str):
        nonlocal first_raw
        if raw and not first_raw:
            first_raw = raw
        m = re.search(r"(\d{1,3})", raw)
        if not m:
            return None
        val = int(m.group(1))
        if not (min_val <= val <= max_val):
            return None
        if multiples_of_5 and (val % 5 != 0):
            return None
        if min_digits >= 2 and len(str(val)) < min_digits:
            return None
        votes[val] = votes.get(val, 0) + 1
        raw_by_val.setdefault(val, raw)
        return val

    # 1. Primary passes: soft anti-aliased HSV Value (ideal for Tesseract 5 LSTM).
    #    Fast path: try scale=4 psm=7 first; if high-confidence (>=82%) and matches digit count,
    #    return in a single OCR call (~1.2 ms) instead of voting across multiple passes.
    if inv:
        fast_im = _prep_soft_value(img, scale=4, border=max(14, border))
        if fast_im is None and min_digits == 0:
            return None, ""
        if fast_im is not None:
            raw_fast, conf_fast = ocr_recognize_with_conf(fast_im, psm=7, whitelist="0123456789")
            val_fast = _record(raw_fast)
            if val_fast is not None and conf_fast >= 82:
                return val_fast, raw_by_val[val_fast]

        soft_im = _prep_soft_value(img, scale=6, border=max(20, border))
        if soft_im is not None:
            soft_psms = (7, 8, 10) if min_digits == 1 else (7, 8)
            for psm in soft_psms:
                raw, conf = ocr_recognize_with_conf(soft_im, psm=psm, whitelist="0123456789")
                val = _record(raw)
                if val is not None and (votes[val] >= 2 or conf >= 88):
                    return val, raw_by_val[val]

    # 2. Fallback passes: binary HSV Value & grayscale
    passes = (
        [(True, 145, 7), (True, 165, 7), (True, 145, 8), (False, 145, 7)]
        if inv
        else [(True, 125, 7), (True, 105, 7), (True, 125, 8), (False, 125, 7)]
    )
    for use_v, th, psm in passes:
        raw = ocr_img(
            img,
            "0123456789",
            psm=psm,
            inv=inv,
            scale=scale,
            border=border,
            median_filter=median_filter,
            use_value=use_v,
            threshold=th,
        )
        val = _record(raw)
        if val is not None and votes[val] >= 2:
            return val, raw_by_val[val]

    # 3. Per-digit segmented fallback for tightly-spaced multi-digit numbers (e.g. '111' -> '11')
    if not votes and inv and 2 <= len(digit_spans) <= 3:
        w, h = img.size
        chars = []
        for sx0, sx1 in digit_spans:
            g_crop = img.crop((max(0, sx0 - 1), 0, min(w, sx1 + 2), h))
            gs = _prep_soft_value(g_crop, scale=6, border=24)
            if gs is None:
                break
            ch_raw = ocr_recognize(gs, psm=10, whitelist="0123456789")
            m_d = re.search(r"(\d)", ch_raw)
            if not m_d:
                break
            chars.append(m_d.group(1))
        if len(chars) == len(digit_spans):
            val = _record("".join(chars))
            if val is not None:
                return val, raw_by_val[val]

    if not votes and inv and border > 0 and min_digits <= 1:
        raw = ocr_img(
            img,
            "0123456789",
            psm=10,
            inv=inv,
            scale=scale,
            border=border,
            median_filter=median_filter,
            use_value=True,
            threshold=145,
        )
        val = _record(raw)
        if val is not None:
            return val, raw_by_val[val]

    if not votes:
        return None, first_raw

    best = max(votes.keys(), key=lambda v: (votes[v], len(str(v)), v))
    return best, raw_by_val[best]


def get_uk_time_hms():
    """Return current real-world UK time (Europe/London, GMT/BST) as 'HH:MM:SS', or None if unavailable."""
    try:
        return datetime.now(ZoneInfo("Europe/London")).strftime("%H:%M:%S")
    except Exception:
        return None


def grab_ocr(sct, box, wl="", psm=7, inv=False, frame=None, scale=None, border=0, median_filter=True):
    return ocr_img(
        grab_rgb(sct, box, frame=frame),
        wl,
        psm,
        inv,
        scale=scale,
        border=border,
        median_filter=median_filter,
    )


def parse_sec(s, has_s=False):
    m = re.match(r"^(\d{1,2}):(\d{2}):(\d{2})$" if has_s else r"^(\d{1,2}):(\d{2})$", s.strip())
    if not m:
        return None
    v = [int(x) for x in m.groups()]
    h, mi, sec = v[0], v[1], (v[2] if has_s else 0)
    return None if (h > 23 or mi > 59 or sec > 59) else h * 3600 + mi * 60 + sec


def parse_hm_with_half(txt):
    """Parse HH:MM with optional British Railway half-minute marker ('½', '1/2', OCR '¥2'/'V2'/'Ya'/'%'/' 2')."""
    if not txt:
        return None
    m = re.search(r"(?<!\d)(\d{2}:\d{2})(?!\d)(.*)", txt.strip())
    if not m:
        return None
    base = parse_sec(m.group(1))
    if base is None:
        return None
    tail = m.group(2).strip()
    if tail and re.match(r"^(?:½|1/2|%|¥\s*[2%]?|v\s*2|ya|2\b)", tail, flags=re.IGNORECASE):
        return base + 30
    return base


def extract_expt_time(txt):
    """偵測文字中是否包含 'Expt.'（或 'Expt'），若有則擷取其後方的 HH:MM（含 ½ 半分）時間秒數"""
    if not txt:
        return None
    m = re.search(r"\bexpt\.?[\s:：-]*(.+)$", txt.strip(), flags=re.IGNORECASE)
    if not m:
        return None
    return parse_hm_with_half(m.group(1))


def classify_remind_ui(text: str) -> dict[str, bool]:
    """Classify British Railway remindUI banner OCR text into structured flags.

    Detects:
      - ``open_doors``: '[T] Open doors' (stopped at platform, ready to open)
      - ``doors_open``: 'Doors open' (boarding / loading progress bar)
      - ``close_doors``: '[T] Close doors' / 'loading complete'
      - ``door_closed``: 'Door Closed' / 'Doors closed'
      - ``signal_bell``: '[T] Signal Bell' / 'Buzz to signal departure'
      - ``cancel_aws``: 'Cancel AWS'
      - ``start_engines``: '[O] Start Engines' / 'No power' engine prompt
      - ``raise_pantograph``: '[P] Raise Pantograph'
      - ``enable_battery``: '[9] Enable Battery'
      - ``door_prompt``: any door/departure prompt (including 'Press T')
    """
    norm = " ".join((text or "").lower().split())
    open_doors = bool(re.search(r"\bopen\s+doors?\b", norm))
    doors_open = bool(not open_doors and re.search(r"\bdoors?\s+open\b", norm))
    close_doors = bool(
        re.search(r"\bclose\s+doors?\b", norm)
        or "loading complete" in norm
        or ("loading" in norm and "complete" in norm)
    )
    door_closed = bool(
        re.search(r"\bdoors?\s+closed\b", norm)
        or ("door" in norm and "closed" in norm)
    )
    signal_bell = bool(
        re.search(r"\bsignal\s+bell\b", norm)
        or "buzz to signal departure" in norm
        or ("buzz" in norm and ("signal" in norm or "departure" in norm))
    )
    cancel_aws = bool("cancel aws" in norm or ("cancel" in norm and "aws" in norm))
    start_engines = bool(
        re.search(r"\bstart\s+engines?\b", norm)
        or ("no power" in norm and "engine" in norm)
    )
    raise_pantograph = bool("pantograph" in norm)
    enable_battery = bool("battery" in norm)
    door_prompt = bool(
        open_doors
        or doors_open
        or close_doors
        or door_closed
        or signal_bell
        or "door" in norm
        or bool(re.search(r"\bpress\s+\[?t\]?\b", norm))
    )
    return {
        "open_doors": open_doors,
        "doors_open": doors_open,
        "close_doors": close_doors,
        "door_closed": door_closed,
        "signal_bell": signal_bell,
        "cancel_aws": cancel_aws,
        "start_engines": start_engines,
        "raise_pantograph": raise_pantograph,
        "enable_battery": enable_battery,
        "door_prompt": door_prompt,
    }


def read_power_prompt_progress(img: Image.Image) -> Optional[float]:
    """Detect the horizontal hold-to-fill progress bar inside a British Railway remindUI card.

    Returns the fill fraction in ``[0.0, 1.0]`` when a valid progress bar is visible
    (bright white filled portion on the left over a neutral grey track), or ``None``
    if no progress bar is present.
    """
    if img is None or img.width < 40 or img.height < 20:
        return None
    arr = np.asarray(img.convert("RGB"), dtype=np.int16)
    h, w, _ = arr.shape
    gray = arr.mean(axis=2)
    sat = arr.max(axis=2) - arr.min(axis=2)

    # Progress bar track (grey ~115-140) and filled portion (white ~235-255) are both neutral and brighter than card bg
    track_mask = (sat <= 35) & (gray >= 85)

    min_bar_w = max(24, int(w * 0.22))
    max_bar_w = int(w * 0.85)
    min_bar_h = 2
    max_bar_h = max(12, int(h * 0.16))

    # For each row inside the card interior, find the longest contiguous horizontal track run
    y_lo = max(2, int(h * 0.12))
    y_hi = min(h - 2, int(h * 0.88))
    row_runs: dict[int, tuple[int, int]] = {}
    for y in range(y_lo, y_hi):
        cols = np.flatnonzero(track_mask[y])
        if cols.size < min_bar_w:
            continue
        best_x1 = int(cols[0])
        best_x2 = best_x1 + 1
        cur_x1 = best_x1
        prev = best_x1
        for c_val in cols[1:]:
            c = int(c_val)
            if c - prev <= 2:
                prev = c
            else:
                if (prev + 1 - cur_x1) > (best_x2 - best_x1):
                    best_x1, best_x2 = cur_x1, prev + 1
                cur_x1 = c
                prev = c
        if (prev + 1 - cur_x1) > (best_x2 - best_x1):
            best_x1, best_x2 = cur_x1, prev + 1
        bw = best_x2 - best_x1
        if min_bar_w <= bw <= max_bar_w:
            row_runs[y] = (best_x1, best_x2)

    if not row_runs:
        return None

    # Group consecutive rows with aligned [x1, x2] bounds into candidate horizontal bars
    sorted_ys = sorted(row_runs)
    groups: list[list[int]] = []
    cur_grp = [sorted_ys[0]]
    for y in sorted_ys[1:]:
        prev_y = cur_grp[-1]
        px1, px2 = row_runs[prev_y]
        cx1, cx2 = row_runs[y]
        if y == prev_y + 1 and abs(cx1 - px1) <= 4 and abs(cx2 - px2) <= 4:
            cur_grp.append(y)
        else:
            groups.append(cur_grp)
            cur_grp = [y]
    groups.append(cur_grp)

    best_score = -1.0
    best_fill: Optional[float] = None
    for grp in groups:
        bh = len(grp)
        if not (min_bar_h <= bh <= max_bar_h):
            continue
        y1, y2 = grp[0], grp[-1] + 1
        x1 = int(np.median([row_runs[y][0] for y in grp]))
        x2 = int(np.median([row_runs[y][1] for y in grp]))
        bw = x2 - x1
        if not (min_bar_w <= bw <= max_bar_w):
            continue
        if (bw / max(1, bh)) < 5.0:
            continue
        # Must be a solid horizontal bar
        if float(track_mask[y1:y2, x1:x2].mean()) < 0.88:
            continue
        # Dark card background directly above and below the bar
        above_y1 = max(0, y1 - 3)
        below_y2 = min(h, y2 + 3)
        if above_y1 < y1 and float(gray[above_y1:y1, x1:x2].mean()) >= 85.0:
            continue
        if y2 < below_y2 and float(gray[y2:below_y2, x1:x2].mean()) >= 85.0:
            continue

        col_med = np.median(gray[y1:y2, x1:x2], axis=0)
        filled_cols = np.flatnonzero(col_med >= 195.0)
        if filled_cols.size > 0:
            # Filled region must start near the left edge of the track
            if int(filled_cols[0]) > max(4, int(bw * 0.12)):
                continue
            fill_ratio = float(filled_cols[-1] + 1) / float(bw)
        else:
            fill_ratio = 0.0
        fill_ratio = max(0.0, min(1.0, fill_ratio))

        score = float(bw * bh)
        if score > best_score:
            best_score = score
            best_fill = fill_ratio

    return best_fill
