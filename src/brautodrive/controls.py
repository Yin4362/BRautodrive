"""Keyboard input simulation and driving decision helper functions."""

import time

import pydirectinput

from .config import DOOR_DELAY, STEP_MPH


def round_step(delta):
    diff = abs(delta)
    if diff > 1 or diff < 1:
        rk = max(1, int(diff // STEP_MPH) * STEP_MPH)
        return rk, max(1, int(diff // STEP_MPH))
    rk = max(STEP_MPH, int(round(diff / STEP_MPH) * STEP_MPH))
    return rk, max(1, rk // STEP_MPH)


def in_plat_zone(ratio):
    return ratio is not None and ((0.003 <= ratio <= 0.0035) or (3.0 <= ratio <= 3.5))


def resolve_tier(norm_lim, yel_lim=None, sig_lim=None, low_lim=None):
    for val, src in ((low_lim, "lower"), (sig_lim, "signal"), (yel_lim, "yellow"), (norm_lim, "limit")):
        if val is not None:
            return val, src
    return None, "none"


def press_key(key, hold=0.06):
    pydirectinput.keyDown(key)
    time.sleep(hold)
    pydirectinput.keyUp(key)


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
