"""Stateless vision & OCR module for GoA4 route continuation and Consist Stats."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import logging
import re
from typing import Any, Optional, Sequence

import numpy as np
from PIL import Image, ImageOps

from .ocr_engine import ocr_recognize

_log = logging.getLogger(__name__)

VALID_SERVICE_TYPES: tuple[str, ...] = (
    "ECS",
    "Intercity",
    "Semifast",
    "Regional",
    "Shuttle",
)

_CANONICAL_SERVICE_MAP: dict[str, str] = {
    "ecs": "ECS",
    "empty": "ECS",
    "empty coaching stock": "ECS",
    "intercity": "Intercity",
    "semifast": "Semifast",
    "semi-fast": "Semifast",
    "semi fast": "Semifast",
    "regional": "Regional",
    "shuttle": "Shuttle",
}


class RouteScreen(str, Enum):
    NONE = "none"
    ROUTE_COMPLETED = "route_completed"
    CHOOSE_DESTINATION = "choose_destination"
    CHOOSE_PATTERN = "choose_pattern"
    CONFIRM_START = "confirm_start"


@dataclass
class RouteCard:
    index: int
    bbox: tuple[int, int, int, int]
    center: tuple[float, float]
    title: str
    service_types: tuple[str, ...]
    coins_min: Optional[int]
    coins_max: Optional[int]
    mins_min: Optional[int]
    mins_max: Optional[int]
    stops: Optional[int]
    raw_text: str


@dataclass
class ScreenDetection:
    screen: RouteScreen
    action_button: Optional[tuple[float, float]] = None
    cards: tuple[RouteCard, ...] = ()
    origin_station: Optional[str] = None
    sidebar_center: Optional[tuple[float, float]] = None


@dataclass
class ConsistLength:
    length_m: int
    coaches: Optional[int]


@dataclass
class ConsistStats:
    top_speed_mph: int
    acceleration_mps2: float
    braking_mps2: float
    length_m: int
    coaches: int
    power_modes: tuple[str, ...]
    service_types: tuple[str, ...]


# ---------------------------------------------------------------------------
# Proportional cropping, OCR, and color-pill helpers
# ---------------------------------------------------------------------------


def _crop_frac(
    img: Image.Image,
    x1f: float,
    y1f: float,
    x2f: float,
    y2f: float,
) -> tuple[Image.Image, tuple[int, int]]:
    """Crop ``img`` using fractional coordinates ``[0.0, 1.0]`` and return ``(crop, (x1, y1))``."""
    w, h = img.size
    x1 = max(0, min(w - 1, int(round(w * x1f))))
    y1 = max(0, min(h - 1, int(round(h * y1f))))
    x2 = max(x1 + 1, min(w, int(round(w * x2f))))
    y2 = max(y1 + 1, min(h, int(round(h * y2f))))
    return img.crop((x1, y1, x2, y2)), (x1, y1)


def _crop_region_or_frac(
    img: Image.Image,
    regions: Optional[dict[str, dict[str, int]]],
    key: str,
    x1f: float,
    y1f: float,
    x2f: float,
    y2f: float,
) -> tuple[Image.Image, tuple[int, int]]:
    """Crop ``img`` using configured ``regions[key]`` when present and in-bounds, else fractional fallback."""
    if regions and key in regions:
        box = regions[key]
        w, h = img.size
        raw_x1 = int(box["left"])
        raw_y1 = int(box["top"])
        raw_x2 = raw_x1 + int(box["width"])
        raw_y2 = raw_y1 + int(box["height"])
        # If configured box is completely outside the frame, fall back to fractional crop
        # instead of silently clamping to a degenerate 1px strip.
        if raw_x2 > 0 and raw_y2 > 0 and raw_x1 < w and raw_y1 < h:
            x1 = max(0, raw_x1)
            y1 = max(0, raw_y1)
            x2 = min(w, raw_x2)
            y2 = min(h, raw_y2)
            if x2 > x1 and y2 > y1:
                return img.crop((x1, y1, x2, y2)), (x1, y1)
    return _crop_frac(img, x1f, y1f, x2f, y2f)


def _ocr_crop(
    img: Image.Image,
    *,
    psm: int = 6,
    whitelist: str = "",
    invert: bool = True,
    scale: int = 2,
    border: int = 8,
    threshold: Optional[int] = None,
) -> str:
    """Preprocess a UI crop and run OCR, returning ``""`` on blank crops or errors."""
    if img is None or img.width < 2 or img.height < 2:
        return ""
    gray = img if img.mode == "L" else ImageOps.grayscale(img)
    lo, hi = gray.getextrema()
    if (hi - lo) < 18:
        return ""
    if scale > 1:
        gray = gray.resize((gray.width * scale, gray.height * scale), Image.Resampling.LANCZOS)
    gray = ImageOps.autocontrast(gray, cutoff=1)
    if invert:
        gray = ImageOps.invert(gray)
    if threshold is not None:
        gray = gray.point(lambda x, th=threshold: 255 if x > th else 0)
    if border > 0:
        gray = ImageOps.expand(gray, border=border, fill=255)
    try:
        return ocr_recognize(gray, psm=psm, whitelist=whitelist)
    except Exception as exc:
        _log.debug("_ocr_crop failed: %s", exc)
        return ""


def _contiguous_runs(flags: np.ndarray, max_gap: int = 2) -> list[tuple[int, int]]:
    """Return ``[(start, end_exclusive), ...]`` of True runs, bridging gaps ``<= max_gap``."""
    n = int(flags.shape[0])
    if n == 0:
        return []
    idx = np.flatnonzero(flags)
    if idx.size == 0:
        return []
    runs: list[tuple[int, int]] = []
    start = int(idx[0])
    prev = start
    for cur_val in idx[1:]:
        cur = int(cur_val)
        if cur - prev - 1 <= max_gap:
            prev = cur
        else:
            runs.append((start, prev + 1))
            start = cur
            prev = cur
    runs.append((start, prev + 1))
    return runs


def _green_pill_mask(arr: np.ndarray) -> np.ndarray:
    r = arr[:, :, 0]
    g = arr[:, :, 1]
    b = arr[:, :, 2]
    return (g - r >= 25) & (g - b >= 25) & (g >= 110)


def _red_pill_mask(arr: np.ndarray) -> np.ndarray:
    r = arr[:, :, 0]
    g = arr[:, :, 1]
    b = arr[:, :, 2]
    return (r - g >= 25) & (r - b >= 15) & (r >= 120)


def _find_color_pill(
    arr: np.ndarray,
    mask: np.ndarray,
    min_w: int,
    max_w: int,
    min_h: int,
    max_h: int,
    offset: tuple[int, int] = (0, 0),
    min_fill: float = 0.40,
) -> Optional[tuple[int, int, int, int]]:
    """Locate the largest pill-shaped region in ``mask`` matching size bounds.

    Returns ``(x1, y1, x2, y2)`` in full-frame coordinates, or ``None``.
    """
    if mask.size == 0 or not np.any(mask):
        return None
    row_counts = mask.sum(axis=1)
    y_runs = _contiguous_runs(row_counts >= max(4, int(min_w * 0.45)), max_gap=2)
    ox, oy = offset
    best_box: Optional[tuple[int, int, int, int]] = None
    best_area = 0

    for y1, y2 in y_runs:
        band = mask[y1:y2, :]
        col_counts = band.sum(axis=0)
        col_thresh = max(2, int(min(y2 - y1, max_h) * 0.35))
        x_runs = _contiguous_runs(col_counts >= col_thresh, max_gap=3)
        for x1, x2 in x_runs:
            sub = mask[y1:y2, x1:x2]
            sub_rows = np.flatnonzero(sub.any(axis=1))
            if sub_rows.size == 0:
                continue
            ty1 = y1 + int(sub_rows[0])
            ty2 = y1 + int(sub_rows[-1]) + 1
            bw = x2 - x1
            bh = ty2 - ty1
            if not (min_w <= bw <= max_w and min_h <= bh <= max_h):
                continue
            fill = float(mask[ty1:ty2, x1:x2].mean())
            if fill < min_fill:
                continue
            area = bw * bh
            if area > best_area:
                best_area = area
                best_box = (x1 + ox, ty1 + oy, x2 + ox, ty2 + oy)

    return best_box


def _box_center(box: tuple[int, int, int, int]) -> tuple[float, float]:
    x1, y1, x2, y2 = box
    return ((x1 + x2) / 2.0, (y1 + y2) / 2.0)


# ---------------------------------------------------------------------------
# Pure text parsers (exposed for unit testing)
# ---------------------------------------------------------------------------


def _infer_service_types_from_title(title: str) -> list[str]:
    low = title.lower()
    found: list[str] = []
    if re.search(r"\b(?:ecs|empty)\b", low):
        found.append("ECS")
    if "intercity" in low:
        found.append("Intercity")
    if "semifast" in low or "semi-fast" in low or "semi fast" in low:
        found.append("Semifast")
    if "regional" in low:
        found.append("Regional")
    if "shuttle" in low:
        found.append("Shuttle")
    return found


def _normalize_service_types(types: Sequence[str]) -> tuple[str, ...]:
    out: list[str] = []
    for raw in types:
        canon = _CANONICAL_SERVICE_MAP.get(str(raw).strip().lower())
        if canon and canon not in out:
            out.append(canon)
    return tuple(out)


def parse_card_text(
    title_text: str,
    body_text: str,
    badge_types: Sequence[str] = (),
) -> dict[str, Any]:
    """Parse structured card fields from OCR title/body text and detected badge types."""
    title = re.sub(r"\s+", " ", (title_text or "")).strip()
    body = re.sub(r"\s+", " ", (body_text or "")).strip()

    # Stops count from title, e.g. "Intercity (8 stops)", "Intercity [7 stops)", or "Empty (1 stop)"
    stops: Optional[int] = None
    m_stops = re.search(r"[\(\[\{]\s*(\d{1,2})\s*stops?\s*[\)\]\}]", title, re.IGNORECASE)
    if m_stops:
        stops = int(m_stops.group(1))

    # Service types: explicit title type overrides ambiguous badge OCR
    title_types = _infer_service_types_from_title(title)
    if title_types:
        service_types = tuple(title_types)
    else:
        service_types = _normalize_service_types(badge_types)

    # Duration range or single value (parsed first & stripped before coin parsing)
    mins_min: Optional[int] = None
    mins_max: Optional[int] = None
    coins_source = body

    m_mins_range = re.search(r"(\d{1,3})\s*[-–—]\s*(\d{1,3})\s*mins?\b", body, re.IGNORECASE)
    if m_mins_range:
        a, b = int(m_mins_range.group(1)), int(m_mins_range.group(2))
        # If the right side is smaller than the left (e.g. OCR clipped '31 - 31' -> '31 - 3'),
        # treat the right bound as truncated rather than collapsing mins_min down to 3.
        mins_min, mins_max = (a, b) if a <= b else (a, a)
        coins_source = body[: m_mins_range.start()] + " " + body[m_mins_range.end() :]
    else:
        m_mins_single = re.search(r"(\d{1,3})\s*mins?\b", body, re.IGNORECASE)
        if m_mins_single:
            val = int(m_mins_single.group(1))
            mins_min, mins_max = val, val
            coins_source = body[: m_mins_single.start()] + " " + body[m_mins_single.end() :]

    # Coins range or single value from remaining body text
    coins_min: Optional[int] = None
    coins_max: Optional[int] = None
    m_coins_range = re.search(r"(\d{2,4})\s*[-–—]\s*(\d{2,4})", coins_source)
    if m_coins_range:
        a, b = int(m_coins_range.group(1)), int(m_coins_range.group(2))
        coins_min, coins_max = (a, b) if a <= b else (a, a)
    else:
        m_coins_single = re.search(r"\b(\d{2,4})\b", coins_source)
        if m_coins_single:
            val = int(m_coins_single.group(1))
            coins_min, coins_max = val, val

    raw_text = f"{title} | {body}".strip(" |")
    return {
        "title": title,
        "service_types": service_types,
        "coins_min": coins_min,
        "coins_max": coins_max,
        "mins_min": mins_min,
        "mins_max": mins_max,
        "stops": stops,
        "raw_text": raw_text,
    }


def parse_consist_length_text(text: str) -> Optional[ConsistLength]:
    """Parse available length/coaches even when other Consist Stats OCR is incomplete."""
    if not text or not text.strip():
        return None

    match = re.search(r"length\D{0,16}(\d{1,4})\s*m\b(?!\s*/|ph|in)", text, re.IGNORECASE)
    if not match:
        match = re.search(r"\b(\d{1,4})\s*m\b(?!\s*/|ph|in)", text, re.IGNORECASE)
    if not match:
        return None
    length_m = int(match.group(1))
    if length_m <= 0:
        return None

    coaches_match = re.search(r"coach\w*\D{0,16}(\d{1,2})\b", text, re.IGNORECASE)
    coaches = int(coaches_match.group(1)) if coaches_match else None
    if coaches is not None and coaches <= 0:
        coaches = None
    return ConsistLength(length_m=length_m, coaches=coaches)


def parse_consist_stats_text(text: str) -> Optional[ConsistStats]:
    """Parse ``ConsistStats`` from OCR text of the Consist Builder right-hand panel."""
    if not text or not text.strip():
        return None

    m_speed = re.search(r"(?:top\s*speed\D{0,16})?(\d{1,3})\s*mph\b", text, re.IGNORECASE)
    top_speed = int(m_speed.group(1)) if m_speed else None

    m_accel = re.search(r"accel\w*\D{0,16}(\d+(?:\.\d+)?)\s*m\s*/\s*s", text, re.IGNORECASE)
    m_brake = re.search(r"brak\w*\D{0,16}(\d+(?:\.\d+)?)\s*m\s*/\s*s", text, re.IGNORECASE)
    accel = float(m_accel.group(1)) if m_accel else None
    brake = float(m_brake.group(1)) if m_brake else None

    if accel is None or brake is None:
        all_mps2 = re.findall(r"(\d+(?:\.\d+)?)\s*m\s*/\s*s", text, re.IGNORECASE)
        if accel is None and len(all_mps2) >= 1:
            accel = float(all_mps2[0])
        if brake is None and len(all_mps2) >= 2:
            brake = float(all_mps2[1])

    m_len = re.search(r"length\D{0,16}(\d{1,4})\s*m\b(?!\s*/|ph|in)", text, re.IGNORECASE)
    if not m_len:
        m_len = re.search(r"\b(\d{1,4})\s*m\b(?!\s*/|ph|in)", text, re.IGNORECASE)
    length_m = int(m_len.group(1)) if m_len else None

    m_coaches = re.search(r"coach\w*\D{0,16}(\d{1,2})\b", text, re.IGNORECASE)
    coaches = int(m_coaches.group(1)) if m_coaches else None

    # Empty or incomplete consist guard
    if (
        top_speed is None
        or top_speed <= 0
        or coaches is None
        or coaches <= 0
        or accel is None
        or accel <= 0.0
        or brake is None
        or brake <= 0.0
        or length_m is None
        or length_m <= 0
    ):
        return None

    low = text.lower()
    power_modes: list[str] = []
    if "diesel" in low or re.search(r"\bdie[szc]e[lt]\b", low):
        power_modes.append("Diesel")
    if "25kv" in low or "overhead" in low:
        power_modes.append("Electric (25kV AC)")
    if "battery" in low or ("electric" in low and re.search(r"\bbatt\w*", low)):
        power_modes.append("Electric (Battery)")
    if "750v" in low or "third rail" in low:
        power_modes.append("Electric (750V DC)")
    if "electric" in low and not any(m.startswith("Electric") for m in power_modes):
        power_modes.append("Electric")

    service_types = tuple(_infer_service_types_from_title(text))

    return ConsistStats(
        top_speed_mph=top_speed,
        acceleration_mps2=accel,
        braking_mps2=brake,
        length_m=length_m,
        coaches=coaches,
        power_modes=tuple(power_modes),
        service_types=service_types,
    )


# ---------------------------------------------------------------------------
# Badge classification & left-sidebar card segmentation
# ---------------------------------------------------------------------------


def _find_badge_blobs(
    mask: np.ndarray,
    min_dim: int,
    max_dim: int,
    min_fill: float = 0.35,
    min_aspect: float = 0.55,
    max_aspect: float = 1.75,
) -> list[tuple[int, int, int, int]]:
    """Find compact circular/square badge bounding boxes in a 2D boolean mask."""
    if mask.size == 0 or not np.any(mask):
        return []
    col_counts = mask.sum(axis=0)
    x_runs = _contiguous_runs(col_counts >= max(2, min_dim // 3), max_gap=2)
    blobs: list[tuple[int, int, int, int]] = []
    for x1, x2 in x_runs:
        sub = mask[:, x1:x2]
        row_counts = sub.sum(axis=1)
        y_runs = _contiguous_runs(row_counts >= max(2, min_dim // 3), max_gap=2)
        for y1, y2 in y_runs:
            bw = x2 - x1
            bh = y2 - y1
            if not (min_dim <= bw <= max_dim and min_dim <= bh <= max_dim):
                continue
            aspect = bw / max(1, bh)
            if not (min_aspect <= aspect <= max_aspect):
                continue
            fill = float(mask[y1:y2, x1:x2].mean())
            if fill < min_fill:
                continue
            blobs.append((x1, y1, x2, y2))
    return blobs


def _classify_blue_badge_letter(strip_img: Image.Image, box: tuple[int, int, int, int]) -> Optional[str]:
    """Distinguish blue ``S`` (Semifast) from blue ``R`` (Regional) via single-char OCR."""
    x1, y1, x2, y2 = box
    bw = max(1, x2 - x1)
    bh = max(1, y2 - y1)
    inset_x = max(1, int(bw * 0.12))
    inset_y = max(1, int(bh * 0.12))
    crop = strip_img.crop(
        (
            min(x2 - 1, x1 + inset_x),
            min(y2 - 1, y1 + inset_y),
            max(x1 + 1, x2 - inset_x),
            max(y1 + 1, y2 - inset_y),
        )
    )
    # Use the Red channel: both the blue badge (R<=95) and dark card bg (R<=50)
    # are dark, leaving only the white S/R glyph bright.
    red_ch = (crop if crop.mode == "RGB" else crop.convert("RGB")).getchannel("R")
    txt = _ocr_crop(red_ch, psm=10, whitelist="SR", invert=True, scale=4, border=12, threshold=140)
    if not txt.strip():
        txt = _ocr_crop(red_ch, psm=8, whitelist="SR", invert=True, scale=4, border=12, threshold=140)
    ch = txt.strip().upper()
    if "R" in ch and "S" not in ch:
        return "Regional"
    if "S" in ch:
        return "Semifast"
    return None


def _boxes_overlap(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    return ax1 < bx2 and ax2 > bx1 and ay1 < by2 and ay2 > by1


def _classify_badges(card_img: Image.Image) -> tuple[str, ...]:
    """Detect and classify circular service badges in the top-left strip of a card."""
    strip, _ = _crop_frac(card_img, 0.0, 0.0, 0.55, 0.44)
    arr = np.asarray(strip.convert("RGB"), dtype=np.int16)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]

    card_h = card_img.height
    min_dim = max(5, int(card_h * 0.12))
    max_dim = max(min_dim + 4, int(card_h * 0.42))

    yellow_mask = (r >= 165) & (g >= 130) & (b <= 115) & ((r - b) >= 60)
    purple_mask = (r >= 115) & (b >= 155) & (g <= 170) & ((b - g) >= 35)
    blue_mask = (b >= 140) & (g >= 85) & (r <= 110) & ((b - r) >= 45)
    max_c = np.maximum(np.maximum(r, g), b)
    min_c = np.minimum(np.minimum(r, g), b)
    grey_mask = (
        ((max_c - min_c) <= 25)
        & (min_c >= 115)
        & (~yellow_mask)
        & (~purple_mask)
        & (~blue_mask)
    )

    colored_boxes: list[tuple[int, int, int, int]] = []
    found: list[tuple[int, str]] = []
    for box in _find_badge_blobs(yellow_mask, min_dim, max_dim, min_fill=0.25):
        colored_boxes.append(box)
        found.append((box[0], "Intercity"))
    for box in _find_badge_blobs(purple_mask, min_dim, max_dim, min_fill=0.25):
        colored_boxes.append(box)
        found.append((box[0], "Shuttle"))
    for box in _find_badge_blobs(blue_mask, min_dim, max_dim, min_fill=0.30):
        colored_boxes.append(box)
        blue_type = _classify_blue_badge_letter(strip, box)
        if blue_type is not None:
            found.append((box[0], blue_type))
    for box in _find_badge_blobs(
        grey_mask,
        min_dim,
        max_dim,
        min_fill=0.40,
        min_aspect=0.65,
        max_aspect=1.45,
    ):
        if any(_boxes_overlap(box, cb) for cb in colored_boxes):
            continue
        found.append((box[0], "ECS"))

    found.sort(key=lambda item: item[0])
    ordered: list[str] = []
    for _, stype in found:
        if stype not in ordered:
            ordered.append(stype)
    return tuple(ordered)


def _segment_cards_by_borders(
    region: Image.Image,
    ox: int,
    oy: int,
    frame_h: int,
) -> list[tuple[int, int, int, int]]:
    """Segment dark rounded sidebar cards by detecting thin horizontal border ridges."""
    gray = np.asarray(ImageOps.grayscale(region), dtype=np.float32)
    if gray.size == 0 or gray.shape[0] < 10 or gray.shape[1] < 10:
        return []

    rw = gray.shape[1]
    mid = gray[:, int(rw * 0.18) : int(rw * 0.82)]
    med = np.median(mid, axis=1)
    std = np.std(mid, axis=1)
    n = len(med)

    is_ridge = np.zeros(n, dtype=bool)
    for y in range(2, n - 2):
        if std[y] > 24.0:
            continue
        above = min(med[y - 2], med[y - 1])
        below = min(med[y + 1], med[y + 2])
        if max(med[y] - above, med[y] - below) >= 3.5 and min(med[y] - above, med[y] - below) >= 1.0:
            is_ridge[y] = True

    runs = _contiguous_runs(is_ridge, max_gap=1)
    max_ridge_h = max(4, int(round(frame_h * 0.008)))
    lines = [int(round((a + b - 1) / 2.0)) for a, b in runs if (b - a) <= max_ridge_h]
    if len(lines) < 2:
        return []

    min_card_h = max(24, int(frame_h * 0.045))
    max_card_h = int(frame_h * 0.16)
    max_gap_px = max(10, int(frame_h * 0.025))

    # Estimate canonical card height from tight pairs followed by a short inter-card gap
    tight_hs: list[int] = []
    for k in range(len(lines) - 2):
        dh = lines[k + 1] - lines[k]
        gap = lines[k + 2] - lines[k + 1]
        if min_card_h <= dh <= max_card_h and 2 <= gap <= max_gap_px:
            tight_hs.append(dh)
    est_h = int(round(float(np.median(tight_hs)))) if tight_hs else None
    est_tol = max(2, int(round(est_h * 0.05))) if est_h is not None else 2

    boxes: list[tuple[int, int, int, int]] = []
    i = 0
    while i < len(lines) - 1:
        matched = False
        for j in range(i + 1, len(lines)):
            bh = lines[j] - lines[i]
            if bh < min_card_h:
                continue
            if bh > max_card_h:
                break
            interior_med = float(np.median(med[lines[i] + 2 : lines[j] - 1]))
            if interior_med >= 85.0:
                break
            # If this card's bottom border was faint/missed, lines[j] may be the next card's top border.
            if est_h is not None and bh >= est_h + est_tol and j + 1 < len(lines):
                next_bh = lines[j + 1] - lines[j]
                if abs(next_bh - est_h) <= est_tol:
                    boxes.append((ox, oy + lines[i], ox + rw, oy + lines[i] + est_h))
                    i = j
                    matched = True
                    break
            boxes.append((ox, oy + lines[i], ox + rw, oy + lines[j]))
            i = j + 1
            matched = True
            break
        if not matched:
            i += 1
    return boxes


def _segment_cards(
    frame: Image.Image,
    header_bottom_y: int,
    regions: Optional[dict[str, dict[str, int]]] = None,
) -> list[tuple[int, int, int, int]]:
    """Segment dark rounded route cards vertically inside the left sidebar."""
    w, h = frame.size
    y1f = max(0.08, min(0.80, header_bottom_y / max(1, h)))
    eff_regions = regions
    if regions and "goa4_route_cards" in regions:
        rc = regions["goa4_route_cards"]
        rc_top = int(rc["top"])
        if rc_top < header_bottom_y:
            rc_bottom = rc_top + int(rc["height"])
            new_h = rc_bottom - header_bottom_y
            if new_h > 20:
                eff_regions = dict(regions)
                eff_regions["goa4_route_cards"] = {
                    "left": int(rc["left"]),
                    "top": int(header_bottom_y),
                    "width": int(rc["width"]),
                    "height": int(new_h),
                }
    region, (ox, oy) = _crop_region_or_frac(frame, eff_regions, "goa4_route_cards", 0.005, y1f, 0.150, 0.88)

    border_boxes = _segment_cards_by_borders(region, ox, oy, h)
    if border_boxes:
        return border_boxes

    # Fallback: contrast-blob segmentation (for borderless synthetic cards)
    region_fb, (ox_fb, oy_fb) = _crop_region_or_frac(frame, eff_regions, "goa4_route_cards", 0.004, y1f, 0.165, 0.88)
    gray = np.asarray(ImageOps.grayscale(region_fb), dtype=np.float32)
    if gray.size == 0:
        return []

    bg_val = float(np.percentile(gray, 10))
    diff = np.abs(gray - bg_val) >= 8.0
    row_frac = diff.mean(axis=1)
    y_runs = _contiguous_runs(row_frac >= 0.45, max_gap=2)

    min_card_h = max(24, int(h * 0.04))
    max_card_h = int(h * 0.16)
    min_card_w = int(w * 0.09)

    boxes: list[tuple[int, int, int, int]] = []
    for ry1, ry2 in y_runs:
        bh = ry2 - ry1
        if not (min_card_h <= bh <= max_card_h):
            continue
        col_frac = diff[ry1:ry2, :].mean(axis=0)
        x_runs = _contiguous_runs(col_frac >= 0.35, max_gap=3)
        if not x_runs:
            continue
        rx1, rx2 = max(x_runs, key=lambda span: span[1] - span[0])
        if (rx2 - rx1) < min_card_w:
            continue
        boxes.append((rx1 + ox_fb, ry1 + oy_fb, rx2 + ox_fb, ry2 + oy_fb))

    return boxes


def _clean_title_lines(raw_title: str) -> str:
    """Drop isolated single-letter badge artifacts from OCR'd card title lines."""
    lines = [ln.strip() for ln in raw_title.splitlines() if ln.strip()]
    kept = [ln for ln in lines if len(re.sub(r"[^A-Za-z0-9]", "", ln)) >= 2]
    if kept:
        return " ".join(kept)
    return " ".join(lines)


def _ocr_card_strip(
    crop: Image.Image,
    *,
    psm: int = 7,
    whitelist: str = "",
    scale: int = 4,
    resampling: Image.Resampling = Image.Resampling.BICUBIC,
) -> str:
    if crop is None or crop.width < 2 or crop.height < 2:
        return ""
    gray = crop if crop.mode == "L" else ImageOps.grayscale(crop)
    lo, hi = gray.getextrema()
    if (hi - lo) < 18:
        return ""
    if scale > 1:
        gray = gray.resize((gray.width * scale, gray.height * scale), resampling)
    gray = ImageOps.autocontrast(gray, cutoff=0)
    gray = ImageOps.invert(gray)
    gray = ImageOps.expand(gray, border=16, fill=255)
    try:
        return ocr_recognize(gray, psm=psm, whitelist=whitelist).strip()
    except Exception as exc:
        _log.debug("_ocr_card_strip failed: %s", exc)
        return ""


def _ocr_card_coins(card_img: Image.Image, scale: int) -> str:
    """OCR the bottom-left coins field, skipping the coin icon and card border."""
    coins_crop, _ = _crop_frac(card_img, 0.125, 0.65, 0.50, 0.91)
    txt = _ocr_card_strip(coins_crop, psm=7, whitelist="0123456789- ", scale=scale)
    if re.search(r"\d{2,4}", txt):
        return txt
    # Tightly crop to bright ink columns for short single-value coins (e.g. "506", "536", "552")
    tight_src, _ = _crop_frac(card_img, 0.14, 0.65, 0.50, 0.91)
    gray = np.asarray(ImageOps.grayscale(tight_src), dtype=np.float32)
    if gray.size > 0:
        bg = float(np.percentile(gray, 25))
        ink_cols = (gray > bg + 30.0).any(axis=0)
        runs = _contiguous_runs(ink_cols, max_gap=4)
        if runs:
            x1 = max(0, runs[0][0] - 3)
            x2 = min(gray.shape[1], runs[-1][1] + 3)
            tight = tight_src.crop((x1, 0, x2, tight_src.height))
            for psm in (7, 8, 6):
                t2 = _ocr_card_strip(
                    tight,
                    psm=psm,
                    whitelist="0123456789- ",
                    scale=max(scale, 5),
                    resampling=Image.Resampling.LANCZOS,
                )
                if re.search(r"\d{2,4}", t2):
                    return t2
    return txt


def _parse_card_from_frame(
    frame: Image.Image,
    idx: int,
    bbox: tuple[int, int, int, int],
) -> RouteCard:
    card_img = frame.crop(bbox)
    badges = _classify_badges(card_img)
    scale = 4 if card_img.height < 60 else 2

    # Title sits below the top-left badge strip and above the bottom coins/mins row.
    title_crop, _ = _crop_frac(card_img, 0.04, 0.34, 0.96, 0.67)
    title_raw = _ocr_card_strip(title_crop, psm=7, scale=scale)
    if not _clean_title_lines(title_raw):
        fallback_crop, _ = _crop_frac(card_img, 0.02, 0.24, 0.98, 0.64)
        title_raw = _ocr_crop(fallback_crop, psm=6, invert=True, scale=2)
    title_text = _clean_title_lines(title_raw)

    # Split bottom strip cleanly above the bottom card border so coins and mins never bleed.
    coins_txt = _ocr_card_coins(card_img, scale)
    mins_crop, _ = _crop_frac(card_img, 0.51, 0.65, 0.96, 0.91)
    mins_txt = _ocr_card_strip(mins_crop, psm=7, whitelist="0123456789-mins ", scale=scale)
    body_text = f"{coins_txt} | {mins_txt}".strip(" |")
    if not re.search(r"\d", body_text):
        body_crop, _ = _crop_frac(card_img, 0.02, 0.56, 0.98, 0.96)
        body_text = _ocr_crop(body_crop, psm=6, invert=True, scale=2)

    parsed = parse_card_text(title_text, body_text, badges)
    return RouteCard(
        index=idx,
        bbox=bbox,
        center=_box_center(bbox),
        title=parsed["title"],
        service_types=parsed["service_types"],
        coins_min=parsed["coins_min"],
        coins_max=parsed["coins_max"],
        mins_min=parsed["mins_min"],
        mins_max=parsed["mins_max"],
        stops=parsed["stops"],
        raw_text=parsed["raw_text"],
    )


def _extract_origin_station(
    frame: Image.Image,
    header_text: str,
    regions: Optional[dict[str, dict[str, int]]] = None,
) -> Optional[str]:
    """Parse ``From <Station>`` from the top-left header pill."""
    for candidate in (header_text,):
        m = re.search(r"\bfrom\s+([A-Za-z][A-Za-z0-9\s'&-]{1,36})", candidate, re.IGNORECASE)
        if m:
            line = m.group(1).splitlines()[0].strip()
            if line:
                return line
    origin_crop, _ = _crop_region_or_frac(frame, regions, "goa4_origin", 0.00, 0.04, 0.20, 0.14)
    origin_txt = _ocr_crop(origin_crop, psm=6, invert=True, scale=2)
    m = re.search(r"\bfrom\s+([A-Za-z][A-Za-z0-9\s'&-]{1,36})", origin_txt, re.IGNORECASE)
    if m:
        line = m.group(1).splitlines()[0].strip()
        if line:
            return line
    return None


# ---------------------------------------------------------------------------
# Public screen & Consist Stats detectors
# ---------------------------------------------------------------------------


def _has_dark_sidebar_header_precheck(hdr_crop: Image.Image) -> bool:
    """Cheap visual precheck (~0.3 ms) before running Tesseract on the left sidebar header.

    British Railway's Choose Destination / Choose Stopping Pattern sidebar renders crisp
    bright white text on a dark neutral translucent panel. Skipping OCR on bright/colorful
    3D driving scenery avoids hundreds of milliseconds of wasted Tesseract work per tick.
    """
    if hdr_crop is None or hdr_crop.width < 16 or hdr_crop.height < 12:
        return False
    step = max(1, hdr_crop.width // 160)
    arr = np.asarray(hdr_crop, dtype=np.int16)[::step, ::step, :]
    if arr.size == 0:
        return False
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    v = np.maximum(np.maximum(r, g), b)
    sat = v - np.minimum(np.minimum(r, g), b)
    dark_neutral_frac = float(((v <= 90) & (sat <= 32)).mean())
    if dark_neutral_frac < 0.35:
        return False
    white_text_frac = float(((v >= 175) & (sat <= 40)).mean())
    return 0.002 <= white_text_frac <= 0.40


def _find_color_pill_downsampled(
    crop_rgb: Image.Image,
    mask_fn,
    min_w: int,
    max_w: int,
    min_h: int,
    max_h: int,
    offset: tuple[int, int],
    step: int,
) -> Optional[tuple[int, int, int, int]]:
    arr_u8 = np.asarray(crop_rgb)
    arr = (arr_u8[::step, ::step, :] if step > 1 else arr_u8).astype(np.int16, copy=False)
    box = _find_color_pill(
        arr,
        mask_fn(arr),
        max(4, min_w // step),
        max(4, (max_w + step - 1) // step),
        max(3, min_h // step),
        max(3, (max_h + step - 1) // step),
        offset=(0, 0),
    )
    if box is None:
        return None
    ox, oy = offset
    x1, y1, x2, y2 = box
    return (
        ox + x1 * step,
        oy + y1 * step,
        ox + min(crop_rgb.width, x2 * step),
        oy + min(crop_rgb.height, y2 * step),
    )


def detect_screen(
    frame: Image.Image,
    regions: Optional[dict[str, dict[str, int]]] = None,
) -> ScreenDetection:
    """Detect active British Railway end-of-route / route-selection screen from a full frame."""
    if frame is None or frame.width < 64 or frame.height < 64:
        return ScreenDetection(screen=RouteScreen.NONE)

    rgb = frame if frame.mode == "RGB" else frame.convert("RGB")
    w, h = rgb.size
    ds = max(1, w // 1280)

    # 1. ROUTE_COMPLETED: green pill stacked above red pill in center zone
    center_crop, center_off = _crop_region_or_frac(rgb, regions, "goa4_summary", 0.10, 0.15, 0.90, 0.88)
    min_w = max(40, int(w * 0.08))
    max_w = int(w * 0.75)
    min_h = max(16, int(h * 0.022))
    max_h = int(h * 0.12)

    green_pill = _find_color_pill_downsampled(
        center_crop, _green_pill_mask, min_w, max_w, min_h, max_h, center_off, ds
    )
    red_pill = (
        _find_color_pill_downsampled(
            center_crop, _red_pill_mask, min_w, max_w, min_h, max_h, center_off, ds
        )
        if green_pill is not None
        else None
    )
    if green_pill is not None and red_pill is not None:
        gx1, gy1, gx2, gy2 = green_pill
        rx1, ry1, rx2, ry2 = red_pill
        gw = gx2 - gx1
        rw = rx2 - rx1
        gcx, gcy = _box_center(green_pill)
        rcx, rcy = _box_center(red_pill)
        stacked = (
            gcy < rcy
            and (ry1 - gy2) <= int(h * 0.12)
            and abs(gcx - rcx) <= max(gw, rw) * 0.35
            and 0.5 <= (rw / max(1, gw)) <= 1.6
        )
        if stacked:
            btn_txt = _ocr_crop(rgb.crop(green_pill), psm=7, invert=True, scale=2).lower()
            confirmed = ("choose next" in btn_txt) or ("choose" in btn_txt and "route" in btn_txt)
            if not confirmed:
                hdr_box = (
                    max(0, gx1 - int(gw * 0.2)),
                    max(0, gy1 - int(h * 0.32)),
                    min(w, gx2 + int(gw * 0.2)),
                    max(1, gy1),
                )
                hdr_txt = _ocr_crop(rgb.crop(hdr_box), psm=6, invert=True, scale=2).lower()
                confirmed = ("route completed" in hdr_txt) or ("stops made" in hdr_txt)
            if confirmed:
                return ScreenDetection(
                    screen=RouteScreen.ROUTE_COMPLETED,
                    action_button=(gcx, gcy),
                )

    # 2. CONFIRM_START: green "Start Route" pill in bottom bar
    bot_crop, bot_off = _crop_region_or_frac(rgb, regions, "goa4_start_btn", 0.30, 0.88, 0.70, 1.00)
    bot_green = _find_color_pill_downsampled(
        bot_crop,
        _green_pill_mask,
        min_w=max(40, int(w * 0.06)),
        max_w=int(w * 0.30),
        min_h=max(14, int(h * 0.02)),
        max_h=int(h * 0.10),
        offset=bot_off,
        step=ds,
    )
    if bot_green is not None:
        btn_txt = _ocr_crop(rgb.crop(bot_green), psm=7, invert=True, scale=2).lower()
        if "start route" in btn_txt or ("start" in btn_txt and "route" in btn_txt):
            return ScreenDetection(
                screen=RouteScreen.CONFIRM_START,
                action_button=_box_center(bot_green),
            )

    # 3. CHOOSE_DESTINATION / CHOOSE_PATTERN: left sidebar header OCR + card segmentation
    hdr_crop, (_, hdr_y1) = _crop_region_or_frac(rgb, regions, "goa4_sidebar_header", 0.00, 0.08, 0.20, 0.24)
    if not _has_dark_sidebar_header_precheck(hdr_crop):
        return ScreenDetection(screen=RouteScreen.NONE)
    hdr_txt = _ocr_crop(hdr_crop, psm=6, invert=True, scale=2)
    hdr_low = hdr_txt.lower()

    sidebar_screen: Optional[RouteScreen] = None
    if "choose destination" in hdr_low or ("choose" in hdr_low and "destin" in hdr_low):
        sidebar_screen = RouteScreen.CHOOSE_DESTINATION
    elif "choose stopping" in hdr_low or "stopping pattern" in hdr_low:
        sidebar_screen = RouteScreen.CHOOSE_PATTERN

    if sidebar_screen is not None:
        origin = _extract_origin_station(rgb, hdr_txt, regions=regions)
        if sidebar_screen == RouteScreen.CHOOSE_DESTINATION:
            header_bottom_y = int(h * 0.145)
        else:
            header_bottom_y = int(h * 0.185)
        card_boxes = _segment_cards(rgb, header_bottom_y, regions=regions)
        cards = tuple(
            _parse_card_from_frame(rgb, idx, bbox) for idx, bbox in enumerate(card_boxes)
        )
        if regions and "goa4_route_cards" in regions:
            rc = regions["goa4_route_cards"]
            sidebar_center = (
                float(rc["left"]) + float(rc["width"]) / 2.0,
                float(rc["top"]) + float(rc["height"]) / 2.0,
            )
        else:
            sidebar_center = (w * 0.08, (header_bottom_y + h * 0.88) / 2.0)
        return ScreenDetection(
            screen=sidebar_screen,
            action_button=None,
            cards=cards,
            origin_station=origin,
            sidebar_center=sidebar_center,
        )

    return ScreenDetection(screen=RouteScreen.NONE)


def _detect_consist_service_pills(panel_rgb: Image.Image, panel_text: str) -> tuple[str, ...]:
    """Detect Consist Stats service-type pills via color + non-inverted OCR + text fallback."""
    strip, _ = _crop_frac(panel_rgb, 0.02, 0.08, 0.98, 0.24)
    arr = np.asarray(strip, dtype=np.int16)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    sat = (np.maximum(np.maximum(r, g), b) - np.minimum(np.minimum(r, g), b)) >= 45

    found: list[tuple[int, str]] = []
    min_px = max(12, int(strip.width * strip.height * 0.008))

    yellow_m = sat & (r >= 160) & (g >= 130) & (b <= 110)
    if int(yellow_m.sum()) >= min_px:
        found.append((int(np.where(yellow_m)[1].min()), "Intercity"))

    purple_m = sat & (r >= 110) & (b >= 150) & (g <= 170) & ((b - g) >= 35)
    if int(purple_m.sum()) >= min_px:
        found.append((int(np.where(purple_m)[1].min()), "Shuttle"))

    blue_m = sat & (b >= 140) & (r <= 115) & ((b - r) >= 45)
    if int(blue_m.sum()) >= min_px:
        # Blue pills can be SEMIFAST, REGIONAL, or BOTH side-by-side.
        # Inspect each horizontal blue pill component independently first.
        col_has_blue = blue_m.sum(axis=0) >= max(2, strip.height // 5)
        blue_runs = _contiguous_runs(col_has_blue, max_gap=2)
        blue_found: list[tuple[int, str]] = []
        for x1, x2 in blue_runs:
            sub_blue = blue_m[:, x1:x2]
            if int(sub_blue.sum()) < min_px:
                continue
            ys = np.where(sub_blue)[0]
            py1 = max(0, int(ys.min()))
            py2 = min(strip.height, int(ys.max()) + 1)
            px1 = max(0, x1)
            px2 = min(strip.width, x2)
            pill_crop = strip.crop((px1, py1, px2, py2))
            ptxt = _ocr_crop(pill_crop, psm=7, invert=False, scale=4).lower()
            if not any(k in ptxt for k in ("regional", "recional", "semifast", "semi-fast", "semi fast")):
                ptxt = _ocr_crop(pill_crop, psm=8, invert=False, scale=4).lower()
            has_reg = ("regional" in ptxt) or ("recional" in ptxt)
            has_semi = ("semifast" in ptxt) or ("semi-fast" in ptxt) or ("semi fast" in ptxt)
            if has_reg:
                blue_found.append((x1, "Regional"))
            if has_semi:
                blue_found.append((x1 + 1, "Semifast"))

        if blue_found:
            found.extend(blue_found)
        else:
            # Fallback: check whole strip (both non-inverted & inverted) + panel text independently
            pill_txt = _ocr_crop(strip, psm=7, invert=False, scale=4).lower()
            pill_inv = _ocr_crop(strip, psm=7, invert=True, scale=4).lower()
            combo = f"{pill_txt} {pill_inv} {panel_text.lower()}"
            bx = int(np.where(blue_m)[1].min())
            has_reg = ("regional" in combo) or ("recional" in combo)
            has_semi = ("semifast" in combo) or ("semi-fast" in combo) or ("semi fast" in combo)
            if has_semi and has_reg:
                semi_pos = combo.find("semi")
                reg_pos = combo.find("regional") if "regional" in combo else combo.find("recional")
                if reg_pos <= semi_pos:
                    found.append((bx, "Regional"))
                    found.append((bx + 1, "Semifast"))
                else:
                    found.append((bx, "Semifast"))
                    found.append((bx + 1, "Regional"))
            elif has_reg:
                found.append((bx, "Regional"))
            else:
                found.append((bx, "Semifast"))

    if found:
        found.sort(key=lambda item: item[0])
        ordered: list[str] = []
        for _, st in found:
            if st not in ordered:
                ordered.append(st)
        return tuple(ordered)

    return tuple(_infer_service_types_from_title(panel_text))


def _ocr_gray_row(
    arr_2d: np.ndarray,
    *,
    scale: int = 4,
    resamp: Image.Resampling = Image.Resampling.BICUBIC,
    threshold: Optional[int] = None,
    whitelist: str = "",
    psm: int = 7,
) -> str:
    if arr_2d.size == 0 or arr_2d.shape[0] < 2 or arr_2d.shape[1] < 2:
        return ""
    crop = Image.fromarray(arr_2d.astype(np.uint8), mode="L")
    g = crop.resize((crop.width * scale, crop.height * scale), resamp)
    g = ImageOps.autocontrast(g, cutoff=0)
    g = ImageOps.invert(g)
    if threshold is not None:
        g = g.point(lambda x, t=threshold: 255 if x > t else 0)
    g = ImageOps.expand(g, border=16, fill=255)
    try:
        return ocr_recognize(g, psm=psm, whitelist=whitelist).strip()
    except Exception as exc:
        _log.debug("_ocr_gray_pass failed: %s", exc)
        return ""


def _select_consensus_int(
    candidates: Sequence[str],
    *,
    min_val: int = 1,
    max_val: int = 999,
) -> Optional[int]:
    """Select an integer from OCR candidates via consensus while recovering dropped leading ``1``s.

    Prevents a single hallucinated extra-digit outlier (e.g. ``"600"`` among ``"60"``s) from
    overriding majority consensus, while still recovering thin leading ``"1"`` drops
    (e.g. ``"125"`` when other passes read ``"25"``, or ``"126"`` when other passes read ``"26"``).
    """
    valid: list[str] = []
    for raw in candidates:
        s = str(raw).strip()
        if not s.isdigit():
            continue
        val = int(s)
        if min_val <= val <= max_val:
            valid.append(s)
    if not valid:
        return None

    counts: dict[str, int] = {}
    for s in valid:
        counts[s] = counts.get(s, 0) + 1

    # Majority / highest-frequency candidate first (ties broken by length then numeric value)
    mode = max(counts, key=lambda s: (counts[s], len(s), int(s)))

    # Recover a thin leading "1" dropped by some passes (e.g. "125" vs "25", "126" vs "26", "132" vs "32").
    # Guard against a single hallucinated "160" overriding a 3-to-1 "60" consensus: require either
    # an implausibly low 2-digit mode (< 45) or at least 2 votes for the prefixed candidate.
    if len(mode) == 2:
        prefixed = f"1{mode}"
        if prefixed in counts and (int(mode) < 45 or counts[prefixed] >= 2):
            return int(prefixed)

    return int(mode)


def _parse_consist_panel_rows(panel_rgb: Image.Image) -> Optional[ConsistStats]:
    """Row-level Consist Stats extractor that suppresses horizontal progress bars."""
    gray = np.asarray(ImageOps.grayscale(panel_rgb), dtype=np.float32)
    if gray.size == 0:
        return None
    bg = float(np.percentile(gray, 25))
    cleaned = gray.copy()
    max_bar_h = max(2, int(round(gray.shape[0] * 0.015)))
    for y1, y2 in _contiguous_runs((gray > bg + 18.0).mean(axis=1) >= 0.55, max_gap=0):
        if (y2 - y1) <= max_bar_h:
            cleaned[y1:y2, :] = bg

    rows = [
        r
        for r in _contiguous_runs((cleaned > bg + 35.0).sum(axis=1) >= 4, max_gap=1)
        if (r[1] - r[0]) >= 5
    ]
    if not rows:
        return None

    top_speed: Optional[int] = None
    accel: Optional[float] = None
    brake: Optional[float] = None
    length_m: Optional[int] = None
    coaches: Optional[int] = None
    all_row_texts: list[str] = []

    small = panel_rgb.width < 220

    for y1, y2 in rows:
        ry1 = max(0, y1 - 2)
        ry2 = min(cleaned.shape[0], y2 + 2)
        row = cleaned[ry1:ry2, :]
        rw = row.shape[1]
        full_txt = _ocr_gray_row(
            row, scale=4 if small else 2, resamp=Image.Resampling.LANCZOS, psm=7
        )
        all_row_texts.append(full_txt)
        left_txt = _ocr_gray_row(row[:, : int(rw * 0.62)], scale=4 if small else 2, psm=7)
        low = f"{left_txt} {full_txt}".lower()

        if "speed" in low and top_speed is None:
            sub = row[:, int(rw * 0.48) : int(rw * 0.98)]
            speed_cands: list[str] = []
            m_full = re.search(r"(\d{2,3})\s*mph\b", full_txt, re.IGNORECASE)
            if m_full:
                speed_cands.append(m_full.group(1))
            scales = (6, 4) if small else (3, 2)
            for sc in scales:
                for resamp in (Image.Resampling.LANCZOS, Image.Resampling.BICUBIC):
                    t_sub = _ocr_gray_row(
                        sub,
                        scale=sc,
                        resamp=resamp,
                        whitelist="0123456789mph ",
                    )
                    m_sub = re.search(r"(\d{1,3})", t_sub)
                    if m_sub:
                        speed_cands.append(m_sub.group(1))
                # Stop early once a 3-digit consensus or 3-vote 2-digit consensus is reached
                if len(speed_cands) >= 2:
                    cur = _select_consensus_int(speed_cands, min_val=1, max_val=250)
                    if cur is not None and (
                        (cur >= 100 and speed_cands.count(str(cur)) >= 2)
                        or speed_cands.count(str(cur)) >= 3
                    ):
                        break
            top_speed = _select_consensus_int(speed_cands, min_val=1, max_val=250)
        elif "accel" in low and accel is None:
            sub = row[:, int(rw * 0.50) : int(rw * 0.97)]
            for th in (165, None):
                t = _ocr_gray_row(
                    sub,
                    scale=4 if small else 2,
                    resamp=Image.Resampling.LANCZOS,
                    threshold=th,
                    whitelist="0123456789.m/s ",
                )
                m = re.search(r"(\d+\.\d+)", t)
                if m:
                    accel = float(m.group(1))
                    break
        elif "brak" in low and brake is None:
            sub = row[:, int(rw * 0.50) : int(rw * 0.97)]
            for th in (165, None):
                t = _ocr_gray_row(
                    sub,
                    scale=4 if small else 2,
                    resamp=Image.Resampling.LANCZOS,
                    threshold=th,
                    whitelist="0123456789.m/s ",
                )
                m = re.search(r"(\d+\.\d+)", t)
                if m:
                    brake = float(m.group(1))
                    break
        elif "length" in low and length_m is None:
            sub = row[:, int(rw * 0.48) : int(rw * 0.98)]
            runs = _contiguous_runs((sub > bg + 25.0).any(axis=0), max_gap=1)
            candidates: list[str] = []
            m_full = re.search(r"(\d{1,3})\s*m\b", full_txt, re.IGNORECASE)
            if m_full:
                candidates.append(m_full.group(1))
            scales = (6, 4) if small else (3, 2)
            consensus_done = False
            if len(runs) >= 2:
                # Only strip the trailing 'm' run if it is clearly separate and not a wide
                # merged digit+'m' blob (e.g. touching '6m' in '126m' would truncate to '12').
                run_widths = [r[1] - r[0] for r in runs]
                med_w = float(np.median(run_widths[:-1])) if len(run_widths) > 1 else 0.0
                last_w = run_widths[-1]
                last_gap = runs[-1][0] - runs[-2][1]
                trailing_is_separate_m = last_gap >= 1 and (med_w <= 0 or last_w <= med_w * 1.45)
                if trailing_is_separate_m:
                    nx1 = max(0, runs[0][0] - 3)
                    nx2 = min(sub.shape[1], runs[-2][1] + 2)
                    num_sub = sub[:, nx1:nx2]
                    for sc in scales:
                        for resamp in (Image.Resampling.LANCZOS, Image.Resampling.BICUBIC):
                            t = _ocr_gray_row(
                                num_sub,
                                scale=sc,
                                resamp=resamp,
                                whitelist="0123456789",
                            )
                            if t.isdigit() and len(t) <= 3:
                                candidates.append(t)
                        cur = _select_consensus_int(candidates, min_val=1, max_val=500)
                        if cur is not None and (
                            (cur >= 100 and candidates.count(str(cur)) >= 2)
                            or candidates.count(str(cur)) >= 3
                        ):
                            consensus_done = True
                            break
            if not consensus_done:
                for resamp in (Image.Resampling.LANCZOS, Image.Resampling.BICUBIC):
                    t = _ocr_gray_row(
                        sub,
                        scale=4 if small else 2,
                        resamp=resamp,
                        whitelist="0123456789m ",
                    )
                    m = re.search(r"(\d{1,3})\s*m", t)
                    if m:
                        candidates.append(m.group(1))
            length_m = _select_consensus_int(candidates, min_val=1, max_val=500)
        elif "coach" in low and coaches is None:
            sub = row[:, int(rw * 0.60) : int(rw * 0.97)]
            for psm in (8, 10, 7):
                t = _ocr_gray_row(
                    sub,
                    scale=6 if small else 3,
                    resamp=Image.Resampling.BICUBIC,
                    whitelist="0123456789",
                    psm=psm,
                )
                m = re.search(r"(\d{1,2})", t)
                if m:
                    coaches = int(m.group(1))
                    break

    if (
        top_speed is None
        or top_speed <= 0
        or coaches is None
        or coaches <= 0
        or accel is None
        or accel <= 0.0
        or brake is None
        or brake <= 0.0
        or length_m is None
        or length_m <= 0
    ):
        return None

    joined = "\n".join(all_row_texts)
    low_all = joined.lower()
    power_modes: list[str] = []
    if "diesel" in low_all or re.search(r"\bdie[szc]e[lt]\b", low_all):
        power_modes.append("Diesel")
    if "25kv" in low_all or "overhead" in low_all:
        power_modes.append("Electric (25kV AC)")
    if "battery" in low_all or ("electric" in low_all and re.search(r"\bbatt\w*", low_all)):
        power_modes.append("Electric (Battery)")
    if "750v" in low_all or "third rail" in low_all:
        power_modes.append("Electric (750V DC)")
    if "electric" in low_all and not any(m.startswith("Electric") for m in power_modes):
        power_modes.append("Electric")

    service_types = _detect_consist_service_pills(panel_rgb, joined)
    return ConsistStats(
        top_speed_mph=top_speed,
        acceleration_mps2=accel,
        braking_mps2=brake,
        length_m=length_m,
        coaches=coaches,
        power_modes=tuple(power_modes),
        service_types=service_types,
    )


def _looks_like_consist_panel(panel_rgb: Image.Image) -> bool:
    """Fast dark-panel precheck before running Tesseract on the Consist Stats region."""
    arr = np.asarray(panel_rgb)
    if arr.size == 0 or arr.ndim < 3:
        return False
    sub = arr[::2, ::2, :] if (arr.shape[0] >= 32 and arr.shape[1] >= 32) else arr
    v = sub.max(axis=2)
    dark_frac = float((v <= 85).mean())
    if dark_frac < 0.30:
        return False
    bright_frac = float((v >= 145).mean())
    return 0.002 <= bright_frac <= 0.65


def detect_consist_stats(
    frame: Image.Image,
    regions: Optional[dict[str, dict[str, int]]] = None,
) -> Optional[ConsistStats]:
    """Passively detect and parse ``Consist Stats`` from the right-hand Consist Builder panel."""
    if frame is None or frame.width < 64 or frame.height < 64:
        return None
    panel_raw, _ = _crop_region_or_frac(frame, regions, "consist_stats", 0.855, 0.085, 0.992, 0.42)
    panel = panel_raw if panel_raw.mode == "RGB" else panel_raw.convert("RGB")
    if not _looks_like_consist_panel(panel):
        return None
    text = _ocr_crop(panel, psm=6, invert=True, scale=2)
    low = text.lower()
    if "consist stats" not in low and not ("consist" in low and "stats" in low):
        return None
    parsed = parse_consist_stats_text(text)
    if parsed is not None:
        pills = _detect_consist_service_pills(panel, text)
        if pills and pills != parsed.service_types:
            parsed = ConsistStats(
                top_speed_mph=parsed.top_speed_mph,
                acceleration_mps2=parsed.acceleration_mps2,
                braking_mps2=parsed.braking_mps2,
                length_m=parsed.length_m,
                coaches=parsed.coaches,
                power_modes=parsed.power_modes,
                service_types=pills,
            )
        return parsed
    return _parse_consist_panel_rows(panel)


def detect_consist_length(
    frame: Image.Image,
    regions: Optional[dict[str, dict[str, int]]] = None,
) -> Optional[ConsistLength]:
    """Read train length/coaches independently of other possibly incomplete stats."""
    if frame is None or frame.width < 64 or frame.height < 64:
        return None
    panel_raw, _ = _crop_region_or_frac(frame, regions, "consist_stats", 0.855, 0.085, 0.992, 0.42)
    panel = panel_raw if panel_raw.mode == "RGB" else panel_raw.convert("RGB")
    if not _looks_like_consist_panel(panel):
        return None
    text = _ocr_crop(panel, psm=6, invert=True, scale=2)
    low = text.lower()
    if "consist stats" not in low and not ("consist" in low and "stats" in low):
        return None
    return parse_consist_length_text(text)


def _find_horizontal_pill_box(
    mask: np.ndarray,
    *,
    min_w: int,
    min_h: int,
) -> Optional[tuple[int, int, int, int]]:
    """Locate the widest contiguous horizontal pill region in a boolean 2D mask."""
    row_counts = mask.sum(axis=1)
    ys = np.flatnonzero(row_counts >= min_w)
    if ys.size < min_h:
        return None

    groups: list[tuple[int, int]] = []
    start_y = int(ys[0])
    prev_y = start_y
    for y_val in ys[1:]:
        y = int(y_val)
        if y <= prev_y + 2:
            prev_y = y
        else:
            groups.append((start_y, prev_y + 1))
            start_y = y
            prev_y = y
    groups.append((start_y, prev_y + 1))

    best_box: Optional[tuple[int, int, int, int]] = None
    best_area = 0
    for y1, y2 in groups:
        if (y2 - y1) < min_h:
            continue
        cols = np.flatnonzero(mask[y1:y2].mean(axis=0) >= 0.40)
        if cols.size < min_w:
            continue
        x1, x2 = int(cols[0]), int(cols[-1]) + 1
        bw = x2 - x1
        bh = y2 - y1
        if bw < min_w or (bw / max(1, bh)) < 2.2:
            continue
        area = bw * bh
        if area > best_area:
            best_area = area
            best_box = (x1, y1, x2, y2)
    return best_box


def find_guard_request_accept_button(frame: Image.Image) -> Optional[tuple[int, int]]:
    """Detect the center-screen ``Guard Request`` modal and return ``(cx, cy)`` for Accept.

    Uses a fast color pre-filter for the stacked green ``Accept`` and red ``Decline``
    pill buttons in the center of the window, then confirms ``Guard Request`` via OCR.
    """
    if frame is None or frame.width < 120 or frame.height < 120:
        return None
    w, h = frame.size
    x0 = int(w * 0.25)
    x1 = int(w * 0.75)
    y0 = int(h * 0.20)
    y1 = int(h * 0.85)
    crop = frame.crop((x0, y0, x1, y1))
    rgb = crop if crop.mode == "RGB" else crop.convert("RGB")
    arr = np.asarray(rgb, dtype=np.int16)
    if arr.size == 0 or arr.ndim < 3:
        return None

    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    green_mask = (g - r >= 22) & (g - b >= 22) & (g >= 110)
    red_mask = (r - g >= 22) & (r - b >= 22) & (r >= 120)

    min_w = max(50, int(w * 0.06))
    min_h = max(12, int(h * 0.015))
    g_box = _find_horizontal_pill_box(green_mask, min_w=min_w, min_h=min_h)
    if g_box is None:
        return None
    r_box = _find_horizontal_pill_box(red_mask, min_w=min_w, min_h=min_h)
    if r_box is None:
        return None

    gx1, gy1, gx2, gy2 = g_box
    rx1, ry1, rx2, ry2 = r_box
    gw = gx2 - gx1
    gh = gy2 - gy1
    rw = rx2 - rx1
    gcx = (gx1 + gx2) // 2
    gcy = (gy1 + gy2) // 2
    rcx = (rx1 + rx2) // 2
    rcy = (ry1 + ry2) // 2

    if rcy <= gcy:
        return None
    if abs(gcx - rcx) > max(20, int(w * 0.03)):
        return None
    if abs(gw - rw) > max(25, int(gw * 0.25)):
        return None
    if not (0 <= (ry1 - gy2) <= max(40, int(h * 0.06))):
        return None

    # OCR the modal header/body directly above the green Accept button
    card_x1 = max(0, gx1 - 16)
    card_x2 = min(rgb.width, gx2 + 16)
    card_y2 = max(1, gy1)
    card_y1 = max(0, card_y2 - max(60, int(gh * 5.2)))
    header_img = rgb.crop((card_x1, card_y1, card_x2, card_y2))
    low = _ocr_crop(header_img, psm=6, invert=True, scale=2).lower()
    if not (
        ("guard" in low and ("request" in low or "extra score" in low or "having a guard" in low))
        or "guard request" in low
    ):
        return None

    return (x0 + gcx, y0 + gcy)
