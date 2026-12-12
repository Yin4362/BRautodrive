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
        self._lock = threading.RLock()
        self.power_pos: float = 0.0  # 0.0 .. +1.0
        self.brake_pos: float = 0.0  # 0.0 .. +1.0 (magnitude of braking)
        self.eb_active: bool = False
        self.busy: bool = False
        self._state_gen: int = 0
        self.last_cmd_time: float = 0.0
        self._eb_cmd_time: float = -1e9
        self._eb_cmd_target: Optional[bool] = None
        self._base_ato_params: ATOParams = ato_params or ATOParams()
        self._active_power_mode: str = "default"
        self._tract_curves_by_mode: dict[str, TractionCurveRecorder] = {
            "default": TractionCurveRecorder(profile.tract_curve),
        }
        self.ato = ATOController(
            params=self._params_with_profile_priors(self._base_ato_params, profile),
            brake_curve=BrakeCurveRecorder(profile.brake_curve),
            tract_curve=self._tract_curves_by_mode["default"],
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
        with self._lock:
            if self.brake_pos > 0.01:
                return -self.brake_pos
            return self.power_pos

    def set_profile(self, profile: TrainProfile) -> None:
        with self._lock:
            self._state_gen += 1
            self.profile = profile
            self.ato.params = self._params_with_profile_priors(self._base_ato_params, profile)
            self.ato.brake_curve = BrakeCurveRecorder(profile.brake_curve)
            self._active_power_mode = "default"
            self._tract_curves_by_mode = {"default": TractionCurveRecorder(profile.tract_curve)}
            self.ato.tract_curve = self._tract_curves_by_mode["default"]

    def set_power_mode(self, mode: str) -> None:
        """Switch active TractionCurveRecorder bucket when bi-mode/tri-mode power changes."""
        key = (mode or "default").lower().strip() or "default"
        with self._lock:
            if key == self._active_power_mode:
                return
            self._active_power_mode = key
            rec = self._tract_curves_by_mode.get(key)
            if rec is None:
                default_rec = self._tract_curves_by_mode.get("default")
                if key == "ohle" and default_rec is not None and default_rec.total_samples > 0:
                    rec = default_rec
                else:
                    rec = TractionCurveRecorder()
                self._tract_curves_by_mode[key] = rec
            self.ato.tract_curve = rec

    def set_ato_params(self, params: ATOParams) -> None:
        with self._lock:
            self._base_ato_params = params
            self.ato.params = self._params_with_profile_priors(params, self.profile)

    def export_brake_curve(self) -> Optional[dict]:
        with self._lock:
            data = self.ato.brake_curve.to_dict()
            return data if data else None

    def export_tract_curve(self) -> Optional[dict]:
        with self._lock:
            rec = self._tract_curves_by_mode.get("ohle")
            if rec is None or rec.total_samples <= 0:
                rec = self._tract_curves_by_mode.get("default")
            if rec is None:
                return None
            data = rec.to_dict()
            return data if data else None

    def reset_learned_dynamics(self) -> None:
        """Clear learned brake & traction curves for the active consist."""
        with self._lock:
            self.ato.brake_curve = BrakeCurveRecorder()
            self._tract_curves_by_mode = {self._active_power_mode: TractionCurveRecorder()}
            self.ato.tract_curve = self._tract_curves_by_mode[self._active_power_mode]

    def reset_state(self, power_pos: float = 0.0, brake_pos: float = 0.0) -> None:
        with self._lock:
            self._state_gen += 1
            self.power_pos = _clamp(power_pos, 0.0, 1.0)
            self.brake_pos = _clamp(brake_pos, 0.0, 1.0)
            self.eb_active = False
            self._eb_cmd_time = -1e9
            self._eb_cmd_target = None
            self.ato.reset()
            self.last_decision = None

    def eb_grace_active(self, gauge_in_eb: Optional[bool]) -> bool:
        """Return True while the HUD brake bar is still animating after an EB command."""
        with self._lock:
            if self._eb_cmd_target is None:
                return False
            if (time.monotonic() - self._eb_cmd_time) >= 1.0:
                self._eb_cmd_target = None
                return False
            if gauge_in_eb is not None and bool(gauge_in_eb) == self._eb_cmd_target:
                self._eb_cmd_target = None
                return False
            return True

    def sync_from_gauge(self, gauge_pos: Optional[float], in_eb: Optional[bool] = None) -> None:
        """Update tracked handle position (and optional visual EB state) from HUD gauge when idle."""
        if gauge_pos is None and in_eb is None:
            return
        with self._lock:
            if self.busy:
                return
            in_grace = self.eb_grace_active(in_eb)
            if in_eb is True:
                if in_grace:
                    return
                self.power_pos = 0.0
                self.brake_pos = 1.0
                self.eb_active = True
                return
            if gauge_pos is None:
                if in_eb is False and not in_grace:
                    self.eb_active = False
                return
            pos = _clamp(gauge_pos, -1.0, 1.0)
            if pos >= 0.05:
                self.power_pos = self._quantize_power(pos)
                self.brake_pos = 0.0
                self.eb_active = False
                self._eb_cmd_target = None
            elif pos <= -0.05:
                self.power_pos = 0.0
                self.brake_pos = self._quantize_brake(-pos)
                if pos > -0.82:
                    self.eb_active = False
                    self._eb_cmd_target = None
                elif in_eb is False and not in_grace:
                    self.eb_active = False
            else:
                self.power_pos = 0.0
                self.brake_pos = 0.0
                self.eb_active = False
                self._eb_cmd_target = None

    def sync_from_two_handle_gauges(
        self,
        power_pos: Optional[float],
        brake_pos: Optional[float],
        in_eb: Optional[bool] = None,
    ) -> None:
        """Update independent power and brake handle positions from two-handle HUD gauges."""
        if power_pos is None and brake_pos is None and in_eb is None:
            return
        with self._lock:
            if self.busy:
                return
            in_grace = self.eb_grace_active(in_eb)
            if power_pos is not None:
                p = _clamp(power_pos, 0.0, 1.0)
                self.power_pos = 0.0 if p < 0.05 else self._quantize_power(p)
            if in_eb is True:
                if in_grace:
                    return
                self.brake_pos = 1.0
                self.eb_active = True
                return
            if brake_pos is not None:
                b = _clamp(brake_pos, 0.0, 1.0)
                self.brake_pos = 0.0 if b < 0.05 else self._quantize_brake(b)
                if b < 0.82:
                    self.eb_active = False
                    self._eb_cmd_target = None
                elif in_eb is False and not in_grace:
                    self.eb_active = False
            elif in_eb is False and not in_grace:
                self.eb_active = False

    def _quantize_power(self, pos: float, profile: Optional[TrainProfile] = None) -> float:
        p = profile or self.profile
        pos = _clamp(pos, 0.0, 1.0)
        if p.notched_power and p.power_notches > 0:
            notch = round(pos * p.power_notches)
            return notch / p.power_notches
        return pos

    def _quantize_brake(self, mag: float, profile: Optional[TrainProfile] = None) -> float:
        p = profile or self.profile
        mag = _clamp(mag, 0.0, 1.0)
        if p.notched_brakes and p.brake_notches > 0:
            notch = round(mag * p.brake_notches)
            return notch / p.brake_notches
        return mag

    def format_handle(self) -> str:
        """Human-readable handle label, e.g. 'P3/4', 'OFF', 'B50%', 'EB', or 'P1/4+B1/3'."""
        with self._lock:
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
        in_eb: bool = False,
        speeding_warning: bool = False,
        stop_dist_live: bool = True,
    ) -> float:
        """Compute desired signed handle position in [-1.0, +1.0] via physics ATO."""
        t = time.monotonic() if now_time is None else now_time
        with self._lock:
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
                in_eb=in_eb,
                speeding_warning=speeding_warning,
                stop_dist_live=stop_dist_live,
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
        if duration_s <= 0.015 or (stop_ev is not None and stop_ev.is_set()):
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
        self,
        curr_p: float,
        target_p: float,
        stop_ev: Optional[threading.Event],
        profile: Optional[TrainProfile] = None,
    ) -> float:
        p = profile or self.profile
        target_p = self._quantize_power(target_p, p)
        delta = target_p - curr_p
        if abs(delta) < 0.04 and not (target_p == 0.0 and curr_p > 0.02):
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

        # Unnotched continuous power: only oversend at true end-stops (never at 0.0 on combined handles)
        full_s = max(0.05, p.power_full_range_ms / 1000.0)
        dur = abs(delta) * full_s
        oversend = 0.08 if (target_p == 1.0 or (target_p == 0.0 and p.control_mode == "two_handle")) else 0.0
        held = self._hold(key, dur + oversend, stop_ev)
        if stop_ev is not None and stop_ev.is_set() and held < dur:
            frac = min(1.0, held / max(0.001, dur))
            return _clamp(curr_p + delta * frac, 0.0, 1.0)
        return target_p

    def _move_brake_segment(
        self,
        curr_b: float,
        target_b: float,
        stop_ev: Optional[threading.Event],
        profile: Optional[TrainProfile] = None,
    ) -> float:
        p = profile or self.profile
        target_b = self._quantize_brake(target_b, p)
        delta = target_b - curr_b
        if abs(delta) < 0.04 and not (target_b == 0.0 and curr_b > 0.02):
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

        # Unnotched continuous brake: only oversend at true end-stops (never at 0.0 on combined handles)
        full_s = max(0.05, p.brake_full_range_ms / 1000.0)
        dur = abs(delta) * full_s
        oversend = 0.08 if (target_b == 1.0 or (target_b == 0.0 and p.control_mode == "two_handle")) else 0.0
        held = self._hold(key, dur + oversend, stop_ev)
        if stop_ev is not None and stop_ev.is_set() and held < dur:
            frac = min(1.0, held / max(0.001, dur))
            return _clamp(curr_b + delta * frac, 0.0, 1.0)
        return target_b

    def apply_emergency_brake(
        self,
        engage: bool,
        stop_ev: Optional[threading.Event] = None,
        hold_done_ev: Optional[threading.Event] = None,
        force: bool = False,
    ) -> bool:
        """Engage or release Emergency Brake ('E'). Returns True if keys were sent."""
        with self._lock:
            if self.busy:
                return False
            if not force and bool(engage) == self.eb_active:
                return False
            self.busy = True
            gen = self._state_gen
            p = self.profile
            curr_p = self.power_pos

        completed = False
        try:
            with self.sender.target_window():
                if engage:
                    # Cut traction first so the train does not keep accelerating
                    # while holding 'E' to fill BR's [E] Emergency progress bar (~1.5s).
                    if curr_p > 0.02:
                        curr_p = self._move_power_segment(curr_p, 0.0, stop_ev, p)
                        if stop_ev is None or not stop_ev.is_set():
                            time.sleep(0.04)
                    if stop_ev is not None and stop_ev.is_set():
                        completed = False
                    else:
                        eb_key = p.eb_key or "e"
                        if hold_done_ev is not None:
                            start_t = time.monotonic()
                            self.sender.key_down(eb_key)
                            try:
                                end_t = start_t + 1.65
                                while time.monotonic() < end_t:
                                    if (stop_ev is not None and stop_ev.is_set()) or (
                                        (time.monotonic() - start_t) >= 0.35 and hold_done_ev.is_set()
                                    ):
                                        break
                                    time.sleep(0.02)
                            finally:
                                self.sender.key_up(eb_key)
                            held = time.monotonic() - start_t
                            completed = (stop_ev is None or not stop_ev.is_set()) or held >= 1.2 or hold_done_ev.is_set()
                        else:
                            held = self._hold(eb_key, 1.6, stop_ev)
                            completed = (stop_ev is None or not stop_ev.is_set()) or held >= 1.2
                else:
                    rel_key = p.brake_release_key if p.control_mode == "two_handle" else p.power_up_key
                    if p.notched_brakes and p.brake_notches > 0:
                        sent = self._tap(rel_key, 1, p.brake_delay_ms, stop_ev)
                        completed = sent > 0
                    else:
                        # Unnotched continuous brakes need a firm release hold to exit 'E-' cleanly
                        held = self._hold(rel_key, 0.22, stop_ev)
                        completed = held >= 0.10 or (stop_ev is None or not stop_ev.is_set())
            with self._lock:
                if self._state_gen == gen:
                    if completed:
                        self.eb_active = bool(engage)
                        self._eb_cmd_time = time.monotonic()
                        self._eb_cmd_target = bool(engage)
                        self.power_pos = 0.0
                        self.brake_pos = 1.0 if (engage or (p.notched_brakes and p.brake_notches > 0)) else 0.80
                    else:
                        self.power_pos = curr_p
            return completed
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

        with self._lock:
            if self.busy or self.eb_active:
                return False
            p = self.profile
            gen = self._state_gen
            tgt_power = self._quantize_power(desired_pos, p) if desired_pos > 0.02 else 0.0
            tgt_brake = self._quantize_brake(-desired_pos, p) if desired_pos < -0.02 else 0.0
            need_power = abs(tgt_power - self.power_pos) >= 0.05 or (tgt_power == 0.0 and self.power_pos > 0.02)
            need_brake = abs(tgt_brake - self.brake_pos) >= 0.05 or (tgt_brake == 0.0 and self.brake_pos > 0.02)
            if not need_power and not need_brake:
                return False
            self.busy = True
            curr_p = self.power_pos
            curr_b = self.brake_pos

        try:
            with self.sender.target_window():
                # Never hold power and brake simultaneously: unwind active side to 0 first
                if curr_p > 0.02 and tgt_brake > 0.02:
                    curr_p = self._move_power_segment(curr_p, 0.0, stop_ev, p)
                    if stop_ev is None or not stop_ev.is_set():
                        time.sleep(0.06)
                        curr_b = self._move_brake_segment(curr_b, tgt_brake, stop_ev, p)
                elif curr_b > 0.02 and tgt_power > 0.02:
                    curr_b = self._move_brake_segment(curr_b, 0.0, stop_ev, p)
                    if stop_ev is None or not stop_ev.is_set():
                        time.sleep(0.06)
                        curr_p = self._move_power_segment(curr_p, tgt_power, stop_ev, p)
                else:
                    if abs(tgt_power - curr_p) >= 0.04 or (tgt_power == 0.0 and curr_p > 0.02):
                        curr_p = self._move_power_segment(curr_p, tgt_power, stop_ev, p)
                    if (stop_ev is None or not stop_ev.is_set()) and (
                        abs(tgt_brake - curr_b) >= 0.04 or (tgt_brake == 0.0 and curr_b > 0.02)
                    ):
                        curr_b = self._move_brake_segment(curr_b, tgt_brake, stop_ev, p)
            return True
        finally:
            with self._lock:
                if self._state_gen == gen:
                    self.power_pos = curr_p
                    self.brake_pos = curr_b
                self.busy = False
                self.last_cmd_time = time.monotonic()
