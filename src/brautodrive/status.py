"""Live multi-status badge computation and bounded status event log."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import threading
import time
from typing import Optional


@dataclass(frozen=True)
class StatusBadge:
    """A single active status pill displayed in the UI."""

    key: str
    text: str
    bg: str
    fg: str


@dataclass
class StatusSnapshot:
    """Current runtime flags used to compute simultaneous live status badges."""

    monitoring: bool = True
    auto_drive: bool = False
    auto_limit: bool = True
    throttle_mode: str = "arcade"
    eb_active: bool = False
    has_red: bool = False
    red_hold: bool = False
    shunt_sig: bool = False
    stop_mark: bool = False
    at_plat: bool = False
    arr_act: bool = False
    arr_mi: Optional[float] = None
    is_pass_station: bool = False
    creep_active: bool = False
    open_doors_ready: bool = False
    doors_open: bool = False
    close_doors_ready: bool = False
    signal_bell_ready: bool = False
    door_prompt_seen: bool = False
    aws_trig: bool = False
    aws_caution: bool = False
    yellow_limit: Optional[int] = None
    sig_cap: Optional[int] = None
    ato_regime: Optional[str] = None
    key_busy: bool = False


def compute_status_badges(snap: StatusSnapshot) -> tuple[StatusBadge, ...]:
    """Return all currently active status badges in display priority order."""
    badges: list[StatusBadge] = []

    if not snap.monitoring:
        badges.append(StatusBadge("paused", "偵測已暫停", "#78350f", "#fef3c7"))

    if snap.auto_drive:
        badges.append(StatusBadge("auto_drive", "自動駕駛", "#0d9488", "#f0fdfa"))

    if not snap.auto_limit:
        badges.append(StatusBadge("limit_off", "自動限速:關", "#475569", "#e2e8f0"))

    if snap.eb_active:
        badges.append(StatusBadge("eb", "緊急煞車 (EB)", "#991b1b", "#ffffff"))

    if snap.red_hold:
        badges.append(StatusBadge("red_hold", "紅燈停車等待", "#991b1b", "#fee2e2"))
    elif snap.has_red:
        badges.append(StatusBadge("red_sig", "紅燈訊號", "#b91c1c", "#fee2e2"))

    if snap.aws_trig:
        badges.append(StatusBadge("aws", "AWS 觸發", "#b45309", "#fef3c7"))
    elif snap.aws_caution:
        badges.append(StatusBadge("aws_caution", "AWS 注意", "#a16207", "#fef08a"))

    if snap.creep_active:
        badges.append(StatusBadge("creep", "微調前進", "#7c3aed", "#f3e8ff"))

    if snap.signal_bell_ready:
        badges.append(StatusBadge("signal_bell", "訊號鈴 (Signal Bell)", "#0f766e", "#ccfbf1"))
    elif snap.close_doors_ready:
        badges.append(StatusBadge("close_doors", "上客完成 / 可關門", "#0f766e", "#ccfbf1"))
    elif snap.doors_open:
        badges.append(StatusBadge("doors_open", "車門開啟 (上客中)", "#0284c7", "#e0f2fe"))
    elif snap.open_doors_ready:
        badges.append(StatusBadge("open_doors", "可開門 (Open Doors)", "#0369a1", "#e0f2fe"))
    elif snap.door_prompt_seen:
        badges.append(StatusBadge("door_prompt", "車門提示", "#0369a1", "#e0f2fe"))

    if snap.shunt_sig:
        badges.append(StatusBadge("shunt_sig", "調車訊號 (SHUNT)", "#0e7490", "#cffafe"))

    if snap.stop_mark:
        badges.append(StatusBadge("stop_mark", "停車標", "#c2410c", "#ffedd5"))

    if snap.at_plat:
        badges.append(StatusBadge("at_plat", "At Platform", "#1d4ed8", "#dbeafe"))
    elif snap.arr_act:
        arr_txt = f"進站 {snap.arr_mi:.2f}mi" if snap.arr_mi is not None else "進站停靠"
        badges.append(StatusBadge("arriving", arr_txt, "#1e40af", "#dbeafe"))
    elif snap.is_pass_station:
        badges.append(StatusBadge("pass_sta", "通過車站", "#334155", "#cbd5e1"))

    if snap.yellow_limit is not None:
        badges.append(StatusBadge("yel_lim", f"黃色限速 {snap.yellow_limit}", "#a16207", "#fef9c3"))

    if snap.sig_cap is not None:
        badges.append(StatusBadge("sig_cap", f"訊號上限 {snap.sig_cap}", "#92400e", "#fef3c7"))

    if snap.throttle_mode == "advanced" and snap.auto_drive and snap.ato_regime:
        badges.append(StatusBadge("ato_regime", f"ATO: {snap.ato_regime}", "#6d28d9", "#ede9fe"))

    if snap.key_busy:
        badges.append(StatusBadge("key_busy", "按鍵執行中", "#0f766e", "#ccfbf1"))

    if not badges:
        badges.append(StatusBadge("idle", "待機 / 正常巡航", "#334155", "#cbd5e1"))

    return tuple(badges)


def infer_log_level(message: str) -> str:
    """Infer severity tag ('error', 'warn', 'action', 'info') from status text."""
    if any(tok in message for tok in ("失敗", "錯誤")):
        return "error"
    if any(tok in message for tok in ("自動關閉", "關閉柴油", "關閉電池")):
        return "action"
    if any(tok in message for tok in ("紅燈", "AWS", "未偵測到", "暫停", "關閉")):
        return "warn"
    if any(
        tok in message
        for tok in (
            "按 ",
            "進階油門",
            "自動駕駛",
            "已套用",
            "已儲存",
            "已切換",
            "已開啟",
            "Door Closed",
            "測試關門",
        )
    ):
        return "action"
    return "info"


@dataclass
class LogEntry:
    """A single timestamped line in the multi-status event log."""

    timestamp: str
    message: str
    level: str = "info"
    count: int = 1

    def format(self) -> str:
        suffix = f" (x{self.count})" if self.count > 1 else ""
        return f"[{self.timestamp}] {self.message}{suffix}"


class StatusLogBuffer:
    """Bounded status log that collapses rapid consecutive identical messages."""

    def __init__(self, max_entries: int = 100, dedup_window_s: float = 5.0) -> None:
        self.max_entries = max(1, int(max_entries))
        self.dedup_window_s = max(0.0, float(dedup_window_s))
        self._lock = threading.RLock()
        self._entries: deque[LogEntry] = deque(maxlen=self.max_entries)
        self._last_time: float = -1e9

    @property
    def entries(self) -> tuple[LogEntry, ...]:
        with self._lock:
            return tuple(
                LogEntry(e.timestamp, e.message, e.level, e.count)
                for e in self._entries
            )

    def append(
        self,
        message: str,
        level: Optional[str] = None,
        now: Optional[float] = None,
        timestamp: Optional[str] = None,
    ) -> tuple[bool, bool]:
        """Add a status message.

        Returns ``(changed, updated_last)`` where ``updated_last`` is True when
        an identical recent entry was incremented in place instead of appending
        a new line.
        """
        clean = message.strip()
        if not clean:
            return False, False

        ts = timestamp if timestamp is not None else time.strftime("%H:%M:%S")
        t_now = time.monotonic() if now is None else float(now)
        lvl = level or infer_log_level(clean)

        with self._lock:
            if (
                self._entries
                and self._entries[-1].message == clean
                and self._entries[-1].level == lvl
                and (t_now - self._last_time) <= self.dedup_window_s
            ):
                self._entries[-1].count += 1
                self._entries[-1].timestamp = ts
                self._last_time = t_now
                return True, True

            self._entries.append(LogEntry(timestamp=ts, message=clean, level=lvl, count=1))
            self._last_time = t_now
            return True, False

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._last_time = -1e9
