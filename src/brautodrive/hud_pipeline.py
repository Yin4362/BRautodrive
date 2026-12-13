"""Headless HUD filtering, distance-guard, and route-loop state for BRautodrive.

Extracted from ``ui.py`` so safety-critical OCR jump filters, distance teleport
guards, HUD occlusion checks, and per-route loop state can be reset atomically
across GoA4 legs and unit-tested directly without Tkinter.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from .config import MAX_SPD_JUMP, METERS_PER_MILE


def default_live_flags() -> dict[str, Any]:
    """Return a clean default ``_live_flags`` dictionary."""
    return {
        "has_red": False,
        "red_hold": False,
        "shunt_sig": False,
        "stop_mark": False,
        "at_plat": False,
        "arr_act": False,
        "arr_mi": None,
        "sig_cap": None,
    }


@dataclass
class HudLoopState:
    """Mutable HUD/signal tracking state owned by the monitoring loop.

    Resetting this dataclass in ``_reset_route_state()`` prevents stale
    distance, platform, or signal readings from leaking across GoA4 legs.
    """

    last_dots: tuple[int, int, int, int] = (0, 0, 0, 0)
    last_stop_mark: bool = False
    last_shunt_sig: bool = False
    last_sig_ink: bool = False
    last_dist_mi: Optional[float] = None
    last_dist_t: float = 0.0
    last_valid_dist_m: Optional[float] = None
    last_valid_dist_t: float = 0.0
    dist_drop_cand_m: Optional[float] = None
    dist_drop_streak: int = 0
    dist_none_streak: int = 0
    prev_has_red_sig: bool = False
    red_appeared_t: float = 0.0
    red_close_confirm: int = 0
    last_sig_disp: str = "Signal: --"
    last_arr_state: tuple = field(
        default_factory=lambda: (False, False, "Next Stop: --", None, None, False, None)
    )
    last_c_hms: Optional[str] = None
    last_full_frame_t: float = 0.0

    def reset(self) -> None:
        """Reset all route-scoped HUD state to clean initial values."""
        self.last_dots = (0, 0, 0, 0)
        self.last_stop_mark = False
        self.last_shunt_sig = False
        self.last_sig_ink = False
        self.last_dist_mi = None
        self.last_dist_t = 0.0
        self.last_valid_dist_m = None
        self.last_valid_dist_t = 0.0
        self.dist_drop_cand_m = None
        self.dist_drop_streak = 0
        self.dist_none_streak = 0
        self.prev_has_red_sig = False
        self.red_appeared_t = 0.0
        self.red_close_confirm = 0
        self.last_sig_disp = "Signal: --"
        self.last_arr_state = (False, False, "Next Stop: --", None, None, False, None)
        self.last_c_hms = None


def filter_speed_reading(
    val: Optional[int],
    prev_spd: Optional[int],
    jump_cand: Optional[int],
    jump_streak: int,
    *,
    max_jump: int = MAX_SPD_JUMP,
) -> tuple[Optional[int], Optional[int], int]:
    """Reject single-frame OCR speed jump glitches and digit-truncation drops.

    Returns ``(accepted_val_or_None, next_jump_cand, next_jump_streak)``.
    """
    if val is not None and prev_spd is not None and abs(val - prev_spd) > max_jump:
        looks_truncated = (
            val < prev_spd
            and prev_spd >= 15
            and (
                val <= 9
                or abs(val * 10 - prev_spd) <= 10
                or (prev_spd >= 100 and (prev_spd % 100) == val)
            )
        )
        req_streak = 4 if looks_truncated else 2
        if jump_cand is not None and abs(val - jump_cand) <= 10:
            jump_streak += 1
        else:
            jump_cand = val
            jump_streak = 1
        if jump_streak < req_streak:
            return None, jump_cand, jump_streak
        return val, None, 0
    return val, None, 0


def update_distance_state(
    state: HudLoopState,
    *,
    now: float,
    dist_read: Optional[str],
    p_mi: Optional[float],
    p_unit: Optional[str],
    p_m: Optional[float],
    spd: Optional[int],
    has_red_sig: bool,
    at_plat: bool,
    stop_mark: bool,
    creep_active: bool,
) -> tuple[Optional[float], str]:
    """Update ``state`` with a new signal-distance OCR pass and return ``(eff_dist_mi, sig_disp)``.

    Enforces:
    1. Safe 0 cm fallback (never teleports a fast-moving train or fresh red signal to 0 cm).
    2. 1.5 s brief hold across single-frame OCR slips.
    3. Downward teleport guard (requires 2 consistent readings on impossible jumps).
    4. 2-frame confirmation for close red signals (<= 45 m) right after transitioning to RED at >= 15 mph.
    """
    if dist_read is not None:
        if p_mi is None and (at_plat or stop_mark or has_red_sig or creep_active):
            state.dist_none_streak += 1
            prev_m = (state.last_dist_mi * METERS_PER_MILE) if state.last_dist_mi is not None else None
            elapsed_d = max(0.0, now - state.last_dist_t) if state.last_dist_t > 0.0 else 999.0
            spd_mps = (float(spd) if spd is not None else 0.0) * 0.44704
            est_m = max(0.0, prev_m - spd_mps * elapsed_d) if prev_m is not None else None
            can_zero = (
                (prev_m is not None and prev_m <= 6.0)
                or (
                    prev_m is None
                    and not has_red_sig
                    and (at_plat or stop_mark or creep_active)
                    and (spd is None or spd <= 6)
                )
                or (creep_active and state.dist_none_streak >= 2 and (est_m is None or est_m <= 8.0))
                or (state.dist_none_streak >= 3 and est_m is not None and est_m <= 5.0)
            )
            if can_zero:
                state.last_dist_mi = 0.0
                state.last_dist_t = now
                state.last_valid_dist_m = 0.0
                state.last_valid_dist_t = now
                state.last_sig_disp = f"Signal: 0 cm [{dist_read[:14]}]" if dist_read else "Signal: 0 cm"
            elif state.last_dist_mi is not None and (now - state.last_dist_t) > 1.5:
                state.last_dist_mi = None
                state.dist_drop_cand_m = None
                state.dist_drop_streak = 0
                state.last_sig_disp = f"Signal: -- [{dist_read[:14]}]" if dist_read else "Signal: --"
        elif p_mi is None:
            state.dist_none_streak += 1
            if state.last_dist_mi is not None and (now - state.last_dist_t) <= 1.5:
                pass
            else:
                state.last_dist_mi = None
                state.dist_drop_cand_m = None
                state.dist_drop_streak = 0
                state.last_sig_disp = f"Signal: -- [{dist_read[:14]}]" if dist_read else "Signal: --"
        else:
            state.dist_none_streak = 0
            cur_m = p_mi * METERS_PER_MILE
            accept_dist = True
            ref_m: Optional[float] = None
            ref_t: float = 0.0
            if state.last_dist_mi is not None and state.last_dist_t > 0.0:
                ref_m = state.last_dist_mi * METERS_PER_MILE
                ref_t = state.last_dist_t
            elif (
                state.last_valid_dist_m is not None
                and state.last_valid_dist_t > 0.0
                and (now - state.last_valid_dist_t) <= 6.0
            ):
                ref_m = state.last_valid_dist_m
                ref_t = state.last_valid_dist_t
            if ref_m is not None and ref_t > 0.0:
                prev_m = ref_m
                dt_d = max(0.05, now - ref_t)
                spd_mps = (float(spd) if spd is not None else 60.0) * 0.44704
                if prev_m <= 60.0:
                    max_drop_m = max(6.0, spd_mps * dt_d * 1.6 + 5.0)
                    cand_tol_m = 6.0
                else:
                    max_drop_m = max(20.0, (spd_mps + 8.0) * dt_d + 15.0)
                    cand_tol_m = 15.0
                if (prev_m - cur_m) > max_drop_m:
                    if state.dist_drop_cand_m is not None and abs(cur_m - state.dist_drop_cand_m) <= cand_tol_m:
                        state.dist_drop_streak += 1
                    else:
                        state.dist_drop_cand_m = cur_m
                        state.dist_drop_streak = 1
                    if state.dist_drop_streak < 2:
                        accept_dist = False
                    else:
                        state.dist_drop_cand_m = None
                        state.dist_drop_streak = 0
                else:
                    state.dist_drop_cand_m = None
                    state.dist_drop_streak = 0
            if accept_dist:
                state.last_dist_mi = p_mi
                state.last_dist_t = now
                state.last_valid_dist_m = cur_m
                state.last_valid_dist_t = now
                if p_unit == "m" and p_m is not None:
                    state.last_sig_disp = f"Signal: {p_m:g} m"
                elif p_unit == "mi" and p_mi is not None:
                    state.last_sig_disp = f"Signal: {p_mi:g} mi"

    dist_mi = state.last_dist_mi
    if (
        has_red_sig
        and (now - state.red_appeared_t) <= 0.8
        and spd is not None
        and spd >= 15
        and dist_mi is not None
        and (dist_mi * METERS_PER_MILE) <= 45.0
    ):
        if dist_read is not None:
            state.red_close_confirm += 1
        if state.red_close_confirm < 2:
            dist_mi = None
    else:
        state.red_close_confirm = 0

    return dist_mi, state.last_sig_disp


def is_hud_occluded(
    *,
    has_gauge_box: bool,
    live_gauge_ok: bool,
    probe_spd: Optional[int],
    probe_lim: Optional[int],
) -> bool:
    """Return True when the driving HUD is occluded (e.g. map/menu overlay)."""
    if not has_gauge_box or live_gauge_ok:
        return False
    return probe_spd is None and probe_lim is None


def should_release_eb_at_standstill(
    *,
    spd: Optional[float],
    force_stop: bool,
    doors_blocking_eb: bool,
    eb_released_this_stop: bool,
    now: float,
    last_eb_release_t: float,
    retry_cooldown_s: float = 2.0,
) -> bool:
    """Decide whether to send an EB release command when EB is active.

    - Never release while moving (``spd is None or spd > 0.5``) — British Railway
      locks Emergency Brake until standstill.
    - While deliberately holding at standstill (``force_stop`` is True), never
      fight door-interlock brakes (``doors_blocking_eb``) and do not retry EB
      release repeatedly once it has already been released during this stop.
    - When ready to move (``force_stop`` is False, e.g. doors closed / signal
      cleared), allow releasing EB with a retry cooldown so a stuck gauge never
      spams keystrokes every frame.
    """
    if spd is None or spd > 0.5:
        return False
    if force_stop:
        if doors_blocking_eb or eb_released_this_stop:
            return False
        return True
    return (now - last_eb_release_t) >= retry_cooldown_s


def should_send_depart_close_doors(
    *,
    auto_doors_enabled: bool,
    diff_s: int,
    already_notified: bool,
    spd: Optional[int],
    doors_open: bool,
    open_doors_ready: bool,
    close_doors_ready: bool,
    now: float,
    last_open_doors_t: float,
    open_grace_s: float = 8.0,
) -> bool:
    """Decide whether the scheduled ``Depart`` clock should trigger ``press_t3``.

    Prevents premature closing when a late train has just arrived and pressed T
    to open doors (before ``Doors open`` appears in ``remindUI``), or while the
    train is still moving.
    """
    if not auto_doors_enabled or diff_s < 1 or already_notified:
        return False
    if spd is not None and spd > 0:
        return False
    if doors_open or open_doors_ready:
        return False
    if not close_doors_ready and last_open_doors_t > 0.0 and (now - last_open_doors_t) < open_grace_s:
        return False
    return True


def should_send_remind_close_doors(
    *,
    auto_doors_enabled: bool,
    can_retry_close: bool,
    has_depart: bool,
    depart_notified: bool,
    now: float,
    depart_t3_sent_t: float,
    depart_retry_s: float = 3.5,
) -> bool:
    """Decide whether ``remindUI`` 'Close doors' should trigger ``press_t3``.

    Normally defers to the ``Depart`` clock when a departure time is shown, but
    if the departure clock already fired (``depart_notified``) and 'Close doors'
    is still on screen after ``depart_retry_s``, allow retrying ``press_t3`` so
    a missed keypress never deadlocks the station stop.
    """
    if not auto_doors_enabled or not can_retry_close:
        return False
    if not has_depart:
        return True
    return depart_notified and (now - depart_t3_sent_t) >= depart_retry_s
