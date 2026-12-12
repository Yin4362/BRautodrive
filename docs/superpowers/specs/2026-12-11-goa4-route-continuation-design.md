# GoA4 Phase 1: End-of-Route Auto-Continuation Design

**Date:** 2026-12-11  
**Status:** Draft for Review  
**Scope:** Phase 1 of the GoA4 unattended loop: end-of-route detection & ATO pause, automated route selection & continuation, passive `Consist Stats` auto-read on the Consist Builder screen, and power-up prompt handling (`O` engine / `P` pantograph / `9` battery). Phase 2 (Main Menu & Depot auto-spawn) and Phase 3 (unattended watchdog/recovery) will be specified separately. Mid-route turnarounds are handled natively by British Railway and are out of scope.

---

## 1. Problem & Goals

When a British Railway route ends at its terminus, the train HUD disappears and a **Route Completed** modal appears with `Choose Next Route` (green) and `Despawn` (red). Currently:

1. BRautodrive has no mouse/pointer backend — it can only send keyboard events (`w/s/t/q/etc.`).
2. When the train HUD vanishes on `Route Completed` or the route-selection map, ATO keeps issuing traction commands (e.g. `P5/5`).
3. Starting the next route requires manual clicks through `Choose Next Route` → `Choose Destination` → `Choose Stopping Pattern` → `Start Route`.

**Goals for Phase 1:**
- Add `GoAMode.GOA4 = "GoA4"` as a first-class automation level alongside `GoA2` and `GoA3` in `cab_display`, `settings.py`, `popout.py`, and `ui.py`.
- Detect `Route Completed` and route-selection screens reliably without false positives on Esc menu or in-game Map.
- Always pause ATO and reset route/door state as soon as `Route Completed` or a route-selection screen is detected (even in `GoA2` / `GoA3`).
- When in `GoA4`, automatically select and start the next route according to user-configurable filters and scoring policy, then wait for the train HUD to reappear and resume ATO.
- Passively read `Consist Stats` (`Top Speed`, `Acceleration`, `Braking`, `Length`, `Coaches`, power modes) whenever the Consist Builder screen is open and apply `Acceleration` / `Braking` to the active ATO controller.
- Detect power-up prompts in `remindUI` and press `o` (Start Engines), `p` (Pantograph), or `9` (Battery) automatically in GoA3/GoA4.
- Expose GoA4 route filter & policy controls in a dedicated tab of the existing Settings dialog.

---

## 2. Architecture & Module Boundaries

Phase 1 introduces three focused modules plus a settings dataclass and a single minimal hook in `ui.py`:

| Module | Responsibility | Dependencies |
|---|---|---|
| `src/brautodrive/pointer_backend.py` | Cross-platform mouse click & scroll (`PointerSender` interface + Wayland/KWin `EvdevPointerSender`, X11 `XdotoolPointerSender`, Windows `Win32PointerSender`, test `NullPointerSender`). | `input_backend.KWinWindowFocuser`, `evdev` (Linux), `ctypes` (Win32) |
| `src/brautodrive/goa4_vision.py` | Pure, stateless full-frame screen detection, button localization, left-sidebar card segmentation, service-badge color detection, and targeted OCR parsing. | `PIL`, `numpy`, `ocr_engine` |
| `src/brautodrive/goa4.py` | Route filtering, scoring policy, session visit-history tracking, and the `GoA4Controller` state machine. | `goa4_vision`, `pointer_backend`, `settings.GoA4Settings` |
| `src/brautodrive/settings.py` | Add `"GoA4"` to `VALID_GOA_MODES` and add `GoA4Settings` dataclass persisted under `"goa4"` in `profiles/settings.json`. | stdlib |
| `src/brautodrive/cab_display/` | Add `GoAMode.GOA4` and `goa4_state` to `CabTelemetry`; use `VALID_GOA_MODES` in `popout.py`; display `AUTO (GoA4)` / GoA4 state in `e233_tims.py` and `etcs_dmi.py`. | `settings` |
| `src/brautodrive/ui.py` | Hook `goa4.step(frame, hud_visible, now, active=(goa_mode == GoAMode.GOA4))` in `_loop()`, log `GoA4` mode switch, and add a **GoA4 路線** tab in the Settings notebook. | `goa4`, `cab_display` |

### 2.1 Pointer Input Backend (`pointer_backend.py`)

```python
class PointerSender:
    name: str
    @contextmanager
    def target_window(self) -> Iterator[None]: ...
    def click(self, frame_x: float, frame_y: float, frame_size: tuple[int, int]) -> bool: ...
    def scroll(self, frame_x: float, frame_y: float, delta: int, frame_size: tuple[int, int]) -> bool: ...
    def close(self) -> None: ...
```

- **`KWinWindowFocuser.get_target_geometry()`** (added to `input_backend.py`):
  - Runs a short-lived KWin 6 D-Bus script (same pattern as `_focus_target_and_capture_prev`) that prints:
    - Target window `clientGeometry`: `(wx, wy, ww, wh)`
    - Virtual desktop bounding box across all screens (`workspace.virtualScreenSize` or max screen extents): `(desk_w, desk_h)`
  - Caches geometry briefly (e.g. 2s TTL) and invalidates on focus switch.
- **`EvdevPointerSender` (Linux Wayland / KDE KWin 6)**:
  - Creates a `/dev/uinput` absolute pointer device advertising `EV_ABS` (`ABS_X` `0..65535`, `ABS_Y` `0..65535`), `EV_KEY` (`BTN_LEFT`), and `EV_REL` (`REL_WHEEL`).
  - Maps captured frame pixel `(frame_x, frame_y)` to desktop coordinates:
    - `desk_x = wx + frame_x * (ww / frame_w)`
    - `desk_y = wy + frame_y * (wh / frame_h)`
    - `abs_x = int(round(clamp(desk_x / desk_w, 0.0, 1.0) * 65535))`
    - `abs_y = int(round(clamp(desk_y / desk_h, 0.0, 1.0) * 65535))`
  - Inside `with self.target_window():`: emits `ABS_X`/`ABS_Y` + `SYN_REPORT`, short settle (~40ms), `BTN_LEFT` down/up (or `REL_WHEEL` `delta`), short settle (~40ms), then restores focus.
- **`XdotoolPointerSender` (Linux X11)**: uses `xdotool mousemove --window ...` + `click 1` (or `click 4`/`5` for scroll).
- **`Win32PointerSender` (Windows)**: uses `ctypes` `SendInput` with `MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_MOVE | MOUSEEVENTF_VIRTUALDESK` and `MOUSEEVENTF_LEFTDOWN/LEFTUP` or `MOUSEEVENTF_WHEEL`.
- **`NullPointerSender`**: records all `(action, frame_x, frame_y, delta, frame_size)` calls in memory for dry-run and unit tests.
- Factory `create_pointer_sender(backend=None)` follows the same `BRAUTODRIVE_POINTER` / auto-detection pattern as `create_key_sender()`.

---

## 3. Vision & Screen Detection (`goa4_vision.py`)

### 3.1 Fast-Path HUD Gate
- In `ui.py`, `hud_visible` is `True` whenever at least one core driving HUD read (`now_speed`, `speed_limit`, or `distance`) is currently valid and the driving HUD is not occluded (zero-lag gauge + digit occlusion check).
- When `hud_visible == True` and `GoA4Controller.state == IDLE`, `goa4_vision.detect_screen()` is **not** called (zero OCR overhead during normal driving).
- When `hud_visible == False` (or `state != IDLE`), `detect_screen(frame)` runs at most once every `poll_interval_sec` (default `0.7s`).
- Because Esc menu and Map also hide the train HUD, `detect_screen()` requires explicit visual + OCR confirmation and returns `RouteScreen.NONE` otherwise.

### 3.2 Screen Classification & Anchors

All search zones are expressed as proportional rectangles `(x1_frac, y1_frac, x2_frac, y2_frac)` of `(frame_w, frame_h)` so they work across 1080p windowed (`1920x1046`), 1080p fullscreen, and 4K (`3840x2160`):

```python
class RouteScreen(str, Enum):
    NONE = "none"
    ROUTE_COMPLETED = "route_completed"
    CHOOSE_DESTINATION = "choose_destination"
    CHOOSE_PATTERN = "choose_pattern"
    CONFIRM_START = "confirm_start"
```

1. **`ROUTE_COMPLETED`**:
   - Search center zone `(0.25, 0.15, 0.75, 0.85)` for a wide horizontal green pill button (`G - R >= 25`, `G - B >= 25`, `G >= 110`) stacked directly above a red/salmon pill button (`R - G >= 25`, `R >= 120`, similar width).
   - Verify via OCR on the modal header above the buttons (`"route completed"` or `"stops made"`) OR on the green button itself (`"choose next"`).
   - Output: `action_button = (cx, cy)` of the green `Choose Next Route` button.

2. **`CONFIRM_START`**:
   - Search bottom bar `(0.30, 0.90, 0.70, 1.00)` for a green pill button (`G - R >= 25`, `G - B >= 25`, `G >= 110`).
   - Verify via OCR on that button (`"start route"`).
   - Output: `action_button = (cx, cy)` of the green `Start Route` button.

3. **`CHOOSE_DESTINATION` / `CHOOSE_PATTERN`**:
   - Search bottom bar `(0.30, 0.90, 0.70, 1.00)` for the muted red/brown `Select a Route` pill next to `Cancel and Despawn` (or verify left sidebar header directly).
   - OCR the left sidebar header zone `(0.00, 0.08, 0.18, 0.25)`:
     - Matches `"choose destination"` → `CHOOSE_DESTINATION`
     - Matches `"choose stopping"` / `"stopping pattern"` → `CHOOSE_PATTERN`
   - Also parse the `"From <Station>"` header pill `(0.00, 0.04, 0.18, 0.13)` when available so the controller knows the current origin station.

### 3.3 Left-Sidebar Card Segmentation & Parsing

When on `CHOOSE_DESTINATION` or `CHOOSE_PATTERN`:
- Crop the left sidebar list region below the header (`x: 0.005..0.155`, `y: header_bottom..0.88`).
- Segment cards vertically:
  - Each card is a dark rounded rectangle (`rgb ~ 25..45`) outlined by a subtle lighter border (`~55..85`) against the dark panel container.
  - Project horizontal rows to find contiguous dark card interiors bounded by horizontal border lines / gaps with height within `[0.04 * H, 0.16 * H]` and width `>= 0.09 * W`.
  - Each detected card yields `bbox = (x1, y1, x2, y2)` and click target `(cx, cy)`.
- For each card, extract structured `RouteCard`:
  ```python
  @dataclass
  class RouteCard:
      index: int
      bbox: tuple[int, int, int, int]
      center: tuple[float, float]
      title: str                        # e.g. "Cuffley" or "Intercity (8 stops)"
      service_types: tuple[str, ...]    # subset of ("ECS", "Intercity", "Semifast", "Regional", "Shuttle")
      coins_min: Optional[int]          # e.g. 506
      coins_max: Optional[int]          # e.g. 536 (or same as coins_min)
      mins_min: Optional[int]           # e.g. 50
      mins_max: Optional[int]           # e.g. 65 (or same as mins_min)
      stops: Optional[int]              # e.g. 8 (stopping pattern cards)
      raw_text: str
  ```
- **Service badge detection (`ECS`, `Intercity`, `Semifast`, `Regional`, `Shuttle`)**:
  - Locate circular colored badge blobs in the top-left strip of the card (`x: 0..42%`, `y: 0..38%`):
    - Yellow/gold (`R >= 180, G >= 140, B <= 90`, letter `I`) → `"Intercity"`
    - Neutral grey/white (`R, G, B` close and `>= 130` in badge cluster, letter `E`) → `"ECS"` (Empty Coaching Stock)
    - Purple/violet (`R >= 130, B >= 170, G <= 125`, letter `S`) → `"Shuttle"`
    - Blue (`B >= 150, G >= 95, R <= 95`, letter `S` or `R`) → `"Semifast"` (`S`) or `"Regional"` (`R`) — since Semifast and Regional share the same blue badge color, crop & upscale the badge interior and run single-character OCR (`--psm 10`, whitelist `SR`) to distinguish `S` (`"Semifast"`) vs `R` (`"Regional"`).
  - For stopping pattern cards, also infer service type directly from the title (`"ecs"` / `"empty"` → `"ECS"`, `"intercity"` → `"Intercity"`, `"semifast"` / `"semi-fast"` → `"Semifast"`, `"regional"` → `"Regional"`, `"shuttle"` → `"Shuttle"`).
- **Text & numeric parsing**:
  - Regexes extract:
    - Coin range: `(\d{2,4})\s*[-–]\s*(\d{2,4})` or single `(\d{2,4})` on the bottom-left sub-crop.
    - Duration range: `(\d{1,3})\s*[-–]\s*(\d{1,3})\s*mins?` or `(\d{1,3})\s*mins?` on the bottom-right sub-crop.
    - Stop count: `\((\d{1,2})\s*stops?\)` on the title line.

### 3.4 Passive Consist Stats Auto-Read (`goa4_vision.py`)

When `hud_visible == False` and `detect_screen()` returns `NONE`, check the right-side Consist Builder panel (`x: 0.85..1.00, y: 0.08..0.40`):
- Verify header OCR contains `"consist stats"`.
- Parse numeric fields via regex:
  - `Top Speed`: `(\d{2,3})\s*mph`
  - `Acceleration`: `(\d+(?:\.\d+)?)\s*m/s`
  - `Braking`: `(\d+(?:\.\d+)?)\s*m/s`
  - `Length`: `(\d{1,4})\s*m`
  - `Coaches`: `(\d{1,2})`
- Parse power mode pills (`Diesel`, `Electric (25kV AC)`, `Electric (Battery)`) and service type pills (`INTERCITY`, `SEMIFAST`, `REGIONAL`, `SHUTTLE`).
- Ignore empty consists (`top_speed_mph == 0` or `coaches == 0`).
- When valid non-zero stats are read (and differ from the last applied consist), return `consist_stats` in `GoA4Action` so `BRMonitorApp` updates the active ATO session's `a_max_tract` / `a_max_brake` (clamped to valid `ATOParams` bounds) and logs the detected consist specs.

### 3.5 Power-Up Prompt Handling (`ocr.py`, `input_backend.py`, `ui.py`)

- Add `"o": ecodes.KEY_O` and `"9": ecodes.KEY_9` to `EvdevKeySender._keymap` (`"p": ecodes.KEY_P` is already present).
- Extend `classify_remind_ui()` in `ocr.py` with three flags:
  - `start_engines`: matches `"start engines"` or (`"no power"` and `"engine"`) → press `o`
  - `raise_pantograph`: matches `"pantograph"` (e.g. `"raise pantograph"` / `"no power"`) → press `p`
  - `enable_battery`: matches `"battery"` (e.g. `"start battery"` / `"enable battery"` / `"battery"`) → press `9`
- In `ui.py` (when `auto_doors_enabled`, i.e. `GoA3` / `GoA4`), trigger the matching key with a 4.0s per-action cooldown so power is never toggled back off.

---

## 4. Route Filtering & Selection Policy (`goa4.py` & `settings.py`)

### 4.1 `GoA4Settings` (`settings.py`)

```python
@dataclass
class GoA4Settings:
    policy: str = "coins_per_min"             # "coins_per_min" | "highest_coins" | "shortest" | "random"
    service_types: list[str] = field(default_factory=list)         # e.g. ["Intercity", "Semifast", "Regional", "Shuttle", "ECS"]; empty = all
    allowed_destinations: list[str] = field(default_factory=list)  # whitelist; e.g. ["Pencarn", "Cuffley"]
    excluded_destinations: list[str] = field(default_factory=list) # blacklist
    spread_mode: bool = False                 # prefer least-recently-visited destinations
    min_duration_mins: Optional[int] = None
    max_duration_mins: Optional[int] = None
    min_stops: Optional[int] = None
    max_stops: Optional[int] = None
    filter_fallback: str = "relax"            # "relax" | "stop"
    max_scrolls: int = 2                      # 0 = visible cards only
    poll_interval_sec: float = 0.7
    click_cooldown_sec: float = 1.5
    max_retries: int = 3
    hud_missing_grace_sec: float = 1.2
    hud_ready_timeout_sec: float = 15.0
```

### 4.2 Filtering & Relaxation Order

1. **Destination name matching**: case-insensitive normalized comparison using `difflib.SequenceMatcher` (ratio `>= 0.78`) or exact substring match, tolerating minor OCR typos (e.g. `Cuffiey` ↔ `Cuffley`).
2. **Filter application** (in order):
   - `excluded_destinations` (blacklist — never relaxed unless zero cards remain at all)
   - `service_types` (card must have at least one matching badge/type)
   - `allowed_destinations` (whitelist — destination stage only)
   - `min_duration_mins` / `max_duration_mins` (uses midpoint duration if range)
   - `min_stops` / `max_stops` (stopping pattern stage only)
   - `spread_mode`: among remaining candidates, keep only those with the minimum session visit count; tie-break by least-recently-visited.
3. **Fallback (`filter_fallback`)**:
   - If `"relax"` and strict filtering yields 0 candidates, relax filters step-by-step in reverse priority:
     1. Drop `spread_mode`
     2. Drop `min_duration_mins` / `max_duration_mins` and `min_stops` / `max_stops`
     3. Drop `allowed_destinations`
     4. Drop `service_types`
     5. If still empty (all excluded or OCR failed on all cards), fall back to the first segmented card.
   - If `"stop"`, do not click; pause GoA4 and emit a clear log message explaining which filter matched nothing.

### 4.3 Scoring Policy
- `coins_per_min`: `((coins_min + coins_max) / 2) / max(1.0, (mins_min + mins_max) / 2)` (higher is better).
- `highest_coins`: `coins_max` (higher is better).
- `shortest`: `-mins_min` (lower duration is better).
- `random`: uniform random choice among filtered candidates.
- Cards missing parsed numbers receive a fallback score below any parsed card so valid OCR cards always win.

### 4.4 Scroll Handling
- On `CHOOSE_DESTINATION` (and `CHOOSE_PATTERN` if `max_scrolls > 0` and policy != `"random"`):
  - Collect visible cards on page 0.
  - Scroll down inside the left sidebar (`delta = -3`) up to `max_scrolls` times, stopping early if the list of parsed card titles does not change.
  - Select the winning card from the union of seen cards.
  - If the winning card is not currently visible on screen, scroll back up step-by-step until a visible card matches `(title, coins_min, mins_min)` and click its live `(cx, cy)`.

---

## 5. State Machine & Loop Integration

### 5.1 States

```
IDLE
  ├─(ROUTE_COMPLETED detected)──▶ ROUTE_COMPLETED ──(click Choose Next Route)──▶ CHOOSE_DESTINATION
  ├─(mid-flow entry if already on CHOOSE_DESTINATION / CHOOSE_PATTERN / CONFIRM_START)
  ▼
CHOOSE_DESTINATION ──(pick & click destination)──▶ CHOOSE_PATTERN
CHOOSE_PATTERN     ──(pick & click pattern)──────▶ CONFIRM_START
CONFIRM_START      ──(click Start Route)─────────▶ WAIT_HUD_READY
WAIT_HUD_READY     ──(hud_visible == True)───────▶ IDLE (emit resume_ato=True)
```

### 5.2 Loop Integration (`ui.py`)

`GoA4Controller.step(frame, hud_visible, now, *, active: bool = False) -> GoA4Action`:

```python
@dataclass
class GoA4Action:
    pause_ato: bool = False
    reset_route_state: bool = False
    resume_ato: bool = False
    state: str = "idle"
    log_message: Optional[str] = None
```

- **When `ROUTE_COMPLETED` or any route-selection screen is detected**:
  - Always returns `pause_ato=True, reset_route_state=True` (even when `active == False`, i.e. in `GoA2` / `GoA3`), immediately stopping throttle commands like `P5/5` on the map screen.
- **When `active == True` (`goa_mode == GoAMode.GOA4`)**:
  - Executes the click/scroll actions through `PointerSender`, respecting `click_cooldown_sec` between inputs.
  - Records the chosen destination in session history (`visit_counts`, `visit_order`) once `CONFIRM_START` clicks `Start Route`.
  - When `WAIT_HUD_READY` sees `hud_visible == True` for 2 consecutive ticks, transitions to `IDLE` and returns `resume_ato=True` so `BRMonitorApp` re-enables ATO and lets existing `remindUI` / `depart` logic take over.
  - Publishes `goa4_state` into `CabTelemetry` so `E233TIMSPanel` and `ETCSDMIPanel` reflect the active GoA4 status.

### 5.3 Safety & Error Handling
- **Forbidden buttons**: `Despawn` and `Cancel and Despawn` are never valid click targets — every click is either a verified green action pill or a segmented card inside the left sidebar list.
- **Retry & Backoff**: If clicking in a state does not transition to the expected next screen after `max_retries` attempts, the controller logs a warning, enters a 10s backoff cooldown, and avoids spam-clicking.
- **HUD-ready timeout**: If `WAIT_HUD_READY` exceeds `hud_ready_timeout_sec` (default 15s) without HUD reappearing, it re-checks `detect_screen(frame)` (in case `Start Route` click was missed) before timing out back to `IDLE` with a warning.

---

## 6. Testing & Verification Plan

1. **`tests/test_pointer_backend.py`**:
   - Frame-to-desktop and desktop-to-`ABS_X`/`ABS_Y` coordinate mapping across 1080p windowed (`1920x1046` at `(0, 30)`), multi-monitor offsets, and 4K.
   - `KWinWindowFocuser.get_target_geometry()` journal output parsing.
   - `NullPointerSender` recording and `create_pointer_sender("null")` factory.
2. **`tests/test_goa4.py`**:
   - `goa4_vision`: synthetic frames for `ROUTE_COMPLETED`, `CHOOSE_DESTINATION`, `CHOOSE_PATTERN` (including duplicate `Intercity (7 stops)` entries), `CONFIRM_START`, and negative cases (Esc menu / blank map / normal HUD → `RouteScreen.NONE`).
   - Card segmentation, 5-badge classification (grey `E` = ECS, yellow `I` = Intercity, blue `S`/`R` = Semifast/Regional via single-char OCR, purple `S` = Shuttle), coin/duration/stops regex parsing.
   - Policy & filter unit tests: `coins_per_min`, `highest_coins`, `shortest`, `random`, `service_types`, 2-destination shuttle (`allowed_destinations`), `excluded_destinations`, `spread_mode`, fuzzy destination matching, and `"relax"` vs `"stop"` fallback.
   - Full `GoA4Controller` state machine tests with `NullPointerSender`: full happy path, mid-flow entry, `active=False` (GoA2/GoA3) ATO pause without clicking, retry cap & backoff, and `WAIT_HUD_READY` → `resume_ato=True`.
   - `GoAMode.GOA4` parsing, `GoADepartureController` auto-door inheritance, and `CabTelemetry.goa4_state`.
3. **Real-screenshot smoke check**: verify `goa4_vision.detect_screen()` directly on the 5 captured British Railway screenshots to confirm real button coordinates, card counts, and parsed destination/pattern data.
