"""Interactive GUI and headless geometry/preview helpers for BRautodrive region profiles."""

from __future__ import annotations

import copy
from dataclasses import dataclass
import os
import queue
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Callable, Optional

from PIL import Image, ImageTk

from .capture import FrameCapturer, create_capturer
from .config import MAX_LIMIT, MIN_LIMIT
from .ocr import (
    classify_remind_ui,
    count_dots,
    has_color,
    has_shunt_signal,
    has_stop_mark,
    ocr_dist_variants,
    ocr_img,
    ocr_speed_digits,
    parse_arrsta_dist,
    parse_signal_distance,
    read_throttle_bar_state,
    read_two_handle_brake_state,
    read_two_handle_power_bar,
)
from .platform_win import configure_tesseract, setup_windows_environment
from .profiles import (
    RegionProfile,
    delete_region_profile,
    load_region_profiles,
    regions_json_path,
    slugify_profile_name,
    upsert_region_profile,
)

UI_FONT = "Microsoft JhengHei" if sys.platform == "win32" else "Noto Sans CJK TC"
MONO_FONT = "Consolas" if sys.platform == "win32" else "DejaVu Sans Mono"

BG_DARK = "#141820"
BG_CARD = "#1e2430"
BG_CTRL = "#273042"
BG_BTN = "#334155"
FG_MAIN = "#f1f5f9"
FG_MUTED = "#94a3b8"


@dataclass(frozen=True)
class RegionSpec:
    key: str
    label: str
    color: str
    required: bool = True
    preview_mode: str = "ocr_text"


REGION_SPECS: tuple[RegionSpec, ...] = (
    RegionSpec("depart", "Depart / Pass 標頭", "#38bdf8", True, "ocr_text"),
    RegionSpec("expt_depart", "預計出發 (Expt.)", "#60a5fa", True, "ocr_text"),
    RegionSpec("target_hm", "表定出發 (Target)", "#818cf8", True, "ocr_text"),
    RegionSpec("current_hms", "遊戲時間 (Clock)", "#a78bfa", True, "ocr_clock"),
    RegionSpec("remindUI", "提示橫幅 (AWS/門)", "#f472b6", True, "ocr_remind"),
    RegionSpec("now_speed", "目前速度 (Now Speed)", "#34d399", True, "ocr_speed"),
    RegionSpec("speed_limit", "速限 (Speed Limit)", "#facc15", True, "ocr_limit"),
    RegionSpec("arrsta", "下站距離 (Next Stop)", "#fb923c", True, "ocr_arrsta"),
    RegionSpec("signal", "號誌/停車標 (Signal)", "#f87171", True, "signal"),
    RegionSpec("distance", "號誌距離 (Distance)", "#fbbf24", True, "ocr_dist"),
    RegionSpec("throttle_gauge", "單手柄油門條 (Throttle, 選填)", "#c084fc", False, "throttle"),
    RegionSpec("brake_gauge", "雙手柄煞車條 (Brake, 選填)", "#e879f9", False, "two_handle_brake"),
    RegionSpec("power_gauge", "雙手柄動力條 (Power, 選填)", "#2dd4bf", False, "two_handle_power"),
    RegionSpec("goa4_summary", "GoA4 結算視窗區 (Summary, 選填)", "#22d3ee", False, "goa4_panel"),
    RegionSpec("goa4_start_btn", "GoA4 開始按鈕區 (Start Btn, 選填)", "#4ade80", False, "goa4_panel"),
    RegionSpec("goa4_sidebar_header", "GoA4 側欄標題區 (Sidebar Hdr, 選填)", "#fb7185", False, "goa4_panel"),
    RegionSpec("goa4_origin", "GoA4 起點車站區 (Origin, 選填)", "#fda4af", False, "goa4_panel"),
    RegionSpec("goa4_route_cards", "GoA4 路線卡片區 (Route Cards, 選填)", "#f59e0b", False, "goa4_panel"),
    RegionSpec("consist_stats", "列車編組資訊區 (Consist Stats, 選填)", "#a3e635", False, "goa4_panel"),
)

REGION_SPEC_MAP: dict[str, RegionSpec] = {spec.key: spec for spec in REGION_SPECS}
REQUIRED_REGION_KEYS: tuple[str, ...] = tuple(spec.key for spec in REGION_SPECS if spec.required)

HANDLE_NAMES: tuple[str, ...] = ("nw", "n", "ne", "e", "se", "s", "sw", "w")
HANDLE_CURSORS: dict[str, str] = {
    "nw": "top_left_corner",
    "ne": "top_right_corner",
    "sw": "bottom_left_corner",
    "se": "bottom_right_corner",
    "n": "sb_v_double_arrow",
    "s": "sb_v_double_arrow",
    "w": "sb_h_double_arrow",
    "e": "sb_h_double_arrow",
}


class CanvasViewport:
    """Pure coordinate transform between image space and canvas space."""

    MIN_ZOOM = 0.1
    MAX_ZOOM = 16.0

    def __init__(self, image_w: int = 1920, image_h: int = 1080):
        self.image_w = max(1, int(image_w))
        self.image_h = max(1, int(image_h))
        self.zoom: float = 1.0
        self.pan_x: float = 0.0
        self.pan_y: float = 0.0

    def set_image_size(self, w: int, h: int) -> None:
        self.image_w = max(1, int(w))
        self.image_h = max(1, int(h))

    def image_to_canvas(self, ix: float, iy: float) -> tuple[float, float]:
        return ix * self.zoom + self.pan_x, iy * self.zoom + self.pan_y

    def canvas_to_image(self, cx: float, cy: float) -> tuple[float, float]:
        return (cx - self.pan_x) / self.zoom, (cy - self.pan_y) / self.zoom

    def fit_to_canvas(self, canvas_w: int, canvas_h: int, margin: int = 16) -> None:
        cw = max(1, int(canvas_w))
        ch = max(1, int(canvas_h))
        avail_w = max(1, cw - 2 * margin)
        avail_h = max(1, ch - 2 * margin)
        scale = min(avail_w / self.image_w, avail_h / self.image_h)
        self.zoom = max(self.MIN_ZOOM, min(self.MAX_ZOOM, scale))
        self.pan_x = (cw - self.image_w * self.zoom) / 2.0
        self.pan_y = (ch - self.image_h * self.zoom) / 2.0

    def zoom_at(self, cx: float, cy: float, factor: float) -> None:
        ix, iy = self.canvas_to_image(cx, cy)
        new_zoom = max(self.MIN_ZOOM, min(self.MAX_ZOOM, self.zoom * factor))
        self.zoom = new_zoom
        self.pan_x = cx - ix * self.zoom
        self.pan_y = cy - iy * self.zoom

    def set_zoom_centered(self, canvas_w: int, canvas_h: int, new_zoom: float) -> None:
        cx, cy = canvas_w / 2.0, canvas_h / 2.0
        ix, iy = self.canvas_to_image(cx, cy)
        self.zoom = max(self.MIN_ZOOM, min(self.MAX_ZOOM, new_zoom))
        self.pan_x = cx - ix * self.zoom
        self.pan_y = cy - iy * self.zoom

    def center_on_box(self, box: dict[str, int], canvas_w: int, canvas_h: int) -> None:
        bx = box["left"] + box["width"] / 2.0
        by = box["top"] + box["height"] / 2.0
        self.pan_x = canvas_w / 2.0 - bx * self.zoom
        self.pan_y = canvas_h / 2.0 - by * self.zoom


def normalize_box(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    img_w: Optional[int] = None,
    img_h: Optional[int] = None,
    min_size: int = 2,
) -> Optional[dict[str, int]]:
    """Normalize arbitrary (x1, y1, x2, y2) into a clamped {left, top, width, height} dict."""
    lx, rx = int(round(min(x1, x2))), int(round(max(x1, x2)))
    ty, by = int(round(min(y1, y2))), int(round(max(y1, y2)))
    if img_w is not None and (rx <= 0 or lx >= img_w):
        return None
    if img_h is not None and (by <= 0 or ty >= img_h):
        return None
    lx = max(0, lx)
    ty = max(0, ty)
    if img_w is not None:
        lx = min(lx, max(0, img_w - min_size))
        rx = min(rx, img_w)
    if img_h is not None:
        ty = min(ty, max(0, img_h - min_size))
        by = min(by, img_h)
    w = rx - lx
    h = by - ty
    if w < min_size or h < min_size:
        return None
    return {"left": lx, "top": ty, "width": w, "height": h}


def scale_regions_to_size(
    regions: dict[str, dict[str, int]],
    src_size: tuple[int, int],
    dst_size: tuple[int, int],
) -> dict[str, dict[str, int]]:
    """Proportionally rescale all region boxes from src_size to dst_size."""
    sw, sh = max(1, int(src_size[0])), max(1, int(src_size[1]))
    dw, dh = max(2, int(dst_size[0])), max(2, int(dst_size[1]))
    sx = dw / sw
    sy = dh / sh
    out: dict[str, dict[str, int]] = {}
    for key, box in regions.items():
        x1 = int(round(box["left"] * sx))
        y1 = int(round(box["top"] * sy))
        x2 = int(round((box["left"] + box["width"]) * sx))
        y2 = int(round((box["top"] + box["height"]) * sy))
        x1 = max(0, min(dw - 2, x1))
        y1 = max(0, min(dh - 2, y1))
        x2 = max(x1 + 2, min(dw, x2))
        y2 = max(y1 + 2, min(dh, y2))
        out[key] = {"left": x1, "top": y1, "width": x2 - x1, "height": y2 - y1}
    return out


def validate_profile_regions(regions: dict[str, dict[str, int]]) -> list[str]:
    """Return list of missing or invalid required region keys."""
    missing: list[str] = []
    for key in REQUIRED_REGION_KEYS:
        box = regions.get(key)
        if not box or int(box.get("width", 0)) < 2 or int(box.get("height", 0)) < 2:
            missing.append(key)
    return missing


def handle_positions(x1: float, y1: float, x2: float, y2: float) -> dict[str, tuple[float, float]]:
    xm = (x1 + x2) / 2.0
    ym = (y1 + y2) / 2.0
    return {
        "nw": (x1, y1),
        "n": (xm, y1),
        "ne": (x2, y1),
        "e": (x2, ym),
        "se": (x2, y2),
        "s": (xm, y2),
        "sw": (x1, y2),
        "w": (x1, ym),
    }


def hit_test_box(
    cx: float,
    cy: float,
    boxes_canvas: dict[str, tuple[float, float, float, float]],
    selected_key: Optional[str] = None,
    handle_px: float = 7.0,
) -> tuple[str, Optional[str], Optional[str]]:
    """Determine interaction target at canvas coordinates (cx, cy).

    Returns (action, key, handle) where action is 'resize', 'move', or 'draw'.
    """
    if selected_key and selected_key in boxes_canvas:
        x1, y1, x2, y2 = boxes_canvas[selected_key]
        bw = max(0.0, x2 - x1)
        bh = max(0.0, y2 - y1)
        inside_box = x1 < cx < x2 and y1 < cy < y2
        # For small boxes at low zoom, shrink the interior handle hit radius so the
        # center remains draggable for moving while exterior grabs still resize easily.
        eff_px = min(handle_px, max(2.0, min(bw, bh) * 0.25)) if inside_box else handle_px
        positions = handle_positions(x1, y1, x2, y2)
        # Check corners first, then edge midpoints (skip cramped edge handles inside tiny boxes)
        for hname in ("nw", "ne", "sw", "se", "n", "s", "e", "w"):
            if inside_box and hname in ("n", "s") and bh < handle_px * 2.5:
                continue
            if inside_box and hname in ("e", "w") and bw < handle_px * 2.5:
                continue
            hx, hy = positions[hname]
            if abs(cx - hx) <= eff_px and abs(cy - hy) <= eff_px:
                return "resize", selected_key, hname

    # Check interior hits; prefer selected_key, then smallest area box
    hits: list[tuple[float, str]] = []
    for key, (x1, y1, x2, y2) in boxes_canvas.items():
        if x1 <= cx <= x2 and y1 <= cy <= y2:
            if key == selected_key:
                return "move", key, None
            area = max(1.0, (x2 - x1) * (y2 - y1))
            hits.append((area, key))

    if hits:
        hits.sort(key=lambda item: item[0])
        return "move", hits[0][1], None

    return "draw", None, None


def apply_resize(
    orig_box: dict[str, int],
    handle: str,
    dx_img: float,
    dy_img: float,
    img_w: Optional[int] = None,
    img_h: Optional[int] = None,
    min_size: int = 2,
) -> dict[str, int]:
    """Apply a handle resize delta in image pixels to a box."""
    x1 = int(orig_box["left"])
    y1 = int(orig_box["top"])
    x2 = x1 + int(orig_box["width"])
    y2 = y1 + int(orig_box["height"])
    dx = int(round(dx_img))
    dy = int(round(dy_img))

    if "w" in handle:
        x1 = min(x2 - min_size, max(0, x1 + dx))
    if "e" in handle:
        nx2 = x2 + dx
        if img_w is not None:
            nx2 = min(img_w, nx2)
        x2 = max(x1 + min_size, nx2)
    if "n" in handle:
        y1 = min(y2 - min_size, max(0, y1 + dy))
    if "s" in handle:
        ny2 = y2 + dy
        if img_h is not None:
            ny2 = min(img_h, ny2)
        y2 = max(y1 + min_size, ny2)

    return {"left": x1, "top": y1, "width": x2 - x1, "height": y2 - y1}


def apply_move(
    orig_box: dict[str, int],
    dx_img: float,
    dy_img: float,
    img_w: Optional[int] = None,
    img_h: Optional[int] = None,
) -> dict[str, int]:
    """Translate a box by (dx_img, dy_img) while keeping it within image bounds."""
    w = int(orig_box["width"])
    h = int(orig_box["height"])
    nx = max(0, int(round(orig_box["left"] + dx_img)))
    ny = max(0, int(round(orig_box["top"] + dy_img)))
    if img_w is not None:
        nx = min(nx, max(0, img_w - w))
    if img_h is not None:
        ny = min(ny, max(0, img_h - h))
    return {"left": nx, "top": ny, "width": w, "height": h}


def evaluate_region_preview(key: str, crop_img: Image.Image, profile: RegionProfile) -> str:
    """Run the corresponding OCR / signal / throttle detector on a cropped region image."""
    if crop_img is None or crop_img.width < 2 or crop_img.height < 2:
        return "裁切區域過小"

    spec = REGION_SPEC_MAP.get(key)
    mode = spec.preview_mode if spec else "ocr_text"
    okw = {
        "scale": profile.ocr_scale,
        "border": profile.ocr_border,
        "median_filter": profile.ocr_median_filter,
    }
    inv_txt = profile.ocr_border > 0

    try:
        if mode == "signal":
            dots = count_dots(crop_img, min_area=profile.min_dot_area)
            shunt_sig = has_shunt_signal(crop_img, dots=dots, min_area=profile.min_dot_area)
            stop_mark = False if shunt_sig else has_stop_mark(
                crop_img,
                dots=dots,
                min_area=profile.min_dot_area,
                shunt_sig=shunt_sig,
            )
            shunt_txt = " | Shunt: True" if shunt_sig else ""
            return f"Dots Y:{dots[0]} R:{dots[1]} L:{dots[2]} G:{dots[3]} | StopMark: {stop_mark}{shunt_txt}"

        if mode == "throttle":
            pos, in_eb = read_throttle_bar_state(crop_img)
            if pos is None:
                return "Throttle: 未偵測到紅色油門條"
            eb_tag = " [EB]" if in_eb else ""
            return f"Throttle: {pos:+.2f} ({pos * 100:+.0f}%){eb_tag}"

        if mode == "two_handle_brake":
            pos, in_eb = read_two_handle_brake_state(crop_img)
            if pos is None:
                return "Brake: 未偵測到紅色煞車條"
            eb_tag = " [EB]" if in_eb else ""
            return f"Brake: {pos * 100:.0f}% ({pos:.2f}){eb_tag}"

        if mode == "two_handle_power":
            pos = read_two_handle_power_bar(crop_img)
            if pos is None:
                return "Power: 未偵測到動力條"
            return f"Power: {pos * 100:.0f}% ({pos:.2f})"

        if mode == "ocr_speed":
            val, raw = ocr_speed_digits(
                crop_img,
                inv=inv_txt,
                min_val=0,
                max_val=MAX_LIMIT,
                multiples_of_5=False,
                **okw,
            )
            return f"Speed: {val if val is not None else '--'}  (raw={raw!r})"

        if mode == "ocr_limit":
            val, raw = ocr_speed_digits(
                crop_img,
                inv=inv_txt,
                min_val=MIN_LIMIT,
                max_val=MAX_LIMIT,
                multiples_of_5=True,
                **okw,
            )
            is_yel = has_color(crop_img, "yellow")
            return f"Limit: {val if val is not None else '--'}  Yellow:{is_yel}  (raw={raw!r})"

        if mode == "ocr_dist":
            raw = ocr_dist_variants(
                crop_img,
                validator=lambda t: parse_signal_distance(t, allow_plain_meters=True)[0] is not None,
                whitelist="0123456789.inmlesydftcCoOYDMILES",
            )
            mi, unit, meters = parse_signal_distance(raw, allow_plain_meters=True)
            parsed = f"{meters:g} m" if unit == "m" and meters is not None else (f"{mi:g} mi" if mi is not None else "--")
            return f"Dist: {parsed}  (raw={raw!r})"

        if mode == "ocr_arrsta":
            raw = ocr_dist_variants(crop_img)
            arr_mi, lbl = parse_arrsta_dist(raw.lower())
            parsed = lbl or (f"{arr_mi:g} mi" if arr_mi is not None else "--")
            return f"NextStop: {parsed}  (raw={raw!r})"

        if mode == "ocr_remind":
            raw = ocr_img(crop_img, psm=6, inv=True, **okw)
            if not raw:
                return "Remind: (空白)"
            flags = [k for k, v in classify_remind_ui(raw).items() if v]
            flag_txt = f"  [{', '.join(flags)}]" if flags else ""
            return f"Remind: {raw!r}{flag_txt}"

        if mode == "ocr_clock":
            raw = ocr_img(crop_img, "0123456789:", psm=7, inv=inv_txt, **okw)
            return f"Clock: {raw!r}" if raw else "Clock: (空白)"

        if mode == "goa4_panel":
            raw = ocr_img(crop_img, psm=6, inv=True, scale=2, border=8, median_filter=False)
            snippet = " ".join(raw.split())[:120]
            return f"Panel: {snippet!r}" if snippet else "Panel: (空白)"

        raw = ocr_img(crop_img, psm=7, inv=inv_txt, **okw)
        return f"OCR: {raw!r}" if raw else "OCR: (空白)"
    except Exception as exc:
        return f"OCR 錯誤: {exc}"


class RegionEditorWindow:
    """Interactive region calibration GUI (works as tk.Toplevel or standalone tk.Tk)."""

    def __init__(
        self,
        master: tk.Misc,
        frame_provider: Optional[Callable[[], Optional[Image.Image]]] = None,
        initial_profile_name: Optional[str] = None,
        initial_image: Optional[Image.Image] = None,
        on_saved: Optional[Callable[[dict[str, RegionProfile], str], None]] = None,
        profiles_path: Optional[str] = None,
        standalone: bool = False,
    ):
        self.master = master
        self.is_standalone = bool(standalone)
        self.win = master if self.is_standalone else tk.Toplevel(master)
        self.win.title("BRautodrive — 畫面區域編輯器 (Region Editor)")
        self.win.geometry("1280x800")
        self.win.minsize(960, 640)
        self.win.configure(bg=BG_DARK)
        if not self.is_standalone:
            self.win.transient(master)

        self.frame_provider = frame_provider
        self.on_saved = on_saved
        self.profiles_path = profiles_path
        self._own_capturer: Optional[FrameCapturer] = None

        self.profiles, self.default_profile_name = load_region_profiles(profiles_path)
        start_name = initial_profile_name if initial_profile_name in self.profiles else self.default_profile_name
        self.current_profile_name = start_name
        self.working_profile: RegionProfile = copy.deepcopy(self.profiles[start_name])
        self.selected_key: str = REGION_SPECS[0].key
        self.dirty: bool = False

        self.image: Optional[Image.Image] = initial_image.copy() if initial_image is not None else None
        self.viewport = CanvasViewport(*self.working_profile.reference_size)
        if self.image is not None:
            self.viewport.set_image_size(self.image.width, self.image.height)

        self._photo: Optional[ImageTk.PhotoImage] = None
        self._crop_photo: Optional[ImageTk.PhotoImage] = None
        self._canvas_boxes: dict[str, tuple[float, float, float, float]] = {}

        # Drag state
        self._drag_mode: Optional[str] = None  # "draw" | "move" | "resize" | "pan"
        self._drag_key: Optional[str] = None
        self._drag_handle: Optional[str] = None
        self._drag_start_canvas: tuple[float, float] = (0.0, 0.0)
        self._drag_start_img: tuple[float, float] = (0.0, 0.0)
        self._drag_orig_box: Optional[dict[str, int]] = None
        self._drag_orig_pan: tuple[float, float] = (0.0, 0.0)
        self._drag_pre_snapshot: Optional[dict[str, dict[str, int]]] = None
        self._drag_pre_dirty: bool = False
        self._drag_changed: bool = False
        self._space_held: bool = False
        self._syncing_spinboxes: bool = False
        self._loading_profile: bool = False
        self._needs_fit: bool = True
        self._undo_stack: list[dict[str, object]] = []
        self._redo_stack: list[dict[str, object]] = []
        self._ocr_seq: int = 0
        self._ocr_after_id: Optional[str] = None
        self._fit_after_id: Optional[str] = None
        self._ui_queue: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()
        self._ui_poll_after_id: Optional[str] = None
        self._ocr_lock = threading.Lock()
        self._capturer_lock = threading.Lock()
        self._ocr_pending: Optional[tuple[int, str, Image.Image, RegionProfile]] = None
        self._ocr_worker_running: bool = False
        self._grab_in_progress: bool = False
        self._closed: bool = False

        self._build_ui()
        self._load_profile_into_ui(self.working_profile)
        self._bind_events()
        self._poll_ui_queue()

        if self.image is None and self.frame_provider is not None:
            snap = self.frame_provider()
            if snap is not None:
                self.set_image(snap)
        elif self.image is not None:
            self._needs_fit = True
            self._fit_after_id = self.win.after(50, self._fit_if_needed)

        self.win.protocol("WM_DELETE_WINDOW", self._on_close)

    def _enqueue_ui(self, fn: Callable[[], None]) -> None:
        if not self._closed:
            self._ui_queue.put(fn)

    def _poll_ui_queue(self) -> None:
        self._ui_poll_after_id = None
        if self._closed:
            return
        try:
            if not self.win.winfo_exists():
                return
        except tk.TclError:
            return
        for _ in range(32):
            try:
                fn = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            if self._closed:
                return
            try:
                fn()
            except tk.TclError:
                return
        if not self._closed:
            try:
                self._ui_poll_after_id = self.win.after(20, self._poll_ui_queue)
            except tk.TclError:
                pass

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        self.win.columnconfigure(0, weight=1)
        self.win.rowconfigure(1, weight=1)

        # --- Top toolbar ---
        tb = tk.Frame(self.win, bg=BG_CARD, padx=10, pady=8)
        tb.grid(row=0, column=0, sticky="ew")

        tk.Label(tb, text="設定檔:", font=(UI_FONT, 9), bg=BG_CARD, fg=FG_MUTED).pack(side=tk.LEFT)
        self.profile_var = tk.StringVar(value=self.current_profile_name)
        self.profile_cb = ttk.Combobox(
            tb,
            textvariable=self.profile_var,
            values=list(self.profiles.keys()),
            state="readonly",
            width=18,
        )
        self.profile_cb.pack(side=tk.LEFT, padx=(4, 6))
        self.profile_cb.bind("<<ComboboxSelected>>", self._on_profile_selected)

        self._btn(tb, "+ 新增", self._new_profile, bg="#0284c7").pack(side=tk.LEFT, padx=2)
        self._btn(tb, "複製", self._clone_profile).pack(side=tk.LEFT, padx=2)
        self._btn(tb, "刪除", self._delete_profile, bg="#7f1d1d").pack(side=tk.LEFT, padx=(2, 8))

        ttk.Separator(tb, orient="vertical").pack(side=tk.LEFT, fill="y", padx=5)

        self._btn(tb, "抓取畫面", self._grab_frame, bg="#0d9488").pack(side=tk.LEFT, padx=2)
        self._btn(tb, "載入圖片", self._load_image_file).pack(side=tk.LEFT, padx=2)

        self.scale_btn = self._btn(tb, "依解析度縮放", self._scale_to_image, bg="#b45309")
        # Shown dynamically when image size != reference_size

        # Right side of toolbar: zoom & cursor readout
        self.coord_var = tk.StringVar(value="Cursor: --, --")
        tk.Label(tb, textvariable=self.coord_var, font=(MONO_FONT, 9), bg=BG_CARD, fg=FG_MUTED).pack(side=tk.RIGHT, padx=(8, 0))
        self.zoom_var = tk.StringVar(value="100%")
        tk.Label(tb, textvariable=self.zoom_var, font=(MONO_FONT, 9, "bold"), bg=BG_CARD, fg="#38bdf8", width=6).pack(side=tk.RIGHT, padx=4)
        self._btn(tb, "+", lambda: self._step_zoom(1.25), padx=6).pack(side=tk.RIGHT, padx=1)
        self._btn(tb, "適應", self._fit_view, padx=6).pack(side=tk.RIGHT, padx=1)
        self._btn(tb, "100%", self._reset_zoom, padx=6).pack(side=tk.RIGHT, padx=1)
        self._btn(tb, "-", lambda: self._step_zoom(0.8), padx=6).pack(side=tk.RIGHT, padx=1)

        # --- Main body: canvas (left) + sidebar (right) ---
        body = tk.Frame(self.win, bg=BG_DARK)
        body.grid(row=1, column=0, sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)

        canvas_wrap = tk.Frame(body, bg="#0b0e14", bd=0)
        canvas_wrap.grid(row=0, column=0, sticky="nsew", padx=(8, 4), pady=8)
        canvas_wrap.columnconfigure(0, weight=1)
        canvas_wrap.rowconfigure(0, weight=1)

        self.canvas = tk.Canvas(canvas_wrap, bg="#0b0e14", highlightthickness=0, cursor="crosshair")
        self.canvas.grid(row=0, column=0, sticky="nsew")

        # Hint bar below canvas
        hint = (
            "左鍵拖曳空白/Shift+拖曳: 繪製 | 拖曳框內: 移動 | 控點: 縮放 | Esc: 取消拖曳 | "
            "滾輪: 縮放 | 右/中/Space+拖曳: 平移 | 方向鍵: 微調 (Shift:5px, Ctrl:改大小) | Ctrl+Z/Y: 復原/重做 | Ctrl+S: 儲存"
        )
        tk.Label(canvas_wrap, text=hint, font=(UI_FONT, 8), bg=BG_DARK, fg=FG_MUTED, anchor="w").grid(
            row=1, column=0, sticky="ew", pady=(4, 0)
        )

        # --- Right sidebar (scrollable) ---
        side_outer = tk.Frame(body, bg=BG_CARD, width=355)
        side_outer.grid(row=0, column=1, sticky="ns", padx=(4, 8), pady=8)
        side_outer.grid_propagate(False)
        side_outer.rowconfigure(0, weight=1)
        side_outer.columnconfigure(0, weight=1)

        self._side_canvas = tk.Canvas(side_outer, bg=BG_CARD, highlightthickness=0, width=338)
        side_scroll = ttk.Scrollbar(side_outer, orient="vertical", command=self._side_canvas.yview)
        self._side_canvas.configure(yscrollcommand=side_scroll.set)
        self._side_canvas.grid(row=0, column=0, sticky="nsew")
        side_scroll.grid(row=0, column=1, sticky="ns")

        side = tk.Frame(self._side_canvas, bg=BG_CARD, padx=10, pady=8)
        side_win_id = self._side_canvas.create_window((0, 0), window=side, anchor="nw")
        side.bind("<Configure>", lambda _e: self._side_canvas.configure(scrollregion=self._side_canvas.bbox("all")))
        self._side_canvas.bind("<Configure>", lambda e: self._side_canvas.itemconfigure(side_win_id, width=e.width))
        self._side_frame = side

        # 1. Profile Metadata
        self._section_label(side, "設定檔資訊 (Profile)").pack(anchor="w")
        meta = tk.Frame(side, bg=BG_CARD)
        meta.pack(fill="x", pady=(4, 8))
        meta.columnconfigure(1, weight=1)

        tk.Label(meta, text="名稱 ID:", font=(UI_FONT, 8), bg=BG_CARD, fg=FG_MUTED).grid(row=0, column=0, sticky="w", pady=2)
        self.name_var = tk.StringVar()
        tk.Entry(meta, textvariable=self.name_var, bg=BG_CTRL, fg=FG_MAIN, insertbackground=FG_MAIN, relief=tk.FLAT).grid(
            row=0, column=1, sticky="ew", padx=(6, 0), pady=2
        )

        tk.Label(meta, text="說明:", font=(UI_FONT, 8), bg=BG_CARD, fg=FG_MUTED).grid(row=1, column=0, sticky="w", pady=2)
        self.desc_var = tk.StringVar()
        tk.Entry(meta, textvariable=self.desc_var, bg=BG_CTRL, fg=FG_MAIN, insertbackground=FG_MAIN, relief=tk.FLAT).grid(
            row=1, column=1, sticky="ew", padx=(6, 0), pady=2
        )

        tk.Label(meta, text="基準解析度:", font=(UI_FONT, 8), bg=BG_CARD, fg=FG_MUTED).grid(row=2, column=0, sticky="w", pady=2)
        ref_row = tk.Frame(meta, bg=BG_CARD)
        ref_row.grid(row=2, column=1, sticky="ew", padx=(6, 0), pady=2)
        self.ref_w_var = tk.StringVar()
        self.ref_h_var = tk.StringVar()
        tk.Entry(ref_row, textvariable=self.ref_w_var, width=6, bg=BG_CTRL, fg=FG_MAIN, insertbackground=FG_MAIN, relief=tk.FLAT).pack(side=tk.LEFT)
        tk.Label(ref_row, text=" × ", bg=BG_CARD, fg=FG_MUTED).pack(side=tk.LEFT)
        tk.Entry(ref_row, textvariable=self.ref_h_var, width=6, bg=BG_CTRL, fg=FG_MAIN, insertbackground=FG_MAIN, relief=tk.FLAT).pack(side=tk.LEFT)

        self.set_default_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            meta,
            text="儲存時設為此平台預設 (Set as default)",
            variable=self.set_default_var,
            bg=BG_CARD,
            fg=FG_MAIN,
            selectcolor=BG_BTN,
            activebackground=BG_CARD,
            activeforeground=FG_MAIN,
            font=(UI_FONT, 8),
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(3, 0))

        for var in (self.name_var, self.desc_var, self.set_default_var):
            var.trace_add("write", lambda *_a: self._on_meta_changed(ref_changed=False))
        for var in (self.ref_w_var, self.ref_h_var):
            var.trace_add("write", lambda *_a: self._on_meta_changed(ref_changed=True))

        # 2. Region List
        reg_hdr = tk.Frame(side, bg=BG_CARD)
        reg_hdr.pack(fill="x", pady=(4, 2))
        self._section_label(reg_hdr, "區域清單 (Regions)").pack(side=tk.LEFT)
        self._btn(reg_hdr, "清除選取", self._clear_selected_region, bg="#475569", padx=6, pady=1, font_size=8).pack(side=tk.RIGHT)

        self.region_rows: dict[str, tuple[tk.Frame, tk.Label, tk.Label]] = {}
        reg_list_frame = tk.Frame(side, bg=BG_DARK, padx=2, pady=2)
        reg_list_frame.pack(fill="x", pady=(2, 8))
        for spec in REGION_SPECS:
            row = tk.Frame(reg_list_frame, bg=BG_CARD, padx=6, pady=3, cursor="hand2")
            row.pack(fill="x", pady=1)
            swatch = tk.Label(row, text="●", font=(MONO_FONT, 9), bg=BG_CARD, fg=spec.color)
            swatch.pack(side=tk.LEFT)
            lbl = tk.Label(row, text=f" {spec.key}", font=(MONO_FONT, 8, "bold"), bg=BG_CARD, fg=FG_MAIN, anchor="w")
            lbl.pack(side=tk.LEFT)
            coord = tk.Label(row, text="未設定", font=(MONO_FONT, 8), bg=BG_CARD, fg=FG_MUTED, anchor="e")
            coord.pack(side=tk.RIGHT)
            for w in (row, swatch, lbl, coord):
                w.bind("<Button-1>", lambda _e, k=spec.key: self._select_region(k))
                w.bind("<Double-Button-1>", lambda _e, k=spec.key: self._focus_region(k))
            self.region_rows[spec.key] = (row, lbl, coord)

        # 3. Manual Coordinate Spinboxes
        self.sel_label_var = tk.StringVar(value="")
        self.sel_size_var = tk.StringVar(value="")
        coord_hdr = tk.Frame(side, bg=BG_CARD)
        coord_hdr.pack(fill="x")
        self._section_label(coord_hdr, "座標微調 (x1, y1, x2, y2)").pack(side=tk.LEFT)
        tk.Label(coord_hdr, textvariable=self.sel_size_var, font=(MONO_FONT, 8), bg=BG_CARD, fg=FG_MUTED).pack(
            side=tk.RIGHT
        )
        tk.Label(side, textvariable=self.sel_label_var, font=(UI_FONT, 8), bg=BG_CARD, fg="#38bdf8").pack(anchor="w", pady=(0, 3))

        coord_grid = tk.Frame(side, bg=BG_CARD)
        coord_grid.pack(fill="x", pady=(0, 8))
        self.box_vars: dict[str, tk.StringVar] = {}
        for idx, cname in enumerate(("x1", "y1", "x2", "y2")):
            tk.Label(coord_grid, text=f"{cname}:", font=(MONO_FONT, 8), bg=BG_CARD, fg=FG_MUTED).grid(
                row=idx // 2, column=(idx % 2) * 2, sticky="e", padx=(2, 3), pady=2
            )
            v = tk.StringVar(value="0")
            sb = tk.Spinbox(
                coord_grid,
                from_=0,
                to=7680,
                textvariable=v,
                width=7,
                bg=BG_CTRL,
                fg=FG_MAIN,
                buttonbackground=BG_BTN,
                insertbackground=FG_MAIN,
                relief=tk.FLAT,
                command=self._on_spinbox_changed,
            )
            sb.grid(row=idx // 2, column=(idx % 2) * 2 + 1, sticky="w", padx=(0, 8), pady=2)
            sb.bind("<Return>", lambda _e: self._on_spinbox_changed())
            sb.bind("<FocusOut>", lambda _e: self._on_spinbox_changed())
            self.box_vars[cname] = v

        # 4. Live Crop & OCR Preview
        prev_hdr = tk.Frame(side, bg=BG_CARD)
        prev_hdr.pack(fill="x", pady=(2, 2))
        self._section_label(prev_hdr, "即時預覽 / 辨識測試").pack(side=tk.LEFT)
        self._btn(prev_hdr, "測試辨識", self._run_ocr_preview, bg="#0284c7", padx=6, pady=1, font_size=8).pack(side=tk.RIGHT)
        self.auto_ocr_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            prev_hdr,
            text="即時",
            variable=self.auto_ocr_var,
            bg=BG_CARD,
            fg=FG_MUTED,
            selectcolor=BG_BTN,
            activebackground=BG_CARD,
            activeforeground=FG_MAIN,
            font=(UI_FONT, 8),
        ).pack(side=tk.RIGHT, padx=(0, 4))

        self.crop_preview_lbl = tk.Label(
            side,
            text="(尚未載入畫面或未設定此區域)",
            bg="#0b0e14",
            fg=FG_MUTED,
            height=4,
            font=(UI_FONT, 8),
        )
        self.crop_preview_lbl.pack(fill="x", pady=(2, 4))

        self.ocr_result_var = tk.StringVar(value="OCR: --")
        tk.Label(
            side,
            textvariable=self.ocr_result_var,
            font=(MONO_FONT, 8),
            bg=BG_DARK,
            fg="#34d399",
            anchor="w",
            justify=tk.LEFT,
            wraplength=310,
            padx=6,
            pady=4,
        ).pack(fill="x", pady=(0, 8))

        # 5. OCR Tuning Parameters
        self._section_label(side, "OCR / 號誌 / 雙手柄參數 (Tuning)").pack(anchor="w")
        tune = tk.Frame(side, bg=BG_CARD)
        tune.pack(fill="x", pady=(3, 8))
        self.ocr_scale_var = tk.StringVar(value="3")
        self.ocr_border_var = tk.StringVar(value="0")
        self.min_dot_var = tk.StringVar(value="16")
        self.two_handle_shift_var = tk.StringVar(value="0")
        self.median_var = tk.BooleanVar(value=True)
        self.preview_2h_var = tk.BooleanVar(value=False)

        for row_i, (lbl_txt, var, lo, hi) in enumerate(
            (
                ("ocr_scale", self.ocr_scale_var, 1, 8),
                ("ocr_border", self.ocr_border_var, 0, 64),
                ("min_dot_area", self.min_dot_var, 1, 200),
                ("two_handle_shift_x", self.two_handle_shift_var, -500, 500),
            )
        ):
            tk.Label(tune, text=lbl_txt, font=(MONO_FONT, 8), bg=BG_CARD, fg=FG_MUTED).grid(
                row=row_i, column=0, sticky="w", pady=2
            )
            sb = tk.Spinbox(
                tune,
                from_=lo,
                to=hi,
                textvariable=var,
                width=7,
                bg=BG_CTRL,
                fg=FG_MAIN,
                buttonbackground=BG_BTN,
                insertbackground=FG_MAIN,
                relief=tk.FLAT,
                command=self._on_tuning_changed,
            )
            sb.grid(row=row_i, column=1, sticky="w", padx=(8, 0), pady=2)
            sb.bind("<Return>", lambda _e: self._on_tuning_changed())
            sb.bind("<FocusOut>", lambda _e: self._on_tuning_changed())

        tk.Checkbutton(
            tune,
            text="ocr_median_filter",
            variable=self.median_var,
            command=self._on_tuning_changed,
            bg=BG_CARD,
            fg=FG_MAIN,
            selectcolor=BG_BTN,
            activebackground=BG_CARD,
            activeforeground=FG_MAIN,
            font=(MONO_FONT, 8),
        ).grid(row=4, column=0, columnspan=2, sticky="w", pady=(3, 0))

        tk.Checkbutton(
            tune,
            text="預覽雙手柄偏移 (2H Ghost Overlay)",
            variable=self.preview_2h_var,
            command=self._redraw,
            bg=BG_CARD,
            fg="#e879f9",
            selectcolor=BG_BTN,
            activebackground=BG_CARD,
            activeforeground="#e879f9",
            font=(UI_FONT, 8),
        ).grid(row=5, column=0, columnspan=2, sticky="w", pady=(2, 0))

        self._bind_sidebar_wheel(side_outer)

        # --- Footer actions (pinned at bottom of sidebar) ---
        footer = tk.Frame(side_outer, bg=BG_CARD, padx=10, pady=8)
        footer.grid(row=1, column=0, columnspan=2, sticky="ew")
        self._btn(footer, "儲存設定 (Save)", self._save_profile, bg="#16a34a", padx=12, pady=5).pack(
            side=tk.LEFT, fill="x", expand=True, padx=(0, 4)
        )
        self._btn(footer, "關閉", self._on_close, padx=10, pady=5).pack(side=tk.RIGHT)

        # Status bar
        self.status_var = tk.StringVar(value="就緒 — 請點擊「抓取畫面」或「載入圖片」開始標定區域")
        tk.Label(
            self.win,
            textvariable=self.status_var,
            font=(UI_FONT, 8),
            bg=BG_CARD,
            fg=FG_MUTED,
            anchor="w",
            padx=10,
            pady=4,
        ).grid(row=2, column=0, sticky="ew")

    def _btn(
        self,
        parent: tk.Misc,
        text: str,
        cmd: Callable[[], None],
        bg: str = BG_BTN,
        fg: str = FG_MAIN,
        padx: int = 8,
        pady: int = 3,
        font_size: int = 9,
    ) -> tk.Button:
        return tk.Button(
            parent,
            text=text,
            font=(UI_FONT, font_size, "bold"),
            bg=bg,
            fg=fg,
            activebackground=bg,
            activeforeground=fg,
            relief=tk.FLAT,
            padx=padx,
            pady=pady,
            command=cmd,
        )

    def _section_label(self, parent: tk.Misc, text: str) -> tk.Label:
        return tk.Label(parent, text=text, font=(UI_FONT, 9, "bold"), bg=BG_CARD, fg=FG_MAIN)

    def _bind_sidebar_wheel(self, root_widget: tk.Misc) -> None:
        def _scroll_sidebar(delta_units: int) -> None:
            self._side_canvas.yview_scroll(delta_units, "units")

        def _on_wheel(event) -> None:
            if isinstance(event.widget, (tk.Spinbox, ttk.Spinbox, ttk.Combobox)):
                return
            step = -1 if event.delta > 0 else 1
            _scroll_sidebar(step)

        def _on_btn4(event) -> None:
            if isinstance(event.widget, (tk.Spinbox, ttk.Spinbox, ttk.Combobox)):
                return
            _scroll_sidebar(-2)

        def _on_btn5(event) -> None:
            if isinstance(event.widget, (tk.Spinbox, ttk.Spinbox, ttk.Combobox)):
                return
            _scroll_sidebar(2)

        def _attach(widget: tk.Misc) -> None:
            if not isinstance(widget, (tk.Spinbox, ttk.Spinbox, ttk.Combobox)):
                widget.bind("<MouseWheel>", _on_wheel, add="+")
                widget.bind("<Button-4>", _on_btn4, add="+")
                widget.bind("<Button-5>", _on_btn5, add="+")
            for child in widget.winfo_children():
                _attach(child)

        _attach(root_widget)

    def _is_text_widget_focused(self) -> bool:
        return isinstance(
            self.win.focus_get(),
            (tk.Entry, tk.Spinbox, ttk.Entry, ttk.Spinbox, ttk.Combobox),
        )

    def _set_dirty(self, dirty: bool) -> None:
        self.dirty = bool(dirty)
        suffix = " *" if self.dirty else ""
        self.win.title(f"BRautodrive — 畫面區域編輯器 (Region Editor){suffix}")

    def _make_undo_snapshot(
        self,
        regions: Optional[dict[str, dict[str, int]]] = None,
    ) -> dict[str, object]:
        return {
            "regions": copy.deepcopy(self.working_profile.regions if regions is None else regions),
            "reference_size": tuple(self.working_profile.reference_size),
            "two_handle_hud_shift_x": int(getattr(self.working_profile, "two_handle_hud_shift_x", 0)),
        }

    def _apply_undo_snapshot(self, snap: dict[str, object]) -> None:
        self.working_profile.regions = copy.deepcopy(snap["regions"])  # type: ignore[arg-type]
        ref_size = snap.get("reference_size")
        if isinstance(ref_size, tuple) and len(ref_size) == 2:
            self.working_profile.reference_size = (int(ref_size[0]), int(ref_size[1]))
        shift_x = int(snap.get("two_handle_hud_shift_x", 0))  # type: ignore[arg-type]
        self.working_profile.two_handle_hud_shift_x = shift_x
        self._loading_profile = True
        try:
            self.ref_w_var.set(str(self.working_profile.reference_size[0]))
            self.ref_h_var.set(str(self.working_profile.reference_size[1]))
            self.two_handle_shift_var.set(str(shift_x))
        finally:
            self._loading_profile = False
        self._update_scale_button()

    def _push_undo_state(self, snapshot: Optional[dict[str, dict[str, int]]] = None) -> None:
        snap = self._make_undo_snapshot(snapshot)
        if self._undo_stack and self._undo_stack[-1] == snap:
            return
        self._undo_stack.append(snap)
        if len(self._undo_stack) > 50:
            self._undo_stack.pop(0)
        self._redo_stack.clear()

    def _undo(self, _event=None) -> None:
        if self._is_text_widget_focused() or not self._undo_stack:
            return
        self._redo_stack.append(self._make_undo_snapshot())
        self._apply_undo_snapshot(self._undo_stack.pop())
        self._set_dirty(True)
        self._refresh_region_list()
        self._sync_spinboxes_from_selected()
        self._redraw()
        self._update_crop_preview()
        self.status_var.set("已復原上一步區域變更 (Undo)")

    def _redo(self, _event=None) -> None:
        if self._is_text_widget_focused() or not self._redo_stack:
            return
        self._undo_stack.append(self._make_undo_snapshot())
        self._apply_undo_snapshot(self._redo_stack.pop())
        self._set_dirty(True)
        self._refresh_region_list()
        self._sync_spinboxes_from_selected()
        self._redraw()
        self._update_crop_preview()
        self.status_var.set("已重做區域變更 (Redo)")

    def _on_ctrl_z(self, event) -> None:
        # Respect actual Shift modifier rather than uppercase keysym (Caps Lock)
        if bool(getattr(event, "state", 0) & 0x0001):
            self._redo(event)
        else:
            self._undo(event)

    def _bind_events(self) -> None:
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.canvas.bind("<ButtonPress-1>", self._on_left_down)
        self.canvas.bind("<B1-Motion>", self._on_left_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_left_up)
        self.canvas.bind("<ButtonPress-2>", self._on_pan_down)
        self.canvas.bind("<B2-Motion>", self._on_pan_drag)
        self.canvas.bind("<ButtonRelease-2>", self._on_pan_up)
        self.canvas.bind("<ButtonPress-3>", self._on_pan_down)
        self.canvas.bind("<B3-Motion>", self._on_pan_drag)
        self.canvas.bind("<ButtonRelease-3>", self._on_pan_up)
        self.canvas.bind("<Motion>", self._on_mouse_move)
        self.canvas.bind("<MouseWheel>", self._on_mouse_wheel)
        self.canvas.bind("<Button-4>", lambda e: self._zoom_wheel(e, 1.2))
        self.canvas.bind("<Button-5>", lambda e: self._zoom_wheel(e, 1.0 / 1.2))

        self.win.bind("<KeyPress-space>", self._on_space_down)
        self.win.bind("<KeyRelease-space>", self._on_space_up)
        self.win.bind("<Escape>", self._on_escape)
        self.win.bind("<Control-s>", lambda _e: self._save_profile())
        self.win.bind("<Control-S>", lambda _e: self._save_profile())
        self.win.bind("<Control-z>", self._on_ctrl_z)
        self.win.bind("<Control-Z>", self._on_ctrl_z)
        self.win.bind("<Control-Shift-Z>", self._redo)
        self.win.bind("<Control-y>", self._redo)
        self.win.bind("<Control-Y>", self._redo)
        self.win.bind("<Delete>", self._on_delete_key)
        self.win.bind("<BackSpace>", self._on_delete_key)
        for key, dx, dy in (("Left", -1, 0), ("Right", 1, 0), ("Up", 0, -1), ("Down", 0, 1)):
            self.win.bind(f"<{key}>", lambda e, x=dx, y=dy: self._on_arrow_key(e, x, y, 1, False))
            self.win.bind(f"<Shift-{key}>", lambda e, x=dx, y=dy: self._on_arrow_key(e, x, y, 5, False))
            self.win.bind(f"<Control-{key}>", lambda e, x=dx, y=dy: self._on_arrow_key(e, x, y, 1, True))
            self.win.bind(f"<Control-Shift-{key}>", lambda e, x=dx, y=dy: self._on_arrow_key(e, x, y, 5, True))

    # ------------------------------------------------------------------
    # Profile management
    # ------------------------------------------------------------------

    def _load_profile_into_ui(self, prof: RegionProfile) -> None:
        self._loading_profile = True
        try:
            self.working_profile = copy.deepcopy(prof)
            self.name_var.set(prof.name)
            self.desc_var.set(prof.description)
            self.ref_w_var.set(str(prof.reference_size[0]))
            self.ref_h_var.set(str(prof.reference_size[1]))
            self.ocr_scale_var.set(str(prof.ocr_scale))
            self.ocr_border_var.set(str(prof.ocr_border))
            self.min_dot_var.set(str(prof.min_dot_area))
            self.two_handle_shift_var.set(str(int(getattr(prof, "two_handle_hud_shift_x", 0))))
            self.median_var.set(bool(prof.ocr_median_filter))
            self.set_default_var.set(prof.name == self.default_profile_name)
        finally:
            self._loading_profile = False
        self._undo_stack.clear()
        self._redo_stack.clear()
        self._set_dirty(False)
        if self.image is None:
            self.viewport.set_image_size(*prof.reference_size)
            self._fit_if_needed(force=True)
        self._update_scale_button()
        self._refresh_region_list()
        self._select_region(self.selected_key)
        self._redraw()

    def _on_meta_changed(self, ref_changed: bool = False) -> None:
        if self._loading_profile:
            return
        self._set_dirty(True)
        if ref_changed:
            self._update_scale_button()

    def _confirm_discard_if_dirty(self) -> bool:
        if not self.dirty:
            return True
        return messagebox.askyesno("未儲存變更", "目前設定檔有未儲存的修改，確定要捨棄嗎？", parent=self.win)

    def _on_profile_selected(self, _event=None) -> None:
        chosen = self.profile_var.get()
        if chosen == self.current_profile_name or chosen not in self.profiles:
            return
        if not self._confirm_discard_if_dirty():
            if self.current_profile_name in self.profiles:
                self.profile_var.set(self.current_profile_name)
            else:
                self.profile_var.set(f"{self.working_profile.name} (未儲存)")
            return
        self.current_profile_name = chosen
        self._load_profile_into_ui(self.profiles[chosen])
        self.status_var.set(f"已載入設定檔：{chosen}")

    def _new_profile(self) -> None:
        if not self._confirm_discard_if_dirty():
            return
        raw_name = simpledialog.askstring("新增區域設定檔", "輸入新設定檔名稱 (例: win_1440p):", parent=self.win)
        if not raw_name:
            return
        name = slugify_profile_name(raw_name)
        ref = (self.image.width, self.image.height) if self.image is not None else (1920, 1080)
        new_prof = RegionProfile(
            name=name,
            description=raw_name.strip(),
            reference_size=ref,
            regions={},
            min_dot_area=6 if ref[0] <= 1920 else 16,
            ocr_scale=4 if ref[0] <= 1920 else 3,
            ocr_border=16 if ref[0] <= 1920 else 0,
            ocr_median_filter=ref[0] > 1920,
        )
        self.current_profile_name = ""
        self.profile_var.set(f"{name} (未儲存)")
        self._load_profile_into_ui(new_prof)
        self._set_dirty(True)
        self.status_var.set(f"已建立空白設定檔：{name}（尚未儲存）")

    def _clone_profile(self) -> None:
        if not self._confirm_discard_if_dirty():
            return
        raw_name = simpledialog.askstring(
            "複製區域設定檔",
            f"從「{self.working_profile.name}」複製為新名稱:",
            initialvalue=f"{self.working_profile.name}_copy",
            parent=self.win,
        )
        if not raw_name:
            return
        name = slugify_profile_name(raw_name)
        cloned = copy.deepcopy(self.working_profile)
        cloned.name = name
        cloned.description = raw_name.strip()
        self.current_profile_name = ""
        self.profile_var.set(f"{name} (未儲存)")
        self._load_profile_into_ui(cloned)
        self._set_dirty(True)
        self.status_var.set(f"已複製為：{name}（尚未儲存）")

    def _delete_profile(self) -> None:
        name = self.current_profile_name
        if not name or name not in self.profiles:
            messagebox.showinfo(
                "尚未儲存",
                f"設定檔「{self.working_profile.name}」尚未儲存，無需刪除。",
                parent=self.win,
            )
            return
        if len(self.profiles) <= 1:
            messagebox.showwarning("無法刪除", "至少必須保留一個區域設定檔。", parent=self.win)
            return
        if not messagebox.askyesno("刪除設定檔", f"確定要永久刪除設定檔「{name}」嗎？", parent=self.win):
            return
        try:
            self.profiles, self.default_profile_name = delete_region_profile(name, path=self.profiles_path)
        except Exception as exc:
            messagebox.showerror("刪除失敗", str(exc), parent=self.win)
            return
        self.current_profile_name = self.default_profile_name
        self.profile_cb["values"] = list(self.profiles.keys())
        self.profile_var.set(self.current_profile_name)
        self._load_profile_into_ui(self.profiles[self.current_profile_name])
        if self.on_saved is not None:
            self.on_saved(self.profiles, self.current_profile_name)
        self.status_var.set(f"已刪除設定檔：{name}")

    def _save_profile(self) -> None:
        raw_name = self.name_var.get().strip()
        if not raw_name:
            messagebox.showerror("錯誤", "請輸入設定檔名稱 ID。", parent=self.win)
            return
        name = slugify_profile_name(raw_name)
        self.name_var.set(name)

        missing = validate_profile_regions(self.working_profile.regions)
        if missing:
            messagebox.showwarning(
                "缺少必要區域",
                "以下必要區域尚未設定，無法儲存：\n\n" + ", ".join(missing),
                parent=self.win,
            )
            return

        try:
            ref_w = max(1, int(self.ref_w_var.get()))
            ref_h = max(1, int(self.ref_h_var.get()))
            ocr_scale = max(1, int(self.ocr_scale_var.get()))
            ocr_border = max(0, int(self.ocr_border_var.get()))
            min_dot = max(1, int(self.min_dot_var.get()))
            two_handle_shift_x = int(self.two_handle_shift_var.get())
        except ValueError:
            messagebox.showerror("錯誤", "基準解析度與 OCR / 雙手柄參數必須為整數。", parent=self.win)
            return

        prof = RegionProfile(
            name=name,
            description=self.desc_var.get().strip() or name,
            reference_size=(ref_w, ref_h),
            regions=copy.deepcopy(self.working_profile.regions),
            min_dot_area=min_dot,
            ocr_scale=ocr_scale,
            ocr_border=ocr_border,
            ocr_median_filter=bool(self.median_var.get()),
            two_handle_hud_shift_x=two_handle_shift_x,
        )
        try:
            self.profiles, self.default_profile_name = upsert_region_profile(
                prof,
                set_as_default=bool(self.set_default_var.get()),
                path=self.profiles_path,
            )
        except OSError as exc:
            messagebox.showerror("儲存失敗", str(exc), parent=self.win)
            return

        self.current_profile_name = prof.name
        self.working_profile = copy.deepcopy(prof)
        self._set_dirty(False)
        self.profile_cb["values"] = list(self.profiles.keys())
        self.profile_var.set(prof.name)
        self._update_scale_button()
        if self.on_saved is not None:
            self.on_saved(self.profiles, prof.name)
        saved_path = self.profiles_path or regions_json_path()
        self.status_var.set(f"已儲存區域設定檔至 {os.path.basename(saved_path)}：{prof.name}")

    # ------------------------------------------------------------------
    # Image capture & loading
    # ------------------------------------------------------------------

    def set_image(self, img: Image.Image) -> None:
        self.image = img.convert("RGB")
        self.viewport.set_image_size(self.image.width, self.image.height)
        self._update_scale_button()
        self._fit_if_needed(force=True)
        self._update_crop_preview()
        self.status_var.set(f"已載入畫面：{self.image.width}×{self.image.height}")

    def _update_scale_button(self) -> None:
        if self.image is None:
            self.scale_btn.pack_forget()
            return
        try:
            rw = int(self.ref_w_var.get())
            rh = int(self.ref_h_var.get())
        except ValueError:
            rw, rh = self.working_profile.reference_size
        if (self.image.width, self.image.height) != (rw, rh) and self.working_profile.regions:
            if not self.scale_btn.winfo_ismapped():
                self.scale_btn.pack(side=tk.LEFT, padx=(6, 2))
        else:
            self.scale_btn.pack_forget()

    def _scale_to_image(self) -> None:
        if self.image is None:
            return
        try:
            src = (int(self.ref_w_var.get()), int(self.ref_h_var.get()))
        except ValueError:
            src = self.working_profile.reference_size
        dst = (self.image.width, self.image.height)
        self._push_undo_state()
        self.working_profile.regions = scale_regions_to_size(self.working_profile.regions, src, dst)
        if self.working_profile.two_handle_hud_shift_x:
            sx = dst[0] / max(1, src[0])
            self.working_profile.two_handle_hud_shift_x = int(round(self.working_profile.two_handle_hud_shift_x * sx))
        self.working_profile.reference_size = dst
        self._loading_profile = True
        try:
            self.ref_w_var.set(str(dst[0]))
            self.ref_h_var.set(str(dst[1]))
            self.two_handle_shift_var.set(str(self.working_profile.two_handle_hud_shift_x))
        finally:
            self._loading_profile = False
        self._set_dirty(True)
        self._update_scale_button()
        self._refresh_region_list()
        self._sync_spinboxes_from_selected()
        self._redraw()
        self._update_crop_preview()
        self.status_var.set(f"已將所有區域由 {src[0]}×{src[1]} 等比例縮放至 {dst[0]}×{dst[1]}")

    def _grab_frame(self) -> None:
        img: Optional[Image.Image] = None
        if self.frame_provider is not None:
            try:
                img = self.frame_provider()
            except Exception as exc:
                messagebox.showerror("抓取失敗", f"無法從主程式取得畫面：{exc}", parent=self.win)
                return
            if img is None:
                messagebox.showinfo("尚無畫面", "主程式目前尚未擷取到畫面，請稍候再試或改用「載入圖片」。", parent=self.win)
                return
            self.set_image(img)
            return

        # Standalone mode: lazily open a capturer off the Tk main thread so Wayland
        # portal dialogs do not freeze the UI.
        if self._grab_in_progress:
            return
        self._grab_in_progress = True
        self.status_var.set("正在開啟畫面擷取裝置（若為 Wayland 請選擇遊戲視窗）...")

        def _grab_worker() -> None:
            with self._capturer_lock:
                cap = self._own_capturer
            created_new = False
            try:
                if cap is None:
                    cap = create_capturer()
                    created_new = True
                    cap.open()
                grabbed = cap.grab_frame()
                err = None
            except Exception as exc:
                if cap is not None:
                    try:
                        cap.close()
                    except Exception:
                        pass
                    cap = None
                grabbed = None
                err = exc

            with self._capturer_lock:
                if self._closed:
                    if cap is not None:
                        try:
                            cap.close()
                        except Exception:
                            pass
                    return
                self._own_capturer = cap

            def _finish() -> None:
                self._grab_in_progress = False
                if self._closed:
                    return
                if err is not None:
                    self.status_var.set("畫面擷取失敗")
                    messagebox.showerror("抓取失敗", f"畫面擷取失敗：{err}", parent=self.win)
                    return
                if grabbed is None:
                    self.status_var.set("目前無法擷取到畫面")
                    messagebox.showinfo("尚無畫面", "目前無法擷取到畫面，請再試一次或改用「載入圖片」。", parent=self.win)
                    return
                self.set_image(grabbed)

            self._enqueue_ui(_finish)

        threading.Thread(target=_grab_worker, daemon=True).start()

    def _load_image_file(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.win,
            title="選擇遊戲截圖",
            filetypes=[("圖片檔案", "*.png *.jpg *.jpeg *.bmp *.webp"), ("所有檔案", "*.*")],
        )
        if not path:
            return
        try:
            img = Image.open(path)
            img.load()
        except Exception as exc:
            messagebox.showerror("載入失敗", f"無法開啟圖片：{exc}", parent=self.win)
            return
        self.set_image(img)

    # ------------------------------------------------------------------
    # Region selection & spinbox sync
    # ------------------------------------------------------------------

    def _refresh_region_list(self) -> None:
        for spec in REGION_SPECS:
            row, lbl, coord = self.region_rows[spec.key]
            box = self.working_profile.regions.get(spec.key)
            is_sel = spec.key == self.selected_key
            bg = "#2b3952" if is_sel else BG_CARD
            row.configure(bg=bg)
            for child in row.winfo_children():
                child.configure(bg=bg)
            if box:
                x1, y1 = box["left"], box["top"]
                x2, y2 = x1 + box["width"], y1 + box["height"]
                coord.configure(text=f"✓ {x1},{y1},{x2},{y2}", fg="#34d399" if is_sel else FG_MUTED)
            else:
                coord.configure(text="— 未設定" if spec.required else "— 選填", fg="#f87171" if spec.required else FG_MUTED)

    def _select_region(self, key: str) -> None:
        if key not in REGION_SPEC_MAP:
            return
        self.selected_key = key
        spec = REGION_SPEC_MAP[key]
        self.sel_label_var.set(f"{spec.key} — {spec.label}")
        self._refresh_region_list()
        self._sync_spinboxes_from_selected()
        self._redraw()
        self._update_crop_preview()

    def _focus_region(self, key: str) -> None:
        self._select_region(key)
        box = self.working_profile.regions.get(key)
        if box is not None:
            cw = max(1, self.canvas.winfo_width())
            ch = max(1, self.canvas.winfo_height())
            if self.viewport.zoom < 2.0:
                self.viewport.zoom = 3.0
            self.viewport.center_on_box(box, cw, ch)
            self._redraw()

    def _clear_selected_region(self) -> None:
        if self.selected_key in self.working_profile.regions:
            self._push_undo_state()
            del self.working_profile.regions[self.selected_key]
            self._set_dirty(True)
            self._refresh_region_list()
            self._sync_spinboxes_from_selected()
            self._redraw()
            self._update_crop_preview()

    def _sync_spinboxes_from_selected(self) -> None:
        self._syncing_spinboxes = True
        try:
            box = self.working_profile.regions.get(self.selected_key)
            if box:
                self.box_vars["x1"].set(str(box["left"]))
                self.box_vars["y1"].set(str(box["top"]))
                self.box_vars["x2"].set(str(box["left"] + box["width"]))
                self.box_vars["y2"].set(str(box["top"] + box["height"]))
                self.sel_size_var.set(f"{box['width']} × {box['height']} px")
            else:
                for k in ("x1", "y1", "x2", "y2"):
                    self.box_vars[k].set("0")
                self.sel_size_var.set("未設定")
        finally:
            self._syncing_spinboxes = False

    def _on_spinbox_changed(self) -> None:
        if self._syncing_spinboxes:
            return
        try:
            x1 = int(self.box_vars["x1"].get())
            y1 = int(self.box_vars["y1"].get())
            x2 = int(self.box_vars["x2"].get())
            y2 = int(self.box_vars["y2"].get())
        except ValueError:
            return
        img_w = self.image.width if self.image is not None else None
        img_h = self.image.height if self.image is not None else None
        box = normalize_box(x1, y1, x2, y2, img_w=img_w, img_h=img_h)
        if box is None:
            return
        if box == self.working_profile.regions.get(self.selected_key):
            self._sync_spinboxes_from_selected()
            return
        self._push_undo_state()
        self.working_profile.regions[self.selected_key] = box
        self._set_dirty(True)
        self._sync_spinboxes_from_selected()
        self._refresh_region_list()
        self._redraw()
        self._update_crop_preview()

    def _on_tuning_changed(self) -> None:
        if self._loading_profile:
            return
        try:
            new_scale = max(1, int(self.ocr_scale_var.get()))
            new_border = max(0, int(self.ocr_border_var.get()))
            new_min_dot = max(1, int(self.min_dot_var.get()))
            new_shift = int(self.two_handle_shift_var.get())
        except ValueError:
            return
        new_median = bool(self.median_var.get())
        changed = (
            new_scale != self.working_profile.ocr_scale
            or new_border != self.working_profile.ocr_border
            or new_min_dot != self.working_profile.min_dot_area
            or new_median != self.working_profile.ocr_median_filter
            or new_shift != int(getattr(self.working_profile, "two_handle_hud_shift_x", 0))
        )
        if not changed:
            return
        shift_changed = new_shift != int(getattr(self.working_profile, "two_handle_hud_shift_x", 0))
        self.working_profile.ocr_scale = new_scale
        self.working_profile.ocr_border = new_border
        self.working_profile.min_dot_area = new_min_dot
        self.working_profile.ocr_median_filter = new_median
        self.working_profile.two_handle_hud_shift_x = new_shift
        self._set_dirty(True)
        if shift_changed and self.preview_2h_var.get():
            self._redraw()
        if self.auto_ocr_var.get():
            self._schedule_ocr_preview()

    # ------------------------------------------------------------------
    # Canvas rendering (viewport-cropped for smooth 800%+ zoom)
    # ------------------------------------------------------------------

    def _fit_if_needed(self, force: bool = False) -> None:
        self._fit_after_id = None
        if self._closed:
            return
        try:
            if not self.win.winfo_exists():
                return
        except tk.TclError:
            return
        cw = self.canvas.winfo_width()
        ch = self.canvas.winfo_height()
        if cw > 20 and ch > 20:
            if force or self._needs_fit:
                self._needs_fit = False
                self._fit_view()
        else:
            self._needs_fit = True
            self._redraw()

    def _on_canvas_configure(self, _event=None) -> None:
        if self._needs_fit and self.canvas.winfo_width() > 20 and self.canvas.winfo_height() > 20:
            self._needs_fit = False
            self._fit_view()
        else:
            self._redraw()

    def _fit_view(self) -> None:
        cw = max(1, self.canvas.winfo_width())
        ch = max(1, self.canvas.winfo_height())
        if cw <= 20 or ch <= 20:
            self._needs_fit = True
            return
        self._needs_fit = False
        self.viewport.fit_to_canvas(cw, ch)
        self._redraw()

    def _reset_zoom(self) -> None:
        cw = max(1, self.canvas.winfo_width())
        ch = max(1, self.canvas.winfo_height())
        self.viewport.set_zoom_centered(cw, ch, 1.0)
        self._redraw()

    def _step_zoom(self, factor: float) -> None:
        cw = max(1, self.canvas.winfo_width())
        ch = max(1, self.canvas.winfo_height())
        self.viewport.zoom_at(cw / 2.0, ch / 2.0, factor)
        self._redraw()

    def _redraw(self) -> None:
        self.canvas.delete("all")
        cw = max(1, self.canvas.winfo_width())
        ch = max(1, self.canvas.winfo_height())
        self.zoom_var.set(f"{int(round(self.viewport.zoom * 100))}%")

        if self.image is not None:
            # Render only the visible slice of the image for instant zooming on 4K frames
            ix0, iy0 = self.viewport.canvas_to_image(0, 0)
            ix1, iy1 = self.viewport.canvas_to_image(cw, ch)
            sx0 = max(0, int(ix0))
            sy0 = max(0, int(iy0))
            sx1 = min(self.image.width, int(ix1) + 2)
            sy1 = min(self.image.height, int(iy1) + 2)
            if sx1 > sx0 and sy1 > sy0:
                crop = self.image.crop((sx0, sy0, sx1, sy1))
                tw = max(1, int(round((sx1 - sx0) * self.viewport.zoom)))
                th = max(1, int(round((sy1 - sy0) * self.viewport.zoom)))
                resample = Image.Resampling.NEAREST if self.viewport.zoom >= 2.0 else Image.Resampling.BILINEAR
                resized = crop.resize((tw, th), resample)
                self._photo = ImageTk.PhotoImage(resized)
                dx, dy = self.viewport.image_to_canvas(sx0, sy0)
                self.canvas.create_image(dx, dy, anchor="nw", image=self._photo)
        else:
            self.canvas.create_text(
                cw / 2,
                ch / 2,
                text="尚未載入遊戲畫面\n請按上方「抓取畫面 (Grab)」或「載入圖片 (Load)」",
                fill=FG_MUTED,
                font=(UI_FONT, 12),
                justify=tk.CENTER,
            )

        # Draw all region boxes (draw selected last so it stays on top)
        self._canvas_boxes = {}
        order = [s.key for s in REGION_SPECS if s.key != self.selected_key] + [self.selected_key]
        for key in order:
            box = self.working_profile.regions.get(key)
            if not box:
                continue
            spec = REGION_SPEC_MAP[key]
            cx1, cy1 = self.viewport.image_to_canvas(box["left"], box["top"])
            cx2, cy2 = self.viewport.image_to_canvas(box["left"] + box["width"], box["top"] + box["height"])
            self._canvas_boxes[key] = (cx1, cy1, cx2, cy2)
            is_sel = key == self.selected_key

            self.canvas.create_rectangle(
                cx1,
                cy1,
                cx2,
                cy2,
                outline=spec.color,
                width=2 if is_sel else 1,
                dash=() if is_sel else (4, 2),
            )
            # Label pill above box
            ty = cy1 - 12 if cy1 >= 14 else cy2 + 2
            self.canvas.create_text(
                cx1 + 2,
                ty,
                text=key,
                anchor="nw",
                fill=spec.color,
                font=(MONO_FONT, 8, "bold" if is_sel else "normal"),
            )

            if is_sel:
                r = 4
                for hx, hy in handle_positions(cx1, cy1, cx2, cy2).values():
                    self.canvas.create_rectangle(
                        hx - r,
                        hy - r,
                        hx + r,
                        hy + r,
                        fill="#ffffff",
                        outline=spec.color,
                        width=1,
                    )

        # Optional two-handle shifted HUD ghost overlay
        if self.preview_2h_var.get():
            eff_2h = self.working_profile.regions_for_control_mode("two_handle")
            for key, box in eff_2h.items():
                if box == self.working_profile.regions.get(key):
                    continue
                spec = REGION_SPEC_MAP.get(key)
                color = spec.color if spec else "#e879f9"
                cx1, cy1 = self.viewport.image_to_canvas(box["left"], box["top"])
                cx2, cy2 = self.viewport.image_to_canvas(box["left"] + box["width"], box["top"] + box["height"])
                self.canvas.create_rectangle(
                    cx1,
                    cy1,
                    cx2,
                    cy2,
                    outline=color,
                    width=1,
                    dash=(2, 3),
                )
                ty = cy2 + 2
                self.canvas.create_text(
                    cx1 + 2,
                    ty,
                    text=f"{key}[2H]",
                    anchor="nw",
                    fill=color,
                    font=(MONO_FONT, 7),
                )

    # ------------------------------------------------------------------
    # Mouse & keyboard interactions
    # ------------------------------------------------------------------

    def _on_mouse_move(self, event) -> None:
        ix, iy = self.viewport.canvas_to_image(event.x, event.y)
        self.coord_var.set(f"Cursor: {int(round(ix))}, {int(round(iy))}")
        if self._space_held:
            self.canvas.configure(cursor="fleur")
            return
        action, _key, handle = hit_test_box(event.x, event.y, self._canvas_boxes, self.selected_key)
        if action == "resize" and handle:
            self.canvas.configure(cursor=HANDLE_CURSORS.get(handle, "crosshair"))
        elif action == "move":
            self.canvas.configure(cursor="fleur")
        else:
            self.canvas.configure(cursor="crosshair")

    def _on_left_down(self, event) -> None:
        self.canvas.focus_set()
        if self._space_held:
            self._on_pan_down(event)
            return

        shift_held = bool(event.state & 0x0001)
        if shift_held:
            action, key, handle = "draw", None, None
        else:
            action, key, handle = hit_test_box(event.x, event.y, self._canvas_boxes, self.selected_key)

        self._drag_start_canvas = (event.x, event.y)
        self._drag_start_img = self.viewport.canvas_to_image(event.x, event.y)
        self._drag_pre_snapshot = copy.deepcopy(self.working_profile.regions)
        self._drag_pre_dirty = self.dirty
        self._drag_changed = False

        if action == "resize" and key and handle:
            self._drag_mode = "resize"
            self._drag_key = key
            self._drag_handle = handle
            self._drag_orig_box = dict(self.working_profile.regions[key])
        elif action == "move" and key:
            if key != self.selected_key:
                self._select_region(key)
            self._drag_mode = "move"
            self._drag_key = key
            self._drag_orig_box = dict(self.working_profile.regions[key])
        else:
            self._drag_mode = "draw"
            self._drag_key = self.selected_key
            self._drag_orig_box = copy.deepcopy(self.working_profile.regions.get(self.selected_key))

    def _on_left_drag(self, event) -> None:
        if self._drag_mode == "pan":
            self._on_pan_drag(event)
            return
        if not self._drag_mode or not self._drag_key:
            return

        ix, iy = self.viewport.canvas_to_image(event.x, event.y)
        self.coord_var.set(f"Cursor: {int(round(ix))}, {int(round(iy))}")
        img_w = self.image.width if self.image is not None else None
        img_h = self.image.height if self.image is not None else None

        if self._drag_mode == "draw":
            sx, sy = self._drag_start_img
            box = normalize_box(sx, sy, ix, iy, img_w=img_w, img_h=img_h, min_size=3)
            if box is not None:
                self.working_profile.regions[self._drag_key] = box
                self._drag_changed = True
                self._set_dirty(True)
        elif self._drag_mode == "move" and self._drag_orig_box is not None:
            dx = ix - self._drag_start_img[0]
            dy = iy - self._drag_start_img[1]
            new_box = apply_move(self._drag_orig_box, dx, dy, img_w=img_w, img_h=img_h)
            if new_box != self.working_profile.regions.get(self._drag_key):
                self.working_profile.regions[self._drag_key] = new_box
                self._drag_changed = True
                self._set_dirty(True)
        elif self._drag_mode == "resize" and self._drag_orig_box is not None and self._drag_handle:
            dx = ix - self._drag_start_img[0]
            dy = iy - self._drag_start_img[1]
            new_box = apply_resize(self._drag_orig_box, self._drag_handle, dx, dy, img_w=img_w, img_h=img_h)
            if new_box != self.working_profile.regions.get(self._drag_key):
                self.working_profile.regions[self._drag_key] = new_box
                self._drag_changed = True
                self._set_dirty(True)

        self._sync_spinboxes_from_selected()
        self._redraw()

    def _on_left_up(self, _event) -> None:
        if self._drag_mode == "pan":
            self._drag_mode = None
            self.canvas.configure(cursor="fleur" if self._space_held else "crosshair")
            return
        was_editing = self._drag_mode in ("draw", "move", "resize")
        changed = self._drag_changed
        pre_snap = self._drag_pre_snapshot
        self._drag_mode = None
        self._drag_key = None
        self._drag_handle = None
        self._drag_orig_box = None
        self._drag_pre_snapshot = None
        self._drag_changed = False
        if was_editing and changed:
            if pre_snap is not None:
                self._push_undo_state(pre_snap)
            self._refresh_region_list()
            self._sync_spinboxes_from_selected()
            self._update_crop_preview()

    def _on_escape(self, _event=None) -> None:
        if self._drag_mode in ("draw", "move", "resize") and self._drag_pre_snapshot is not None:
            self.working_profile.regions = self._drag_pre_snapshot
            self._set_dirty(self._drag_pre_dirty)
            self._drag_mode = None
            self._drag_key = None
            self._drag_handle = None
            self._drag_orig_box = None
            self._drag_pre_snapshot = None
            self._drag_changed = False
            self._refresh_region_list()
            self._sync_spinboxes_from_selected()
            self._redraw()
            self._update_crop_preview()
            self.status_var.set("已取消拖曳編輯")

    def _on_delete_key(self, _event=None) -> None:
        if self._is_text_widget_focused():
            return
        self._clear_selected_region()

    def _on_pan_down(self, event) -> None:
        self._drag_mode = "pan"
        self._drag_start_canvas = (event.x, event.y)
        self._drag_orig_pan = (self.viewport.pan_x, self.viewport.pan_y)
        self.canvas.configure(cursor="fleur")

    def _on_pan_drag(self, event) -> None:
        if self._drag_mode != "pan":
            return
        self.viewport.pan_x = self._drag_orig_pan[0] + (event.x - self._drag_start_canvas[0])
        self.viewport.pan_y = self._drag_orig_pan[1] + (event.y - self._drag_start_canvas[1])
        self._redraw()

    def _on_pan_up(self, _event) -> None:
        if self._drag_mode == "pan":
            self._drag_mode = None
            self.canvas.configure(cursor="crosshair")

    def _on_mouse_wheel(self, event) -> None:
        factor = 1.2 if event.delta > 0 else (1.0 / 1.2)
        self._zoom_wheel(event, factor)

    def _zoom_wheel(self, event, factor: float) -> None:
        self.viewport.zoom_at(event.x, event.y, factor)
        self._redraw()

    def _on_space_down(self, _event) -> None:
        if self._is_text_widget_focused():
            return
        self._space_held = True
        self.canvas.configure(cursor="fleur")

    def _on_space_up(self, _event) -> None:
        self._space_held = False
        if self._drag_mode != "pan":
            self.canvas.configure(cursor="crosshair")

    def _on_arrow_key(self, _event, dx: int, dy: int, step: int, resize: bool) -> None:
        if self._is_text_widget_focused():
            return
        box = self.working_profile.regions.get(self.selected_key)
        if not box:
            return
        img_w = self.image.width if self.image is not None else None
        img_h = self.image.height if self.image is not None else None
        if resize:
            new_box = apply_resize(box, "se", dx * step, dy * step, img_w=img_w, img_h=img_h)
        else:
            new_box = apply_move(box, dx * step, dy * step, img_w=img_w, img_h=img_h)
        if new_box == box:
            return
        self._push_undo_state()
        self.working_profile.regions[self.selected_key] = new_box
        self._set_dirty(True)
        self._refresh_region_list()
        self._sync_spinboxes_from_selected()
        self._redraw()
        self._update_crop_preview()

    # ------------------------------------------------------------------
    # Live crop thumbnail & threaded OCR preview
    # ------------------------------------------------------------------

    def _get_selected_crop(self) -> Optional[Image.Image]:
        if self.image is None:
            return None
        box = self.working_profile.regions.get(self.selected_key)
        if not box:
            return None
        x1 = max(0, int(box["left"]))
        y1 = max(0, int(box["top"]))
        x2 = min(self.image.width, x1 + int(box["width"]))
        y2 = min(self.image.height, y1 + int(box["height"]))
        if x2 <= x1 or y2 <= y1:
            return None
        return self.image.crop((x1, y1, x2, y2))

    def _update_crop_preview(self) -> None:
        crop = self._get_selected_crop()
        if crop is None:
            self._crop_photo = None
            self.crop_preview_lbl.configure(image="", text="(尚未載入畫面或未設定此區域)", height=4)
            self.ocr_result_var.set("OCR: --")
            return

        # Scale crop nicely into a 300x90 preview box
        max_w, max_h = 300, 90
        scale = min(max_w / max(1, crop.width), max_h / max(1, crop.height), 4.0)
        pw = max(1, int(round(crop.width * scale)))
        ph = max(1, int(round(crop.height * scale)))
        thumb = crop.resize((pw, ph), Image.Resampling.NEAREST if scale >= 2.0 else Image.Resampling.BILINEAR)
        self._crop_photo = ImageTk.PhotoImage(thumb)
        self.crop_preview_lbl.configure(image=self._crop_photo, text="", height=0)

        if self.auto_ocr_var.get():
            self._schedule_ocr_preview()

    def _schedule_ocr_preview(self, delay_ms: int = 120) -> None:
        if self._ocr_after_id is not None:
            try:
                self.win.after_cancel(self._ocr_after_id)
            except tk.TclError:
                pass
            self._ocr_after_id = None
        if not self._closed:
            self._ocr_after_id = self.win.after(delay_ms, self._run_ocr_preview)

    def _run_ocr_preview(self) -> None:
        self._ocr_after_id = None
        if self._closed:
            return
        crop = self._get_selected_crop()
        if crop is None:
            self.ocr_result_var.set("OCR: (無可測試區域)")
            return
        self._ocr_seq += 1
        seq = self._ocr_seq
        key = self.selected_key
        prof_snap = copy.deepcopy(self.working_profile)
        self.ocr_result_var.set("辨識中...")

        with self._ocr_lock:
            self._ocr_pending = (seq, key, crop, prof_snap)
            if self._ocr_worker_running:
                return
            self._ocr_worker_running = True

        def worker():
            while not self._closed:
                with self._ocr_lock:
                    task = self._ocr_pending
                    self._ocr_pending = None
                    if task is None:
                        self._ocr_worker_running = False
                        return
                t_seq, t_key, t_crop, t_prof = task
                res = evaluate_region_preview(t_key, t_crop, t_prof)

                def apply(result_seq=t_seq, result_text=res):
                    if not self._closed and result_seq == self._ocr_seq:
                        try:
                            if self.win.winfo_exists():
                                self.ocr_result_var.set(result_text)
                        except tk.TclError:
                            pass

                self._enqueue_ui(apply)
            with self._ocr_lock:
                self._ocr_worker_running = False

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def _on_close(self) -> None:
        if not self._confirm_discard_if_dirty():
            return
        with self._capturer_lock:
            self._closed = True
            cap = self._own_capturer
            self._own_capturer = None
        for attr in ("_ui_poll_after_id", "_ocr_after_id", "_fit_after_id"):
            aid = getattr(self, attr, None)
            if aid is not None:
                try:
                    self.win.after_cancel(aid)
                except tk.TclError:
                    pass
                setattr(self, attr, None)
        if cap is not None:
            try:
                cap.close()
            except Exception:
                pass
        self.win.destroy()


def run_region_editor(
    initial_image_path: Optional[str] = None,
    initial_profile_name: Optional[str] = None,
) -> None:
    """Launch the region editor as a standalone desktop application."""
    setup_windows_environment()
    configure_tesseract()
    img: Optional[Image.Image] = None
    if initial_image_path:
        img = Image.open(initial_image_path)
        img.load()
    root = tk.Tk()
    RegionEditorWindow(root, initial_profile_name=initial_profile_name, initial_image=img, standalone=True)
    root.mainloop()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="BRautodrive Region Profile Editor GUI")
    parser.add_argument("--image", help="Optional screenshot image to open immediately")
    parser.add_argument("--profile", help="Optional region profile name to select initially")
    args = parser.parse_args()
    run_region_editor(initial_image_path=args.image, initial_profile_name=args.profile)
