"""GoA4 route filter/policy engine and end-of-route continuation state machine."""

from __future__ import annotations

from dataclasses import dataclass
import difflib
import random
import re
import threading
from typing import Callable, Mapping, Optional, Sequence

from PIL import Image

from .goa4_vision import (
    ConsistLength,
    ConsistStats,
    RouteCard,
    RouteScreen,
    ScreenDetection,
    detect_consist_length,
    detect_consist_stats,
    detect_screen,
)
from .pointer_backend import PointerSender
from .settings import GoA4Settings

STATE_IDLE = "idle"
STATE_ROUTE_COMPLETED = RouteScreen.ROUTE_COMPLETED.value
STATE_CHOOSE_DESTINATION = RouteScreen.CHOOSE_DESTINATION.value
STATE_CHOOSE_PATTERN = RouteScreen.CHOOSE_PATTERN.value
STATE_CONFIRM_START = RouteScreen.CONFIRM_START.value
STATE_WAIT_HUD_READY = "wait_hud_ready"

_FUZZY_THRESHOLD = 0.78
_SCROLL_STEP_DELTA = -3
_SCROLL_BACK_DELTA = 3
CURSOR_PARK_FRAC: tuple[float, float] = (0.12, 0.28)


def park_cursor(pointer: PointerSender, frame_size: tuple[int, int]) -> None:
    """Best-effort move away from the bottom driving HUD after a successful start click."""
    try:
        w, h = frame_size
        pointer.move(w * CURSOR_PARK_FRAC[0], h * CURSOR_PARK_FRAC[1], frame_size)
    except Exception:
        pass


@dataclass
class GoA4Action:
    """Action/telemetry returned by ``GoA4Controller.step()`` on each monitor tick."""

    pause_ato: bool = False
    reset_route_state: bool = False
    resume_ato: bool = False
    state: str = STATE_IDLE
    consist_stats: Optional[ConsistStats] = None
    log_message: Optional[str] = None
    consist_length: Optional[ConsistLength] = None


# ---------------------------------------------------------------------------
# Station name matching & route card filtering / scoring
# ---------------------------------------------------------------------------


def _normalize_station(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9\s]", " ", (name or "").lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def _fuzzy_match_station(name: str, targets: Sequence[str]) -> bool:
    """Return True if ``name`` matches any station in ``targets`` (whole-word/long substring or fuzzy >= 0.78)."""
    n_norm = _normalize_station(name)
    if not n_norm:
        return False
    for target in targets:
        t_norm = _normalize_station(target)
        if not t_norm:
            continue
        if n_norm == t_norm:
            return True
        if len(t_norm) >= 4 and re.search(rf"(?<![a-z0-9]){re.escape(t_norm)}(?![a-z0-9])", n_norm):
            return True
        if len(n_norm) >= 4 and re.search(rf"(?<![a-z0-9]){re.escape(n_norm)}(?![a-z0-9])", t_norm):
            return True
        if difflib.SequenceMatcher(None, n_norm, t_norm).ratio() >= _FUZZY_THRESHOLD:
            return True
    return False


def _card_midpoint_mins(card: RouteCard) -> Optional[float]:
    if card.mins_min is not None and card.mins_max is not None:
        return (card.mins_min + card.mins_max) / 2.0
    if card.mins_min is not None:
        return float(card.mins_min)
    if card.mins_max is not None:
        return float(card.mins_max)
    return None


def _lookup_visit_count(title: str, visit_counts: Mapping[str, int]) -> int:
    total = 0
    for station, count in visit_counts.items():
        if _fuzzy_match_station(title, (station,)):
            total += int(count)
    return total


def _lookup_last_visit_index(title: str, visit_order: Sequence[str]) -> int:
    last_idx = -1
    for idx, station in enumerate(visit_order):
        if _fuzzy_match_station(title, (station,)):
            last_idx = idx
    return last_idx


def _apply_filters(
    cards: Sequence[RouteCard],
    settings: GoA4Settings,
    *,
    stage: str,
    visit_counts: Mapping[str, int],
    visit_order: Sequence[str],
    use_excluded: bool = True,
    use_service: bool = True,
    use_allowed: bool = True,
    use_dur_stops: bool = True,
    use_spread: bool = True,
) -> tuple[list[RouteCard], str]:
    """Run the filter pipeline and return ``(matching_cards, failure_reason)``."""
    pool = list(cards)

    if use_excluded and stage == "destination" and settings.excluded_destinations:
        pool = [c for c in pool if not _fuzzy_match_station(c.title, settings.excluded_destinations)]
        if not pool:
            return [], "excluded_destinations"

    if use_service and settings.service_types:
        wanted = {s.strip().lower() for s in settings.service_types if s and s.strip()}
        if wanted:
            pool = [c for c in pool if any(st.lower() in wanted for st in c.service_types)]
            if not pool:
                return [], f"service_types={settings.service_types}"

    if use_allowed and stage == "destination" and settings.allowed_destinations:
        pool = [c for c in pool if _fuzzy_match_station(c.title, settings.allowed_destinations)]
        if not pool:
            return [], f"allowed_destinations={settings.allowed_destinations}"

    if use_dur_stops:
        if settings.min_duration_mins is not None or settings.max_duration_mins is not None:
            filtered: list[RouteCard] = []
            for card in pool:
                mid = _card_midpoint_mins(card)
                if mid is None:
                    continue
                if settings.min_duration_mins is not None and mid < settings.min_duration_mins:
                    continue
                if settings.max_duration_mins is not None and mid > settings.max_duration_mins:
                    continue
                filtered.append(card)
            pool = filtered
            if not pool:
                return [], "duration_mins"

        if stage == "pattern" and (settings.min_stops is not None or settings.max_stops is not None):
            filtered = []
            for card in pool:
                if card.stops is None:
                    continue
                if settings.min_stops is not None and card.stops < settings.min_stops:
                    continue
                if settings.max_stops is not None and card.stops > settings.max_stops:
                    continue
                filtered.append(card)
            pool = filtered
            if not pool:
                return [], "stops"

    if use_spread and stage == "destination" and settings.spread_mode and len(pool) > 1:
        counts = [(card, _lookup_visit_count(card.title, visit_counts)) for card in pool]
        min_count = min(cnt for _, cnt in counts)
        least_visited = [card for card, cnt in counts if cnt == min_count]
        if len(least_visited) > 1:
            recencies = [
                (card, _lookup_last_visit_index(card.title, visit_order))
                for card in least_visited
            ]
            min_recency = min(rec for _, rec in recencies)
            pool = [card for card, rec in recencies if rec == min_recency]
        else:
            pool = least_visited

    return pool, ""


def _score_card(card: RouteCard, policy: str) -> tuple[int, float, int]:
    """Return a comparable sort key (higher is better); unparsed cards rank below parsed ones."""
    if policy == "highest_coins":
        coins = card.coins_max if card.coins_max is not None else card.coins_min
        if coins is None:
            return (0, 0.0, -card.index)
        return (1, float(coins), -card.index)

    if policy == "shortest":
        mins = card.mins_min if card.mins_min is not None else card.mins_max
        if mins is None:
            return (0, 0.0, -card.index)
        return (1, -float(mins), -card.index)

    # Default: coins_per_min
    c_lo = card.coins_min if card.coins_min is not None else card.coins_max
    c_hi = card.coins_max if card.coins_max is not None else card.coins_min
    m_lo = card.mins_min if card.mins_min is not None else card.mins_max
    m_hi = card.mins_max if card.mins_max is not None else card.mins_min
    if c_lo is None or c_hi is None or m_lo is None or m_hi is None:
        return (0, 0.0, -card.index)
    avg_coins = (c_lo + c_hi) / 2.0
    avg_mins = max(1.0, (m_lo + m_hi) / 2.0)
    return (1, avg_coins / avg_mins, -card.index)


def _pick_by_policy(
    candidates: Sequence[RouteCard],
    policy: str,
    rng: Optional[random.Random] = None,
) -> RouteCard:
    if policy == "random":
        chooser = rng if rng is not None else random
        return chooser.choice(list(candidates))
    return max(candidates, key=lambda c: _score_card(c, policy))


def select_route_card(
    cards: Sequence[RouteCard],
    settings: GoA4Settings,
    *,
    stage: str,
    visit_counts: Mapping[str, int],
    visit_order: Sequence[str],
    rng: Optional[random.Random] = None,
) -> tuple[Optional[RouteCard], str]:
    """Select the best ``RouteCard`` according to ``settings`` filters and scoring policy."""
    if not cards:
        return None, "no cards available"

    candidates, fail_reason = _apply_filters(
        cards,
        settings,
        stage=stage,
        visit_counts=visit_counts,
        visit_order=visit_order,
    )
    if candidates:
        chosen = _pick_by_policy(candidates, settings.policy, rng=rng)
        return chosen, f"policy={settings.policy}"

    if settings.filter_fallback == "stop":
        return None, f"no {stage} cards matched ({fail_reason}); filter_fallback=stop"

    # Progressive relaxation in reverse priority order:
    # 1. spread_mode -> 2. duration/stops -> 3. service_types (keep allowed_destinations)
    # -> 4. allowed_destinations -> 5. both -> 6. first card
    relax_steps: tuple[tuple[str, dict[str, bool]], ...] = (
        ("relaxed spread_mode", {"use_spread": False}),
        ("relaxed duration/stops", {"use_spread": False, "use_dur_stops": False}),
        (
            "relaxed service_types",
            {"use_spread": False, "use_dur_stops": False, "use_service": False},
        ),
        (
            "relaxed allowed_destinations",
            {"use_spread": False, "use_dur_stops": False, "use_allowed": False},
        ),
        (
            "relaxed service_types and allowed_destinations",
            {"use_spread": False, "use_dur_stops": False, "use_allowed": False, "use_service": False},
        ),
    )
    for label, flags in relax_steps:
        candidates, _ = _apply_filters(
            cards,
            settings,
            stage=stage,
            visit_counts=visit_counts,
            visit_order=visit_order,
            **flags,
        )
        if candidates:
            chosen = _pick_by_policy(candidates, settings.policy, rng=rng)
            return chosen, f"{label}; policy={settings.policy}"

    return cards[0], "relaxed all filters; fallback to first card"


# ---------------------------------------------------------------------------
# GoA4Controller State Machine
# ---------------------------------------------------------------------------


def _card_identity_key(card: RouteCard) -> tuple[str, Optional[int], Optional[int], Optional[int]]:
    return (_normalize_station(card.title), card.coins_min, card.mins_min, card.stops)


def _cards_match(a: RouteCard, b: RouteCard) -> bool:
    if a.coins_min != b.coins_min or a.mins_min != b.mins_min:
        return False
    if a.stops is not None and b.stops is not None and a.stops != b.stops:
        return False
    na = _normalize_station(a.title)
    nb = _normalize_station(b.title)
    if na == nb:
        return True
    if na and nb and difflib.SequenceMatcher(None, na, nb).ratio() >= _FUZZY_THRESHOLD:
        return True
    return False


class GoA4Controller:
    """State machine managing end-of-route ATO pause, route continuation, and Consist Stats."""

    BACKOFF_SEC: float = 10.0
    NONE_RESET_POLLS: int = 3

    def __init__(
        self,
        settings: GoA4Settings,
        pointer: PointerSender,
        detector: Callable[[Image.Image], ScreenDetection] = detect_screen,
        consist_detector: Callable[[Image.Image], Optional[ConsistStats]] = detect_consist_stats,
        rng: Optional[random.Random] = None,
        consist_length_detector: Callable[[Image.Image], Optional[ConsistLength]] = detect_consist_length,
    ) -> None:
        self._lock = threading.RLock()
        self.settings: GoA4Settings = settings
        self._pointer: PointerSender = pointer
        self._detector = detector
        self._consist_detector = consist_detector
        self._consist_length_detector = consist_length_detector
        self._rng = rng

        self.state: str = STATE_IDLE
        self.visit_counts: dict[str, int] = {}
        self.visit_order: list[str] = []

        self._last_hud_visible_at: Optional[float] = None
        self._last_poll_at: Optional[float] = None
        self._last_click_at: Optional[float] = None
        self._state_retries: int = 0
        self._backoff_until: Optional[float] = None
        self._stopped_by_filter: bool = False
        self._none_streak: int = 0

        self._pending_destination: Optional[str] = None
        self._wait_hud_since: Optional[float] = None
        self._hud_ready_ticks: int = 0
        self._wait_hud_screen_cleared: bool = False
        self._last_consist_stats: Optional[ConsistStats] = None
        self._last_consist_length: Optional[ConsistLength] = None

        # Scroll-scan state for CHOOSE_DESTINATION / CHOOSE_PATTERN
        self._scan_phase: str = "idle"  # "idle" | "scanning" | "scrolling_back"
        self._scan_scrolls_done: int = 0
        self._scan_scroll_back_steps: int = 0
        self._scan_prev_titles: Optional[tuple[str, ...]] = None
        self._scan_seen_cards: dict[tuple[str, Optional[int], Optional[int], Optional[int]], RouteCard] = {}
        self._scan_target_card: Optional[RouteCard] = None
        self._scan_target_reason: str = ""

    def update_settings(self, settings: GoA4Settings) -> None:
        """Apply updated ``GoA4Settings`` and clear any filter-stop halt."""
        with self._lock:
            self.settings = settings
            self._stopped_by_filter = False

    def set_pointer(self, pointer: PointerSender) -> None:
        """Swap the underlying pointer backend (e.g. after changing input/focus settings)."""
        with self._lock:
            self._pointer = pointer

    def _reset_scroll_scan(self) -> None:
        self._scan_phase = "idle"
        self._scan_scrolls_done = 0
        self._scan_scroll_back_steps = 0
        self._scan_prev_titles = None
        self._scan_seen_cards.clear()
        self._scan_target_card = None
        self._scan_target_reason = ""

    def _transition_to(self, new_state: str) -> None:
        if new_state == self.state:
            return
        prev_state = self.state
        self.state = new_state
        # Preserve retry count when bouncing between CONFIRM_START and WAIT_HUD_READY
        # so failed Start Route clicks still trigger max_retries backoff.
        if {prev_state, new_state} != {STATE_CONFIRM_START, STATE_WAIT_HUD_READY}:
            self._state_retries = 0
        self._backoff_until = None
        self._stopped_by_filter = False
        if new_state != STATE_WAIT_HUD_READY:
            self._wait_hud_since = None
            self._hud_ready_ticks = 0
            self._wait_hud_screen_cleared = False
        if new_state in (STATE_IDLE, STATE_ROUTE_COMPLETED):
            self._pending_destination = None
        self._reset_scroll_scan()

    def _record_visit(self, destination: str) -> None:
        dest = (destination or "").strip()
        if not dest:
            return
        canonical = dest
        for existing in self.visit_counts:
            if _fuzzy_match_station(dest, (existing,)):
                canonical = existing
                break
        self.visit_counts[canonical] = self.visit_counts.get(canonical, 0) + 1
        self.visit_order.append(canonical)

    @staticmethod
    def _call_detector(fn, frame: Image.Image, regions: Optional[dict[str, dict[str, int]]]):
        if regions is not None:
            try:
                return fn(frame, regions=regions)
            except TypeError:
                pass
        return fn(frame)

    def _poll_consist_stats(
        self,
        frame: Image.Image,
        regions: Optional[dict[str, dict[str, int]]] = None,
    ) -> tuple[Optional[ConsistStats], Optional[ConsistLength], Optional[str]]:
        stats = self._call_detector(self._consist_detector, frame, regions)
        if stats is not None:
            if stats == self._last_consist_stats:
                return None, None, None
            self._last_consist_stats = stats
            msg = (
                f"GoA4: Consist Stats ({stats.top_speed_mph} mph, "
                f"accel {stats.acceleration_mps2:.2f} m/s², "
                f"brake {stats.braking_mps2:.2f} m/s², {stats.coaches} coaches)"
            )
            return stats, None, msg

        length = self._call_detector(self._consist_length_detector, frame, regions)
        if length is None or length == self._last_consist_length:
            return None, None, None
        self._last_consist_length = length
        return None, length, f"GoA4: partial Consist Stats ({length.length_m} m)"

    def _step_wait_hud_ready_no_screen(
        self,
        hud_visible: bool,
        now: float,
    ) -> GoA4Action:
        if hud_visible and self._wait_hud_screen_cleared:
            self._hud_ready_ticks += 1
            if self._hud_ready_ticks >= 2:
                if self._pending_destination:
                    self._record_visit(self._pending_destination)
                    self._pending_destination = None
                self._last_hud_visible_at = now
                self._transition_to(STATE_IDLE)
                return GoA4Action(
                    pause_ato=False,
                    reset_route_state=False,
                    resume_ato=True,
                    state=STATE_IDLE,
                    log_message="GoA4: train HUD ready, resuming ATO",
                )
            return GoA4Action(pause_ato=True, state=STATE_WAIT_HUD_READY)

        self._hud_ready_ticks = 0
        if (
            self._wait_hud_since is not None
            and (now - self._wait_hud_since) >= self.settings.hud_ready_timeout_sec
        ):
            self._transition_to(STATE_IDLE)
            return GoA4Action(
                pause_ato=False,
                reset_route_state=False,
                resume_ato=False,
                state=STATE_IDLE,
                log_message="GoA4: timed out waiting for HUD; returning to idle",
            )

        return GoA4Action(pause_ato=True, state=STATE_WAIT_HUD_READY)

    def _click_card(
        self,
        card: RouteCard,
        stage: str,
        reason: str,
        frame_size: tuple[int, int],
        now: float,
    ) -> GoA4Action:
        cx, cy = card.center
        ok = bool(self._pointer.click(cx, cy, frame_size))
        self._last_click_at = now
        self._state_retries += 1
        if not ok:
            return GoA4Action(
                pause_ato=True,
                reset_route_state=True,
                state=self.state,
                log_message=f"GoA4: click failed on {stage} '{card.title}' (retrying)",
            )
        if stage == "destination":
            self._pending_destination = card.title
        self._reset_scroll_scan()
        return GoA4Action(
            pause_ato=True,
            reset_route_state=True,
            state=self.state,
            log_message=f"GoA4: clicked {stage} '{card.title}' ({reason})",
        )

    def _handle_card_selection(
        self,
        det: ScreenDetection,
        stage: str,
        frame_size: tuple[int, int],
        now: float,
    ) -> GoA4Action:
        if not det.cards:
            self._state_retries += 1
            self._last_click_at = now
            return GoA4Action(
                pause_ato=True,
                reset_route_state=True,
                state=self.state,
                log_message=f"GoA4: no cards detected on {self.state}",
            )

        can_scroll = (
            self.settings.max_scrolls > 0
            and self.settings.policy != "random"
            and det.sidebar_center is not None
        )

        # If currently scrolling back up to locate the winning card
        if self._scan_phase == "scrolling_back" and self._scan_target_card is not None:
            for live_card in det.cards:
                if _cards_match(live_card, self._scan_target_card):
                    return self._click_card(
                        live_card, stage, self._scan_target_reason, frame_size, now
                    )
            if (
                det.sidebar_center is not None
                and self._scan_scroll_back_steps <= self._scan_scrolls_done
            ):
                sx, sy = det.sidebar_center
                if self._pointer.scroll(sx, sy, _SCROLL_BACK_DELTA, frame_size):
                    self._scan_scroll_back_steps += 1
                else:
                    self._state_retries += 1
                    self._last_click_at = now
                return GoA4Action(pause_ato=True, reset_route_state=True, state=self.state)
            # Exhausted scroll-back without finding exact match; select from currently visible cards
            self._reset_scroll_scan()
            can_scroll = False

        # Merge visible cards into seen union
        for card in det.cards:
            key = _card_identity_key(card)
            if key not in self._scan_seen_cards:
                self._scan_seen_cards[key] = card

        cur_titles = tuple(_normalize_station(c.title) for c in det.cards)

        if can_scroll:
            titles_unchanged = (
                self._scan_prev_titles is not None and cur_titles == self._scan_prev_titles
            )
            self._scan_prev_titles = cur_titles
            if not titles_unchanged and self._scan_scrolls_done < self.settings.max_scrolls:
                self._scan_phase = "scanning"
                sx, sy = det.sidebar_center  # type: ignore[misc]
                if self._pointer.scroll(sx, sy, _SCROLL_STEP_DELTA, frame_size):
                    self._scan_scrolls_done += 1
                else:
                    self._state_retries += 1
                    self._last_click_at = now
                return GoA4Action(pause_ato=True, reset_route_state=True, state=self.state)

        # Scanning complete (or scrolling disabled): select from union of seen cards
        candidate_pool = list(self._scan_seen_cards.values()) if self._scan_seen_cards else list(det.cards)
        chosen, reason = select_route_card(
            candidate_pool,
            self.settings,
            stage=stage,
            visit_counts=self.visit_counts,
            visit_order=self.visit_order,
            rng=self._rng,
        )
        if chosen is None:
            self._stopped_by_filter = True
            self._reset_scroll_scan()
            return GoA4Action(
                pause_ato=True,
                reset_route_state=True,
                state=self.state,
                log_message=f"GoA4: paused — {reason}",
            )

        # Check if winning card is currently visible on screen
        for live_card in det.cards:
            if _cards_match(live_card, chosen):
                return self._click_card(live_card, stage, reason, frame_size, now)

        # Winning card is off-screen above: scroll back up step-by-step
        if det.sidebar_center is not None and self._scan_scrolls_done > 0:
            sx, sy = det.sidebar_center
            if self._pointer.scroll(sx, sy, _SCROLL_BACK_DELTA, frame_size):
                self._scan_phase = "scrolling_back"
                self._scan_target_card = chosen
                self._scan_target_reason = reason
                self._scan_scroll_back_steps = 1
            else:
                self._state_retries += 1
                self._last_click_at = now
            return GoA4Action(pause_ato=True, reset_route_state=True, state=self.state)

        # Never click stale off-screen coordinates from an earlier page; fall back to visible cards
        vis_chosen, vis_reason = select_route_card(
            det.cards,
            self.settings,
            stage=stage,
            visit_counts=self.visit_counts,
            visit_order=self.visit_order,
            rng=self._rng,
        )
        if vis_chosen is None:
            self._stopped_by_filter = True
            self._reset_scroll_scan()
            return GoA4Action(
                pause_ato=True,
                reset_route_state=True,
                state=self.state,
                log_message=f"GoA4: paused — {vis_reason}",
            )
        return self._click_card(vis_chosen, stage, vis_reason, frame_size, now)

    def step(
        self,
        frame: Image.Image,
        hud_visible: bool,
        now: float,
        *,
        active: bool = False,
        regions: Optional[dict[str, dict[str, int]]] = None,
    ) -> GoA4Action:
        """Advance the GoA4 controller by one monitor tick.

        Continuously checks what is on screen (throttled by ``poll_interval_sec``)
        and reacts directly to whatever route UI is visible without HUD or stage gating.
        """
        with self._lock:
            return self._step_locked(frame, hud_visible, now, active=active, regions=regions)

    def _step_locked(
        self,
        frame: Image.Image,
        hud_visible: bool,
        now: float,
        *,
        active: bool = False,
        regions: Optional[dict[str, dict[str, int]]] = None,
    ) -> GoA4Action:
        if hud_visible:
            self._last_hud_visible_at = now

        # If mode was deactivated while waiting for HUD after Start Route, return to idle
        if self.state == STATE_WAIT_HUD_READY and not active:
            self._transition_to(STATE_IDLE)
            return GoA4Action(
                pause_ato=False,
                reset_route_state=False,
                resume_ato=False,
                state=STATE_IDLE,
                log_message="GoA4: mode deactivated while waiting for HUD; returning to idle",
            )

        # 1. Poll throttling
        poll_due = (
            self._last_poll_at is None
            or (now - self._last_poll_at) >= self.settings.poll_interval_sec
        )
        if not poll_due:
            if self.state == STATE_WAIT_HUD_READY:
                return self._step_wait_hud_ready_no_screen(hud_visible, now)
            return GoA4Action(pause_ato=(self.state != STATE_IDLE), state=self.state)

        self._last_poll_at = now

        # 2. Always check what is currently on screen
        det = self._call_detector(self._detector, frame, regions)

        if det.screen == RouteScreen.NONE:
            if self.state == STATE_WAIT_HUD_READY:
                self._wait_hud_screen_cleared = True
                return self._step_wait_hud_ready_no_screen(hud_visible, now)

            stats, partial_length, stats_msg = (
                (None, None, None)
                if hud_visible
                else self._poll_consist_stats(frame, regions=regions)
            )
            if self.state != STATE_IDLE:
                self._none_streak += 1
                # Reset immediately when HUD reappears or GoA4 is inactive; otherwise require
                # consecutive NONE polls so 1-frame OCR flickers never wipe retries, backoff,
                # or _stopped_by_filter halts.
                if hud_visible or not active:
                    self._none_streak = 0
                    self._transition_to(STATE_IDLE)
                elif (
                    self._none_streak >= self.NONE_RESET_POLLS
                    and (
                        self._last_click_at is None
                        or (now - self._last_click_at) >= self.settings.click_cooldown_sec
                    )
                ):
                    self._none_streak = 0
                    self._transition_to(STATE_IDLE)
            return GoA4Action(
                pause_ato=(self.state != STATE_IDLE),
                reset_route_state=False,
                resume_ato=False,
                state=self.state,
                consist_stats=stats,
                consist_length=partial_length,
                log_message=stats_msg,
            )

        self._none_streak = 0

        # 3. Route Completed / Route Selection screen detected
        if self.state == STATE_WAIT_HUD_READY:
            self._hud_ready_ticks = 0
            if (
                det.screen == RouteScreen.CONFIRM_START
                and self._last_click_at is not None
                and (now - self._last_click_at) < self.settings.click_cooldown_sec
            ):
                return GoA4Action(pause_ato=True, state=STATE_WAIT_HUD_READY)

        prev_state = self.state
        self._transition_to(det.screen.value)
        entered_new = prev_state != self.state

        # Always pause ATO & reset route state, even when active=False (GoA2/GoA3)
        if not active:
            msg = f"GoA4: detected {self.state}; pausing ATO (inactive mode)" if entered_new else None
            return GoA4Action(
                pause_ato=True,
                reset_route_state=True,
                resume_ato=False,
                state=self.state,
                log_message=msg,
            )

        # Active GoA4 automation guards
        if self._stopped_by_filter:
            return GoA4Action(pause_ato=True, reset_route_state=True, state=self.state)

        if self._backoff_until is not None:
            if now < self._backoff_until:
                return GoA4Action(pause_ato=True, reset_route_state=True, state=self.state)
            self._backoff_until = None
            self._state_retries = 0

        if (
            self._last_click_at is not None
            and (now - self._last_click_at) < self.settings.click_cooldown_sec
        ):
            return GoA4Action(pause_ato=True, reset_route_state=True, state=self.state)

        if self._state_retries >= self.settings.max_retries:
            self._backoff_until = now + self.BACKOFF_SEC
            return GoA4Action(
                pause_ato=True,
                reset_route_state=True,
                state=self.state,
                log_message=(
                    f"GoA4: max retries ({self.settings.max_retries}) reached in "
                    f"{self.state}; backing off {self.BACKOFF_SEC:.0f}s"
                ),
            )

        frame_size = frame.size

        if det.screen == RouteScreen.ROUTE_COMPLETED:
            if det.action_button is None:
                self._state_retries += 1
                self._last_click_at = now
                return GoA4Action(pause_ato=True, reset_route_state=True, state=self.state)
            ax, ay = det.action_button
            ok = bool(self._pointer.click(ax, ay, frame_size))
            self._last_click_at = now
            self._state_retries += 1
            return GoA4Action(
                pause_ato=True,
                reset_route_state=True,
                state=self.state,
                log_message="GoA4: clicking Choose Next Route" if ok else "GoA4: click failed on Choose Next Route",
            )

        if det.screen == RouteScreen.CONFIRM_START:
            if det.action_button is None:
                self._state_retries += 1
                self._last_click_at = now
                return GoA4Action(pause_ato=True, reset_route_state=True, state=self.state)
            ax, ay = det.action_button
            ok = bool(self._pointer.click(ax, ay, frame_size))
            self._last_click_at = now
            self._state_retries += 1
            if not ok:
                return GoA4Action(
                    pause_ato=True,
                    reset_route_state=True,
                    state=self.state,
                    log_message="GoA4: click failed on Start Route (retrying)",
                )
            park_cursor(self._pointer, frame_size)
            self._transition_to(STATE_WAIT_HUD_READY)
            self._wait_hud_since = now
            self._hud_ready_ticks = 0
            self._wait_hud_screen_cleared = False
            return GoA4Action(
                pause_ato=True,
                reset_route_state=True,
                state=STATE_WAIT_HUD_READY,
                log_message="GoA4: clicking Start Route; waiting for train HUD",
            )

        if det.screen == RouteScreen.CHOOSE_DESTINATION:
            return self._handle_card_selection(det, "destination", frame_size, now)

        if det.screen == RouteScreen.CHOOSE_PATTERN:
            return self._handle_card_selection(det, "pattern", frame_size, now)

        return GoA4Action(pause_ato=True, reset_route_state=True, state=self.state)
