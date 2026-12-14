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
    if img is None or img.width <= 0 or img.height <= 0:
        return False
    g = img if img.mode == "L" else ImageOps.grayscale(img)
    total = g.width * g.height
    if total <= 0:
        return False
    hist = g.histogram()
    return (sum(hist[int(th) :]) / total) >= ratio


def grab_rgb(sct, box, frame=None):
    if frame is not None:
        raw_x1 = int(box["left"])
        raw_y1 = int(box["top"])
        raw_x2 = raw_x1 + int(box["width"])
        raw_y2 = raw_y1 + int(box["height"])
        x1 = max(0, raw_x1)
        y1 = max(0, raw_y1)
        x2 = min(frame.width, raw_x2)
        y2 = min(frame.height, raw_y2)
        if x2 <= x1 or y2 <= y1:
            return Image.new("RGB", (1, 1))
        return frame.crop((x1, y1, x2, y2))
    if hasattr(sct, "grab_region"):
        img = sct.grab_region(box)
        return img if img is not None else Image.new("RGB", (1, 1))
    raw = sct.grab(box)
    return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")


def read_throttle_bar_state(img):
    """Detect the red handle bar and Emergency Brake ('E-') state on a combined gauge.

    Returns ``(pos, in_eb)`` where ``pos`` is in ``[-1.0, +1.0]`` (+1.0 = FULL power,
    0.0 = OFF, -1.0 = Full Service Brake / EB) and ``in_eb`` is True when the bar sits
    below the ``FULL-`` notch in the ``E-`` emergency zone. Returns ``(None, False)``
    if no red bar is visible.
    """
    if img is None or img.width < 10 or img.height < 20:
        return None, False
    rgb = img if img.mode == "RGB" else img.convert("RGB")
    w, h = rgb.size
    x_start = max(0, w - max(16, int(round(w * 0.22))))
    arr = np.asarray(rgb, dtype=np.int16)[:, x_start:, :]
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    mask = (r >= 135) & (g <= 85) & (b <= 85) & ((r - g) >= 65) & ((r - b) >= 65)
    ys = np.nonzero(mask)[0]
    if ys.size < 6:
        return None, False
    cy = float(ys.mean())
    ratio = cy / max(1.0, float(h))
    # Measured on 1080p gauge (115 px tall):
    #   FULL power ~0.08-0.10, OFF ~0.49, FULL- (100% service brake) ~0.804, E- (EB) ~0.878-0.887
    off_y = h * 0.49
    top_y = h * 0.08
    full_brake_y = h * 0.805
    in_eb = ratio >= 0.845
    if cy <= off_y:
        pos = max(0.0, min(1.0, (off_y - cy) / max(1.0, off_y - top_y)))
        return pos, False
    pos = -max(0.0, min(1.0, (cy - off_y) / max(1.0, full_brake_y - off_y)))
    return pos, in_eb


def read_throttle_bar(img):
    """Detect the red handle bar inside the British Railway throttle gauge.

    Returns a normalized signed position in [-1.0, +1.0] (+1.0 = FULL power,
    0.0 = OFF, -1.0 = Full Brake / EB), or None if no red bar is visible.
    """
    pos, _ = read_throttle_bar_state(img)
    return pos


def read_two_handle_brake_state(img, brake_notches=3):
    """Detect the red brake handle bar and Emergency Brake ('E') state on a two-handle gauge.

    On two-handle trains the left gauge is the brake handle: OFF is at the bottom
    (~89% height), service notches 1..FULL progress upward, and E-brake is at the
    top (~12%). Returns ``(brake_mag, in_eb)`` or ``(None, False)`` if not visible.
    """
    if img is None or img.width < 10 or img.height < 20:
        return None, False
    rgb = img if img.mode == "RGB" else img.convert("RGB")
    w, h = rgb.size
    # Scan the track half (right 50%) so the red 'E' label on the left is excluded.
    x_start = int(w * 0.50)
    arr = np.asarray(rgb, dtype=np.int16)[:, x_start:, :]
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    mask = (r >= 145) & (g <= 75) & (b <= 75) & ((r - g) >= 75) & ((r - b) >= 75)
    ys = np.nonzero(mask)[0]
    if ys.size < 6:
        return None, False
    cy = float(ys.mean())
    off_y = h * 0.89
    e_y = h * 0.12
    full_y = e_y + (off_y - e_y) / (max(1, int(brake_notches)) + 1)
    eb_thresh_y = (e_y + full_y) * 0.5
    in_eb = cy <= eb_thresh_y
    mag = max(0.0, min(1.0, (off_y - cy) / max(1.0, off_y - full_y)))
    return mag, in_eb


def read_two_handle_brake_bar(img, brake_notches=3):
    """Detect the red brake handle bar on a two-handle British Railway HUD gauge.

    Returns brake magnitude in [0.0, 1.0], or None if not visible.
    """
    mag, _ = read_two_handle_brake_state(img, brake_notches=brake_notches)
    return mag


def read_two_handle_power_bar(img):
    """Detect the grey power handle bar on a two-handle British Railway HUD gauge.

    On two-handle trains the right gauge is the power handle: OFF is at the bottom
    (~89% height) and FULL power is at the top (~12%). Locates the dark vertical
    track and finds the grey handle knob interrupting it. Returns [0.0, 1.0] or None.
    """
    if img is None or img.width < 10 or img.height < 20:
        return None
    rgb = img if img.mode == "RGB" else img.convert("RGB")
    w, h = rgb.size
    lum = np.asarray(rgb, dtype=np.float32).mean(axis=2)

    y_scan0 = int(h * 0.10)
    y_scan1 = max(y_scan0 + 1, int(h * 0.88))
    x_lo = int(w * 0.45)
    x_hi = min(w, int(w * 0.85))
    if x_hi <= x_lo:
        return None
    col_slice = np.sort(lum[y_scan0:y_scan1, x_lo:x_hi], axis=0)
    idx35 = int(col_slice.shape[0] * 0.35)
    track_cols = x_lo + np.flatnonzero(col_slice[idx35] < 42.0)
    if track_cols.size < 3:
        return None

    y_lo = int(h * 0.06)
    y_hi = min(h, int(h * 0.96))
    if y_hi <= y_lo:
        return None
    row_avgs = lum[y_lo:y_hi, :][:, track_cols].mean(axis=1)
    sorted_vals = np.sort(row_avgs)
    track_base = float(sorted_vals[int(sorted_vals.size * 0.25)])
    thresh = track_base + 22.0

    best_score = 0.0
    best_cy = None
    run_ys: list[int] = []
    run_score = 0.0
    for offset, avg in enumerate(row_avgs.tolist()):
        y = y_lo + offset
        if avg >= thresh:
            run_ys.append(y)
            run_score += avg - track_base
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
    if img is None or img.width <= 0 or img.height <= 0:
        return False
    rgb = img if img.mode == "RGB" else img.convert("RGB")
    arr = np.asarray(rgb, dtype=np.int16)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    if mode == "red":
        mask = (r >= 150) & ((r - g) >= 55) & ((r - b) >= 55)
    else:
        mask = (r >= 165) & (g >= 130) & (b <= 135) & ((r - b) >= 65) & ((g - b) >= 40)
    return float(mask.mean()) >= ratio


def count_dots(img, min_area=16):
    """Count yellow, red, white/light, and green signal blobs in a cropped signal image."""
    if img is None or img.width <= 0 or img.height <= 0:
        return 0, 0, 0, 0
    rgb = img if img.mode == "RGB" else img.convert("RGB")
    w, h = rgb.size
    arr = np.asarray(rgb, dtype=np.int16)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    ym = (r >= 165) & (g >= 130) & (b <= 135) & ((r - b) >= 65) & ((g - b) >= 40)
    rm = (~ym) & (r >= 165) & (g <= 125) & (b <= 125) & ((r - g) >= 65) & ((r - b) >= 65)
    gm = (~ym) & (~rm) & (g >= 150) & (r <= 120) & ((g - r) >= 45) & ((g - b) >= 45)
    lm = (~ym) & (~rm) & (~gm) & (r >= 170) & (g >= 165) & (b >= 160) & (np.abs(r - g) <= 20) & (np.abs(g - b) <= 20)

    def blobs(mask):
        ys_nz, xs_nz = np.nonzero(mask)
        if ys_nz.size < min_area:
            return 0
        m_list = mask.tolist()
        vis = [[False] * w for _ in range(h)]
        n = 0
        for sy, sx in zip(ys_nz.tolist(), xs_nz.tolist()):
            if vis[sy][sx]:
                continue
            q = deque([(sx, sy)])
            vis[sy][sx] = True
            area = 0
            x0 = x1 = sx
            y0 = y1 = sy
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
                    if 0 <= nx < w and 0 <= ny < h and m_list[ny][nx] and not vis[ny][nx]:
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
    rgb = img if img.mode == "RGB" else img.convert("RGB")
    y_dots, r_dots, _, g_dots = dots if dots is not None else count_dots(rgb, min_area=min_area)
    if y_dots > 0 or r_dots > 0 or g_dots > 0:
        return False

    w, h = rgb.size
    upper_h = max(1, int(h * 0.82))
    arr = np.asarray(rgb, dtype=np.int16)[:upper_h, :, :]
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    lm = (r >= 170) & (g >= 165) & (b >= 160) & (np.abs(r - g) <= 20) & (np.abs(g - b) <= 20)
    ys_nz, xs_nz = np.nonzero(lm)
    eff_min = max(6, int(min_area))
    if ys_nz.size < eff_min * 2:
        return False

    lm_list = lm.tolist()
    vis = [[False] * w for _ in range(upper_h)]
    lamps = []
    for sy, sx in zip(ys_nz.tolist(), xs_nz.tolist()):
        if vis[sy][sx]:
            continue
        q = deque([(sx, sy)])
        vis[sy][sx] = True
        area = 0
        sum_x = sum_y = 0
        x0 = x1 = sx
        y0 = y1 = sy
        while q:
            cx, cy = q.popleft()
            area += 1
            sum_x += cx
            sum_y += cy
            if cx < x0:
                x0 = cx
            elif cx > x1:
                x1 = cx
            if cy < y0:
                y0 = cy
            elif cy > y1:
                y1 = cy
            for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
                if 0 <= nx < w and 0 <= ny < upper_h and lm_list[ny][nx] and not vis[ny][nx]:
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
            lamps.append((area, bw, bh, sum_x / area, sum_y / area))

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


def has_stop_mark(img, dots=None, min_area=16, shunt_sig=None):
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
    rgb = img if img.mode == "RGB" else img.convert("RGB")
    if shunt_sig is True:
        return False
    if shunt_sig is None and has_shunt_signal(rgb, dots=dots, min_area=min_area):
        return False
    w, h = rgb.size
    total = max(1, w * h)

    arr = np.asarray(rgb, dtype=np.int16)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    max_rgb = np.maximum(np.maximum(r, g), b)
    min_rgb = np.minimum(np.minimum(r, g), b)

    wide_thresh = max(8, int(w * 0.22))
    upper_h = int(h * 0.85)
    plaque_h = max(1, int(h * 0.62))

    # Buffer stop uses vivid pure red (e.g. RGB(176, 0, 0)), distinct from pastel red signal (210, 97, 97)
    red_mask = (r >= 145) & (g <= 45) & (b <= 45) & ((r - g) >= 110)
    white_mask = (r >= 175) & (g >= 175) & (b >= 175) & ((max_rgb - min_rgb) <= 25)
    upper_black_cnt = int((max_rgb[:plaque_h, :] <= 28).sum())
    purple_cnt = int(((r >= 110) & (b >= 110) & (g <= np.minimum(r, b) - 25)).sum())
    blue_cnt = int(((~((r >= 110) & (b >= 110) & (g <= np.minimum(r, b) - 25))) & (b >= 120) & (r <= 95) & ((b - r) >= 45)).sum())

    # 1. Red-and-white buffer stop (resolution-scaled thresholds)
    red_xs = np.nonzero(red_mask)[1]
    white_cnt = int(white_mask.sum())
    min_buf_red = max(40, int(total * 0.02))
    min_buf_white = max(15, int(total * 0.007))
    if red_xs.size >= min_buf_red and white_cnt >= min_buf_white:
        span = (int(red_xs.max()) - int(red_xs.min()) + 1) / max(1, w)
        if span >= 0.55:
            return True

    # 2. Purple/magenta or blue car stop sign (never present in colour-light signals)
    if (purple_cnt / total) >= 0.03 or (blue_cnt / total) >= 0.04:
        return True

    y_dots, r_dots, _, g_dots = dots if dots is not None else count_dots(rgb, min_area=min(6, int(min_area)))

    # 3. Yellow/black car stop sign
    if r_dots == 0 and g_dots == 0:
        if y_dots >= 3:
            return True
        if y_dots == 1:
            yel_mask = (r >= 165) & (g >= 130) & (b <= 135) & ((r - b) >= 65) & ((g - b) >= 40)
            y_ys, y_xs = np.nonzero(yel_mask)
            if y_xs.size > 0:
                y_x0, y_x1 = int(y_xs.min()), int(y_xs.max())
                y_y0, y_y1 = int(y_ys.min()), int(y_ys.max())
                yw = y_x1 - y_x0 + 1
                yh = y_y1 - y_y0 + 1
                if yw >= max(18, int(w * 0.26)) and yh >= max(18, int(h * 0.26)):
                    cx0, cx1 = y_x0 + yw // 4, y_x1 - yw // 4
                    cy0, cy1 = y_y0 + yh // 4, y_y1 - yh // 4
                    core = max_rgb[cy0 : cy1 + 1, cx0 : cx1 + 1]
                    if core.size > 0 and float((core <= 95).mean()) >= 0.05:
                        return True

    # 4. White / white-bordered car stop sign (e.g. 'S', '4', '6', '8', 'CLASS 80x', 'PLATFORM X')
    if r_dots == 0 and g_dots == 0:
        upper_white = white_mask[:upper_h, :]
        # Count upper rows containing a contiguous white run >= wide_thresh
        white_wide_rows = 0
        row_sums = upper_white.sum(axis=1)
        for ry in np.flatnonzero(row_sums >= wide_thresh).tolist():
            row_vals = upper_white[ry]
            run = 0
            for v in row_vals.tolist():
                if v:
                    run += 1
                    if run >= wide_thresh:
                        white_wide_rows += 1
                        break
                else:
                    run = 0
            if white_wide_rows >= 2:
                return True

        uw_ys, uw_xs = np.nonzero(upper_white)
        upper_white_cnt = int(uw_xs.size)
        if upper_white_cnt > 0:
            w_bw = int(uw_xs.max()) - int(uw_xs.min()) + 1
            w_bh = int(uw_ys.max()) - int(uw_ys.min()) + 1
            if (
                y_dots == 0
                and upper_white_cnt >= max(35, int(total * 0.025))
                and w_bw >= max(12, int(w * 0.22))
                and w_bh >= max(12, int(h * 0.22))
            ):
                return True
            # 5. Black-background car stop plaque with white digits (e.g. '1-6', '5-6', '6' Car Stop)
            if (
                y_dots == 0
                and upper_black_cnt >= max(80, int(w * plaque_h * 0.16))
                and upper_white_cnt >= 16
                and w_bw >= max(6, int(w * 0.10))
                and w_bh >= max(6, int(h * 0.10))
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
    # Anchor 'in' with (?<![a-z]) so leading-garbage strings like 'linism' (actual 'in 115m') never match 'in 15 m'.
    s = re.sub(r"(?<![a-z])in\s*[do]\s*[0o]\.(\d+)", r"in 0.\1", s)
    s = re.sub(r"(?<![a-z])in\s*[do]\s*(0\.\d+)", r"in \1", s)
    s = re.sub(r"(?<![a-z])in\s*[do]\.(\d)", r"in 0.\1", s)
    s = re.sub(r"(?<![a-z])in\s*[do]?\s*0(\d{2})\s*m[il1|]", r"in 0.\1 mi", s)
    s = re.sub(r"(?<![a-z])in\s*[li|](\.\d+)", r"in 1\1", s)
    s = re.sub(r"(?<![a-z])in\s*[li|](\d+(?:\.\d+)?\s*(?:m(?![a-z])|mi\b|miles?\b|yds?\b|yards?\b|ft\b))", r"in 1\1", s)
    # 3-digit 1xx m OCR slips: 'inll6m' -> 'in 116 m', 'inllim' -> 'in 111 m',
    # 'inl0sm' -> 'in 105 m', 'inlo3m' -> 'in 103 m', 'inloim' -> 'in 101 m'
    s = re.sub(r"(?<![a-z])in\s*[li|]{2}(\d)\s*m(?![a-z])", r"in 11\1 m", s)
    s = re.sub(r"(?<![a-z])in\s*[li|]{3}\s*m(?![a-z])", "in 111 m", s)
    s = re.sub(
        r"(?<![a-z])in\s*[li|][0o]([0-9li|s])\s*m(?![a-z])",
        lambda m: "in 10" + {"l": "1", "i": "1", "|": "1", "s": "5"}.get(m.group(1), m.group(1)) + " m",
        s,
    )
    # Close-range meter OCR slips: 'inlim'/'inllm' -> 'in 11 m', 'iniSm'/'inlSm' -> 'in 15 m',
    # 'inlé6m' (stray accented char between 'l' and digit) -> 'in 16 m'
    s = re.sub(r"(?<![a-z])in\s*[li|]{2}\s*m(?![a-z])", "in 11 m", s)
    s = re.sub(r"(?<![a-z])in\s*[li|]s\s*m(?![a-z])", "in 15 m", s)
    s = re.sub(r"(?<![a-z])in\s*[li|][^0-9a-z\s](\d)\s*m(?![a-z])", r"in 1\1 m", s)
    s = re.sub(r"(?<![a-z])in\s*[li|]o\s*m(?![a-z])", "in 10 m", s)
    s = re.sub(r"(?<![a-z])in\s*[li|]\s*m(?![a-z])", "in 1 m", s)
    s = re.sub(r"(?<![a-z])in(?=\d)", "in ", s)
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
    if not norm_txt:
        return None, None
    cleaned = " ".join(str(norm_txt).lower().replace(",", ".").replace("。", ".").split()).strip()
    # Fix common OCR slip where 'in 1.57' becomes 'inl.57' or 'in l.57'
    cleaned = re.sub(r"\bin\s*[li|](\.\d+)", r"in 1\1", cleaned)
    # British Railway NEVER displays decimal meters; 'in 0.46m' is truncated 'in 0.46mi'.
    cleaned = re.sub(r"(\bin\s*\d+\.\d+)\s*m(?![a-z])", r"\1 mi", cleaned)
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


def _find_digit_spans(img, v_channel=None):
    """Return horizontal ``(x0, x1)`` spans of real digit-height ink groups in a dark-bg speed crop."""
    if v_channel is None:
        if img is None or img.width < 4 or img.height < 6:
            return []
        v = img.convert("HSV").getchannel("V")
    else:
        v = v_channel
        if v.width < 4 or v.height < 6:
            return []
    w, h = v.size
    bg, hi = _val_bg_hi(v)
    if hi - bg < 30:
        return []
    th = bg + max(18, int((hi - bg) * 0.45))
    # Ignore 1px outer top/bottom border if tall enough, to avoid dial bezel edge specks
    y_lo = 1 if h >= 12 else 0
    y_hi = h - 1 if h >= 12 else h
    min_h = max(4, int((y_hi - y_lo) * 0.35))

    arr = np.asarray(v, dtype=np.uint8)[y_lo:y_hi, :]
    mask = arr >= th
    col_has = mask.any(axis=0)
    if not col_has.any():
        return []

    spans = []
    padded = np.concatenate(([False], col_has, [False]))
    diff = np.diff(padded.astype(np.int8))
    starts = np.flatnonzero(diff == 1)
    ends = np.flatnonzero(diff == -1) - 1
    for x0, x1 in zip(starts.tolist(), ends.tolist()):
        rows = np.flatnonzero(mask[:, x0 : x1 + 1].any(axis=1))
        if rows.size > 0 and (int(rows[-1]) - int(rows[0]) + 1) >= min_h:
            spans.append((x0, x1))
    return spans


def count_digit_groups(img):
    """Count distinct horizontal ink groups of real digit height in a dark-bg speed crop.

    Used to structurally reject dropped-digit OCR slips (e.g. '110' -> '10' when 3 groups exist).
    """
    return len(_find_digit_spans(img))


def _prep_soft_value(img, scale=6, border=24, v_channel=None):
    """Prepare an anti-aliased black-on-white HSV Value image for Tesseract 5 LSTM."""
    v = v_channel if v_channel is not None else img.convert("HSV").getchannel("V")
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
    if img is None or img.width < 2 or img.height < 2:
        return None, ""
    v_ch = img.convert("HSV").getchannel("V")
    v_lo, v_hi = v_ch.getextrema()
    if (v_hi - v_lo) < 20:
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
    digit_spans = _find_digit_spans(img, v_channel=v_ch) if inv else []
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
        fast_im = _prep_soft_value(img, scale=4, border=max(14, border), v_channel=v_ch)
        if fast_im is None and min_digits == 0:
            return None, ""
        if fast_im is not None:
            raw_fast, conf_fast = ocr_recognize_with_conf(fast_im, psm=7, whitelist="0123456789")
            val_fast = _record(raw_fast)
            if val_fast is not None and conf_fast >= 82:
                return val_fast, raw_by_val[val_fast]

        soft_im = _prep_soft_value(img, scale=6, border=max(20, border), v_channel=v_ch)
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
      - ``open_doors``: '[T] Open doors' / '[T] Unlock Doors' (stopped at platform, ready to open)
      - ``doors_open``: 'Doors open' (boarding / loading progress bar)
      - ``close_doors``: '[T] Close doors' / 'loading complete'
      - ``door_closed``: 'Door Closed' / 'Doors closed'
      - ``signal_bell``: '[T] Signal Bell' / 'Buzz to signal departure'
      - ``cancel_aws``: 'Cancel AWS'
      - ``start_engines``: '[O] Start Engines' / 'No power' engine prompt
      - ``stop_engines``: '[O] Stop Engines' / 'Shut down engines'
      - ``starting_engines``: 'Starting Engines' (in-progress spool-up banner)
      - ``raise_pantograph``: '[P] Raise Pantograph'
      - ``lower_pantograph``: '[P] Lower Pantograph'
      - ``enable_battery``: '[9] Enable Battery'
      - ``disable_battery``: '[9] Disable Battery'
      - ``no_power``: 'No power' warning banner
      - ``emergency_brake``: '[E] Emergency Brake' hold/active banner
      - ``emergency_brake_released``: 'Emergency brake released - you may proceed.'
      - ``speeding``: 'You are speeding! Slow down or your score will decrease.'
      - ``waiting_signal``: 'Waiting at <sig>' red-signal wait banner
      - ``signal_cleared``: 'Signal <sig> cleared'
      - ``door_prompt``: any door/departure prompt (including 'Press T')
    """
    norm = " ".join((text or "").lower().split())
    open_doors = bool(re.search(r"\b(?:open|unlock)\s+doors?\b", norm))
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
    starting_engines = bool(re.search(r"\bstarting\s+engines?\b", norm))
    stop_engines = bool(re.search(r"\b(?:stop|shut\s*down|turn\s*off)\s+engines?\b", norm))
    start_engines = bool(
        not starting_engines
        and not stop_engines
        and (
            re.search(r"\bstart\s+engines?\b", norm)
            or ("no power" in norm and "engine" in norm)
        )
    )
    lower_pantograph = bool("pantograph" in norm and re.search(r"\blower\b", norm))
    raise_pantograph = bool(
        "pantograph" in norm
        and not lower_pantograph
        and not re.search(r"\b(?:raised|lowered)\b", norm)
        and (re.search(r"\braise\b", norm) is not None or re.search(r"\[p\]", norm) is not None)
    )
    disable_battery = bool(
        "battery" in norm
        and not re.search(r"\bdisabled\b", norm)
        and (
            re.search(r"\bdisable\b", norm) is not None
            or "turn off" in norm
            or re.search(r"\b(?:stop|off)\b", norm) is not None
        )
    )
    enable_battery = bool(
        "battery" in norm
        and not disable_battery
        and not re.search(r"\b(?:enabled|disabled)\b", norm)
        and (
            re.search(r"\benable\b", norm) is not None
            or "turn on" in norm
            or re.search(r"\[9\]", norm) is not None
        )
    )
    no_power = bool("no power" in norm)
    emergency_brake_released = bool(
        "emergency" in norm and "brake" in norm and ("released" in norm or "proceed" in norm)
    )
    emergency_brake = bool(
        "emergency" in norm and "brake" in norm and not emergency_brake_released
    )
    speeding = bool("speeding" in norm or ("slow down" in norm and "score" in norm))
    waiting_signal = bool(re.search(r"\bwaiting\s+at\b", norm))
    signal_cleared = bool(re.search(r"\bsignal\b.*\bcleared\b", norm))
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
        "stop_engines": stop_engines,
        "starting_engines": starting_engines,
        "raise_pantograph": raise_pantograph,
        "lower_pantograph": lower_pantograph,
        "enable_battery": enable_battery,
        "disable_battery": disable_battery,
        "no_power": no_power,
        "emergency_brake": emergency_brake,
        "emergency_brake_released": emergency_brake_released,
        "speeding": speeding,
        "waiting_signal": waiting_signal,
        "signal_cleared": signal_cleared,
        "door_prompt": door_prompt,
    }


def read_power_prompt_progress(img: Image.Image) -> Optional[float]:
    """Detect the horizontal hold-to-fill progress bar inside a British Railway remindUI card.

    Supports both neutral white fill bars (e.g. ``[P] Raise Pantograph``, ``[O] Start Engines``)
    and red fill bars (e.g. ``[P] Lower Pantograph``, ``[E] Emergency Brake``) over a neutral
    grey track. Returns the fill fraction in ``[0.0, 1.0]``, or ``None`` if no bar is present.
    """
    if img is None or img.width < 40 or img.height < 20:
        return None
    arr = np.asarray(img.convert("RGB"), dtype=np.int16)
    h, w, _ = arr.shape
    r_ch = arr[:, :, 0]
    g_ch = arr[:, :, 1]
    b_ch = arr[:, :, 2]
    gray = arr.mean(axis=2)
    sat = arr.max(axis=2) - arr.min(axis=2)
    red_excess = r_ch - np.maximum(g_ch, b_ch)

    # Progress bar track (grey ~115-140), white fill (~235-255), or red fill (R>=140, R-max(G,B)>=60)
    neutral_mask = (sat <= 35) & (gray >= 85)
    red_fill_mask = (r_ch >= 140) & (red_excess >= 60)
    track_mask = neutral_mask | red_fill_mask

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

        col_med_gray = np.median(gray[y1:y2, x1:x2], axis=0)
        col_med_red = np.median(red_excess[y1:y2, x1:x2], axis=0)
        col_med_r = np.median(r_ch[y1:y2, x1:x2], axis=0)
        filled_cols = np.flatnonzero((col_med_gray >= 195.0) | ((col_med_r >= 145.0) & (col_med_red >= 65.0)))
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


def parse_timetable_stations(raw_text: str) -> tuple[Optional[str], Optional[str]]:
    """Extract ``(current_station, then_station)`` from bottom-right timetable card OCR.

    Example card text::

        Pass
        Meryon
        Fast Line
        Then pass
        Whetstone - P1

    Returns ``("Meryon", "Whetstone")`` (stripping ``- P1`` / platform suffixes).
    """
    if not raw_text:
        return None, None

    def _clean_station(line: str) -> Optional[str]:
        s = " ".join(line.strip().split())
        if not s:
            return None
        # Strip trailing platform suffix like " - P5", " - Fast Line", " - Platform 2"
        s = re.sub(r"\s*[-–—]\s*(?:p\d+|plat(?:form)?\s*\d+|fast\s+line|slow\s+line|main\s+line)\b.*$", "", s, flags=re.IGNORECASE)
        s = re.sub(r"\b\d{1,2}:\d{2}(?:\s*[½1/2]+)?\b.*$", "", s).strip(" -–—.,:")
        low = s.lower()
        if not s or len(s) < 3:
            return None
        if re.match(r"^(?:stop\s+at|terminate\s+at|depart|pass|then\s+\w+|platform\s*\d*|fast\s+line|slow\s+line|at\s+platform|in\s+[\d.]|expt\.?)\b", low):
            return None
        # Must contain at least 3 letters
        if len(re.findall(r"[a-zA-Z]", s)) < 3:
            return None
        return s

    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    cur_station: Optional[str] = None
    then_station: Optional[str] = None
    in_then = False
    for ln in lines:
        low = ln.lower()
        if re.match(r"^then\b", low):
            in_then = True
            # Handle single-line "Then pass Whetstone - P1"
            rest = re.sub(r"^then\s+(?:pass|stop\s+at|depart|terminate\s+at)\s*", "", ln, flags=re.IGNORECASE)
            if rest and rest != ln:
                cand = _clean_station(rest)
                if cand and then_station is None:
                    then_station = cand
            continue
        if re.match(r"^(?:stop\s+at|terminate\s+at|depart|pass)\b", low):
            rest = re.sub(r"^(?:stop\s+at|terminate\s+at|depart|pass)\s*", "", ln, flags=re.IGNORECASE)
            if rest and rest != ln and cur_station is None:
                cand = _clean_station(rest)
                if cand:
                    cur_station = cand
            continue
        cand = _clean_station(ln)
        if cand:
            if in_then:
                if then_station is None:
                    then_station = cand
            else:
                if cur_station is None:
                    cur_station = cand
    return cur_station, then_station
