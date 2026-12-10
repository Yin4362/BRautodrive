"""Screen capture, color/blob analysis, OCR helpers, and text parsers."""

from collections import deque
import re

from PIL import Image, ImageFilter, ImageOps
import pytesseract

from .config import METERS_PER_MILE


def has_bright(img, th=110, ratio=0.01):
    px = list(ImageOps.grayscale(img).getdata())
    return bool(px) and (sum(v >= th for v in px) / len(px)) >= ratio


def grab_rgb(sct, box):
    raw = sct.grab(box)
    return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")


def has_color(img, mode="red", ratio=0.015):
    px = list(img.convert("RGB").getdata())
    if not px:
        return False
    if mode == "red":
        cnt = sum(r >= 150 and r - g >= 55 and r - b >= 55 for r, g, b in px)
    else:
        cnt = sum(r >= 165 and g >= 130 and b <= 135 and r - b >= 65 and g - b >= 40 for r, g, b in px)
    return (cnt / len(px)) >= ratio


def count_dots(img):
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
            elif r >= 165 and g <= 95 and b <= 95 and r - g >= 75 and r - b >= 75:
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
                    if area >= 16 and 0.5 <= ((x1 - x0 + 1) / max(1, y1 - y0 + 1)) <= 2.0:
                        n += 1
        return n

    return blobs(ym), blobs(rm), blobs(lm), blobs(gm)


def ocr_dist_variants(img):
    """多組前處理嘗試辨識距離/站點區域，回傳第一組非空字串"""
    scale = 4
    base = ImageOps.grayscale(img).resize((img.width * scale, img.height * scale), Image.Resampling.LANCZOS)
    base = ImageOps.autocontrast(base, cutoff=1)

    variants = [
        base.point(lambda x: 255 if x > 105 else 0),
        base.point(lambda x: 255 if x > 80 else 0),
        ImageOps.invert(base).point(lambda x: 255 if x > 105 else 0),
    ]
    for g in variants:
        for psm in (7, 6):
            txt = pytesseract.image_to_string(g, config=f"--psm {psm}").strip()
            cleaned = " ".join(txt.split()).strip()
            if cleaned:
                return cleaned
    return ""


def grab_dist_ocr(sct, box):
    return ocr_dist_variants(grab_rgb(sct, box))


def parse_signal_distance(txt, allow_plain_meters=False):
    """
    擷取 Signal distance 數字與單位（m / mi）。
    若無合法數字或為亂碼，回傳 (None, None, None)。
    """
    if not txt:
        return None, None, None
    s = " ".join(txt.lower().replace(",", ".").replace("。", ".").split()).strip()
    if not s or s in {"--", "-", "ee", "na", "n/a", "none", "null"}:
        return None, None, None

    m_m = re.search(r"(?<![a-z0-9.])(\d+(?:\.\d+)?)\s*m(?![a-z])", s)
    if m_m:
        val_m = float(m_m.group(1))
        if 0.0 <= val_m <= 5000.0:
            return val_m / METERS_PER_MILE, "m", val_m
        return None, None, None

    m_mi = re.search(r"(?<![a-z0-9.])(\d+(?:\.\d+)?)\s*mi\b", s)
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
        if allow_plain_meters and 0.0 <= num <= 2000.0:
            return num / METERS_PER_MILE, "m", num
        if 0.0 <= num <= 50.0:
            return num, "mi", num * METERS_PER_MILE
        return None, None, None

    return None, None, None


def parse_arrsta_dist(norm_txt):
    """僅在出現明確進站距離格式（in X.Xmi / in XXm）時擷取距離，避免雜訊誤觸發"""
    m_m = re.search(r"\bin\s*(\d+(?:\.\d+)?)\s*m(?![a-z])", norm_txt)
    if m_m:
        val_m = float(m_m.group(1))
        if 0.0 < val_m <= 2000.0:
            return val_m / METERS_PER_MILE, f"in {val_m:g}m"

    m_mi = re.search(r"\bin\s*(\d+(?:\.\d+)?)\s*mi\b", norm_txt)
    if m_mi:
        val_mi = float(m_mi.group(1))
        if 0.0 < val_mi <= 5.0:
            return val_mi, f"in {val_mi:g}mi"

    return None, None


def norm_ocr(txt):
    s = " ".join((txt or "").split()).strip()
    return "--" if not s or s.lower() in {"ee", "--", "-"} else s


def ocr_img(img, wl="", psm=7, inv=False):
    scale = 3 if min(img.size) <= 45 else 2
    g = ImageOps.grayscale(img).resize((img.width * scale, img.height * scale), Image.Resampling.LANCZOS)
    g = ImageOps.autocontrast(g, cutoff=2)
    g = g.filter(ImageFilter.MedianFilter(size=3))
    if inv:
        g = ImageOps.invert(g).point(lambda x: 255 if x > 145 else 0)
    else:
        g = g.point(lambda x: 255 if x > 125 else 0)
    cfg = f"--psm {psm}" + (f" -c tessedit_char_whitelist={wl}" if wl else "")
    return pytesseract.image_to_string(g, config=cfg).strip()


def grab_ocr(sct, box, wl="", psm=7, inv=False):
    return ocr_img(grab_rgb(sct, box), wl, psm, inv)


def parse_sec(s, has_s=False):
    m = re.match(r"^(\d{1,2}):(\d{2}):(\d{2})$" if has_s else r"^(\d{1,2}):(\d{2})$", s.strip())
    if not m:
        return None
    v = [int(x) for x in m.groups()]
    h, mi, sec = v[0], v[1], (v[2] if has_s else 0)
    return None if (h > 23 or mi > 59 or sec > 59) else h * 3600 + mi * 60 + sec


def extract_expt_time(txt):
    """偵測文字中是否包含 'Expt.'（或 'Expt'），若有則擷取其後方的 HH:MM 時間秒數"""
    if not txt:
        return None
    m = re.search(r"\bexpt\.?[\s:：-]*(\d{1,2}:\d{2})\b", txt.strip(), flags=re.IGNORECASE)
    if not m:
        return None
    return parse_sec(m.group(1))
