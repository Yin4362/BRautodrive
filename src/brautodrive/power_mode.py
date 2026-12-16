"""Bi-mode and tri-mode power switching controller for British Railway.

Coordinates three complementary layers:
  1. Ground-truth power capability & state tracking (from Consist Stats, TrainProfile,
     and remindUI banners including ``Starting Engines`` spool-up).
  2. Proactive timetable-driven "flying changeover" using ``profiles/electrification.json``:
     - OHLE -> unelectrified: start diesel engines while still under OHLE, wait for
       spool-up completion (~10-12 s), then lower pantograph cleanly.
     - Unelectrified -> OHLE: once confirmed inside an OHLE station/zone (and not
       immediately heading back into unelectrified track), raise pantograph and
       then shut down diesel engines (or disable battery).
  3. Reactive fallback watchdog for unmapped stations/branches: if ``No power`` is
     shown or sustained traction commands produce zero acceleration while on OHLE,
     automatically engage diesel/battery backup and lower the pantograph.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
import re
import threading
from typing import Iterable, Optional

from .profiles import _profiles_dir

_log = logging.getLogger(__name__)


def _norm_station_name(name: Optional[str]) -> str:
    if not name:
        return ""
    s = name.lower().strip()
    s = re.sub(r"[^a-z0-9\s\-]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def infer_power_capabilities(
    train_name: str = "",
    explicit_modes: Optional[Iterable[str]] = None,
) -> set[str]:
    """Return canonical traction capabilities from ``{'ohle', 'third_rail', 'diesel', 'battery'}``."""
    caps: set[str] = set()
    if explicit_modes:
        for raw in explicit_modes:
            low = str(raw or "").lower()
            if "ohle" in low or "overhead" in low or "pantograph" in low or "25kv" in low or low == "electric":
                caps.add("ohle")
            if "3rd" in low or "third" in low or "dc" in low or "750v" in low:
                caps.add("third_rail")
            if "diesel" in low or "engine" in low:
                caps.add("diesel")
            if "battery" in low or "batt" in low:
                caps.add("battery")
        if caps:
            return caps

    low_name = (train_name or "").lower()
    # Composite multi-class profile names that mix pure-diesel/pure-electric with bi/tri-mode
    # (e.g. "Class 231/745/755/756") cannot be reliably classified by name alone; wait for
    # explicit TrainProfile.power_modes or Consist Stats OCR.
    if re.search(r"\b(?:231|745)\b", low_name) and re.search(r"\b(?:755|756)\b", low_name):
        return caps
    # Tri-mode units (OHLE + Diesel + Battery)
    if re.search(r"\b(?:class\s*)?756\b", low_name):
        return {"ohle", "diesel", "battery"}
    # Bi-mode OHLE + Diesel units in British Railway (including "Class 180/80X" / "Class 80X")
    if re.search(r"\b(?:class\s*)?(?:80x|800|802|805|807|810|755|769|222|220|221)\b", low_name):
        if re.search(r"\b(?:220|221|222)\b", low_name):
            return {"diesel"}
        return {"ohle", "diesel"}
    # Bi-mode Battery + Electric units
    if re.search(r"\b(?:class\s*)?(?:230|777)\b", low_name):
        return {"ohle", "battery"}
    return caps


class ElectrificationMap:
    """Station -> supply type lookup loaded from ``profiles/electrification.json``."""

    VALID_SUPPLIES = {"ohle", "boundary", "third_rail", "none"}

    def __init__(self, stations: Optional[dict[str, str]] = None) -> None:
        self._stations: dict[str, str] = {}
        if stations:
            for k, v in stations.items():
                nk = _norm_station_name(k)
                nv = str(v or "").lower().strip()
                if nk and nv in self.VALID_SUPPLIES:
                    self._stations[nk] = nv

    @classmethod
    def load_default(cls) -> "ElectrificationMap":
        path = os.path.join(_profiles_dir(), "electrification.json")
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                raw_map = data.get("stations", data) if isinstance(data, dict) else {}
                if isinstance(raw_map, dict):
                    return cls(raw_map)
            except Exception as exc:
                _log.warning("Failed to load electrification map %s: %s", path, exc)
        return cls(
            {
                "cuffley": "ohle",
                "norrington": "ohle",
                "hulme heath": "ohle",
                "freston junction": "ohle",
                "leaton": "boundary",
                "meryon": "none",
                "whetstone": "none",
                "abbey road": "none",
                "longbow beach": "none",
                "victoria docks": "none",
                "pencarn": "none",
                "brynmouth": "none",
                "ashdean": "none",
                "belmond green": "none",
            }
        )

    def lookup(self, station_name: Optional[str]) -> Optional[str]:
        """Return supply type (``'ohle'``, ``'boundary'``, ``'third_rail'``, ``'none'``) or None."""
        nk = _norm_station_name(station_name)
        if not nk:
            return None
        if nk in self._stations:
            return self._stations[nk]
        # Tolerate trailing/leading OCR words (e.g. "meryon fast") only on whole-word
        # matches of a full known station name; never reverse-match a short word like
        # "junction" or "street" against a longer multi-word station name.
        best_match: Optional[tuple[int, str]] = None
        for key, supply in self._stations.items():
            if len(key) >= 5 and re.search(rf"(?<![a-z0-9]){re.escape(key)}(?![a-z0-9])", nk):
                if best_match is None or len(key) > best_match[0]:
                    best_match = (len(key), supply)
        return best_match[1] if best_match is not None else None


@dataclass
class PowerAction:
    """Power-switching hold action requested by ``PowerModeController``."""

    flag: str           # e.g. "start_engines", "stop_engines", "raise_pantograph", "lower_pantograph", "enable_battery", "disable_battery"
    key: str            # "o", "p", or "9"
    label: str          # Human-readable log label
    reason: str         # Why the transition was triggered
    target_mode: Optional[str] = None  # Resulting logical power mode ("ohle", "diesel", "battery")


class PowerModeController:
    """State machine for clean bi-mode & tri-mode power switching."""

    ENGINE_SPOOL_FALLBACK_S = 11.5
    ENGINE_SPOOL_MIN_S = 6.0
    STARTING_BANNER_MISS_FRAMES = 3
    STARTING_BANNER_MISS_SEC = 1.5
    OHLE_SETTLE_BEFORE_STOP_ENGINES_S = 2.5
    ACTION_COOLDOWN_S = 3.0
    TRACTION_LOSS_TIMEOUT_S = 3.5

    def __init__(
        self,
        capabilities: Optional[set[str]] = None,
        elec_map: Optional[ElectrificationMap] = None,
    ) -> None:
        self._lock = threading.RLock()
        self.capabilities: set[str] = set(capabilities or ())
        self.elec_map: ElectrificationMap = elec_map or ElectrificationMap.load_default()
        self.reset()

    def set_capabilities(self, capabilities: set[str]) -> None:
        with self._lock:
            self.capabilities = set(capabilities or ())

    def reset(self) -> None:
        with self._lock:
            # Unknown until observed via prompt/switch or inferred from running segment
            self.pan_up: Optional[bool] = None
            self.engine_on: Optional[bool] = None
            self.battery_on: Optional[bool] = None
            self.active_mode: str = "unknown"

            # Transition tracking
            self._phase: str = "idle"  # "idle", "to_offwire_wait_engine", "to_offwire_lower_pan", "to_ohle_stop_backup"
            self._engines_starting: bool = False
            self._engines_start_sent_t: float = 0.0
            self._starting_banner_seen: bool = False
            self._starting_banner_first_t: float = 0.0
            self._starting_banner_last_seen_t: float = 0.0
            self._starting_banner_miss_streak: int = 0
            self._pan_raised_t: float = 0.0
            self._last_action_t: float = -1e9
            self._no_power_seen_t: float = -1e9
            self._traction_stall_since: Optional[float] = None

    @property
    def is_multimode(self) -> bool:
        with self._lock:
            has_elec = "ohle" in self.capabilities
            has_offwire = "diesel" in self.capabilities or "battery" in self.capabilities
            return has_elec and has_offwire

    @property
    def prefers_diesel_offwire(self) -> bool:
        with self._lock:
            return "diesel" in self.capabilities

    def _update_active_mode(self) -> str:
        if self.pan_up is True:
            self.active_mode = "ohle"
        elif self.engine_on is True:
            self.active_mode = "diesel"
        elif self.battery_on is True:
            self.active_mode = "battery"
        else:
            self.active_mode = "unknown"
        return self.active_mode

    def on_remind_flags(self, rflags: dict[str, bool], now: float) -> None:
        """Observe live ``remindUI`` flags so manual/game events stay synced with state."""
        with self._lock:
            if rflags.get("starting_engines"):
                if not self._starting_banner_seen:
                    self._starting_banner_first_t = now
                self._engines_starting = True
                self._starting_banner_seen = True
                self._starting_banner_last_seen_t = now
                self._starting_banner_miss_streak = 0
            elif self._engines_starting and self._starting_banner_seen:
                # Debounce 1-frame OCR flickers of 'Starting Engines' so we never drop
                # the pantograph mid-spool before engines are actually ready.
                self._starting_banner_miss_streak += 1
                ref_start_t = (
                    self._engines_start_sent_t
                    if self._engines_start_sent_t > 0.0
                    else self._starting_banner_first_t
                )
                elapsed_spool = max(0.0, now - ref_start_t)
                absent_for = max(0.0, now - self._starting_banner_last_seen_t)
                if elapsed_spool >= self.ENGINE_SPOOL_MIN_S and (
                    self._starting_banner_miss_streak >= self.STARTING_BANNER_MISS_FRAMES
                    or absent_for >= self.STARTING_BANNER_MISS_SEC
                ):
                    self._engines_starting = False
                    self._starting_banner_seen = False
                    self._starting_banner_miss_streak = 0
                    self.engine_on = True
                    self._update_active_mode()

            if rflags.get("no_power"):
                self._no_power_seen_t = now

    def on_hold_completed(self, flag: str, now: float) -> str:
        """Update internal power-source state after a power key hold finishes.

        Returns the resulting active power mode (``'ohle'``, ``'diesel'``, ``'battery'``, or ``'unknown'``).
        """
        with self._lock:
            self._last_action_t = now
            if flag == "raise_pantograph":
                self.pan_up = True
                self._pan_raised_t = now
                if self._phase == "idle" and (self.engine_on is True or self.battery_on is True):
                    self._phase = "to_ohle_stop_backup"
            elif flag == "lower_pantograph":
                self.pan_up = False
                if self._phase == "to_offwire_lower_pan":
                    self._phase = "idle"
            elif flag == "start_engines":
                self._engines_starting = True
                self._engines_start_sent_t = now
                self._starting_banner_seen = False
                self._starting_banner_first_t = 0.0
                self._starting_banner_last_seen_t = 0.0
                self._starting_banner_miss_streak = 0
                if self.pan_up is True and self._phase == "idle":
                    # Manual or remindUI engine start while pan is up -> finish lowering pan after spool-up
                    self._phase = "to_offwire_wait_engine"
            elif flag == "stop_engines":
                self.engine_on = False
                self._engines_starting = False
                self._starting_banner_seen = False
                self._starting_banner_miss_streak = 0
                if self._phase == "to_ohle_stop_backup" and self.battery_on is not True:
                    self._phase = "idle"
            elif flag == "enable_battery":
                self.battery_on = True
                if self._phase == "to_offwire_wait_engine":
                    self._phase = "to_offwire_lower_pan" if self.pan_up is True else "idle"
            elif flag == "disable_battery":
                self.battery_on = False
                if self._phase == "to_ohle_stop_backup" and self.engine_on is not True:
                    self._phase = "idle"
            return self._update_active_mode()

    def step(
        self,
        *,
        now: float,
        current_station: Optional[str] = None,
        then_station: Optional[str] = None,
        dist_mi: Optional[float] = None,
        at_plat: bool = False,
        speed_mph: Optional[float] = None,
        target_speed_mph: Optional[float] = None,
        handle_pos: float = 0.0,
        a_hat: float = 0.0,
        force_stop: bool = False,
        hold_busy: bool = False,
        no_power_now: bool = False,
    ) -> Optional[PowerAction]:
        """Evaluate whether a proactive or fallback power-mode transition should execute."""
        with self._lock:
            return self._step_locked(
                now=now,
                current_station=current_station,
                then_station=then_station,
                dist_mi=dist_mi,
                at_plat=at_plat,
                speed_mph=speed_mph,
                target_speed_mph=target_speed_mph,
                handle_pos=handle_pos,
                a_hat=a_hat,
                force_stop=force_stop,
                hold_busy=hold_busy,
                no_power_now=no_power_now,
            )

    def _step_locked(
        self,
        *,
        now: float,
        current_station: Optional[str] = None,
        then_station: Optional[str] = None,
        dist_mi: Optional[float] = None,
        at_plat: bool = False,
        speed_mph: Optional[float] = None,
        target_speed_mph: Optional[float] = None,
        handle_pos: float = 0.0,
        a_hat: float = 0.0,
        force_stop: bool = False,
        hold_busy: bool = False,
        no_power_now: bool = False,
    ) -> Optional[PowerAction]:
        if not self.is_multimode or "ohle" not in self.capabilities:
            return None

        # Finish timed engine spool-up fallback if Starting Engines banner wasn't caught by OCR
        if self._engines_starting and self._engines_start_sent_t > 0.0:
            if (now - self._engines_start_sent_t) >= self.ENGINE_SPOOL_FALLBACK_S:
                self._engines_starting = False
                self._starting_banner_seen = False
                self._starting_banner_miss_streak = 0
                self.engine_on = True
                self._update_active_mode()

        if hold_busy or (now - self._last_action_t) < self.ACTION_COOLDOWN_S:
            return None

        cur_sup = self.elec_map.lookup(current_station)
        then_sup = self.elec_map.lookup(then_station)
        confirmed_in_ohle = bool(
            then_sup != "none"
            and (
                (cur_sup == "ohle" and (at_plat or (dist_mi is not None and dist_mi <= 0.35)))
                or (cur_sup == "boundary" and at_plat)
            )
        )

        # Infer initial active mode on first known running segment
        if (speed_mph or 0.0) >= 5.0 and self.pan_up is None:
            if cur_sup == "ohle" and self.engine_on is not True and self.battery_on is not True:
                self.pan_up = True
                self._update_active_mode()
            elif cur_sup == "none" and self.engine_on is None and self.battery_on is None:
                self.pan_up = False
                if self.prefers_diesel_offwire:
                    self.engine_on = True
                elif "battery" in self.capabilities:
                    self.battery_on = True
                self._update_active_mode()

        # --- Ongoing multi-step changeover phases ---
        if self._phase in ("to_offwire_wait_engine", "to_offwire_lower_pan") and confirmed_in_ohle:
            # Back under confirmed OHLE: abort off-wire changeover so we don't lower the pantograph.
            if self.pan_up is True and (self.engine_on is True or self.battery_on is True):
                self._phase = "to_ohle_stop_backup"
            else:
                self._phase = "idle"

        if self._phase == "to_offwire_wait_engine":
            if self._engines_starting:
                return None
            if self.engine_on is True or self.battery_on is True:
                if self.pan_up is True:
                    self._phase = "to_offwire_lower_pan"
                else:
                    self._phase = "idle"
                    return None
            else:
                # Never started? abort back to idle
                self._phase = "idle"
                return None

        if self._phase == "to_offwire_lower_pan":
            if self.pan_up is False:
                self._phase = "idle"
                return None
            self._last_action_t = now
            return PowerAction(
                flag="lower_pantograph",
                key="p",
                label="Lower Pantograph",
                reason="引擎/電池已就緒，自動降弓進入非電氣化區間",
                target_mode="diesel" if self.engine_on else "battery",
            )

        if self._phase == "to_ohle_stop_backup":
            # Abort shutdown if the upcoming station is unelectrified again or if OHLE had no power
            if cur_sup == "none" or then_sup == "none":
                self._phase = "idle"
                return None
            if (now - self._no_power_seen_t) <= 4.0:
                self._phase = "idle"
                return None
            if (now - self._pan_raised_t) < self.OHLE_SETTLE_BEFORE_STOP_ENGINES_S:
                return None
            if self.engine_on is True:
                self._last_action_t = now
                return PowerAction(
                    flag="stop_engines",
                    key="o",
                    label="Stop Engines",
                    reason="已進入電氣化區間並升弓供電，自動關閉柴油引擎",
                    target_mode="ohle",
                )
            if self.battery_on is True:
                self._last_action_t = now
                return PowerAction(
                    flag="disable_battery",
                    key="9",
                    label="Disable Battery",
                    reason="已進入電氣化區間並升弓供電，自動關閉電池模式",
                    target_mode="ohle",
                )
            self._phase = "idle"
            return None

        # --- Layer 2A: Proactive OHLE -> Non-electrified flying changeover ---
        approaching_offwire = bool(
            cur_sup == "none"
            or (
                cur_sup == "boundary"
                and then_sup == "none"
                and (at_plat or (dist_mi is not None and dist_mi <= 1.2))
            )
            or (
                cur_sup is None
                and then_sup == "none"
                and dist_mi is not None
                and dist_mi <= 0.8
            )
        )
        offwire_station = (
            current_station
            if cur_sup == "none"
            else (then_station if then_sup == "none" else (current_station or then_station))
        )
        # Only proactively toggle engines/battery when we are known to be on OHLE (pan_up is True).
        # If pan_up is unknown at an unelectrified spawn (cur_sup == "none"), sending 'O' would
        # toggle OFF already-running diesel engines; Layer 3 reactive fallback handles real stalls.
        if approaching_offwire and self.pan_up is True:
            if self.prefers_diesel_offwire:
                if self.engine_on is not True and not self._engines_starting:
                    self._phase = "to_offwire_wait_engine"
                    self._last_action_t = now
                    return PowerAction(
                        flag="start_engines",
                        key="o",
                        label="Start Engines",
                        reason=f"前方非電氣化區間（{offwire_station}），預先啟動柴油引擎",
                        target_mode="diesel",
                    )
                if self.engine_on is True:
                    self._phase = "to_offwire_lower_pan"
                    self._last_action_t = now
                    return PowerAction(
                        flag="lower_pantograph",
                        key="p",
                        label="Lower Pantograph",
                        reason=f"進入非電氣化區間（{offwire_station}），自動降弓",
                        target_mode="diesel",
                    )
            elif "battery" in self.capabilities:
                if self.battery_on is not True:
                    self._phase = "to_offwire_wait_engine"
                    self._last_action_t = now
                    return PowerAction(
                        flag="enable_battery",
                        key="9",
                        label="Enable Battery",
                        reason=f"前方非電氣化區間（{offwire_station}），啟用電池模式",
                        target_mode="battery",
                    )
                self._phase = "to_offwire_lower_pan"
                self._last_action_t = now
                return PowerAction(
                    flag="lower_pantograph",
                    key="p",
                    label="Lower Pantograph",
                    reason=f"進入非電氣化區間（{offwire_station}），自動降弓",
                    target_mode="battery",
                )

        # --- Layer 2B: Proactive Non-electrified -> OHLE switch (raise pan + stop diesel/battery) ---
        # For boundary stations (where OHLE begins at the platform), require at_plat so we don't
        # raise the pantograph 0.35 mi before the wires start.
        need_raise_pan = self.pan_up is not True and (
            self.pan_up is False or self.engine_on is True or self.battery_on is True
        )
        if confirmed_in_ohle and need_raise_pan:
            self._phase = "to_ohle_stop_backup"
            self._last_action_t = now
            return PowerAction(
                flag="raise_pantograph",
                key="p",
                label="Raise Pantograph",
                reason=f"已進入電氣化車站/區間（{current_station}），自動升弓切換電力模式",
                target_mode="ohle",
            )

        # --- Layer 3: Reactive fallback for unmapped non-electrified zones ---
        wanting_power = (
            handle_pos >= 0.45
            and not force_stop
            and not at_plat
            and speed_mph is not None
            and target_speed_mph is not None
            and speed_mph < (target_speed_mph - 4.0)
            and a_hat <= 0.03
        )
        if no_power_now or wanting_power:
            if self._traction_stall_since is None:
                self._traction_stall_since = now
        else:
            self._traction_stall_since = None

        stalled = (
            no_power_now
            or (
                self._traction_stall_since is not None
                and (now - self._traction_stall_since) >= self.TRACTION_LOSS_TIMEOUT_S
            )
        )
        if stalled and not self._engines_starting and (
            self.pan_up is not False
            or (self.engine_on is not True and self.battery_on is not True)
        ):
            self._traction_stall_since = None
            if self.prefers_diesel_offwire and self.engine_on is not True:
                self._phase = "to_offwire_wait_engine"
                self._last_action_t = now
                return PowerAction(
                    flag="start_engines",
                    key="o",
                    label="Start Engines",
                    reason="偵測到無電力/失速（疑似進入未收錄非電氣化區間），自動啟動柴油引擎",
                    target_mode="diesel",
                )
            if "battery" in self.capabilities and self.battery_on is not True:
                self._phase = "to_offwire_wait_engine"
                self._last_action_t = now
                return PowerAction(
                    flag="enable_battery",
                    key="9",
                    label="Enable Battery",
                    reason="偵測到無電力/失速（疑似進入未收錄非電氣化區間），自動啟用電池模式",
                    target_mode="battery",
                )
            if self.pan_up is True and (self.engine_on is True or self.battery_on is True):
                self._phase = "to_offwire_lower_pan"
                self._last_action_t = now
                return PowerAction(
                    flag="lower_pantograph",
                    key="p",
                    label="Lower Pantograph",
                    reason="偵測到無電力且備援動力已啟用，自動降弓",
                    target_mode="diesel" if self.engine_on else "battery",
                )

        return None
