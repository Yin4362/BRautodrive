"""Fast scale-invariant 0-9 HUD digit template matcher for British Railway.

Templates (12x16 uint8) were extracted from real 1080p British Railway HUD
speedometer captures and averaged across 10-41 samples per digit.  Because each
segmented glyph is tightly cropped and resized to 12x16 before zero-mean
Normalized Cross-Correlation (NCC), the matcher is resolution-independent
(works at 1080p, 1440p, 4K) and runs in ~0.15 ms per crop.

When any digit falls below the confidence or margin threshold, callers fall
back seamlessly to Tesseract OCR.
"""

from typing import Optional

import numpy as np
from PIL import Image

TMPL_W = 12
TMPL_H = 16

_RAW_TEMPLATES_HEX: dict[str, bytes] = {
    "0": bytes.fromhex("02013992e0fdf1b9540f0203014397d6f3fef9e5b9640f02158fe1eecbacb8e9f6b2410145cffcc7661d39b5f1e4910399e5ed8b0f040859c5fbbd12cdf2d16600000026aaffce3cedfbbb510000010b9affd65dfeffb1460000010195ffda6dfeffaf440001010095ffda6eecfabb500001000b9affd65bcbf2d16600000025a9ffce3c99e5eb890e040857c4fbbe1543cffcc7651937b3f0e59103148ee0edcaaab7e8f4b14100004196d5f3fffae4b6610e0001003991dffdf2b6510d0000"),
    "1": bytes.fromhex("fffffffffffffffff9c08776fffffffffffffffff9bf8674a7a7a7a7c8edfffff9bf8573111212136bcefffff9bf85730303030362cbfffff9bf85730101000060cafffff9bf86740101000060cafffff9bf85740101000060cafffff9bf84730101000060cafffff9be84720101000060cafffff9bf84730000000060cafffff9bf85730000000060cafffff9bf84730000000060cafffff9bf85730101000060cafffff9bf85730101000060cafffff9bf85730101000060cafffff9bf8574"),
    "2": bytes.fromhex("0f4b95ceeefdfadead5a230197b4d7edf8fefdf2e0c17734d6e9f1cdb7abb2d4f5fdc386a2bdc26a361c2d82daf8efdf17252c13080407499debfcf9010507020100004ca9edf7ef0101010101051672d2f6dfbe0001010004174faefdfab36d010100001f59caf3f7da7210010107206ec3f2f1cc6b2a00010b2771c0fbf3bd731c0300072b6bddfbf3cd680a0302012f87e3f9f6d15d280e0b0a09aed5fcfefbebbbaaa4a4a3a2f9fcfffffffffffefefffefdfffffffffffffffffffffefe"),
    "3": bytes.fromhex("fffffffffffffffffffffffffffffffffffffffffffffdfba7a7a7a6a6b0daf2ffffdcb8111211101637a5e0fcf09944030303032d71dbfbea99470a010104136ccbf4dfa644160001000e44a7fcfedba044170000001a81cdfffff7dd9b4d0f00001a82cdfefefefaf0ac6a00000a314d626ca8e6fadfbe0000000000030d5fbcf1f7f01b161008040307489ceafaf6b8996c371c152f86ddf8e7ceeee1ceb7aba8b3d5f6fbb46cc6d7eaf7fdfefaedd8b567216794c8eaf9fcf3d0983f1500"),
    "4": bytes.fromhex("030303030c38e8fdbe54010403020202279ef5ee812102040202011762e8fcb44101020303020545b4fdee591101020201002286f3f4952703010202010465cef6ce3d1b150f05010133a9f5de7b0b57745825010b89dff3b01302beffc557004dcafac5590301bfffc55700baeeffe6bb9f9fe7ffe9bf9ef9fdfffffffffefffffefefee2e3e3e3e3e3e4f8fef9ede33f3d3c3b3b3c3ecfffd5843c0e0d0d0c0c0c0dc2ffc9620c01010101010000bffec5570001010101010000befec45600"),
    "5": bytes.fromhex("0084e4ffffffffffffe68601008cecffffffffffffe586000096f6f8cbb2a7a6a7955700009efeea712e1110110f090003a0ffe755190303030302010da4ffe7541b0500000000001daafff09573645b441e060030b1fffffffffef3bf631f003db6fffffffffffdf6dc80011845606060617db4f4f9ad350000000000021d60e8ffc25d0e14130904030930e1ffc666618d823e19173f8defffb73fbdd7d7baaaa9badafae18915a6c8e5f5fdfff9ebd09245003177b9e4fafeefca822c0000"),
    "6": bytes.fromhex("04020f3693d0f2fcf1cd8633022060b3d7edfafefaeca4380a5db8fcf2ceb3a9b1c48e2528aafaf6c76e2f182a5544007ecefcdf42150704060c0a00bae5e8ab1d02030601000001e3f4dc96515662655a3b1a01fafddfadc0e8fffdf0a9550efefffaf3f6fcfffffdf3b860f2fafded986f667fd5f4e5b9d9f1f5cd411007269ee2f9efaee1ebb12306041778d3fcf85ac1fbe266281c46c0efeed21d88dcf7cab1abbcecfaca7400418ccceaf9fef9e8c57e2700002979c9effcf1c2672100"),
    "7": bytes.fromhex("fffefefffffffffffffffffffefefffffffffffefffffefefefeeecbaca6a8b6f4fef2deffffd07320101946e3feda9cffffcc6811022573ebffbc4c6b6a5227060040b6f5f49e170c0a0601000c61e7fcd5750000010100002888ffffa3430001010101005dbcfffe73140002010101048ae8f9d45104000201010627affef098340000010101106acdfee5561800000201001ab4edf8cf2504000101000e3ed8fade911500000000002576ebfebf4c0b00000000003eb0f4fea61403000101"),
    "8": bytes.fromhex("020b419cdcf6fcf1cc7b3100045dabdaf2fcfefaeccd8f4326a1f2fad9baaebcebfbd99a5dc3ffef8b3e2244bfeff7ea68c6ffe13009051779d3fdf83ab4fee7591805219ce2e9c41388e0f3ac78647ad3e7b9660b5eb9fef4eff0f5fee1860b4bb0f4f5b59293b9f4fab74daadfe8b24c31324eb0e8dface9f7d681130000137fd6f7e9f7fcd57d1a05051a7ed4fcf7d6f0f3ca52212255cdf4efd575cafbf0c2aeaec3f1fbc972277cc2e4f7fdfdf6e3c17a24001d5fb8e9faf9e7b65d1c00"),
    "9": bytes.fromhex("012165bff0fbefc97a2c03022a7fc5e7f9fef9ebcd8f440178ccfbedbdaeb4cdf7de8b20d7f0f1c44822306ce3fcc360f8fcd67f18060725b8eee0acf1fae4a227071144d2f7f2dbbae5f5d68066709aeffefbf55fb8f2fdfffffcf6f3fbfefd0e55a8eefcfee7beb0e1fdfa001a3a5a6663565199ddf4e2000000010703021dace9e5b9000a0c0603071441dcfbce7e00445428162d6ec8f6f8a7241f8cc3b0a9b3cef3fcb65a0831a1ecfafefbeed7b25f1e012e84cdf3fdf4d295350e0101"),
}

_DIGIT_LABELS = tuple("0123456789")


def _build_template_matrix() -> np.ndarray:
    rows = []
    for d in _DIGIT_LABELS:
        arr = np.frombuffer(_RAW_TEMPLATES_HEX[d], dtype=np.uint8).astype(np.float32) / 255.0
        arr = arr - float(arr.mean())
        norm = float(np.linalg.norm(arr))
        rows.append(arr / max(1e-6, norm))
    return np.stack(rows, axis=0)  # (10, 192)


_TMPL_MATRIX = _build_template_matrix()


def extract_hud_digit_map(img: Image.Image) -> tuple[Optional[np.ndarray], str]:
    """Extract a normalized [0, 1] foreground map for white, red, or yellow HUD digits.

    For red/yellow speed limits, suppresses the neutral grey speedometer bezel
    and dark colored shadow/halo so thin digits (e.g. '1' in '125') stay crisp.
    Returns ``(norm_map_or_None, color_mode)``.
    """
    if img is None or img.width < 4 or img.height < 6:
        return None, "white"
    arr = np.asarray(img.convert("RGB"), dtype=np.float32)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    v = np.maximum(np.maximum(r, g), b)
    sat_red = r - 0.5 * (g + b)
    sat_yel = np.minimum(r, g) - b

    bg_v = float(np.percentile(v, 25))
    white_ink_cnt = int(((v >= bg_v + 55.0) & (np.abs(sat_red) < 25.0) & (np.abs(sat_yel) < 25.0)).sum())

    if float(np.percentile(sat_red, 95)) > 40.0:
        red_ink_cnt = int(((sat_red >= 35.0) & (r >= 130.0)).sum())
        if white_ink_cnt < max(12, int(red_ink_cnt * 1.5)):
            bg_r = float(np.percentile(r, 25))
            sig = np.where(sat_red >= 18.0, np.clip(r - bg_r, 0.0, None), 0.0)
            hi = float(sig.max())
            if hi < 35.0:
                return None, "red"
            return np.clip((sig - 0.35 * hi) / max(1.0, 0.65 * hi), 0.0, 1.0), "red"

    if float(np.percentile(sat_yel, 95)) > 40.0:
        yel_ink_cnt = int(((sat_yel >= 35.0) & (v >= 130.0)).sum())
        if white_ink_cnt < max(12, int(yel_ink_cnt * 1.5)):
            sig = np.where(sat_yel >= 18.0, np.clip(v - bg_v, 0.0, None), 0.0)
            hi = float(sig.max())
            if hi < 35.0:
                return None, "yellow"
            return np.clip((sig - 0.30 * hi) / max(1.0, 0.70 * hi), 0.0, 1.0), "yellow"

    bg = bg_v
    hi = float(v.max())
    if hi - bg < 30.0:
        return None, "white"
    return np.clip((v - bg) / max(1.0, hi - bg), 0.0, 1.0), "white"


def _norm_to_patch(band: np.ndarray, sx0: int, sx1: int, gh: int) -> Optional[np.ndarray]:
    """Crop a horizontal slice vertically and resize to (TMPL_W, TMPL_H)."""
    if sx1 - sx0 < 2:
        return None
    sub = band[:, sx0:sx1]
    sub_ys = np.where(sub.max(axis=1) >= 0.30)[0]
    if len(sub_ys) < 4:
        return None
    sy0, sy1 = int(sub_ys[0]), int(sub_ys[-1]) + 1
    if (sy1 - sy0) < gh * 0.65:
        return None
    pil_g = Image.fromarray(
        np.clip(sub[sy0:sy1, :] * 255.0, 0, 255).astype(np.uint8), mode="L"
    )
    resized = pil_g.resize((TMPL_W, TMPL_H), Image.Resampling.BILINEAR)
    return np.asarray(resized, dtype=np.float32) / 255.0


def _score_patch(patch: np.ndarray) -> tuple[int, float, float]:
    """Return ``(best_digit_idx, best_ncc, margin_over_second)``."""
    vec = patch.ravel()
    vec = vec - float(vec.mean())
    vn = float(np.linalg.norm(vec))
    if vn < 1e-5:
        return -1, 0.0, 0.0
    scores = _TMPL_MATRIX @ (vec / vn)
    order = np.argsort(scores)[::-1]
    best_i = int(order[0])
    second_i = int(order[1])
    best_sc = float(scores[best_i])
    margin = best_sc - float(scores[second_i])
    return best_i, best_sc, margin


def _best_two_split(
    band: np.ndarray, sx0: int, sx1: int, gh: int, min_score_req: float, min_margin_req: float
) -> Optional[list[tuple[int, float]]]:
    """Try splitting a touching 2-digit blob (e.g. '15', '17', '41') at internal valleys."""
    sw = sx1 - sx0
    if sw < 9:
        return None
    best_pair: Optional[tuple[float, list[tuple[int, float]]]] = None
    # Search split positions allowing a narrow '1' (width >= 3px) on either left or right
    for cut_off in range(3, sw - 2):
        left_p = _norm_to_patch(band, sx0, sx0 + cut_off, gh)
        right_p = _norm_to_patch(band, sx0 + cut_off, sx1, gh)
        if left_p is None or right_p is None:
            continue
        li, lsc, lmar = _score_patch(left_p)
        ri, rsc, rmar = _score_patch(right_p)
        if li < 0 or ri < 0:
            continue
        if lsc < min_score_req or rsc < min_score_req:
            continue
        if lmar < min_margin_req or rmar < min_margin_req:
            continue
        score_min = min(lsc, rsc)
        if best_pair is None or score_min > best_pair[0]:
            best_pair = (score_min, [(li, lsc), (ri, rsc)])
    return best_pair[1] if best_pair is not None else None


def segment_hud_digits(norm: Optional[np.ndarray]) -> list[tuple[int, int, np.ndarray]]:
    """Segment horizontal digit glyphs from a normalized foreground map.

    Splits wide touching-digit blobs at vertical-projection valleys and rejects
    short border/bezel artifacts.  Returns ``[(x0, x1, patch_12x16), ...]``.
    """
    if norm is None:
        return []
    h, w = norm.shape
    ys = np.where(norm.max(axis=1) >= 0.35)[0]
    if len(ys) < 4:
        return []
    y0, y1 = int(ys[0]), int(ys[-1]) + 1
    band = norm[y0:y1, :]
    gh = y1 - y0
    col_max = band.max(axis=0)

    spans: list[tuple[int, int]] = []
    in_run = False
    x0 = 0
    for x in range(w):
        if col_max[x] >= 0.35:
            if not in_run:
                in_run = True
                x0 = x
        else:
            if in_run:
                if x - x0 >= 2:
                    spans.append((x0, x))
                in_run = False
    if in_run and w - x0 >= 2:
        spans.append((x0, w))

    # Split wide merged digit blobs (e.g. tight kerning in '41' or '125')
    refined: list[tuple[int, int]] = []
    search_r = max(3, int(round(gh * 0.25)))
    min_part_w = max(2, int(round(gh * 0.15)))
    for sx0, sx1 in spans:
        sw = sx1 - sx0
        if sw > gh * 1.05 and sw >= 10:
            n_parts = max(2, int(round(sw / (gh * 0.68))))
            col_sum = band[:, sx0:sx1].sum(axis=0)
            cuts = [sx0]
            for k in range(1, n_parts):
                est = int(round(sw * k / n_parts))
                lo = max(cuts[-1] - sx0 + min_part_w, est - search_r)
                hi = min(sw - min_part_w, est + search_r)
                if lo <= hi:
                    best = lo + int(np.argmin(col_sum[lo : hi + 1]))
                    cuts.append(sx0 + best)
            cuts.append(sx1)
            for a, b in zip(cuts[:-1], cuts[1:]):
                if b - a >= 2:
                    refined.append((a, b))
        else:
            refined.append((sx0, sx1))

    patches: list[tuple[int, int, np.ndarray]] = []
    for sx0, sx1 in refined:
        arr = _norm_to_patch(band, sx0, sx1, gh)
        if arr is not None:
            patches.append((sx0, sx1, arr))
    return patches


def match_speed_digits(
    img: Image.Image,
    min_val: int = 0,
    max_val: int = 250,
    multiples_of_5: bool = False,
) -> tuple[Optional[int], str, float]:
    """Match 1-3 HUD digits using zero-mean NCC against British Railway font templates.

    Returns ``(parsed_int_or_None, digit_str, min_ncc_score)``.
    Returns ``(None, "", 0.0)`` whenever confidence or margin is insufficient so
    the caller can fall back to Tesseract OCR.
    """
    norm, color_mode = extract_hud_digit_map(img)
    patches = segment_hud_digits(norm)
    if not patches or len(patches) > 3 or norm is None:
        return None, "", 0.0

    ys = np.where(norm.max(axis=1) >= 0.35)[0]
    y0, y1 = int(ys[0]), int(ys[-1]) + 1
    band = norm[y0:y1, :]
    gh = y1 - y0

    # Smaller colored speed-limit glyphs (~8px) have slightly softer correlation
    # than 12px white speedometer glyphs, so require strong margin over runner-up.
    is_colored = color_mode in ("red", "yellow")
    min_score_req = 0.52 if is_colored else 0.74
    min_margin_req = 0.08 if is_colored else 0.06

    digits: list[str] = []
    min_ncc = 1.0
    for sx0, sx1, patch in patches:
        best_i, best_sc, margin = _score_patch(patch)
        if best_i >= 0 and best_sc >= min_score_req and margin >= min_margin_req:
            digits.append(_DIGIT_LABELS[best_i])
            if best_sc < min_ncc:
                min_ncc = best_sc
            continue

        # Adaptive split fallback for narrow+normal touching digit pairs (e.g. '15' -> w=14, gh=14)
        sw = sx1 - sx0
        if sw >= max(9, int(gh * 0.75)):
            pair = _best_two_split(band, sx0, sx1, gh, min_score_req, min_margin_req)
            if pair is not None:
                for pi, psc in pair:
                    digits.append(_DIGIT_LABELS[pi])
                    if psc < min_ncc:
                        min_ncc = psc
                continue

        return None, "", 0.0

    if not digits or len(digits) > 3:
        return None, "", 0.0
    raw = "".join(digits)
    val = int(raw)
    if not (min_val <= val <= max_val):
        return None, "", 0.0
    if multiples_of_5 and (val % 5 != 0):
        return None, "", 0.0
    return val, raw, min_ncc
