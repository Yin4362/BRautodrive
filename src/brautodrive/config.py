"""Configuration constants and screen capture regions for BRautodrive.

Note: Default REGIONS coordinates are calibrated for 3840x2160 (4K) resolution.
"""

RAW_REGIONS = {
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
}

REGIONS = {
    k: {"left": x1, "top": y1, "width": x2 - x1, "height": y2 - y1}
    for k, (x1, y1, x2, y2) in RAW_REGIONS.items()
}

# Window dimensions
WIN_W, WIN_H = 840, 580

# Advanced throttle closed-loop update interval (seconds)
ADV_CONTROL_INTERVAL = 0.45

# Speed & distance thresholds
MIN_LIMIT, MAX_LIMIT = 5, 250
OVERSPEED_BRAKE_MARGIN_MPH = 5.0  # 超過目標速限 <= 5 mph 時僅滑行不煞車
MAX_SPD_JUMP = 25  # 單次輪詢允許的最大合理速度跳變（mph）
PLAT_BRAKE_SPD, PLAT_CLOSE_SPD = 45, 35
METERS_PER_MILE = 1609.344
PLAT_CLOSE_METERS = 70.0
PLAT_CLOSE_MI = PLAT_CLOSE_METERS / METERS_PER_MILE
PLAT_50_MI = 0.38  # 距離車站尚餘約 0.35mi 以下改以 50 為新限速（含 OCR 微幅誤差）
PLAT_60_MI = 0.85  # 距離車站尚餘約 0.8mi 以下改以 60 為新限速（含 OCR 微幅誤差）
PLAT_NO_ACCEL_MI = 0.20  # 距離車站尚餘 0.2mi 以下禁止加速

# Debounce & confirmation counts
ARR_CONFIRM_READS = 3  # arrsta 需連續 3 次明確符合進站條件才視為生效，避免誤觸發
CHANGE_STREAK_MIN = 2  # now_speed 連續同向變化次數門檻
STABLE_READS, ZERO_READS, STALL_READS = 1, 2, 2
STOP_CONFIRM_READS = 2  # 確認完全停定需連續讀到 0 的次數

# Polling & timing intervals (seconds)
SPEED_CHANGE_COOLDOWN, SIG_SAVE_INT = 0.6, 0.8
READ_INTERVAL = 0.25  # 加快各區域讀取更新間隔（秒）
SPEED_LIMIT_READ_INTERVAL = 0.12  # 限速區域提高更新頻率（秒）
LOOP_SLEEP = 0.10  # 主迴圈反應間隔（秒）
SPD_CHANGING_WINDOW = 0.9  # 判定速度仍在上升/下降的觀察時間窗（秒）

# Key simulation settings
STEP_MPH, DOOR_DELAY = 5, 0.5
ACCEL_KEY, BRAKE_KEY = "w", "s"
SPEED_STEP_INTERVAL, SPEED_HOLD_TIME = 0.11, 0.06
KEY_WORKER_MAX_SEC = 6.0  # 單次按鍵序列最長允許時間，防止異常卡死
