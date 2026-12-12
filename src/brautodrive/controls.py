"""Keyboard input simulation and driving decision helper functions."""

import time

from .config import DOOR_DELAY, STEP_MPH
from .input_backend import get_key_sender


def round_step(delta):
    diff = abs(delta)
    if diff <= 0:
        return 0, 0
    steps = max(1, int(round(diff / STEP_MPH)))
    return steps * STEP_MPH, steps


def in_plat_zone(ratio):
    return ratio is not None and ((0.003 <= ratio <= 0.0035) or (3.0 <= ratio <= 3.5))


def resolve_tier(norm_lim, yel_lim=None, sig_lim=None, low_lim=None):
    for val, src in ((low_lim, "lower"), (sig_lim, "signal"), (yel_lim, "yellow"), (norm_lim, "limit")):
        if val is not None:
            return val, src
    return None, "none"


class SpeedLimitDebouncer:
    """Temporal filter for speed-limit OCR to reject single-frame glitches (e.g. 110 -> 10)."""

    def __init__(
        self,
        normal_reads: int = 2,
        large_drop_reads: int = 3,
        large_drop_mph: int = 40,
        initial_reads: int = 1,
    ) -> None:
        self.normal_reads = max(1, int(normal_reads))
        self.large_drop_reads = max(1, int(large_drop_reads))
        self.large_drop_mph = large_drop_mph
        self.initial_reads = max(1, int(initial_reads))
        self.confirmed = None
        self.confirmed_yel = False
        self.pending = None
        self.pending_yel = False
        self.pending_cnt = 0

    def reset(self) -> None:
        self.confirmed = None
        self.confirmed_yel = False
        self.pending = None
        self.pending_yel = False
        self.pending_cnt = 0

    def update(self, val, is_yel: bool):
        if val is None:
            self.pending = None
            self.pending_yel = False
            self.pending_cnt = 0
            return None, False
        if self.confirmed is None:
            if self.initial_reads <= 1:
                self.confirmed = val
                self.confirmed_yel = is_yel
                self.pending = None
                self.pending_cnt = 0
                return val, is_yel
            if val == self.pending and is_yel == self.pending_yel:
                self.pending_cnt += 1
            else:
                self.pending = val
                self.pending_yel = is_yel
                self.pending_cnt = 1
            if self.pending_cnt >= self.initial_reads:
                self.confirmed = val
                self.confirmed_yel = is_yel
                self.pending = None
                self.pending_cnt = 0
                return val, is_yel
            return None, False
        if val == self.confirmed and is_yel == self.confirmed_yel:
            self.pending = None
            self.pending_cnt = 0
            return val, is_yel
        if val == self.pending and is_yel == self.pending_yel:
            self.pending_cnt += 1
        else:
            self.pending = val
            self.pending_yel = is_yel
            self.pending_cnt = 1
        need = (
            self.large_drop_reads
            if (not is_yel and (self.confirmed - val) >= self.large_drop_mph)
            else self.normal_reads
        )
        if self.pending_cnt >= need:
            self.confirmed = val
            self.confirmed_yel = is_yel
            self.pending = None
            self.pending_cnt = 0
            return val, is_yel
        return self.confirmed, self.confirmed_yel


def press_key(key, hold=0.06):
    get_key_sender().press_key(key, hold=hold)


def hold_key_until(
    key,
    should_release,
    *,
    min_hold=0.25,
    max_hold=5.0,
    poll_interval=0.04,
):
    return get_key_sender().hold_key_until(
        key,
        should_release,
        min_hold=min_hold,
        max_hold=max_hold,
        poll_interval=poll_interval,
    )


def _sleep_interruptible(seconds: float, stop_ev=None) -> bool:
    """Sleep for ``seconds`` unless ``stop_ev`` is set. Returns False if cancelled."""
    if seconds <= 0:
        return stop_ev is None or not stop_ev.is_set()
    if stop_ev is not None:
        return not stop_ev.wait(seconds)
    time.sleep(seconds)
    return True


def press_t3(stop_ev=None, interval=0.10, delay=DOOR_DELAY):
    if delay > 0 and not _sleep_interruptible(delay, stop_ev):
        return
    if stop_ev is not None and stop_ev.is_set():
        return
    with get_key_sender().target_window():
        for i in range(3):
            if stop_ev is not None and stop_ev.is_set():
                return
            press_key("t")
            if i < 2 and not _sleep_interruptible(interval, stop_ev):
                return


def test_door_aws():
    with get_key_sender().target_window():
        press_t3(delay=0.0)
        time.sleep(0.12)
        press_key("q", 0.06)
