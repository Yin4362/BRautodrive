"""Physics-based ATO (Automatic Train Operation) speed envelope & closed-loop controller.

Implements the railway ATO control architecture documented in
``docs/research/ato-implementation-and-physics.md``:
  - Longitudinal kinematics in SI units (m/s, m/s^2, m) with Davis running
    resistance feedforward (Section 3.2).
  - ATP/SSEM speed buffer and actuator/OCR lag compensation (Section 4,
    ERA SUBSET-026 / SUBSET-125).
  - C^1-continuous jerk-limited S-curve target braking and cubic flare-out
    for precision station/red-signal stopping (Section 6.2, TASC).
  - PID + physics feedforward speed tracking with derivative-on-measurement,
    anti-windup, and Pontryagin coasting deadband (Sections 5 & 6.1).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import math
from typing import Optional

from .config import METERS_PER_MILE as MI_TO_M, OVERSPEED_BRAKE_MARGIN_MPH

MPH_TO_MPS = 0.44704
MPS_TO_MPH = 1.0 / MPH_TO_MPS


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


@dataclass
class ATOParams:
    """Tunable physics and control parameters for the ATO controller."""

    # Braking & traction capability (m/s^2)
    a_service: float = 0.72       # Nominal ATO service deceleration (a_0)
    a_max_brake: float = 1.05     # Full service brake deceleration (handle = -1.0)
    a_max_tract: float = 0.85     # Full traction acceleration (handle = +1.0)
    j_max: float = 0.25           # Jerk limit during flare-out (m/s^3)

    # SSEM / ATP margins (ERA SUBSET-125)
    t_delay: float = 0.90         # OCR + loop + brake actuator build-up lag (s)
    stop_margin_m: float = 4.0    # Safety buffer upstream of station stop point (m)
    stop_mark_margin_m: float = 1.5  # Tight buffer when signal shows stop mark / buffer stop (m)
    eoa_no_accel_dist_m: float = 200.0  # Unconditional no-accel distance before a red signal (EOA) (m)
    eoa_max_accel_mph: float = 30.0     # Never accelerate at/above this speed when approaching a red signal (EOA)
    stop_no_accel_dist_m: float = 45.0  # Unconditional no-accel distance before a stop mark / station stop (m)
    speed_buffer_mph: float = 1.5 # ATO speed margin below civil/signal ceiling (mph)
    plat_entry_speed_mph: float = 25.0  # Target speed at platform start before stop mark appears
    plat_in_start_mph: float = 20.0     # Initial target speed cap upon entering platform
    plat_creep_min_mph: float = 5.0     # Floor of in-platform decreasing creep curve
    plat_creep_decay_mph_per_s: float = 1.0   # Time decay of in-platform target speed (mph/s)
    plat_creep_decay_mph_per_m: float = 0.10  # Distance decay of in-platform target speed (mph/m)
    train_length_m: Optional[float] = None
    plat_clear_margin_m: float = 5.0
    a_signal_approach: float = 0.55     # Comfortable decel (m/s^2) for distant yellow/YY signals

    # Davis running resistance specific deceleration: r_b(v) = davis_a + davis_b*v + davis_c*v^2 (m/s^2)
    davis_a: float = 0.0147       # ~1.5 N/kN rolling/bearing friction
    davis_b: float = 3.53e-4      # ~0.01 N/(kN * km/h) flange/intake drag
    davis_c: float = 2.54e-5      # ~2.0e-4 N/(kN * (km/h)^2) aerodynamic drag

    # Closed-loop PID + feedforward gains
    kp: float = 0.32              # (1/s)
    ki: float = 0.04              # (1/s^2)
    kd: float = 0.18              # derivative-on-measurement damping on a_hat
    i_clamp: float = 0.35         # integral anti-windup clamp (m/s^2)

    # Pontryagin coasting band & grace-margin hysteresis near cruise target
    coast_under_mps: float = 0.75 # ~1.7 mph under target -> coast (legacy/fallback)
    coast_over_mps: float = 0.45  # ~1.0 mph over target -> coast
    overspeed_brake_margin_mph: float = OVERSPEED_BRAKE_MARGIN_MPH  # Ignore small overspeed <= target + 5 mph (coast, no brake)
    cruise_grace_mph: float = 3.5            # Ride overspeed grace up to limit + 3.5 mph before coasting
    coast_reengage_drop_mph: float = 4.5     # Hysteresis drop (mph) before re-engaging power from coast

    # Acceleration estimator smoothing
    accel_alpha: float = 0.35
    accel_stale_sec: float = 1.8

    # Standstill holding brake (normalized magnitude)
    hold_brake_pos: float = -0.55


@dataclass
class ATODecision:
    """Telemetry snapshot of a single ATO control step."""

    handle: float                 # Desired handle position in [-1.0, +1.0]
    v_ref_mph: Optional[float]    # Effective reference speed after SSEM & braking curve
    v_env_mph: Optional[float]    # Distance braking envelope speed (if active)
    a_cmd: float                  # Commanded longitudinal acceleration (m/s^2)
    a_hat: float                  # Estimated current acceleration (m/s^2)
    regime: str                   # "tract", "cruise", "coast", "brake", "flare", "hold", "eb"
    emergency_brake: bool = False # True when ATP Emergency Brake ('E') intervention is active
    plat_dist_m: float = 0.0
    virt_stop_m: Optional[float] = None


def davis_decel(v_mps: float, params: ATOParams) -> float:
    """Specific running resistance deceleration r_b(v) in m/s^2 (Davis equation)."""
    v = max(0.0, v_mps)
    return params.davis_a + params.davis_b * v + params.davis_c * v * v


def flare_distance(a_svc: float, j_max: float) -> float:
    """Distance covered during cubic jerk-limited flare-out to standstill: a_0^3 / (6 j_max^2)."""
    if a_svc <= 0.0 or j_max <= 0.0:
        return 0.0
    return (a_svc ** 3) / (6.0 * j_max * j_max)


def flare_speed(a_svc: float, j_max: float) -> float:
    """Speed at the start of flare-out: a_0^2 / (2 j_max)."""
    if a_svc <= 0.0 or j_max <= 0.0:
        return 0.0
    return (a_svc ** 2) / (2.0 * j_max)


def speed_reduction_envelope_mph(
    dist_m: float,
    target_mph: float,
    now_mph: float,
    a_decel: float = 0.55,
    margin_m: float = 30.0,
    t_delay: float = 0.90,
) -> float:
    """Max safe speed (mph) at ``dist_m`` ahead to comfortably reach ``target_mph``.

    Used for distance-aware yellow/double-yellow signal approach and platform-start
    entry speed control so the train does not brake prematurely when far away.
    """
    v_tgt = max(0.0, float(target_mph)) * MPH_TO_MPS
    v_now = max(0.0, float(now_mph)) * MPH_TO_MPS
    s_eff = max(0.0, float(dist_m) - margin_m - v_now * t_delay)
    v_env = math.sqrt(v_tgt * v_tgt + 2.0 * max(0.1, a_decel) * s_eff)
    return v_env * MPS_TO_MPH


class CautionSignalTracker:
    """Block-aware caution-signal (Single/Double Yellow) speed-cap tracker.

    Eliminates target-speed hunting while preserving good pace on repeating yellows:
      1. Continuous ``min(civil, v_env)`` curve in Advanced mode (no ``spd + 5`` cliff
         and no 5 mph step chatter).
      2. Dead-reckons signal distance across brief OCR dropouts (<= 2.0 s).
      3. Monotonic ratchet on the *same* signal & aspect (never climbs due to jitter),
         releasing immediately when the aspect upgrades (Single -> Double Yellow / Green)
         or when a new signal block starts (distance jumps upward >= 0.12 mi / 190 m).
      4. Single Yellow targets 42 mph with a 40 m pre-signal margin so short Red blocks
         are entered safely; Double Yellow targets 65 mph with a 30 m margin.
    """

    SINGLE_YELLOW_TARGET_MPH = 42.0
    DOUBLE_YELLOW_TARGET_MPH = 65.0
    SINGLE_YELLOW_MARGIN_M = 40.0
    DOUBLE_YELLOW_MARGIN_M = 30.0
    DIST_DROPOUT_HOLD_S = 2.0
    NEW_BLOCK_JUMP_M = 190.0  # ~0.12 mi upward distance jump = passed into next block

    def __init__(self):
        self.aspect: int = 0          # 0 = none, 1 = single yellow, 2 = double yellow
        self.min_cap_mph: Optional[float] = None
        self.last_dist_m: Optional[float] = None
        self.last_dist_t: float = 0.0

    def reset(self) -> None:
        self.aspect = 0
        self.min_cap_mph = None
        self.last_dist_m = None
        self.last_dist_t = 0.0

    def update(
        self,
        *,
        now: float,
        eff_y: int,
        has_red: bool,
        has_green: bool,
        stop_mark: bool,
        shunt_sig: bool,
        dist_mi: Optional[float],
        spd_mph: Optional[float],
        civil_ref_mph: Optional[float],
        a_decel: float,
        t_delay: float = 0.90,
        advanced_mode: bool = True,
    ) -> tuple[Optional[int], bool, Optional[str]]:
        """Return ``(sig_cap_mph, force_45, tag)``."""
        if has_green or stop_mark or shunt_sig or has_red or eff_y <= 0:
            self.reset()
            return None, False, None

        aspect_lvl = 1 if eff_y == 1 else 2
        raw_target = (
            self.SINGLE_YELLOW_TARGET_MPH if aspect_lvl == 1 else self.DOUBLE_YELLOW_TARGET_MPH
        )
        margin_m = (
            self.SINGLE_YELLOW_MARGIN_M if aspect_lvl == 1 else self.DOUBLE_YELLOW_MARGIN_M
        )

        # Aspect upgraded (Single Yellow -> Double Yellow): release ratchet immediately
        if self.aspect == 1 and aspect_lvl == 2:
            self.min_cap_mph = None

        # Track distance with dead-reckoning across brief OCR dropouts
        eff_dist_m: Optional[float] = None
        if dist_mi is not None:
            cur_m = max(0.0, float(dist_mi) * MI_TO_M)
            if self.last_dist_m is not None:
                dt = max(0.0, now - self.last_dist_t)
                v_mps = max(0.0, float(spd_mph or 0.0)) * MPH_TO_MPS
                expected_m = max(0.0, self.last_dist_m - v_mps * dt)
                if (cur_m - expected_m) >= self.NEW_BLOCK_JUMP_M:
                    # Entered a new signal block -> allow picking up speed to new block's envelope
                    self.min_cap_mph = None
            self.last_dist_m = cur_m
            self.last_dist_t = now
            eff_dist_m = cur_m
        elif self.last_dist_m is not None and (now - self.last_dist_t) <= self.DIST_DROPOUT_HOLD_S:
            dt = max(0.0, now - self.last_dist_t)
            v_mps = max(0.0, float(spd_mph or 0.0)) * MPH_TO_MPS
            eff_dist_m = max(0.0, self.last_dist_m - v_mps * dt)

        computed_from_env = eff_dist_m is not None and spd_mph is not None
        if computed_from_env:
            assert eff_dist_m is not None and spd_mph is not None
            v_env = speed_reduction_envelope_mph(
                eff_dist_m,
                raw_target,
                spd_mph,
                a_decel=a_decel,
                margin_m=margin_m,
                t_delay=t_delay,
            )
            if advanced_mode:
                cand = max(raw_target, round(v_env, 1))
            else:
                cand = max(raw_target, float(int(round(v_env / 5.0) * 5)))
        else:
            cand = raw_target

        # Monotonic ratchet within the same signal block & non-upgrading aspect
        if self.min_cap_mph is not None and aspect_lvl <= self.aspect:
            cap = min(self.min_cap_mph, cand)
        else:
            cap = cand

        self.aspect = aspect_lvl
        if civil_ref_mph is not None and cap >= float(civil_ref_mph):
            return None, False, None

        # Only latch computed envelope caps into the monotonic ratchet so transient
        # missing speed/distance frames never permanently collapse min_cap_mph to 42 mph.
        if computed_from_env:
            self.min_cap_mph = cap
        if advanced_mode:
            sig_cap = int(round(cap))
        else:
            sig_cap = max(int(round(raw_target / 5.0) * 5), int(round(cap / 5.0) * 5))
        force_45 = (aspect_lvl == 1) and (sig_cap <= 45)
        lbl = "單黃訊號" if aspect_lvl == 1 else "雙黃訊號"
        if eff_dist_m is not None:
            tag = f"{lbl}({eff_dist_m / MI_TO_M:.2f}mi)->上限{sig_cap}"
        else:
            tag = f"{lbl}->上限{sig_cap}"
        return sig_cap, force_45, tag


def resolve_stop_mark_control(
    *,
    stop_mark: bool,
    dist_mi: Optional[float],
    at_plat: bool,
    now: float,
    spd_mph: Optional[float],
    last_stop_mark_m: Optional[float],
    last_stop_mark_t: float,
    nodist_since: float,
    door_prompt_seen: bool = False,
    creep_forward: bool = False,
) -> tuple[Optional[float], bool, bool]:
    """Resolve effective ``(stop_dist_m, force_stop, eff_no_accel)`` near a stop board.

    Dead-reckons remaining distance from ``last_stop_mark_m`` when distance OCR
    briefly drops out or disappears close to the board, and prevents acceleration
    whenever a stop mark is visible without a distance reading or within 45 m.
    """
    live_dist_m: Optional[float] = max(0.0, dist_mi * MI_TO_M) if dist_mi is not None else None
    stop_dist_m: Optional[float] = (
        live_dist_m
        if (
            live_dist_m is not None
            and (stop_mark or creep_forward or (at_plat and live_dist_m <= 120.0))
        )
        else None
    )
    force_stop = False

    has_recent_mark = (
        last_stop_mark_m is not None
        and last_stop_mark_t > 0.0
        and (now - last_stop_mark_t) <= 6.0
    )
    brief_flicker = (
        has_recent_mark
        and (now - last_stop_mark_t) <= 1.5
        and last_stop_mark_m <= 220.0
    )

    if stop_dist_m is not None:
        if stop_dist_m <= 0.0:
            force_stop = True
        eff_no_accel = (stop_dist_m <= 45.0) and (
            at_plat
            or stop_dist_m <= 6.5
            or spd_mph is None
            or spd_mph >= 8.0
        )
    elif has_recent_mark and (stop_mark or brief_flicker or (at_plat and last_stop_mark_m <= 60.0) or last_stop_mark_m <= 30.0):
        elapsed = max(0.0, now - last_stop_mark_t)
        v_mps = max(0.0, float(spd_mph or 0.0) * MPH_TO_MPS)
        est_m = max(0.0, last_stop_mark_m - v_mps * elapsed)
        stop_dist_m = est_m
        over_nodist = stop_mark and nodist_since > 0.0 and (now - nodist_since) >= 0.5
        if est_m <= 5.0 or (not stop_mark and est_m <= 20.0) or over_nodist:
            force_stop = True
        eff_no_accel = (est_m <= 45.0) or stop_mark or force_stop
    elif creep_forward:
        # Unparseable/nonsense distance OCR while creeping forward -> treat as 0 cm
        stop_dist_m = 0.0
        force_stop = True
        eff_no_accel = True
    elif stop_mark:
        # Stop mark is visible but distance is unreadable -> never accelerate; stop after 0.5s
        if nodist_since > 0.0 and (now - nodist_since) >= 0.5:
            force_stop = True
        eff_no_accel = True
    else:
        eff_no_accel = at_plat and door_prompt_seen

    if creep_forward and (stop_dist_m is None or stop_dist_m > 0.0):
        force_stop = False

    return stop_dist_m, force_stop, eff_no_accel


def braking_envelope(
    s_rem_m: float,
    v_mps: float,
    params: ATOParams,
    stop_margin_m: Optional[float] = None,
) -> tuple[float, float, bool]:
    """Compute C^1-continuous jerk-limited target speed and feedforward deceleration.

    Returns ``(v_target_mps, a_ff_mps2, in_flare)`` for a stopping point at
    remaining distance ``s_rem_m`` meters ahead.
    """
    margin = params.stop_margin_m if stop_margin_m is None else stop_margin_m
    s_eff = s_rem_m - margin - max(0.0, v_mps) * params.t_delay
    s_fl = flare_distance(params.a_service, params.j_max)
    v_fl = flare_speed(params.a_service, params.j_max)

    if s_eff <= 0.0:
        if v_mps <= v_fl:
            return 0.0, -0.5 * params.a_service, True
        return 0.0, -params.a_max_brake, True

    if s_eff <= s_fl:
        # Cubic flare-out: v(s) = (9/2 * j_max * s^2)^(1/3), a(s) = -(6 * j_max^2 * s)^(1/3)
        v_tgt = (4.5 * params.j_max * s_eff * s_eff) ** (1.0 / 3.0)
        a_ff = -((6.0 * params.j_max * params.j_max * s_eff) ** (1.0 / 3.0))
        return v_tgt, a_ff, True

    # Constant service deceleration segment joined C^1-smoothly to flare-out
    v_tgt = math.sqrt(v_fl * v_fl + 2.0 * params.a_service * (s_eff - s_fl))
    return v_tgt, -params.a_service, False


class BrakeCurveRecorder:
    """Online brake-curve estimator that records actual deceleration per speed band.

    Measures net specific brake deceleration ``a_max_brake = (-a_hat - drag) / u_brake``
    across low (<35 mph), mid (35-70 mph), and high (>70 mph) speed bands so braking
    envelopes and stop predictions adapt to each train's real braking performance.
    """

    BANDS = ("low", "mid", "high")

    def __init__(self, data: Optional[dict] = None) -> None:
        self._bands: dict[str, list[float]] = {b: [0.0, 0.0] for b in self.BANDS}  # [ema_a, count]
        self._braking_since: Optional[float] = None
        self._last_mag: float = 0.0
        if data:
            self.load_dict(data)

    @staticmethod
    def _band_for(v_mph: float) -> str:
        if v_mph < 35.0:
            return "low"
        if v_mph < 70.0:
            return "mid"
        return "high"

    def observe(
        self,
        v_mph: float,
        a_hat: float,
        drag: float,
        handle_pos: float,
        now_t: float,
    ) -> Optional[float]:
        """Record a deceleration sample when sustained steady service braking is active."""
        brake_mag = -handle_pos
        if brake_mag < 0.40 or v_mph < 5.0 or a_hat >= -0.12:
            self._braking_since = None
            self._last_mag = 0.0
            return None
        # Require steady brake handle so partial-release air-brake lag does not divide
        # residual high deceleration by a small brake_mag and spike a_max_brake upward.
        if self._braking_since is None or abs(brake_mag - self._last_mag) > 0.10:
            self._braking_since = now_t
            self._last_mag = brake_mag
            return None
        # Wait >= 1.0s at steady brake so actuator build-up/release lag has settled
        if (now_t - self._braking_since) < 1.0:
            return None

        net_brake = max(0.0, -a_hat - drag)
        est_max = _clamp(net_brake / brake_mag, 0.45, 1.50)
        band = self._band_for(v_mph)
        ema, cnt = self._bands[band]
        if cnt <= 0.0:
            ema = est_max
        else:
            # Smooth EMA so noisy ticks cannot whip braking envelopes mid-approach
            alpha = 0.10
            ema = alpha * est_max + (1.0 - alpha) * ema
        self._bands[band] = [ema, cnt + 1.0]
        return ema

    def effective_max_brake(self, v_mph: float, default: float) -> float:
        """Return learned full-brake deceleration (m/s^2) blended smoothly with default."""
        band = self._band_for(v_mph)
        ema, cnt = self._bands[band]
        if cnt <= 0.0:
            # Fall back to overall average across any recorded bands
            tot_cnt = sum(c for _, c in self._bands.values())
            if tot_cnt <= 0.0:
                return default
            ema = sum(e * c for e, c in self._bands.values()) / tot_cnt
            cnt = tot_cnt
        weight = min(1.0, cnt / 5.0)
        return weight * ema + (1.0 - weight) * default

    def effective_service_decel(self, v_mph: float, default_service: float, default_max: float) -> float:
        """Scale nominal service deceleration proportionally to learned brake capability.

        Never exceeds ``default_service`` so noisy high brake estimates cannot push
        stopping curves to brake later than configured service deceleration.
        """
        eff_max = self.effective_max_brake(v_mph, default_max)
        ratio = default_service / max(0.2, default_max)
        return _clamp(min(default_service, eff_max * ratio), 0.35, 1.25)

    @property
    def total_samples(self) -> int:
        return int(sum(c for _, c in self._bands.values()))

    def to_dict(self) -> dict:
        return {
            b: {"a_max": round(ema, 4), "samples": int(cnt)}
            for b, (ema, cnt) in self._bands.items()
            if cnt > 0
        }

    def load_dict(self, data: dict) -> None:
        for b in self.BANDS:
            entry = data.get(b)
            if isinstance(entry, dict) and "a_max" in entry and "samples" in entry:
                try:
                    raw_a = float(entry["a_max"])
                    raw_cnt = float(entry["samples"])
                except (TypeError, ValueError):
                    continue
                if not (math.isfinite(raw_a) and math.isfinite(raw_cnt)):
                    continue
                a_val = _clamp(raw_a, 0.45, 1.80)
                cnt = max(0.0, raw_cnt)
                self._bands[b] = [a_val, cnt]


class TractionCurveRecorder:
    """Online traction-curve estimator that records actual acceleration per speed band.

    Measures net specific traction acceleration ``a_max_tract = (a_hat + drag) / u_tract``
    across low (<35 mph), mid (35-70 mph), and high (>70 mph) speed bands so throttle
    mapping adapts rapidly to each consist's weight and power mode (AC/DC/diesel).
    """

    BANDS = ("low", "mid", "high")

    def __init__(self, data: Optional[dict] = None) -> None:
        self._bands: dict[str, list[float]] = {b: [0.0, 0.0] for b in self.BANDS}
        self._tract_since: Optional[float] = None
        self._last_mag: float = 0.0
        if data:
            self.load_dict(data)

    @staticmethod
    def _band_for(v_mph: float) -> str:
        if v_mph < 35.0:
            return "low"
        if v_mph < 70.0:
            return "mid"
        return "high"

    def observe(
        self,
        v_mph: float,
        a_hat: float,
        drag: float,
        handle_pos: float,
        now_t: float,
    ) -> Optional[float]:
        """Record an acceleration sample when sustained steady traction is active."""
        tract_mag = handle_pos
        if tract_mag < 0.25 or a_hat <= 0.10:
            self._tract_since = None
            self._last_mag = 0.0
            return None
        if self._tract_since is None or abs(tract_mag - self._last_mag) > 0.12:
            self._tract_since = now_t
            self._last_mag = tract_mag
            return None
        # Wait >= 0.8s at steady throttle so actuator/tractive-effort lag has settled
        if (now_t - self._tract_since) < 0.8:
            return None

        net_tract = max(0.0, a_hat + drag)
        est_max = _clamp(net_tract / tract_mag, 0.25, 2.50)
        band = self._band_for(v_mph)
        ema, cnt = self._bands[band]
        if cnt <= 0.0:
            ema = est_max
        else:
            alpha = 0.35
            ema = alpha * est_max + (1.0 - alpha) * ema
        self._bands[band] = [ema, cnt + 1.0]
        return ema

    def effective_max_tract(self, v_mph: float, default: float) -> float:
        """Return learned full-traction acceleration (m/s^2) blended smoothly with default."""
        band = self._band_for(v_mph)
        ema, cnt = self._bands[band]
        if cnt <= 0.0:
            tot_cnt = sum(c for _, c in self._bands.values())
            if tot_cnt <= 0.0:
                return default
            ema = sum(e * c for e, c in self._bands.values()) / tot_cnt
            cnt = tot_cnt
        weight = min(1.0, cnt / 4.0)
        return weight * ema + (1.0 - weight) * default

    @property
    def total_samples(self) -> int:
        return int(sum(c for _, c in self._bands.values()))

    def to_dict(self) -> dict:
        return {
            b: {"a_max": round(ema, 4), "samples": int(cnt)}
            for b, (ema, cnt) in self._bands.items()
            if cnt > 0
        }

    def load_dict(self, data: dict) -> None:
        for b in self.BANDS:
            entry = data.get(b)
            if isinstance(entry, dict) and "a_max" in entry and "samples" in entry:
                try:
                    raw_a = float(entry["a_max"])
                    raw_cnt = float(entry["samples"])
                except (TypeError, ValueError):
                    continue
                if not (math.isfinite(raw_a) and math.isfinite(raw_cnt)):
                    continue
                a_val = _clamp(raw_a, 0.25, 2.50)
                cnt = max(0.0, raw_cnt)
                self._bands[b] = [a_val, cnt]


class ATOController:
    """Closed-loop physics-based ATO controller."""

    def __init__(
        self,
        params: Optional[ATOParams] = None,
        brake_curve: Optional[BrakeCurveRecorder] = None,
        tract_curve: Optional[TractionCurveRecorder] = None,
    ) -> None:
        self.params = params or ATOParams()
        self.brake_curve = brake_curve or BrakeCurveRecorder()
        self.tract_curve = tract_curve or TractionCurveRecorder()
        self._last_v_mps: Optional[float] = None
        self._last_t: Optional[float] = None
        self._last_v_change_t: Optional[float] = None
        self.a_hat: float = 0.0
        self._integral: float = 0.0
        self._plat_entered_t: Optional[float] = None
        self._plat_dist_m: float = 0.0
        self._coast_latch: bool = False
        self._eb_active: bool = False
        self._eb_confirm_streak: int = 0
        self._overspeed_braking: bool = False
        self.last_decision: Optional[ATODecision] = None

    def reset(self) -> None:
        self._last_v_mps = None
        self._last_t = None
        self._last_v_change_t = None
        self.a_hat = 0.0
        self._integral = 0.0
        self._plat_entered_t = None
        self._plat_dist_m = 0.0
        self._coast_latch = False
        self._eb_active = False
        self._eb_confirm_streak = 0
        self._overspeed_braking = False
        self.last_decision = None

    def _update_accel_estimate(self, v_mps: float, now_t: float) -> float:
        p = self.params
        if self._last_v_mps is not None and self._last_t is not None:
            dt = now_t - self._last_t
            if dt >= 0.05:
                dv = v_mps - self._last_v_mps
                if abs(dv) > 1e-6:
                    # Measure over time since last speed change to reduce 1-mph quantization spikes
                    ref_t = self._last_v_change_t if self._last_v_change_t is not None else self._last_t
                    eff_dt = max(dt, now_t - ref_t)
                    inst_a = _clamp(dv / max(0.05, eff_dt), -2.5, 2.0)
                    self.a_hat = p.accel_alpha * inst_a + (1.0 - p.accel_alpha) * self.a_hat
                    self._last_v_change_t = now_t
                elif self._last_v_change_t is not None and (now_t - self._last_v_change_t) > p.accel_stale_sec:
                    self.a_hat *= 0.5
                    if abs(self.a_hat) < 0.02:
                        self.a_hat = 0.0
                self._last_v_mps = v_mps
                self._last_t = now_t
        else:
            self._last_v_mps = v_mps
            self._last_t = now_t
            self._last_v_change_t = now_t
            self.a_hat = 0.0
        return self.a_hat

    def step(
        self,
        now_speed_mph: Optional[float],
        target_speed_mph: Optional[float],
        now_t: float,
        spd_change_dir: int = 0,
        force_stop: bool = False,
        no_accel: bool = False,
        stop_dist_m: Optional[float] = None,
        red_dist_m: Optional[float] = None,
        plat_start_dist_m: Optional[float] = None,
        at_plat: bool = False,
        stop_mark: bool = False,
        creep_forward: bool = False,
        actual_handle: Optional[float] = None,
        caution_active: bool = False,
        shunt_sig: bool = False,
        in_eb: bool = False,
        speeding_warning: bool = False,
        stop_dist_live: bool = True,
    ) -> ATODecision:
        """Compute desired normalized handle position in [-1.0, +1.0]."""
        p = self.params

        if now_speed_mph is None:
            if self._eb_active or in_eb:
                self._eb_active = True
                dec = ATODecision(
                    handle=-1.0,
                    v_ref_mph=0.0,
                    v_env_mph=0.0,
                    a_cmd=-(p.a_max_brake * 1.25),
                    a_hat=self.a_hat,
                    regime="eb",
                    emergency_brake=True,
                )
                self.last_decision = dec
                return dec
            prior = self.last_decision
            prior_braking = prior is not None and prior.handle < -0.02
            if force_stop:
                hold_u = min(prior.handle, p.hold_brake_pos) if prior_braking else p.hold_brake_pos
                reg = prior.regime if (prior_braking and prior.handle < p.hold_brake_pos) else "hold"
            elif prior_braking:
                hold_u = prior.handle
                reg = prior.regime
            elif (red_dist_m is not None and red_dist_m <= p.eoa_no_accel_dist_m) or (
                stop_dist_m is not None and stop_dist_m <= p.stop_no_accel_dist_m
            ):
                hold_u = p.hold_brake_pos
                reg = "brake"
            else:
                hold_u = 0.0
                reg = "coast"
            dec = ATODecision(
                handle=hold_u,
                v_ref_mph=None,
                v_env_mph=None,
                a_cmd=hold_u * p.a_max_brake if hold_u < 0.0 else 0.0,
                a_hat=self.a_hat,
                regime=reg,
            )
            self.last_decision = dec
            return dec

        v_mps = max(0.0, float(now_speed_mph) * MPH_TO_MPS)
        dt = (now_t - self._last_t) if self._last_t is not None else 0.45
        dt = _clamp(dt, 0.05, 2.0)
        a_hat = self._update_accel_estimate(v_mps, now_t)
        drag = davis_decel(v_mps, p)

        # Online brake & traction curve recording using observed handle position.
        # Never learn service brake curves from Emergency Brake ticks.
        obs_handle = actual_handle if actual_handle is not None else (
            self.last_decision.handle if self.last_decision is not None else 0.0
        )
        if in_eb or self._eb_active:
            self.brake_curve._braking_since = None
            self.tract_curve._tract_since = None
        else:
            self.brake_curve.observe(float(now_speed_mph), a_hat, drag, obs_handle, now_t)
            self.tract_curve.observe(float(now_speed_mph), a_hat, drag, obs_handle, now_t)
        eff_max_brake = self.brake_curve.effective_max_brake(float(now_speed_mph), p.a_max_brake)
        eff_service = self.brake_curve.effective_service_decel(
            float(now_speed_mph), p.a_service, p.a_max_brake
        )
        eff_max_tract = self.tract_curve.effective_max_tract(float(now_speed_mph), p.a_max_tract)
        eff_params = (
            replace(
                p,
                a_service=eff_service,
                a_max_brake=eff_max_brake,
                a_max_tract=eff_max_tract,
            )
            if (self.brake_curve.total_samples > 0 or self.tract_curve.total_samples > 0)
            else p
        )

        # ATP Emergency Brake ('E') intervention for imminent SPAD (Red EOA) or extreme
        # close-range stop-mark overshoot (e.g. terminus buffer stop <= 30 m at >= 14.5 mph).
        # Evaluate red-signal EB and stop-mark EB independently so a distant red starter
        # signal never masks an imminent close buffer-stop overshoot.
        red_eb_trig = False
        stop_eb_trig = False
        if not creep_forward and now_speed_mph > 0.5:
            lag_m = v_mps * (p.t_delay * 0.5)
            if red_dist_m is not None and red_dist_m >= 0.0 and v_mps >= 3.5:
                s_rem_red = max(1.0, float(red_dist_m) - max(p.stop_margin_m, 10.0) - lag_m)
                red_a_req = (v_mps * v_mps) / (2.0 * s_rem_red)
                if red_a_req > eff_max_brake * 0.98:
                    red_eb_trig = True
            if (
                stop_mark
                and stop_dist_live
                and stop_dist_m is not None
                and 0.0 <= stop_dist_m <= 30.0
                and v_mps >= 6.5
            ):
                s_rem_stop = max(1.0, float(stop_dist_m) - p.stop_mark_margin_m - lag_m)
                stop_a_req = (v_mps * v_mps) / (2.0 * s_rem_stop)
                if stop_a_req > eff_max_brake * 1.25:
                    stop_eb_trig = True

        if now_speed_mph <= 0.5:
            self._eb_active = False
            self._eb_confirm_streak = 0
            if in_eb:
                # At standstill while HUD still reports EB: request release (emergency_brake=False)
                # but hold brake instead of commanding traction before EB is cleared.
                self._integral = 0.0
                self._coast_latch = False
                self._overspeed_braking = False
                dec = ATODecision(
                    handle=p.hold_brake_pos,
                    v_ref_mph=0.0,
                    v_env_mph=0.0,
                    a_cmd=-p.a_service,
                    a_hat=a_hat,
                    regime="hold",
                    emergency_brake=False,
                )
                self.last_decision = dec
                return dec
        elif in_eb:
            # External / visually confirmed in-game EB: stay in EB regime until standstill
            self._eb_active = True
            self._eb_confirm_streak = 2
        elif self._eb_active:
            # Standstill latch: keep EB active while still moving (BR cannot release EB > 0 mph)
            pass
        elif red_eb_trig:
            self._eb_active = True
            self._eb_confirm_streak = 2
        elif stop_eb_trig:
            self._eb_confirm_streak += 1
            if self._eb_confirm_streak >= 2:
                self._eb_active = True
        else:
            self._eb_confirm_streak = 0

        if self._eb_active:
            self._integral = 0.0
            self._coast_latch = False
            self._overspeed_braking = False
            dec = ATODecision(
                handle=-1.0,
                v_ref_mph=0.0,
                v_env_mph=0.0,
                a_cmd=-(eff_max_brake * 1.25),
                a_hat=a_hat,
                regime="eb",
                emergency_brake=True,
            )
            self.last_decision = dec
            return dec

        # Gentle self-correction creep targeting the OCR stop mark / signal position
        if creep_forward and red_dist_m is None:
            self._integral = 0.0
            if stop_dist_m is not None:
                if stop_dist_m <= 0.0:
                    if now_speed_mph <= 0.5:
                        u, reg = p.hold_brake_pos, "hold"
                    else:
                        u, reg = -0.45, "brake"
                    dec = ATODecision(
                        handle=u,
                        v_ref_mph=0.0,
                        v_env_mph=0.0,
                        a_cmd=u * eff_max_brake,
                        a_hat=a_hat,
                        regime=reg,
                    )
                    self.last_decision = dec
                    return dec
                v_env_creep_mps, _, _ = braking_envelope(
                    stop_dist_m, v_mps, eff_params, stop_margin_m=0.0
                )
                v_env_creep_mph = v_env_creep_mps * MPS_TO_MPH
                v_tgt_mph = min(4.0, v_env_creep_mph)
                if v_tgt_mph <= 0.5:
                    u, reg = (p.hold_brake_pos, "hold") if now_speed_mph <= 0.5 else (-0.40, "brake")
                elif now_speed_mph < max(1.0, v_tgt_mph - 1.0):
                    u, reg = 0.25, "creep"
                elif now_speed_mph <= v_tgt_mph + 0.5:
                    u, reg = 0.0, "creep"
                else:
                    u, reg = -0.30, "brake"
                dec = ATODecision(
                    handle=u,
                    v_ref_mph=v_tgt_mph,
                    v_env_mph=v_env_creep_mph,
                    a_cmd=u * (eff_max_tract if u >= 0 else eff_max_brake),
                    a_hat=a_hat,
                    regime=reg,
                )
                self.last_decision = dec
                return dec
            if now_speed_mph < 3.0:
                u, reg = 0.25, "creep"
            elif now_speed_mph <= 4.5:
                u, reg = 0.0, "creep"
            else:
                u, reg = -0.30, "brake"
            dec = ATODecision(
                handle=u,
                v_ref_mph=4.0,
                v_env_mph=None,
                a_cmd=u * (eff_max_tract if u >= 0 else eff_max_brake),
                a_hat=a_hat,
                regime=reg,
            )
            self.last_decision = dec
            return dec

        # Standstill hold at platform / red signal / explicit force_stop at 0 speed.
        # If the brake is already firmly applied (within 12% of hold_brake_pos or stronger),
        # keep the current brake position instead of repeatedly micro-nudging while stopped.
        if (force_stop or at_plat) and now_speed_mph <= 0.5:
            self._integral = 0.0
            hold_thresh = min(-0.35, p.hold_brake_pos + 0.12)
            hold_u = (
                actual_handle
                if (actual_handle is not None and actual_handle <= hold_thresh)
                else p.hold_brake_pos
            )
            dec = ATODecision(
                handle=hold_u,
                v_ref_mph=0.0,
                v_env_mph=0.0,
                a_cmd=-p.a_service,
                a_hat=a_hat,
                regime="hold",
                plat_dist_m=self._plat_dist_m,
                virt_stop_m=(
                    max(0.0, float(p.train_length_m) + max(0.0, float(p.plat_clear_margin_m)) - self._plat_dist_m)
                    if at_plat and stop_dist_m is None and p.train_length_m is not None and p.train_length_m > 0.0
                    else None
                ),
            )
            self.last_decision = dec
            return dec

        # Determine nearest effective stopping point (red signal or station/stop-mark stop)
        active_stop_m: Optional[float] = None
        margin_m = p.stop_mark_margin_m if stop_mark else p.stop_margin_m
        if red_dist_m is not None and red_dist_m >= 0.0:
            active_stop_m = red_dist_m
            margin_m = max(p.stop_margin_m, 18.0)  # Extra safety margin before a red signal (EOA)
        if stop_dist_m is not None and stop_dist_m >= 0.0:
            stop_margin = p.stop_mark_margin_m if (stop_mark or at_plat) else p.stop_margin_m
            if active_stop_m is None or (stop_dist_m - stop_margin) < (active_stop_m - margin_m):
                active_stop_m = stop_dist_m
                margin_m = stop_margin

        v_env_mps: Optional[float] = None
        a_ff_brake: float = 0.0
        in_flare: bool = False
        if active_stop_m is not None:
            v_env_mps, a_ff_brake, in_flare = braking_envelope(
                active_stop_m, v_mps, eff_params, stop_margin_m=margin_m
            )

        # Fallback if force_stop is requested without a distance reading
        if force_stop and active_stop_m is None:
            # Smooth service brake proportional to speed (flare-out below 12 mph)
            self._integral = 0.0
            if now_speed_mph >= 35:
                u = -0.95
            elif now_speed_mph >= 15:
                u = -0.70
            else:
                u = -_clamp(0.35 + 0.025 * now_speed_mph, 0.35, 0.65)
            dec = ATODecision(
                handle=u,
                v_ref_mph=0.0,
                v_env_mph=0.0,
                a_cmd=u * eff_max_brake,
                a_hat=a_hat,
                regime="brake",
            )
            self.last_decision = dec
            return dec

        # Compute SSEM speed ceiling (subtract small ATO buffer unless target is 0)
        v_ceil_mps: Optional[float] = None
        eff_limit_mph: Optional[float] = None
        if target_speed_mph is not None:
            eff_limit_mph = max(0.0, float(target_speed_mph))
            if target_speed_mph <= 0:
                v_ceil_mps = 0.0
            else:
                buf = min(p.speed_buffer_mph, max(0.0, target_speed_mph - 5.0))
                v_ceil_mps = max(0.0, (target_speed_mph - buf) * MPH_TO_MPS)

        # Platform-start entry envelope when approaching a station before the stop mark is visible:
        # "in x miles" in the timetable is to the START of the platform, not the stop mark.
        if plat_start_dist_m is not None and plat_start_dist_m >= 0.0 and stop_dist_m is None:
            v_entry_mph = speed_reduction_envelope_mph(
                plat_start_dist_m,
                p.plat_entry_speed_mph,
                now_speed_mph,
                a_decel=eff_service,
                margin_m=0.0,
                t_delay=p.t_delay,
            )
            v_entry_mps = v_entry_mph * MPH_TO_MPS
            v_ceil_mps = v_entry_mps if v_ceil_mps is None else min(v_ceil_mps, v_entry_mps)
            eff_limit_mph = v_entry_mph if eff_limit_mph is None else min(eff_limit_mph, v_entry_mph)

        # In-platform speed cap:
        # - When OCR stop_dist_m is known (e.g. stop mark / buffer stop 0.16 mi ahead),
        #   cap at plat_in_start_mph and let braking_envelope(stop_dist_m) handle the
        #   deceleration curve so we do not brake down to 5 mph hundreds of meters early.
        # - Only fall back to the time/distance decay curve when stop_dist_m is unknown.
        virt_stop_m: Optional[float] = None
        v_virt_mps: Optional[float] = None
        if at_plat:
            if stop_dist_m is not None:
                self._plat_entered_t = None
                self._plat_dist_m = 0.0
                v_plat_cap_mph = p.plat_in_start_mph
            else:
                if self._plat_entered_t is None:
                    self._plat_entered_t = now_t
                    self._plat_dist_m = 0.0
                else:
                    self._plat_dist_m += v_mps * dt
                elapsed_plat_s = max(0.0, now_t - self._plat_entered_t)
                if p.train_length_m is not None and p.train_length_m > 0.0:
                    target_entry_m = float(p.train_length_m) + max(0.0, float(p.plat_clear_margin_m))
                    virt_stop_m = max(0.0, target_entry_m - self._plat_dist_m)
                    v_plat_cap_mph = p.plat_in_start_mph
                    v_virt_mps = braking_envelope(
                        virt_stop_m, v_mps, eff_params, stop_margin_m=p.stop_mark_margin_m
                    )[0]
                    v_env_mps = v_virt_mps if v_env_mps is None else min(v_env_mps, v_virt_mps)
                    if virt_stop_m <= 0.5 or (virt_stop_m <= 1.5 and now_speed_mph <= 1.0):
                        self._integral = 0.0
                        hold_u = p.hold_brake_pos
                        dec = ATODecision(
                            handle=hold_u, v_ref_mph=0.0, v_env_mph=0.0,
                            a_cmd=-p.a_service, a_hat=a_hat, regime="hold",
                            plat_dist_m=self._plat_dist_m, virt_stop_m=virt_stop_m,
                        )
                        self.last_decision = dec
                        return dec
                else:
                    decay_mph = max(
                        elapsed_plat_s * p.plat_creep_decay_mph_per_s,
                        self._plat_dist_m * p.plat_creep_decay_mph_per_m,
                    )
                    v_plat_cap_mph = max(p.plat_creep_min_mph, p.plat_in_start_mph - decay_mph)
            v_plat_cap_mps = v_plat_cap_mph * MPH_TO_MPS
            v_ceil_mps = v_plat_cap_mps if v_ceil_mps is None else min(v_ceil_mps, v_plat_cap_mps)
            eff_limit_mph = v_plat_cap_mph if eff_limit_mph is None else min(eff_limit_mph, v_plat_cap_mph)
        else:
            self._plat_entered_t = None
            self._plat_dist_m = 0.0

        # Combine civil/signal ceiling with distance braking envelope
        if v_ceil_mps is not None and v_env_mps is not None:
            v_ref_mps = min(v_ceil_mps, v_env_mps)
        elif v_env_mps is not None:
            v_ref_mps = v_env_mps
        elif v_ceil_mps is not None:
            v_ref_mps = v_ceil_mps
        else:
            dec = ATODecision(
                handle=0.0,
                v_ref_mph=None,
                v_env_mph=None,
                a_cmd=0.0,
                a_hat=a_hat,
                regime="coast",
            )
            self.last_decision = dec
            return dec

        # Is the distance braking curve currently binding?
        on_brake_curve = (
            v_env_mps is not None
            and (v_ceil_mps is None or v_env_mps <= v_ceil_mps + 1.0)
            and (v_mps >= v_env_mps - 1.5)
        )

        # Do not apply brakes for small overspeed (within +overspeed_brake_margin_mph of limit)
        # on open-line civil limits; tighten to 1.0 mph on caution signals, shunt signals,
        # platform-entry approaches, or low-speed depot/throat limits (<= 20 mph), and 0.0 mph
        # on an active "You are speeding!" warning.
        strict_limit = (
            caution_active
            or shunt_sig
            or plat_start_dist_m is not None
            or (eff_limit_mph is not None and eff_limit_mph <= 20.0)
        )
        eff_overspeed_margin = 0.0 if speeding_warning else (1.0 if strict_limit else p.overspeed_brake_margin_mph)

        # Evaluate overspeed braking hysteresis BEFORE open_line_cruise so cruise grace
        # never fights an active overspeed braking latch.
        if on_brake_curve or force_stop or at_plat or eff_limit_mph is None or eff_limit_mph <= 0.0:
            self._overspeed_braking = False
        elif speeding_warning or now_speed_mph > (eff_limit_mph + eff_overspeed_margin):
            self._overspeed_braking = True
        elif self._overspeed_braking:
            release_margin = min(1.5, eff_overspeed_margin * 0.4)
            if now_speed_mph <= (eff_limit_mph + release_margin):
                self._overspeed_braking = False
                self._coast_latch = True

        # Open-line cruising grace target: ride the overspeed grace window up to
        # limit + cruise_grace_mph (capped safely below overspeed_brake_margin_mph),
        # then latch into coast until speed bleeds down by coast_reengage_drop_mph.
        # Disabled in shunt/depot/low-speed zones (< 30 mph), platform approaches,
        # caution approaches, and while overspeed braking is latched.
        open_line_cruise = (
            not on_brake_curve
            and not force_stop
            and not at_plat
            and not no_accel
            and not caution_active
            and not shunt_sig
            and not speeding_warning
            and not self._overspeed_braking
            and plat_start_dist_m is None
            and stop_dist_m is None
            and red_dist_m is None
            and eff_limit_mph is not None
            and eff_limit_mph >= 30.0
            and (v_env_mps is None or (v_ceil_mps is not None and v_ceil_mps <= v_env_mps))
        )
        if speeding_warning and eff_limit_mph is not None and eff_limit_mph > 0.0:
            v_ref_mps = min(v_ref_mps, max(0.0, (eff_limit_mph - 1.0) * MPH_TO_MPS))
        elif self._overspeed_braking and eff_limit_mph is not None and eff_limit_mph > 0.0:
            v_ref_mps = min(v_ref_mps, eff_limit_mph * MPH_TO_MPS)
        elif open_line_cruise and p.cruise_grace_mph > 0.0:
            eff_grace = min(p.cruise_grace_mph, max(0.0, p.overspeed_brake_margin_mph - 1.0))
            v_cruise_upper_mps = (eff_limit_mph + eff_grace) * MPH_TO_MPS
            if v_env_mps is not None:
                v_cruise_upper_mps = min(v_cruise_upper_mps, v_env_mps)
            v_ref_mps = max(v_ref_mps, v_cruise_upper_mps)

        # EOA (red signal / stop mark) approach & no-acceleration balance:
        # - Never accelerate close to a red signal (<= 65 m) or within stop_no_accel_dist_m
        #   (45 m) of a stop mark.
        # - Never use Davis coast-to-stop distance (s_coast_m) for red signals: steel-wheel
        #   rolling resistance is so tiny (~0.018 m/s^2) that 12-15 mph coasts > 1 km, causing
        #   multi-minute slow crawls that risk server ghosting.
        # - When red_beyond_plat (red starter past upcoming platform start), roll in smoothly
        #   up to min(plat_entry_speed_mph, eoa_max_accel_mph) under the red braking envelope.
        # - Between 65 m and eoa_no_accel_dist_m (200 m), never surge above 15 mph, but allow
        #   drawing forward up to min(15 mph, v_env - 3 mph) if crawling below 15 mph.
        # - Beyond eoa_no_accel_dist_m (> 200 m), approach briskly up to eoa_max_accel_mph
        #   (default 30 mph, bounded by v_env), coasting once at/above eoa_max_accel_mph.
        eoa_no_accel = False
        red_margin = max(p.stop_margin_m, 18.0)
        red_beyond_plat = bool(
            red_dist_m is not None
            and plat_start_dist_m is not None
            and not at_plat
            and red_dist_m > plat_start_dist_m
            and red_dist_m > (red_margin + 10.0)
        )
        if red_dist_m is not None and red_dist_m >= 0.0:
            v_env_mph_now = (v_env_mps * MPS_TO_MPH) if v_env_mps is not None else 999.0
            if red_beyond_plat:
                roll_cap_mph = min(p.plat_entry_speed_mph, p.eoa_max_accel_mph)
                if now_speed_mph >= roll_cap_mph or on_brake_curve:
                    eoa_no_accel = True
                else:
                    v_roll_cap_mps = roll_cap_mph * MPH_TO_MPS
                    v_ref_mps = min(v_ref_mps, v_roll_cap_mps)
            elif red_dist_m <= 65.0 or on_brake_curve:
                eoa_no_accel = True
            elif red_dist_m <= p.eoa_no_accel_dist_m:
                draw_cap_mph = min(15.0, p.eoa_max_accel_mph, max(0.0, v_env_mph_now - 3.0))
                if now_speed_mph >= draw_cap_mph or draw_cap_mph < 5.0:
                    eoa_no_accel = True
                else:
                    v_ref_mps = min(v_ref_mps, draw_cap_mph * MPH_TO_MPS)
            elif now_speed_mph >= p.eoa_max_accel_mph:
                eoa_no_accel = True
            else:
                v_eoa_cap_mps = min(
                    p.eoa_max_accel_mph * MPH_TO_MPS,
                    max(0.0, (v_env_mph_now - 2.0) * MPH_TO_MPS),
                )
                if v_eoa_cap_mps <= v_mps:
                    eoa_no_accel = True
                else:
                    v_ref_mps = min(v_ref_mps, v_eoa_cap_mps)

        if stop_mark and stop_dist_m is not None and stop_dist_m >= 0.0:
            v_env_mph_now = (v_env_mps * MPS_TO_MPH) if v_env_mps is not None else 999.0
            if stop_dist_m <= p.stop_no_accel_dist_m:
                # Close to stop mark (<= 45 m): never accelerate if already at platform,
                # using dead-reckoned distance, or moving briskly; only allow a gentle
                # draw-forward from standstill/crawl when live distance shows ample room.
                draw_cap_mph = min(8.0, max(0.0, v_env_mph_now - 2.0))
                if (
                    at_plat
                    or not stop_dist_live
                    or stop_dist_m <= (p.stop_mark_margin_m + 5.0)
                    or now_speed_mph >= draw_cap_mph
                    or draw_cap_mph < 4.0
                    or on_brake_curve
                ):
                    eoa_no_accel = True
                else:
                    v_ref_mps = min(v_ref_mps, draw_cap_mph * MPH_TO_MPS)
            else:
                # Beyond stop_no_accel_dist_m (> 45 m): do not use Davis s_coast_m (which
                # cuts traction at 3-5 mph); approach cleanly up to 12 mph (<= 200 m) or
                # plat_in_start_mph (> 200 m), bounded by the stop-mark braking envelope.
                stop_cap_base = p.plat_in_start_mph if stop_dist_m > 200.0 else 12.0
                stop_cap_mph = min(stop_cap_base, max(0.0, v_env_mph_now - 2.0))
                if now_speed_mph >= stop_cap_mph or on_brake_curve:
                    eoa_no_accel = True
                else:
                    v_ref_mps = min(v_ref_mps, stop_cap_mph * MPH_TO_MPS)

        # Near-station caller no_accel (PLAT_NO_ACCEL_MI) is meant to prevent high-speed
        # surging before platform entry, NOT to trap a train stopped or crawling after a
        # red signal clears (or with a red starter beyond platform start). Allow smooth
        # acceleration up to approach_cap_mph while still obeying any red/stop-mark EOA.
        approach_cap_mph = (
            min(p.plat_entry_speed_mph, p.eoa_max_accel_mph)
            if red_beyond_plat
            else p.plat_entry_speed_mph
        )
        allow_plat_approach_accel = (
            plat_start_dist_m is not None
            and not at_plat
            and not force_stop
            and not (stop_mark and stop_dist_m is None)
            and now_speed_mph < approach_cap_mph
        )
        if no_accel and allow_plat_approach_accel:
            v_ref_mps = min(v_ref_mps, approach_cap_mph * MPH_TO_MPS)
        eff_caller_no_accel = no_accel and not allow_plat_approach_accel
        virtual_no_accel = (
            virt_stop_m is not None and virt_stop_m <= 30.0
            and v_virt_mps is not None and v_mps >= v_virt_mps - 0.5
        )
        eff_no_accel = eff_caller_no_accel or eoa_no_accel or self._overspeed_braking or virtual_no_accel

        err_v = v_ref_mps - v_mps  # positive = too slow, negative = too fast

        within_overspeed_tol = (
            not on_brake_curve
            and not force_stop
            and not at_plat
            and not speeding_warning
            and not self._overspeed_braking
            and eff_limit_mph is not None
            and eff_limit_mph > 0.0
            and now_speed_mph <= (eff_limit_mph + eff_overspeed_margin)
        )

        # Schmitt-trigger coasting latch: prevents 1-mph chatter (e.g. 98->coast->97->P4->98).
        if on_brake_curve or force_stop or at_plat:
            self._coast_latch = False
        elif err_v <= 0.0 and within_overspeed_tol:
            self._coast_latch = True
        elif self._coast_latch:
            reengage_drop_mps = max(p.coast_under_mps, p.coast_reengage_drop_mph * MPH_TO_MPS)
            if not within_overspeed_tol or err_v > reengage_drop_mps:
                self._coast_latch = False

        # Pontryagin coasting regime: latched glide, small overspeed, or (non-cruise) deadband
        if (
            not on_brake_curve
            and not force_stop
            and (
                self._coast_latch
                or (err_v <= 0.0 and within_overspeed_tol)
                or (
                    not open_line_cruise
                    and (-p.coast_over_mps <= err_v <= p.coast_under_mps)
                    and not (err_v < -0.2 and spd_change_dir > 0)
                )
            )
        ):
            self._integral *= 0.7  # Bleed integral gently while coasting
            dec = ATODecision(
                handle=0.0,
                v_ref_mph=v_ref_mps * MPS_TO_MPH,
                v_env_mph=(v_env_mps * MPS_TO_MPH) if v_env_mps is not None else None,
                a_cmd=-drag,
                a_hat=a_hat,
                regime="coast",
                plat_dist_m=self._plat_dist_m,
                virt_stop_m=virt_stop_m,
            )
            self.last_decision = dec
            return dec

        # Feedforward acceleration
        if on_brake_curve:
            a_ff = a_ff_brake
        elif err_v < -p.coast_over_mps:
            a_ff = 0.0
        else:
            # Cruise / traction feedforward cancels running resistance
            a_ff = drag

        # Integral update with conditional anti-windup & sign-flip reset
        if (err_v > 0.0 and self._integral < 0.0) or (err_v < 0.0 and self._integral > 0.0):
            self._integral = 0.0
        if not (eff_no_accel and err_v > 0.0):
            self._integral = _clamp(self._integral + p.ki * err_v * dt, -p.i_clamp, p.i_clamp)

        # PID + feedforward (derivative on measurement -kd * a_hat avoids kick on limit step)
        a_cmd = a_ff + p.kp * err_v + self._integral - p.kd * a_hat

        # Enforce eff_no_accel (EOA / stop mark / platform)
        if eff_no_accel and a_cmd > 0.0:
            a_cmd = 0.0
            self._integral = min(0.0, self._integral)

        # Map commanded acceleration to normalized handle position in [-1.0, +1.0]
        if a_cmd >= 0.0:
            if eff_no_accel or on_brake_curve:
                u = 0.0
                regime = "coast"
            else:
                # Include drag compensation for traction side
                u = _clamp((a_cmd + (0.0 if a_ff >= drag else drag)) / max(0.2, eff_max_tract), 0.0, 1.0)
                # Avoid tiny meaningless micro-throttle commands
                if u < 0.08:
                    u = 0.0
                    regime = "coast"
                else:
                    regime = "tract" if err_v > 1.5 else "cruise"
        else:
            if within_overspeed_tol:
                u = 0.0
                regime = "coast"
            else:
                # Natural drag assists braking, so net brake effort needed is |a_cmd| - drag
                brake_decel_needed = max(0.0, -a_cmd - drag)
                u = -_clamp(brake_decel_needed / max(0.2, eff_max_brake), 0.0, 1.0)
                if abs(u) < 0.08 and not on_brake_curve:
                    u = 0.0
                    regime = "coast"
                else:
                    regime = "flare" if (on_brake_curve and in_flare) else "brake"

        dec = ATODecision(
            handle=u,
            v_ref_mph=v_ref_mps * MPS_TO_MPH,
            v_env_mph=(v_env_mps * MPS_TO_MPH) if v_env_mps is not None else None,
            a_cmd=a_cmd,
            a_hat=a_hat,
            regime=regime,
            plat_dist_m=self._plat_dist_m,
            virt_stop_m=virt_stop_m,
        )
        self.last_decision = dec
        return dec
