"""GoA2 (STO) vs GoA3 (DTO) departure authorization and manual-door gating."""

from __future__ import annotations

import threading
from typing import Optional

from .telemetry import GoAMode


class GoADepartureController:
    """State machine managing GoA2 platform departure hold and manual door policy.

    - In ``GoA3`` (DTO): automatic door open/close is enabled and trains depart
      automatically without requiring ``ATO START``.
    - In ``GoA2`` (STO): automatic door open/close is disabled (the driver
      operates doors manually), and ATO holds the train at platforms until the
      driver closes the doors and presses ``ATO START`` (UI button or hotkey).
    """

    def __init__(self, mode: GoAMode = GoAMode.GOA3) -> None:
        self._lock = threading.RLock()
        self._mode: GoAMode = GoAMode.parse(mode)
        self._departure_hold: bool = False
        self._ready_to_depart: bool = False
        self._depart_authorized_until_moving: bool = False

    @property
    def mode(self) -> GoAMode:
        with self._lock:
            return self._mode

    @property
    def auto_doors_enabled(self) -> bool:
        """True only in GoA3+; GoA2 leaves door open/close to the driver."""
        with self._lock:
            return self._mode != GoAMode.GOA2

    @property
    def is_holding_departure(self) -> bool:
        with self._lock:
            return self._mode == GoAMode.GOA2 and self._departure_hold

    @property
    def ready_to_depart(self) -> bool:
        with self._lock:
            return self._mode == GoAMode.GOA2 and self._ready_to_depart

    @property
    def is_departing(self) -> bool:
        """True after GoA2 ATO START is confirmed until train clears standstill."""
        with self._lock:
            return self._mode == GoAMode.GOA2 and self._depart_authorized_until_moving

    def set_mode(self, mode: str | GoAMode) -> None:
        new_mode = GoAMode.parse(mode)
        with self._lock:
            if new_mode != self._mode:
                self._mode = new_mode
                if self._mode != GoAMode.GOA2:
                    self.reset()

    def reset(self) -> None:
        with self._lock:
            self._departure_hold = False
            self._ready_to_depart = False
            self._depart_authorized_until_moving = False

    def update(
        self,
        *,
        auto_drive: bool,
        speed_mph: Optional[float],
        at_plat: bool,
        doors_open: bool,
        open_doors_ready: bool,
        close_doors_ready: bool,
        signal_bell_ready: bool,
        has_red: bool,
        red_hold: bool,
    ) -> None:
        """Advance GoA2 hold & readiness state from the latest OCR/ATO flags."""
        with self._lock:
            if self._mode != GoAMode.GOA2 or not auto_drive:
                self.reset()
                return

            # Once moving clearly away from the platform, clear the departure latch
            if speed_mph is not None and speed_mph >= 3.0:
                self._departure_hold = False
                self._ready_to_depart = False
                self._depart_authorized_until_moving = False
                return

            stopped = speed_mph is not None and speed_mph <= 0.5
            station_context = bool(
                at_plat or doors_open or open_doors_ready or close_doors_ready or signal_bell_ready
            )

            if stopped and station_context and not self._depart_authorized_until_moving:
                self._departure_hold = True

            doors_are_closed = not (doors_open or open_doors_ready or close_doors_ready)
            signal_clear = not (has_red or red_hold)
            self._ready_to_depart = bool(self._departure_hold and doors_are_closed and signal_clear)

    def on_doors_closed_detected(self) -> None:
        """Called when OCR sees 'Door Closed' in remindUI while in GoA2."""
        with self._lock:
            if self._mode == GoAMode.GOA2 and not self._depart_authorized_until_moving:
                self._departure_hold = True

    def confirm_departure(self) -> bool:
        """Confirm GoA2 departure via ATO START button or hotkey.

        Returns True if a held departure was released, False otherwise.
        """
        with self._lock:
            if self._mode != GoAMode.GOA2:
                return False
            if not self._ready_to_depart:
                return False
            self._departure_hold = False
            self._ready_to_depart = False
            self._depart_authorized_until_moving = True
            return True
