"""Advanced (realistic notch/continuous) throttle and brake controller."""

from __future__ import annotations

from dataclasses import replace
import threading
import time
from typing import Optional

from .ato import (
    ATOController,
    ATODecision,
    ATOParams,
    BrakeCurveRecorder,
    TractionCurveRecorder,
)
from .input_backend import KeySender, get_key_sender
from .profiles import TrainProfile


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


class AdvancedThrottleController:
    """Closed-loop throttle/brake controller for British Railway Advanced mode.

    Tracks handle position on a normalized scale:
        +1.0 = Full Power (P_max)
         0.0 = Neutral / Coast (OFF)
        -1.0 = Full Service Brake (B_max)
    Supports combined handle (W/S) and two-handle (W/S power, A/D brake),
    with independent notched or unnotched (timed-hold) power and brake profiles.
    """

    def __init__(
        self,
        profile: TrainProfile,
        sender: Optional[KeySender] = None,
        ato_params: Optional[ATOParams] = None,
    ) -> None:
        self.profile = profile
        self._sender = sender
        self._lock = threading.Lock()
        self.power_pos: float = 0.0  # 0.0 .. +1.0
        self.brake_pos: float = 0.0  # 0.0 .. +1.0 (magnitude of braking)
        self.eb_active: bool = False
        self.busy: bool = False
        self.last_cmd_time: float = 0.0
        self._base_ato_params: ATOParams = ato_params or ATOParams()
        self.ato = ATOController(
            params=self._params_with_profile_priors(self._base_ato_params, profile),
            brake_curve=BrakeCurveRecorder(profile.brake_curve),
            tract_curve=TractionCurveRecorder(profile.tract_curve),
        )
        self.last_decision: Optional[ATODecision] = None

    @staticmethod
    def _params_with_profile_priors(base: ATOParams, profile: TrainProfile) -> ATOParams:
        """Apply per-train Fandom wiki acceleration/braking priors when base is at defaults."""
        defaults = ATOParams()
        a_tract = (
            float(profile.a_max_tract)
            if (profile.a_max_tract is not None and abs(base.a_max_tract - defaults.a_max_tract) < 1e-6)
            else base.a_max_tract
        )
        a_brake = (
            float(profile.a_max_brake)
            if (profile.a_max_brake is not None and abs(base.a_max_brake - defaults.a_max_brake) < 1e-6)
            else base.a_max_brake
        )
        if a_tract == base.a_max_tract and a_brake == base.a_max_brake:
            return base
        return replace(base, a_max_tract=a_tract, a_max_brake=a_brake)

    @property
    def sender(self) -> KeySender:
        return self._sender if self._sender is not None else get_key_sender()

    @property
    def handle_pos(self) -> float:
        """Signed handle position in [-1.0, +1.0]."""
        if self.brake_pos > 0.01:
            return -self.brake_pos
        return self.power_pos

    def set_profile(self, profile: TrainProfile) -> None:
        with self._lock:
            self.profile = profile
            self.ato.params = self._params_with_profile_priors(self._base_ato_params, profile)
            self.ato.brake_curve = BrakeCurveRecorder(profile.brake_curve)
            self.ato.tract_curve = TractionCurveRecorder(profile.tract_curve)

    def set_ato_params(self, params: ATOParams) -> None:
        with self._lock:
            self._base_ato_params = params
            self.ato.params = self._params_with_profile_priors(params, self.profile)

    def export_brake_curve(self) -> Optional[dict]:
        data = self.ato.brake_curve.to_dict()
        return data if data else None

    def export_tract_curve(self) -> Optional[dict]:
        data = self.ato.tract_curve.to_dict()
        return data if data else None

    def reset_learned_dynamics(self) -> None:
        """Clear learned brake & traction curves for the active consist."""
        with self._lock:
            self.ato.brake_curve = BrakeCurveRecorder()
            self.ato.tract_curve = TractionCurveRecorder()

    def reset_state(self, power_pos: float = 0.0, brake_pos: float = 0.0) -> None:
        with self._lock:
            self.power_pos = _clamp(power_pos, 0.0, 1.0)
            self.brake_pos = _clamp(brake_pos, 0.0, 1.0)
            self.eb_active = False
            self.ato.reset()
            self.last_decision = None

    def sync_from_gauge(self, gauge_pos: Optional[float]) -> None:
        """Update tracked handle position from visual HUD gauge when idle."""
        if gauge_pos is None:
            return
        pos = _clamp(gauge_pos, -1.0, 1.0)
        with self._lock:
            if self.busy:
                return
            if pos >= 0.05:
                self.power_pos = self._quantize_power(pos)
                self.brake_pos = 0.0
                self.eb_active = False
            elif pos <= -0.05:
                self.power_pos = 0.0
                self.brake_pos = self._quantize_brake(-pos)
                if pos > -0.82:
                    self.eb_active = False
            else:
                self.power_pos = 0.0
                self.brake_pos = 0.0
                self.eb_active = False

    def sync_from_two_handle_gauges(
        self,
        power_pos: Optional[float],
        brake_pos: Optional[float],
    ) -> None:
        """Update independent power and brake handle positions from two-handle HUD gauges."""
        if power_pos is None and brake_pos is None:
            return
        with self._lock:
            if self.busy:
                return
            if power_pos is not None:
                p = _clamp(power_pos, 0.0, 1.0)
                self.power_pos = 0.0 if p < 0.05 else self._quantize_power(p)
            if brake_pos is not None:
                b = _clamp(brake_pos, 0.0, 1.0)
                self.brake_pos = 0.0 if b < 0.05 else self._quantize_brake(b)
                if b < 0.82:
                    self.eb_active = False

    def _quantize_power(self, pos: float) -> float:
        pos = _clamp(pos, 0.0, 1.0)
        if self.profile.notched_power and self.profile.power_notches > 0:
            notch = round(pos * self.profile.power_notches)
            return notch / self.profile.power_notches
        return pos

    def _quantize_brake(self, mag: float) -> float:
        mag = _clamp(mag, 0.0, 1.0)
        if self.profile.notched_brakes and self.profile.brake_notches > 0:
            notch = round(mag * self.profile.brake_notches)
            return notch / self.profile.brake_notches
        return mag

    def format_handle(self) -> str:
        """Human-readable handle label, e.g. 'P3/4', 'OFF', 'B50%', 'EB', or 'P1/4+B1/3'."""
        if self.eb_active:
            return "EB"
        p = self.profile
        parts = []
        if self.power_pos > 0.02:
            if p.notched_power and p.power_notches > 0:
                n = max(1, round(self.power_pos * p.power_notches))
                parts.append(f"P{n}/{p.power_notches}")
            else:
                parts.append(f"P{int(round(self.power_pos * 100))}%")
        if self.brake_pos > 0.02:
            if p.notched_brakes and p.brake_notches > 0:
                n = max(1, round(self.brake_pos * p.brake_notches))
                parts.append(f"B{n}/{p.brake_notches}")
            else:
                parts.append(f"B{int(round(self.brake_pos * 100))}%")
        return "+".join(parts) if parts else "OFF"

    def compute_desired_position(
        self,
        target_speed: Optional[int],
        now_speed: Optional[int],
        spd_change_dir: int = 0,
        force_stop: bool = False,
        no_accel: bool = False,
        now_time: Optional[float] = None,
        stop_dist_m: Optional[float] = None,
        red_dist_m: Optional[float] = None,
        plat_start_dist_m: Optional[float] = None,
        at_plat: bool = False,
        stop_mark: bool = False,
        creep_forward: bool = False,
        caution_active: bool = False,
        shunt_sig: bool = False,
    ) -> float:
        """Compute desired signed handle position in [-1.0, +1.0] via physics ATO."""
        t = time.monotonic() if now_time is None else now_time
        dec = self.ato.step(
            now_speed_mph=now_speed,
            target_speed_mph=target_speed,
            now_t=t,
            spd_change_dir=spd_change_dir,
            force_stop=force_stop,
            no_accel=no_accel,
            stop_dist_m=stop_dist_m,
            red_dist_m=red_dist_m,
            plat_start_dist_m=plat_start_dist_m,
            at_plat=at_plat,
            stop_mark=stop_mark,
            creep_forward=creep_forward,
            actual_handle=self.handle_pos,
            caution_active=caution_active,
            shunt_sig=shunt_sig,
        )
        self.last_decision = dec
        return dec.handle

    def _tap(self, key: str, count: int, delay_ms: int, stop_ev: Optional[threading.Event]) -> int:
        hold_s = max(0.03, delay_ms / 1000.0)
        gap_s = max(0.03, delay_ms / 1000.0)
        sent = 0
        for i in range(count):
            if stop_ev is not None and stop_ev.is_set():
                break
            self.sender.press_key(key, hold=hold_s)
            sent += 1
            if i < count - 1:
                time.sleep(gap_s)
        return sent

    def _hold(self, key: str, duration_s: float, stop_ev: Optional[threading.Event]) -> float:
        if duration_s <= 0.015:
            return 0.0
        start_t = time.monotonic()
        self.sender.key_down(key)
        try:
            end_t = start_t + duration_s
            while time.monotonic() < end_t:
                if stop_ev is not None and stop_ev.is_set():
                    break
                time.sleep(min(0.02, max(0.0, end_t - time.monotonic())))
        finally:
            self.sender.key_up(key)
        return max(0.0, time.monotonic() - start_t)

    def _move_power_segment(
        self, curr_p: float, target_p: float, stop_ev: Optional[threading.Event]
    ) -> float:
        p = self.profile
        target_p = self._quantize_power(target_p)
        delta = target_p - curr_p
        if abs(delta) < 0.04:
            return curr_p

        key = p.power_up_key if delta > 0 else p.power_down_key
        if p.notched_power and p.power_notches > 0:
            curr_n = round(curr_p * p.power_notches)
            tgt_n = round(target_p * p.power_notches)
            steps = abs(tgt_n - curr_n)
            if steps > 0:
                sent = self._tap(key, steps, p.power_delay_ms, stop_ev)
                direction = 1 if tgt_n > curr_n else -1
                return _clamp((curr_n + direction * sent) / p.power_notches, 0.0, 1.0)
            return tgt_n / p.power_notches

        # Unnotched continuous power
        full_s = max(0.05, p.power_full_range_ms / 1000.0)
        dur = abs(delta) * full_s
        oversend = 0.08 if target_p in (0.0, 1.0) else 0.0
        held = self._hold(key, dur + oversend, stop_ev)
        if stop_ev is not None and stop_ev.is_set() and held < dur:
            frac = min(1.0, held / max(0.001, dur))
            return _clamp(curr_p + delta * frac, 0.0, 1.0)
        return target_p

    def _move_brake_segment(
        self, curr_b: float, target_b: float, stop_ev: Optional[threading.Event]
    ) -> float:
        p = self.profile
        target_b = self._quantize_brake(target_b)
        delta = target_b - curr_b
        if abs(delta) < 0.04:
            return curr_b

        if p.control_mode == "two_handle":
            key = p.brake_apply_key if delta > 0 else p.brake_release_key
        else:
            # Combined handle: S applies brake, W releases brake
            key = p.power_down_key if delta > 0 else p.power_up_key

        if p.notched_brakes and p.brake_notches > 0:
            curr_n = round(curr_b * p.brake_notches)
            tgt_n = round(target_b * p.brake_notches)
            steps = abs(tgt_n - curr_n)
            if steps > 0:
                sent = self._tap(key, steps, p.brake_delay_ms, stop_ev)
                direction = 1 if tgt_n > curr_n else -1
                return _clamp((curr_n + direction * sent) / p.brake_notches, 0.0, 1.0)
            return tgt_n / p.brake_notches

        # Unnotched continuous brake
        full_s = max(0.05, p.brake_full_range_ms / 1000.0)
        dur = abs(delta) * full_s
        oversend = 0.08 if target_b in (0.0, 1.0) else 0.0
        held = self._hold(key, dur + oversend, stop_ev)
        if stop_ev is not None and stop_ev.is_set() and held < dur:
            frac = min(1.0, held / max(0.001, dur))
            return _clamp(curr_b + delta * frac, 0.0, 1.0)
        return target_b

    def apply_emergency_brake(
        self,
        engage: bool,
        stop_ev: Optional[threading.Event] = None,
    ) -> bool:
        """Engage or release Emergency Brake ('E'). Returns True if keys were sent."""
        with self._lock:
            if self.busy:
                return False
            if bool(engage) == self.eb_active:
                return False
            self.busy = True
            p = self.profile
            curr_p = self.power_pos

        try:
            with self.sender.target_window():
                if engage:
                    # Cut traction first so the train does not keep accelerating
                    # while holding 'E' to fill BR's [E] Emergency progress bar (~1.5s).
                    if curr_p > 0.02:
                        self._move_power_segment(curr_p, 0.0, stop_ev)
                        time.sleep(0.04)
                    self._hold("e", 1.6, stop_ev)
                else:
                    rel_key = p.brake_release_key if p.control_mode == "two_handle" else p.power_up_key
                    self._tap(rel_key, 1, p.brake_delay_ms, stop_ev)
            with self._lock:
                self.eb_active = bool(engage)
                self.power_pos = 0.0
                self.brake_pos = 1.0
            return True
        finally:
            with self._lock:
                self.busy = False
                self.last_cmd_time = time.monotonic()

    def apply_target_position(
        self,
        desired_pos: float,
        stop_ev: Optional[threading.Event] = None,
    ) -> bool:
        """Move handle toward `desired_pos` in [-1.0, +1.0]. Returns True if keys were sent."""
        desired_pos = _clamp(desired_pos, -1.0, 1.0)
        tgt_power = self._quantize_power(desired_pos) if desired_pos > 0.02 else 0.0
        tgt_brake = self._quantize_brake(-desired_pos) if desired_pos < -0.02 else 0.0

        with self._lock:
            if self.busy:
                return False
            if abs(tgt_power - self.power_pos) < 0.05 and abs(tgt_brake - self.brake_pos) < 0.05:
                return False
            self.busy = True
            curr_p = self.power_pos
            curr_b = self.brake_pos

        try:
            with self.sender.target_window():
                # Never hold power and brake simultaneously: unwind active side to 0 first
                if curr_p > 0.02 and tgt_brake > 0.02:
                    curr_p = self._move_power_segment(curr_p, 0.0, stop_ev)
                    time.sleep(0.06)
                    curr_b = self._move_brake_segment(curr_b, tgt_brake, stop_ev)
                elif curr_b > 0.02 and tgt_power > 0.02:
                    curr_b = self._move_brake_segment(curr_b, 0.0, stop_ev)
                    time.sleep(0.06)
                    curr_p = self._move_power_segment(curr_p, tgt_power, stop_ev)
                else:
                    if abs(tgt_power - curr_p) >= 0.04:
                        curr_p = self._move_power_segment(curr_p, tgt_power, stop_ev)
                    if abs(tgt_brake - curr_b) >= 0.04:
                        curr_b = self._move_brake_segment(curr_b, tgt_brake, stop_ev)
            return True
        finally:
            with self._lock:
                self.power_pos = curr_p
                self.brake_pos = curr_b
                self.busy = False
                self.last_cmd_time = time.monotonic()
