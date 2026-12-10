from collections import deque
import ctypes
import os
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk
import mss
from PIL import Image, ImageFilter, ImageOps
import pydirectinput
import pytesseract

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

if sys.platform == "win32":
    try:
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)
        ctypes.windll.kernel32.FreeConsole()
    except Exception:
        pass

    _orig_popen = subprocess.Popen

    def _hidden_popen(*args, **kwargs):
        si = kwargs.get("startupinfo") or subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = subprocess.SW_HIDE
        kwargs["startupinfo"] = si
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | subprocess.CREATE_NO_WINDOW
        return _orig_popen(*args, **kwargs)

    subprocess.Popen = _hidden_popen


def _find_tesseract():
    base = sys._MEIPASS if hasattr(sys, "_MEIPASS") else (
        os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
    )
    for p in (os.path.join(base, "Tesseract-OCR", "tesseract.exe"), r"C:\Program Files\Tesseract-OCR\tesseract.exe"):
        if os.path.exists(p):
            return p
    return "tesseract"


pytesseract.pytesseract.tesseract_cmd = _find_tesseract()

REGIONS = {
    k: {"left": x1, "top": y1, "width": x2 - x1, "height": y2 - y1}
    for k, (x1, y1, x2, y2) in {
        "depart": (552, 1949, 638, 1974),
        "expt_depart": (853, 2005, 1001, 2027),
        "target_hm": (884, 1966, 1005, 2000),
        "current_hms": (893, 2106, 1001, 2132),
        "remindUI": (1761, 58, 2073, 135),
        "now_speed": (97, 2080, 147, 2109),
        "speed_limit": (97, 2113, 142, 2136),
        "arrsta": (551, 2100, 685, 2133),
        "signal": (243, 1930, 383, 2094),
        "distance": (243, 2113, 368, 2139),
    }.items()
}

WIN_W, WIN_H = 790, 470
MIN_LIMIT, MAX_LIMIT = 5, 250
MAX_SPD_JUMP = 60  # 單次輪詢允許的最大合理速度跳變（mph）
PLAT_BRAKE_SPD, PLAT_CLOSE_SPD = 45, 35
METERS_PER_MILE = 1609.344
PLAT_CLOSE_METERS = 70.0
PLAT_CLOSE_MI = PLAT_CLOSE_METERS / METERS_PER_MILE
PLAT_50_MI = 0.38  # 距離車站尚餘約 0.35mi 以下改以 50 為新限速（含 OCR 微幅誤差）
PLAT_60_MI = 0.85  # 距離車站尚餘約 0.8mi 以下改以 60 為新限速（含 OCR 微幅誤差）
PLAT_NO_ACCEL_MI = 0.20  # 距離車站尚餘 0.2mi 以下禁止加速
ARR_CONFIRM_READS = 3  # arrsta 需連續 3 次明確符合進站條件才視為生效，避免誤觸發
CHANGE_STREAK_MIN = 2  # now_speed 連續同向變化次數門檻
STABLE_READS, ZERO_READS, STALL_READS = 1, 2, 2
STOP_CONFIRM_READS = 2  # 確認完全停定需連續讀到 0 的次數
SPEED_CHANGE_COOLDOWN, SIG_SAVE_INT = 0.6, 0.8
READ_INTERVAL = 0.25  # 加快各區域讀取更新間隔（秒）
LOOP_SLEEP = 0.10  # 主迴圈反應間隔（秒）
SPD_CHANGING_WINDOW = 0.9  # 判定速度仍在上升/下降的觀察時間窗（秒）
STEP_MPH, DOOR_DELAY = 5, 0.5
ACCEL_KEY, BRAKE_KEY = "w", "s"
SPEED_STEP_INTERVAL, SPEED_HOLD_TIME = 0.11, 0.06
KEY_WORKER_MAX_SEC = 6.0  # 單次按鍵序列最長允許時間，防止異常卡死


def round_step(delta):
    diff = abs(delta)
    if diff > 1 or diff < 1:
        rk = max(1, int(diff // STEP_MPH) * STEP_MPH)
        return rk, max(1, int(diff // STEP_MPH))
    rk = max(STEP_MPH, int(round(diff / STEP_MPH) * STEP_MPH))
    return rk, max(1, rk // STEP_MPH)


def in_plat_zone(r):
    return r is not None and ((0.003 <= r <= 0.0035) or (3.0 <= r <= 3.5))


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
                        if cx < x0: x0 = cx
                        elif cx > x1: x1 = cx
                        if cy < y0: y0 = cy
                        elif cy > y1: y1 = cy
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


def extract_expt_time(txt):
    """偵測文字中是否包含 'Expt.'（或 'Expt'），若有則擷取其後方的 HH:MM 時間秒數"""
    if not txt:
        return None
    m = re.search(r"\bexpt\.?[\s:：-]*(\d{1,2}:\d{2})\b", txt.strip(), flags=re.IGNORECASE)
    if not m:
        return None
    return parse_sec(m.group(1))


def parse_sec(s, has_s=False):
    m = re.match(r"^(\d{1,2}):(\d{2}):(\d{2})$" if has_s else r"^(\d{1,2}):(\d{2})$", s.strip())
    if not m:
        return None
    v = [int(x) for x in m.groups()]
    h, mi, sec = v[0], v[1], (v[2] if has_s else 0)
    return None if (h > 23 or mi > 59 or sec > 59) else h * 3600 + mi * 60 + sec


def press_key(k, hold=0.06):
    pydirectinput.keyDown(k)
    time.sleep(hold)
    pydirectinput.keyUp(k)


def press_t3(interval=0.10, delay=DOOR_DELAY):
    if delay > 0:
        time.sleep(delay)
    for i in range(3):
        press_key("t")
        if i < 2:
            time.sleep(interval)


def test_door_aws():
    press_t3(delay=0.0)
    time.sleep(0.12)
    press_key("q", 0.06)


def resolve_tier(norm_lim, yel_lim=None, sig_lim=None, low_lim=None):
    for val, src in ((low_lim, "lower"), (sig_lim, "signal"), (yel_lim, "yellow"), (norm_lim, "limit")):
        if val is not None:
            return val, src
    return None, "none"


class BRMonitorApp:
    def __init__(self, root):
        self.root = root
        root.title("British Railway 自動駕駛輔助系統")
        root.geometry(f"{WIN_W}x{WIN_H}")
        root.minsize(WIN_W, WIN_H)
        root.maxsize(WIN_W, WIN_H)
        root.resizable(False, False)
        root.configure(bg="#141820")

        self.topmost = False
        root.attributes("-topmost", False)

        self.monitoring = self.remindUI = self.door_on = self.auto_limit = True
        self.auto_drive = self.fullscreen = self.aws_trig = self.door_closed_trig = False
        self.plat_braked = self.plat_t_done = self.plat_decel = self.red_braked = self.key_busy = False
        self.limit_init_adj = self.red_stopped_hold = self.drive_just_enabled = self.door_closed_fast_start = False

        self.stop_ev = threading.Event()
        self.lock = threading.Lock()
        self.notified_hm = self.prev_spd = self.last_arr_key = None
        self.last_applied = self.cand_lim = self.cfg_target = self.last_sig_key = None
        self.saved_sig_lim = self.last_white_lim = self.last_yel_lim = None
        self.spd_change_dir = self.zero_streak = self.cand_cnt = self.same_spd_cnt = self.arr_streak = self.spd_change_streak = 0
        self.last_act_t = self.last_sig_save_t = self.last_spd_change_t = self.key_busy_since = 0.0
        self.read_times = {}
        self.view_mode = "current"

        self._build_ui()
        root.bind("<F11>", lambda _: self._set_fs(not self.fullscreen))
        root.bind("<Escape>", lambda _: self._set_fs(False))
        threading.Thread(target=self._loop, daemon=True).start()
        root.protocol("WM_DELETE_WINDOW", self._close)

    def _build_ui(self):
        bg, card, fg, mut = "#141820", "#1e2430", "#f1f5f9", "#94a3b8"
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(1, weight=1)

        hdr = tk.Frame(self.root, bg=bg, padx=16)
        hdr.grid(row=0, column=0, sticky="ew", pady=(12, 8))
        tk.Label(hdr, text="British Railway 自動駕駛輔助系統", font=("Microsoft JhengHei", 14, "bold"), bg=bg, fg=fg).pack(side=tk.LEFT)
        self.badge = tk.Label(hdr, text="偵測中 (AWS/關門:開)", font=("Microsoft JhengHei", 10, "bold"), bg="#166534", fg="#dcfce7", padx=10, pady=3)
        self.badge.pack(side=tk.RIGHT)

        cf = tk.Frame(self.root, bg=card, padx=16, pady=12)
        cf.grid(row=1, column=0, sticky="nsew", padx=16)
        for c in range(3):
            cf.columnconfigure(c, weight=1)

        def info_cell(col, sticky, anc, title, init, color):
            f = tk.Frame(cf, bg=card)
            f.grid(row=0, column=col, sticky=sticky, pady=(0, 8))
            tk.Label(f, text=title, font=("Microsoft JhengHei", 9), bg=card, fg=mut).pack(anchor=anc)
            v = tk.StringVar(value=init)
            row = tk.Frame(f, bg=card)
            row.pack(anchor=anc)
            tk.Label(row, textvariable=v, font=("Consolas", 20, "bold"), bg=card, fg=color).pack(side=tk.LEFT)
            return v, row

        self.target_v, _ = info_cell(0, "w", "w", "出發時間 (Target)", "--:--", "#38bdf8")
        self.curr_v, _ = info_cell(1, "n", "n", "目前時間 (Current)", "--:--:--", "#facc15")
        self.spd_v, spd_row = info_cell(2, "e", "e", "限速辨識 (Speed Limit)", "--", "#facc15")

        self.lim_btn = tk.Button(spd_row, text="自動設定: 開", font=("Microsoft JhengHei", 8, "bold"), bg="#0284c7", fg="#fff", relief=tk.FLAT, padx=6, pady=2, command=self._toggle_limit)
        self.lim_btn.pack(side=tk.LEFT, padx=(6, 0))

        self.now_v = tk.StringVar(value="Now Speed: --")
        self.next_v = tk.StringVar(value="Next Stop: --")
        self.sig_v = tk.StringVar(value="Signal: --")
        for col, st, anc, var, clr in ((0, "w", "w", self.now_v, "#34d399"), (1, "n", "n", self.next_v, "#fbbf24"), (2, "e", "e", self.sig_v, "#93c5fd")):
            f = tk.Frame(cf, bg=card)
            f.grid(row=1, column=col, sticky=st, pady=(0, 6))
            tk.Label(f, textvariable=var, font=("Microsoft JhengHei", 9, "bold"), bg=card, fg=clr).pack(anchor=anc)

        ttk.Separator(cf, orient="horizontal").grid(row=2, column=0, columnspan=3, sticky="ew", pady=4)
        self.detail_v = tk.StringVar(value="等待畫面出現 Depart...")
        tk.Label(cf, textvariable=self.detail_v, font=("Microsoft JhengHei", 10), bg=card, fg=fg, anchor="w", justify=tk.LEFT).grid(row=3, column=0, columnspan=3, sticky="ew", pady=(3, 2))
        self.alert_v = tk.StringVar(value="尚未執行按鍵操作")
        tk.Label(cf, textvariable=self.alert_v, font=("Microsoft JhengHei", 9), bg=card, fg=mut, anchor="w", justify=tk.LEFT).grid(row=4, column=0, columnspan=3, sticky="ew")

        ctrl = tk.Frame(self.root, bg=bg, padx=16)
        ctrl.grid(row=2, column=0, sticky="ew", pady=(10, 14))
        self.mon_btn = tk.Button(ctrl, text="暫停偵測", font=("Microsoft JhengHei", 10, "bold"), bg="#2563eb", fg="white", relief=tk.FLAT, padx=12, pady=6, command=self._toggle_mon)
        self.mon_btn.pack(side=tk.LEFT)
        tk.Button(ctrl, text="測試關門/AWS", font=("Microsoft JhengHei", 10, "bold"), bg="#334155", fg=fg, relief=tk.FLAT, padx=10, pady=6, command=self._test_btn).pack(side=tk.LEFT, padx=(8, 0))
        self.drv_btn = tk.Button(ctrl, text="自動駕駛: 關", font=("Microsoft JhengHei", 10, "bold"), bg="#334155", fg=fg, relief=tk.FLAT, padx=10, pady=6, command=self._toggle_drive)
        self.drv_btn.pack(side=tk.LEFT, padx=(8, 0))
        self.top_btn = tk.Button(ctrl, text="置頂: 關", font=("Microsoft JhengHei", 10, "bold"), bg="#334155", fg=fg, relief=tk.FLAT, padx=10, pady=6, command=self._toggle_top)
        self.top_btn.pack(side=tk.LEFT, padx=(8, 0))
        self.fs_btn = tk.Button(ctrl, text="全螢幕", font=("Microsoft JhengHei", 10), bg="#334155", fg=fg, relief=tk.FLAT, padx=10, pady=6, command=lambda: self._set_fs(not self.fullscreen))
        self.fs_btn.pack(side=tk.RIGHT)

    def _reset_targets(self, clear_arr=False, clear_red=False):
        with self.lock:
            self.cfg_target = self.cand_lim = None
            self.limit_init_adj = False
            self.cand_cnt = 0
            if clear_arr:
                self.last_arr_key = None
            if clear_red:
                self.red_braked = False
                self.red_stopped_hold = False

    def _toggle_limit(self):
        self.auto_limit = not self.auto_limit
        self._reset_targets(True, True)
        self.lim_btn.config(text="自動設定: 開" if self.auto_limit else "自動設定: 關", bg="#0284c7" if self.auto_limit else "#334155", fg="#fff" if self.auto_limit else "#f1f5f9")
        self.alert_v.set("已開啟「自動設定」（依限速與條件自動判定）" if self.auto_limit else "已關閉「自動設定」（停用自動限速與自動降速）")

    def _toggle_top(self):
        self.topmost = not self.topmost
        self.root.attributes("-topmost", self.topmost)
        self.top_btn.config(text="置頂: 開" if self.topmost else "置頂: 關", bg="#7c3aed" if self.topmost else "#334155", fg="white" if self.topmost else "#f1f5f9")
        self.alert_v.set("已開啟視窗永遠置頂" if self.topmost else "已關閉視窗永遠置頂")

    def _key_worker(self, k, cnt, interval):
        start_t = time.monotonic()
        try:
            for i in range(cnt):
                if self.stop_ev.is_set() or (time.monotonic() - start_t) > KEY_WORKER_MAX_SEC:
                    break
                press_key(k, SPEED_HOLD_TIME)
                if i < cnt - 1:
                    time.sleep(interval)
        except Exception:
            pass
        finally:
            with self.lock:
                self.key_busy = False
                self.key_busy_since = 0.0
                self.last_act_t = time.monotonic()

    def _start_keys(self, k, target, curr, interval=SPEED_STEP_INTERVAL):
        rk, cnt = round_step(target - curr)
        cnt = min(cnt, 25)
        now_m = time.monotonic()
        with self.lock:
            self.key_busy = self.limit_init_adj = True
            self.key_busy_since = now_m
            self.cfg_target = self.last_applied = target
        threading.Thread(target=self._key_worker, args=(k, cnt, interval), daemon=True).start()
        return rk, cnt

    def _test_btn(self):
        self.alert_v.set("測試關門/AWS：執行按 T 鍵 3 次並按 Q 鍵 1 次...")
        threading.Thread(target=test_door_aws, daemon=True).start()

    def _set_auto_drive(self, enabled, reason=None):
        self.auto_drive = enabled
        with self.lock:
            self.last_applied = self.cand_lim = self.cfg_target = self.last_sig_key = self.last_arr_key = None
            self.cand_cnt = self.same_spd_cnt = 0
            self.limit_init_adj = self.red_braked = self.red_stopped_hold = False
            self.drive_just_enabled = enabled
            if enabled:
                for k in ("now_speed", "speed_limit", "arrsta", "signal", "distance"):
                    self.read_times.pop(k, None)
        def apply_btn():
            self.drv_btn.config(
                text="自動駕駛: 開" if self.auto_drive else "自動駕駛: 關",
                bg="#0d9488" if self.auto_drive else "#334155",
                fg="white" if self.auto_drive else "#f1f5f9",
            )
            if reason:
                self.alert_v.set(reason)
            else:
                self.alert_v.set("自動駕駛已啟用，立即監測限速並開始加速..." if self.auto_drive else "自動駕駛已關閉")
        if not self.stop_ev.is_set():
            self.root.after(0, apply_btn)

    def _toggle_drive(self):
        self._set_auto_drive(not self.auto_drive)

    def _set_fs(self, st):
        self.fullscreen = st
        self.root.attributes("-fullscreen", st)
        self.root.attributes("-topmost", self.topmost)
        self.fs_btn.config(text="離開全螢幕" if st else "全螢幕")

    def _toggle_mon(self):
        self.monitoring = self.remindUI = self.door_on = not self.monitoring
        if self.monitoring:
            self.mon_btn.config(text="暫停偵測", bg="#2563eb")
            self.badge.config(text="偵測中 (AWS/關門:開)", bg="#166534", fg="#dcfce7")
            self.detail_v.set("已恢復偵測（AWS 與自動關門已同步開啟）...")
        else:
            self.aws_trig = False
            self.door_closed_trig = False
            self.mon_btn.config(text="繼續偵測", bg="#d97706")
            self.badge.config(text="已暫停 (AWS/關門:關)", bg="#78350f", fg="#fef3c7")
            self.detail_v.set("偵測已暫停（AWS 與自動關門已同步關閉）")

    def _ui(self, **kw):
        mapping = {"target": self.target_v, "curr": self.curr_v, "now": self.now_v, "spd": self.spd_v, "nxt": self.next_v, "sig": self.sig_v, "det": self.detail_v, "alt": self.alert_v}
        def apply():
            for k, v in kw.items():
                if v is not None and k in mapping:
                    mapping[k].set(v)
        if not self.stop_ev.is_set():
            self.root.after(0, apply)

    def _poll(self, key, now, fn, default=None, interval=READ_INTERVAL):
        if (now - self.read_times.get(key, -1e9)) < interval:
            return default
        self.read_times[key] = now
        return fn()

    def _read_speed(self, sct, now):
        def _do():
            img = grab_rgb(sct, REGIONS["now_speed"])
            raw = ocr_img(img, "0123456789", 7) or ocr_img(img, "0123456789", 8)
            m = re.search(r"(\d+)", raw)
            val = int(m.group(1)) if m else None
            if val is not None and (val < 0 or val > MAX_LIMIT):
                val = None
            if val is not None and self.prev_spd is not None and abs(val - self.prev_spd) > MAX_SPD_JUMP:
                val = None
            if val == 0:
                self.zero_streak = self.zero_streak + 1 if has_bright(img) else 0
                spd = 0 if (self.zero_streak >= ZERO_READS or (self.prev_spd is not None and self.prev_spd <= 5)) else self.prev_spd
            else:
                self.zero_streak = 0
                spd = val if val is not None else self.prev_spd
            if spd is not None:
                if self.prev_spd is not None and spd != self.prev_spd:
                    new_dir = 1 if spd > self.prev_spd else -1
                    self.spd_change_streak = (self.spd_change_streak + 1) if new_dir == self.spd_change_dir else 1
                    self.spd_change_dir = new_dir
                    self.last_spd_change_t = now
                    self.same_spd_cnt = 1
                else:
                    self.same_spd_cnt += 1
                    if (now - self.last_spd_change_t) > SPD_CHANGING_WINDOW:
                        self.spd_change_dir = 0
                        self.spd_change_streak = 0
                self.prev_spd = spd
            return spd, f"Now Speed: {spd if spd is not None else (raw or '--')}"

        res = self._poll("now_speed", now, _do)
        in_win = (now - self.last_spd_change_t) <= SPD_CHANGING_WINDOW
        spd_changing = (self.spd_change_dir != 0) and in_win
        spd_moving_down = (self.spd_change_dir < 0) and (self.spd_change_streak >= CHANGE_STREAK_MIN) and in_win
        if res is not None:
            spd, now_disp = res
            return True, spd, spd_changing, spd_moving_down, now_disp
        return False, self.prev_spd, spd_changing, spd_moving_down, None

    def _read_arrsta(self, sct, now):
        def _do():
            raw = grab_dist_ocr(sct, REGIONS["arrsta"])
            norm = " ".join(raw.lower().replace(",", ".").replace(";", ".").replace(":", ".").split())
            at_plat = bool(re.search(r"\b(?:at\s*platform|platform)\b", norm))
            arr_mi, dist_lbl = parse_arrsta_dist(norm)

            raw_active = at_plat or (arr_mi is not None)
            if raw_active:
                self.arr_streak += 1
            else:
                self.arr_streak = 0

            active = self.arr_streak >= ARR_CONFIRM_READS
            eff_plat = active and at_plat
            eff_mi = arr_mi if active else None
            no_accel = eff_plat or (eff_mi is not None and eff_mi <= PLAT_NO_ACCEL_MI)

            plat_cap = plat_tag = None
            if active and self.auto_limit and eff_mi is not None:
                if eff_mi <= PLAT_50_MI:
                    plat_cap, plat_tag = 50, dist_lbl or f"in {eff_mi:g}mi"
                elif eff_mi <= PLAT_60_MI:
                    plat_cap, plat_tag = 60, dist_lbl or f"in {eff_mi:g}mi"

            if eff_plat:
                lbl = "At platform"
            elif active and dist_lbl:
                lbl = dist_lbl
            elif raw:
                lbl = f"-- [{raw[:14]}]"
            else:
                lbl = "--"

            if active:
                if self.spd_change_dir < 0:
                    self.plat_decel = True
            else:
                self.plat_decel = self.plat_braked = self.plat_t_done = False
            return active, eff_plat, f"Next Stop: {lbl}", plat_cap, plat_tag, no_accel

        res = self._poll("arrsta", now, _do)
        if res is not None:
            return (True,) + res
        return False, False, False, None, None, None, False

    def _resolve_limit(self, sct, now, spd, dist_mi, y_dots, r_dots, l_dots, g_dots, plat_cap, plat_tag):
        eff_y = y_dots or l_dots
        has_red = r_dots >= 1
        has_clear_sig = (y_dots >= 1) or (l_dots >= 1) or (g_dots >= 1)
        r_ratio = (dist_mi / spd) if (has_red and dist_mi is not None and spd and spd > 0) else None

        if spd == 0 and self.zero_streak >= ZERO_READS and has_red:
            self.red_stopped_hold = True
            self.red_braked = False
        elif self.red_stopped_hold and (not has_red) and has_clear_sig:
            self.red_stopped_hold = False

        if not has_red:
            self.red_braked = False

        force_45 = self.auto_limit and (not has_red) and (eff_y == 1)

        sig_cap = sig_tag = None
        if force_45:
            sig_cap, sig_tag = 45, "單黃訊號->強制上限45"
        elif (not has_red) and eff_y >= 2:
            sig_cap, sig_tag = 60, "兩粒黃/亮圓點->上限60"

        saved_disp = None
        if sig_cap is not None:
            if now - self.last_sig_save_t >= SIG_SAVE_INT:
                self.last_sig_save_t = now
                self.saved_sig_lim = sig_cap
                saved_disp = f"{sig_cap}"
        else:
            self.saved_sig_lim = None

        def _read_spd_lim():
            s_img = grab_rgb(sct, REGIONS["speed_limit"])
            txt = ocr_img(s_img, "0123456789") or ocr_img(s_img, "0123456789", psm=8)
            m_s = re.search(r"\b(\d{1,3})\b", txt)
            raw_n = int(m_s.group(1)) if m_s else None
            is_yel = has_color(s_img, "yellow")
            ocr_lim = raw_n if (raw_n is not None and MIN_LIMIT <= raw_n <= MAX_LIMIT) else None
            return raw_n, is_yel, ocr_lim

        lim_read = self._poll("speed_limit", now, _read_spd_lim)
        if lim_read is not None:
            raw_n, is_yel, ocr_lim = lim_read
            self._last_lim_read = (raw_n, is_yel, ocr_lim)
        elif hasattr(self, "_last_lim_read"):
            raw_n, is_yel, ocr_lim = self._last_lim_read
        else:
            raw_n = ocr_lim = None
            is_yel = False

        yel_lim = None
        if ocr_lim is not None:
            if is_yel:
                yel_lim = self.last_yel_lim = ocr_lim
                self.last_white_lim = None
            else:
                self.last_white_lim = ocr_lim
        elif is_yel and raw_n is not None and MIN_LIMIT <= raw_n <= MAX_LIMIT:
            yel_lim = self.last_yel_lim = raw_n
            self.last_white_lim = None

        eff_low = eff_low_tag = None
        base_other = resolve_tier(self.last_white_lim, yel_lim or self.last_yel_lim, sig_cap or self.saved_sig_lim, None)[0]
        if self.auto_limit:
            if force_45:
                self.last_white_lim = self.last_yel_lim = None
            elif plat_cap is not None:
                if base_other is not None and base_other < plat_cap:
                    eff_low, eff_low_tag = base_other, f"既有較低限速{base_other}（小於新限速{plat_cap}）"
                else:
                    eff_low, eff_low_tag = plat_cap, f"{plat_tag} 新限速{plat_cap}"
            else:
                if yel_lim is not None:
                    self.last_white_lim = None
                    self.last_yel_lim = yel_lim
                elif sig_cap is not None:
                    self.last_white_lim = None
                act_y = yel_lim if yel_lim is not None else self.last_yel_lim
                if act_y is not None and act_y < (sig_cap if sig_cap is not None else act_y):
                    self.last_white_lim = sig_cap = saved_disp = yel_lim = None
                    eff_low, eff_low_tag = act_y, f"更低黃色限速{act_y}"
            if sig_cap is not None or yel_lim is not None:
                self.last_white_lim = None

        norm_lim = None if (self.auto_limit and (force_45 or eff_low is not None or yel_lim is not None or sig_cap is not None)) else self.last_white_lim
        target, src = resolve_tier(norm_lim, yel_lim, sig_cap, eff_low)

        if force_45:
            target, src, disp = 45, "signal", "45"
        else:
            cands = [v for v in (yel_lim, self.last_yel_lim, sig_cap, self.saved_sig_lim) if v is not None]
            if plat_cap is not None and target == plat_cap and (yel_lim is not None or self.last_yel_lim is not None):
                disp = f"{target} (黃)"
            elif ocr_lim is not None and not is_yel and cands and ocr_lim < max(cands):
                target, src, disp = ocr_lim, "limit", f"{ocr_lim}"
            elif self.view_mode == "yellow":
                cy = yel_lim if yel_lim is not None else self.last_yel_lim
                target, src, disp = (cy, "yellow", f"{cy} (黃)") if cy is not None else (None, "none", "--")
            elif self.view_mode == "signal":
                cs = sig_cap if sig_cap is not None else self.saved_sig_lim
                target, src, disp = (cs, "signal", f"{cs}") if cs is not None else (None, "none", "--")
            elif self.auto_limit and target is not None:
                if src == "lower":
                    is_y = (yel_lim is not None or self.last_yel_lim is not None) and (target == (yel_lim if yel_lim is not None else self.last_yel_lim))
                    disp = f"{target} (黃)" if is_y else f"{target}"
                elif src == "signal" and saved_disp is not None:
                    disp = saved_disp
                else:
                    disp = f"{target} (黃)" if src == "yellow" else f"{target}"
            else:
                val = norm_lim if norm_lim is not None else ocr_lim
                disp = f"{val}" if val is not None else "--"

        return {
            "disp": disp,
            "target": target,
            "src": src,
            "sig_cap": sig_cap,
            "sig_tag": sig_tag,
            "low_tag": eff_low_tag,
            "force_45": force_45,
            "has_red": has_red,
            "red_zero": False,
            "red_hold": self.red_stopped_hold and has_red,
            "r_ratio": r_ratio,
        }

    def _loop(self):
        last_dots = (0, 0, 0, 0)
        last_dist_mi = None
        last_sig_disp = "Signal: --"
        last_arr_state = (False, False, "Next Stop: --", None, None, False)
        last_c_hms = None

        with mss.mss() as sct:
            while not self.stop_ev.is_set():
                if not self.monitoring:
                    time.sleep(0.15)
                    continue
                try:
                    now = time.monotonic()

                    # 若 key_busy 超過上限時間仍未釋放，強制解鎖避免後續指令無法觸發
                    with self.lock:
                        if self.key_busy and self.key_busy_since > 0 and (now - self.key_busy_since) > KEY_WORKER_MAX_SEC:
                            self.key_busy = False
                            self.key_busy_since = 0.0
                            self.last_act_t = now

                    if self.remindUI:
                        remind_raw = self._poll("remindUI", now, lambda: grab_ocr(sct, REGIONS["remindUI"], inv=True))
                        if remind_raw is not None:
                            remind_n = " ".join(remind_raw.lower().split())
                            if "cancel aws" in remind_n or ("cancel" in remind_n and "aws" in remind_n):
                                if not self.aws_trig:
                                    self.aws_trig = True
                                    threading.Thread(target=press_key, args=("q", 0.06), daemon=True).start()
                                    self._ui(alt=f"偵測到 Cancel AWS（{remind_raw}），已按 Q 鍵")
                            else:
                                self.aws_trig = False

                            if "door closed" in remind_n or ("door" in remind_n and "closed" in remind_n):
                                if not self.door_closed_trig:
                                    self.door_closed_trig = True
                                    self.plat_braked = self.plat_decel = self.plat_t_done = False
                                    self._reset_targets(True, False)
                                    with self.lock:
                                        self.door_closed_fast_start = True
                                        for k in ("now_speed", "speed_limit", "arrsta", "signal", "distance"):
                                            self.read_times.pop(k, None)
                                    if not self.auto_drive:
                                        self._set_auto_drive(True, f"remindUI 偵測到 Door Closed（{remind_raw}），立即監測限速並開始按 W")
                                    else:
                                        self._ui(alt=f"remindUI 偵測到 Door Closed（{remind_raw}），立即監測限速並開始按 W")
                            else:
                                self.door_closed_trig = False

                    door_closed_now = self.door_closed_fast_start
                    if door_closed_now:
                        self.door_closed_fast_start = False

                    just_started = self.drive_just_enabled
                    if just_started:
                        self.drive_just_enabled = False

                    if door_closed_now or just_started:
                        with self.lock:
                            for k in ("now_speed", "speed_limit", "arrsta", "signal", "distance"):
                                self.read_times.pop(k, None)

                    spd_ok, spd, spd_changing, spd_moving_down, now_disp = self._read_speed(sct, now)

                    zero_spd_now = bool(self.auto_drive and spd == 0)
                    fast_accel_trigger = bool(door_closed_now or just_started or zero_spd_now)
                    if fast_accel_trigger:
                        with self.lock:
                            for k in ("speed_limit", "arrsta", "signal", "distance"):
                                self.read_times.pop(k, None)

                    arr_ok, a_act, a_plat, a_nxt, a_plat_cap, a_plat_tag, a_no_acc = self._read_arrsta(sct, now)
                    if arr_ok:
                        last_arr_state = (a_act, a_plat, a_nxt, a_plat_cap, a_plat_tag, a_no_acc)
                    arr_act, at_plat, nxt_disp, plat_cap, plat_tag, no_accel = last_arr_state

                    dots_read = self._poll("signal", now, lambda: count_dots(grab_rgb(sct, REGIONS["signal"])))
                    if dots_read is not None:
                        last_dots = dots_read
                    y_dots, r_dots, l_dots, g_dots = last_dots

                    dist_read = self._poll("distance", now, lambda: grab_dist_ocr(sct, REGIONS["distance"]))
                    if dist_read is not None:
                        p_mi, p_unit, p_m = parse_signal_distance(dist_read, allow_plain_meters=arr_act)
                        last_dist_mi = p_mi
                        if p_unit == "m" and p_m is not None:
                            last_sig_disp = f"Signal: {p_m:g} m"
                        elif p_unit == "mi" and p_mi is not None:
                            last_sig_disp = f"Signal: {p_mi:g} mi"
                        elif dist_read:
                            last_sig_disp = f"Signal: -- [{dist_read[:14]}]"
                        else:
                            last_sig_disp = "Signal: --"
                    dist_mi = last_dist_mi
                    sig_disp = last_sig_disp

                    lim = self._resolve_limit(sct, now, spd, dist_mi, y_dots, r_dots, l_dots, g_dots, plat_cap, plat_tag)
                    self._ui(
                        now=now_disp if spd_ok else None,
                        spd=lim["disp"],
                        nxt=nxt_disp if arr_ok else None,
                        sig=sig_disp if dist_read is not None else None,
                    )

                    red_started = arr_started = plat_started = False
                    if zero_spd_now and lim["has_red"]:
                        self._ui(alt="現時速度為 0 且偵測到紅燈訊號，暫停按 W 起步")
                    elif zero_spd_now and lim["target"] is None:
                        self._ui(alt="現時速度為 0，正在辨識目標限速中...")
                    elif lim["red_hold"] and spd == 0 and not self.auto_drive:
                        self._ui(alt="紅燈停定狀態（比照停站機制），等待訊號轉為黃色、白色或綠色...")

                    if not red_started and not lim["red_hold"] and plat_cap is not None and lim["target"] is not None and spd is not None and spd > lim["target"]:
                        fkey = f"{lim['low_tag']}:{lim['target']}"
                        with self.lock:
                            can_run = not self.key_busy and (fkey != self.last_arr_key or (now - self.last_act_t) >= SPEED_CHANGE_COOLDOWN * 1.5) and (now - self.last_act_t) >= SPEED_CHANGE_COOLDOWN
                            if can_run:
                                self.last_arr_key = fkey
                        if can_run:
                            rk, cnt = self._start_keys(BRAKE_KEY, lim["target"], spd)
                            self._ui(spd=f"{lim['target']}", alt=f"進站新限速（{lim['low_tag']}）生效，現速 {spd} > {lim['target']}，按 {BRAKE_KEY.upper()} 鍵 {cnt} 次降至 {lim['target']}（約 {rk}mph）")
                            arr_started = True
                    elif not lim["red_zero"] and (plat_cap is None or lim["target"] is None or (spd is not None and spd <= lim["target"])):
                        self.last_arr_key = None

                    stop_zone_active = (not fast_accel_trigger and arr_act) or (self.auto_limit and lim["has_red"] and not fast_accel_trigger)
                    is_stopped = (spd == 0) and (self.zero_streak >= STOP_CONFIRM_READS) and (self.spd_change_dir == 0)
                    if self.auto_limit and not red_started and not arr_started and not lim["red_hold"] and stop_zone_active and spd is not None:
                        if is_stopped:
                            self.plat_braked = False
                            self.red_braked = False
                            if at_plat and not self.plat_t_done:
                                self.plat_t_done = True
                                threading.Thread(target=press_key, args=("t", 0.04), daemon=True).start()
                                self._ui(alt="At platform 且確認車輛已停定，已立即按 T 鍵開門")
                        elif spd > 0:
                            ratio = dist_mi / spd if (dist_mi is not None and spd > 0) else None
                            r_hit = in_plat_zone(ratio)
                            c_hit = dist_mi is not None and dist_mi < PLAT_CLOSE_MI
                            o_hit = spd > PLAT_BRAKE_SPD
                            braked_flag = self.plat_braked if arr_act else self.red_braked
                            src_lbl = "ArrSta" if arr_act else "紅燈訊號"
                            if (r_hit or c_hit or o_hit) and not braked_flag:
                                if c_hit:
                                    dm = dist_mi * METERS_PER_MILE
                                    rsn, tag = f"{src_lbl} 生效且距離 {dm:.0f}m < {PLAT_CLOSE_METERS:.0f}m（現速 {spd}）", f"stop_close_m:{spd}:{dm:.0f}"
                                elif r_hit:
                                    rsn, tag = f"{src_lbl} 生效且距離/現速={ratio:.4f}（3~3.5 或 0.003~0.0035）", f"stop_ratio_0:{spd}:{ratio:.4f}"
                                else:
                                    rsn, tag = f"{src_lbl} 生效且現速 {spd} > {PLAT_BRAKE_SPD}", f"stop_over45_0:{spd}"
                                if arr_act:
                                    self.plat_braked = self.plat_decel = True
                                if lim["has_red"]:
                                    self.red_braked = True
                                with self.lock:
                                    self.last_sig_key = tag
                                rk, cnt = self._start_keys(BRAKE_KEY, 0, spd)
                                self._ui(spd="0", alt=f"{rsn}，開始按 {BRAKE_KEY.upper()} 鍵 {cnt} 次將速度減至 0（約 {rk}mph）")
                                plat_started = True

                    tgt, src = lim["target"], lim["src"]
                    allow_drv = self.auto_drive and (self.auto_limit or self.view_mode != "current")
                    blocking_stop = (lim["red_hold"] and not fast_accel_trigger) or (at_plat and self.plat_braked and not fast_accel_trigger)
                    allow_spd_adj = not (red_started or arr_started or plat_started or blocking_stop or spd_moving_down)
                    if allow_spd_adj and allow_drv and tgt is not None and spd is not None:
                        has_low = src == "lower"
                        has_sig = lim["sig_cap"] is not None or src == "signal"
                        valid = (MIN_LIMIT <= tgt <= MAX_LIMIT) or (tgt == 0 and (has_sig or lim["red_zero"]))
                        if valid and spd != tgt and not (spd < tgt and lim["red_zero"]):
                            min_r = 1 if (fast_accel_trigger or has_low or lim["force_45"]) else STABLE_READS
                            act_k = act_lbl = None
                            with self.lock:
                                if zero_spd_now or (self.cfg_target is not None and self.cfg_target != tgt):
                                    self.cfg_target = None
                                    self.limit_init_adj = False
                                if tgt == self.cand_lim:
                                    self.cand_cnt += 1
                                else:
                                    self.cand_lim, self.cand_cnt, self.cfg_target, self.limit_init_adj = tgt, 1, None, False
                                stalled_under = (not spd_changing) and (spd < tgt) and (self.same_spd_cnt >= STALL_READS)
                                if stalled_under:
                                    self.cfg_target = None
                                    self.limit_init_adj = False
                                ramping_under = spd_changing and spd <= tgt
                                if ramping_under:
                                    self.cfg_target = tgt
                                handled = (not zero_spd_now) and self.cfg_target == tgt and spd <= tgt
                                rk, pc = round_step(tgt - spd)
                                near_tgt_skip = (not zero_spd_now) and abs(rk - tgt) <= 1
                                cooldown_ok = fast_accel_trigger or ((now - self.last_act_t) >= SPEED_CHANGE_COOLDOWN)
                                if not near_tgt_skip and not ((not zero_spd_now and self.key_busy) or ramping_under or handled) and self.cand_cnt >= min_r and cooldown_ok:
                                    if spd > tgt:
                                        act_k = BRAKE_KEY
                                    elif spd < tgt and not self.limit_init_adj and (fast_accel_trigger or (not arr_act and not no_accel)) and not lim["has_red"] and not (lim["force_45"] and spd >= 45):
                                        act_k = ACCEL_KEY
                                    if act_k:
                                        self.last_sig_key = f"{src}:{tgt}->{spd}"
                                        stall_tag = "現速維持不動且低於限速，" if (act_k == ACCEL_KEY and stalled_under) else ""
                                        note = (
                                            f"{lim['sig_tag']}，" if lim["force_45"]
                                            else f"進站限速（{lim['low_tag']}）生效，" if has_low
                                            else f"{lim['sig_tag'] or '訊號限速生效'}，" if src == "signal"
                                            else "黃色限速生效，" if src == "yellow" else stall_tag
                                        )
                                        diff = tgt - spd
                                        act_lbl = f"{note}現速 {spd} -> 限速 {tgt}（差值 {diff:+d}，計算值 {rk}mph），按 {'S 鍵減回' if act_k == BRAKE_KEY else 'W 鍵加回'} {pc} 次"
                            if act_k:
                                self._start_keys(act_k, tgt, spd, SPEED_STEP_INTERVAL)
                                self._ui(alt=f"自動駕駛：{act_lbl}")

                    cur_raw = self._poll("current_hms", now, lambda: grab_ocr(sct, REGIONS["current_hms"], "0123456789:"))
                    if cur_raw is not None:
                        m_cur = re.search(r"(\d{1,2}:\d{2}:\d{2})", cur_raw)
                        if m_cur:
                            last_c_hms = m_cur.group(1)
                    c_hms = last_c_hms

                    dep_raw = self._poll("depart", now, lambda: grab_ocr(sct, REGIONS["depart"]))
                    if dep_raw is not None:
                        self._has_depart = "depart" in dep_raw.lower()
                    has_depart = getattr(self, "_has_depart", False)

                    if has_depart:
                        def _read_target():
                            ex_txt = ocr_img(grab_rgb(sct, REGIONS["expt_depart"]))
                            tgt_txt = grab_ocr(sct, REGIONS["target_hm"])
                            ex_sec = extract_expt_time(ex_txt) or extract_expt_time(tgt_txt)
                            if ex_sec is not None:
                                return ex_sec, True
                            m_tgt = re.search(r"(\d{1,2}:\d{2})", tgt_txt)
                            return (parse_sec(m_tgt.group(1)) if m_tgt else None), False

                        tgt_read = self._poll("target_hm", now, _read_target)
                        if tgt_read is not None:
                            self._last_tgt_read = tgt_read
                        t_sec, use_ex = getattr(self, "_last_tgt_read", (None, False))
                        c_sec = parse_sec(c_hms, True) if c_hms else None

                        if t_sec is not None and c_sec is not None:
                            n_tgt = f"{t_sec // 3600:02d}:{(t_sec % 3600) // 60:02d}"
                            diff_s = c_sec - t_sec + (86400 if c_sec - t_sec < -43200 else 0)
                            closed = self.notified_hm == n_tgt
                            if self.door_on and diff_s >= 1 and not closed:
                                self.notified_hm = n_tgt
                                self.plat_braked = self.plat_decel = self.plat_t_done = False
                                threading.Thread(target=press_t3, daemon=True).start()
                                self._ui(target=n_tgt, curr=c_hms, det=f"時間已同步，延遲 0.5 秒後按 T 鍵 3 次（目標 {n_tgt}，來源 {'Expt.' if use_ex else 'target_hm'}），持續偵測 Current 時間", alt=f"上次按 T：{n_tgt}（於 {c_hms}，延遲 0.5 秒）")
                            else:
                                det = f"已完成關門（目標 {n_tgt}），持續偵測 Current 時間（{c_hms}）" if closed else (f"已偵測到 Expt.，出發時間已替換為 {n_tgt}" if use_ex else f"已偵測到 Depart，目標 {n_tgt}，持續偵測 Current 時間")
                                self._ui(target=n_tgt, curr=c_hms, det=det)
                        else:
                            self._ui(curr=c_hms, det="已偵測到 Depart，持續偵測 Current 時間與等待清晰目標時間...")
                    else:
                        self.notified_hm = None
                        self._ui(
                            target="--:--",
                            curr=c_hms,
                            det=f"等待畫面出現 Depart...（持續偵測 Current 時間：{c_hms}）" if c_hms else "等待畫面出現 Depart...",
                        )
                except Exception as e:
                    self._ui(det=f"讀取錯誤：{e}")
                time.sleep(LOOP_SLEEP)

    def _close(self):
        self.stop_ev.set()
        self.root.destroy()


if __name__ == "__main__":
    r = tk.Tk()
    BRMonitorApp(r)
    r.mainloop()
