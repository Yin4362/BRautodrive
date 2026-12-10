# GoA4 Phase 1: End-of-Route Auto-Continuation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement GoA4 end-of-route auto-continuation (detect `Route Completed` → pause ATO → choose destination & stopping pattern with user-configurable filters/policy → click `Start Route` → resume ATO), passive `Consist Stats` auto-read on the Consist Builder screen, and automatic power-up prompts (`o` Engine / `p` Pantograph / `9` Battery), integrated cleanly into `GoAMode.GOA4` and `cab_display`.

**Architecture:** Split into three decoupled modules (`pointer_backend.py` for cross-platform mouse click/scroll, `goa4_vision.py` for stateless full-frame screen/card/consist detection, and `goa4.py` for route filtering, scoring, and the `GoA4Controller` state machine) plus first-class `GoAMode.GOA4` support across `settings.py`, `cab_display/`, and a single loop hook + Settings tab in `ui.py`.

**Tech Stack:** Python 3.14 (`.venv/bin/python`), PIL/Pillow, NumPy, `ocr_engine.ocr_image` (in-process libtesseract), `evdev` (`/dev/uinput`) + KDE KWin 6 D-Bus Scripting (Linux Wayland), `ctypes` Win32 `SendInput` (Windows), Tkinter, `unittest`.

## Global Constraints

- Test runner: `PYTHONPATH=src .venv/bin/python -m unittest <test_module> -v`
- Never click `Despawn` or `Cancel and Despawn` — all clicks must target a verified green action pill (`Choose Next Route` / `Start Route`) or a segmented left-sidebar card.
- Valid canonical service types: `"ECS"` (grey `E` badge), `"Intercity"` (yellow `I` badge), `"Semifast"` (blue `S` badge), `"Regional"` (blue `R` badge — distinguished from blue `S` Semifast via single-character badge OCR and/or stopping-pattern title), `"Shuttle"` (purple `S` badge).
- Power-up keys: `"o"` (Start Engines), `"p"` (Pantograph), `"9"` (Battery).
- `Route Completed` / route-selection screens MUST pause ATO even in `GoA2` and `GoA3` (without performing mouse clicks).
- Esc menu and in-game Map also hide the train HUD and MUST NOT trigger `Route Completed` or clicks.
- All search zones in `goa4_vision.py` must be proportional to `(frame_w, frame_h)` so 1080p windowed (`1920x1046`), 1080p fullscreen, and 4K (`3840x2160`) all work.

---

### Task 1: `GoAMode.GOA4`, `GoA4Settings`, and `cab_display` Integration

**Files:**
- Modify: `src/brautodrive/cab_display/telemetry.py:11-99`
- Modify: `src/brautodrive/cab_display/popout.py:90-108`
- Modify: `src/brautodrive/cab_display/e233_tims.py:495-520`
- Modify: `src/brautodrive/cab_display/etcs_dmi.py:518-540`
- Modify: `src/brautodrive/settings.py:41-171`
- Test: `tests/test_cab_display.py`
- Test: `tests/test_settings.py`

**Interfaces:**
- Produces:
  - `GoAMode.GOA4 = "GoA4"` and `GoAMode.parse("GoA4") -> GoAMode.GOA4`
  - `CabTelemetry.goa4_state: str = "idle"`
  - `VALID_GOA_MODES = ("GoA2", "GoA3", "GoA4")`
  - `VALID_GOA4_POLICIES = ("coins_per_min", "highest_coins", "shortest", "random")`
  - `VALID_SERVICE_TYPES = ("ECS", "Intercity", "Semifast", "Regional", "Shuttle")`
  - `VALID_FILTER_FALLBACKS = ("relax", "stop")`
  - `GoA4Settings` dataclass with `from_dict(data)` and `to_dict()`
  - `AppSettings.goa4: GoA4Settings`

- [ ] **Step 1: Write failing tests for `GoAMode.GOA4`, `GoA4Settings`, and `CabTelemetry.goa4_state`**

Append to `tests/test_cab_display.py`:

```python
    def test_goa4_mode_parsing_and_auto_doors(self) -> None:
        self.assertEqual(GoAMode.parse("GoA4"), GoAMode.GOA4)
        self.assertEqual(GoAMode.parse("goa4"), GoAMode.GOA4)
        ctrl = GoADepartureController(GoAMode.GOA4)
        self.assertTrue(ctrl.auto_doors_enabled)
        self.assertFalse(ctrl.is_holding_departure)
        tel = CabTelemetry(goa_mode=GoAMode.GOA4, goa4_state="choose_destination")
        self.assertEqual(tel.goa4_state, "choose_destination")
```

Append to `tests/test_settings.py`:

```python
    def test_goa4_settings_roundtrip_and_sanitization(self) -> None:
        from brautodrive.settings import AppSettings, GoA4Settings

        raw = {
            "goa_mode": "GoA4",
            "goa4": {
                "policy": "highest_coins",
                "service_types": ["Intercity", "Shuttle", "invalid", "regional"],
                "allowed_destinations": ["Pencarn", "Cuffley"],
                "excluded_destinations": ["Brynmouth"],
                "spread_mode": True,
                "min_duration_mins": 15,
                "max_duration_mins": 60,
                "min_stops": 2,
                "max_stops": 12,
                "filter_fallback": "stop",
                "max_scrolls": 4,
            },
        }
        s = AppSettings.from_dict(raw)
        self.assertEqual(s.goa_mode, "GoA4")
        self.assertEqual(s.goa4.policy, "highest_coins")
        self.assertEqual(s.goa4.service_types, ["Intercity", "Shuttle", "Regional"])
        self.assertEqual(s.goa4.allowed_destinations, ["Pencarn", "Cuffley"])
        self.assertEqual(s.goa4.excluded_destinations, ["Brynmouth"])
        self.assertTrue(s.goa4.spread_mode)
        self.assertEqual(s.goa4.min_duration_mins, 15)
        self.assertEqual(s.goa4.max_duration_mins, 60)
        self.assertEqual(s.goa4.min_stops, 2)
        self.assertEqual(s.goa4.max_stops, 12)
        self.assertEqual(s.goa4.filter_fallback, "stop")
        self.assertEqual(s.goa4.max_scrolls, 4)

        d = s.to_dict()
        s2 = AppSettings.from_dict(d)
        self.assertEqual(s2.goa4, s.goa4)

        bad = AppSettings.from_dict({"goa4": {"policy": "bogus", "filter_fallback": "nope", "max_scrolls": -5}})
        self.assertEqual(bad.goa4.policy, GoA4Settings().policy)
        self.assertEqual(bad.goa4.filter_fallback, "relax")
        self.assertEqual(bad.goa4.max_scrolls, 0)
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `PYTHONPATH=src .venv/bin/python -m unittest tests/test_cab_display.py tests/test_settings.py -v`
Expected: FAIL (`AttributeError: GOA4`, `ImportError: GoA4Settings`).

- [ ] **Step 3: Implement `GoAMode.GOA4`, `GoA4Settings`, and `cab_display` updates**

1. In `src/brautodrive/cab_display/telemetry.py`:
   - Add `GOA4 = "GoA4"` to `GoAMode` and handle `if norm == "GOA4": return cls.GOA4` in `GoAMode.parse()`.
   - Add `goa4_state: str = "idle"` to `CabTelemetry`.
2. In `src/brautodrive/settings.py`:
   - Update `VALID_GOA_MODES = ("GoA2", "GoA3", "GoA4")`.
   - Define `VALID_GOA4_POLICIES`, `VALID_SERVICE_TYPES`, `VALID_FILTER_FALLBACKS`, and `GoA4Settings` dataclass with `from_dict()` / `to_dict()` (normalizing service type codes to uppercase and filtering to `VALID_SERVICE_TYPES`, clamping `max_scrolls` to `0..10`, clamping floats).
   - Add `goa4: GoA4Settings = field(default_factory=GoA4Settings)` to `AppSettings` and wire it in `AppSettings.from_dict()` and `AppSettings.to_dict()`.
3. In `src/brautodrive/cab_display/popout.py`:
   - Import `VALID_GOA_MODES` from `..settings` and use `values=list(VALID_GOA_MODES)` instead of `["GoA2", "GoA3"]`.
4. In `src/brautodrive/cab_display/e233_tims.py` and `etcs_dmi.py`:
   - When `tel.goa_mode == GoAMode.GOA4` and `tel.goa4_state != "idle"`, show `f"GoA4: {tel.goa4_state.upper()}"`; otherwise show `f"AUTO ({tel.goa_mode.value})"` when `tel.goa_mode in (GoAMode.GOA3, GoAMode.GOA4)`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `PYTHONPATH=src .venv/bin/python -m unittest tests/test_cab_display.py tests/test_settings.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/brautodrive/cab_display/ src/brautodrive/settings.py tests/test_cab_display.py tests/test_settings.py
git commit -m "feat: add GoAMode.GOA4, GoA4Settings, and cab display GoA4 status"
```

---

### Task 2: Power-Up Keys (`o`, `9`) & `classify_remind_ui` Power-Up Prompts

**Files:**
- Modify: `src/brautodrive/input_backend.py:357-373`
- Modify: `src/brautodrive/ocr.py:774-821`
- Test: `tests/test_ato_and_input.py`

**Interfaces:**
- Produces:
  - `EvdevKeySender._keymap` includes `"o": ecodes.KEY_O`, `"p": ecodes.KEY_P`, `"9": ecodes.KEY_9`
  - `classify_remind_ui(text: str) -> dict[str, bool]` adds `"start_engines"`, `"raise_pantograph"`, `"enable_battery"`

- [ ] **Step 1: Write failing tests for power-up prompt classification and keymap**

Add to `tests/test_ato_and_input.py`:

```python
    def test_classify_remind_ui_power_prompts(self) -> None:
        from brautodrive.ocr import classify_remind_ui

        eng = classify_remind_ui("O Start Engines No power - start engines to drive")
        self.assertTrue(eng["start_engines"])
        self.assertFalse(eng["raise_pantograph"])
        self.assertFalse(eng["enable_battery"])
        self.assertFalse(eng["door_prompt"])

        panto = classify_remind_ui("[P] Raise Pantograph No power")
        self.assertTrue(panto["raise_pantograph"])
        self.assertFalse(panto["start_engines"])

        batt = classify_remind_ui("[9] Enable Battery No power")
        self.assertTrue(batt["enable_battery"])
        self.assertFalse(batt["start_engines"])
```

- [ ] **Step 2: Run test to verify it fails**

Run: `PYTHONPATH=src .venv/bin/python -m unittest tests.test_ato_and_input.TestOCRAndSignalDetection.test_classify_remind_ui_power_prompts -v`
Expected: FAIL (`KeyError: 'start_engines'`).

- [ ] **Step 3: Implement `"o"` / `"9"` in `EvdevKeySender._keymap` and power-up flags in `classify_remind_ui()`**

1. In `src/brautodrive/input_backend.py`:
   Add `"o": ecodes.KEY_O` and `"9": ecodes.KEY_9` to `EvdevKeySender._keymap`.
2. In `src/brautodrive/ocr.py`:
   In `classify_remind_ui(text: str)`:
   ```python
   start_engines = bool(
       re.search(r"\bstart\s+engines?\b", norm)
       or ("no power" in norm and "engine" in norm)
   )
   raise_pantograph = bool("pantograph" in norm)
   enable_battery = bool("battery" in norm)
   ```
   Include `"start_engines"`, `"raise_pantograph"`, `"enable_battery"` in the returned dict.

- [ ] **Step 4: Run test to verify it passes**

Run: `PYTHONPATH=src .venv/bin/python -m unittest tests.test_ato_and_input.TestOCRAndSignalDetection.test_classify_remind_ui_power_prompts -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/brautodrive/input_backend.py src/brautodrive/ocr.py tests/test_ato_and_input.py
git commit -m "feat: add engine/pantograph/battery power-up keymap and remindUI classification"
```

---

### Task 3: Cross-Platform `PointerSender` Backend & KWin Window Geometry

**Files:**
- Modify: `src/brautodrive/input_backend.py` (add `WindowGeometry` dataclass + `KWinWindowFocuser.get_target_geometry()`)
- Create: `src/brautodrive/pointer_backend.py`
- Create: `tests/test_pointer_backend.py`

**Interfaces:**
- Produces:
  - `WindowGeometry(x: float, y: float, width: float, height: float, desktop_width: float, desktop_height: float)`
  - `KWinWindowFocuser.get_target_geometry(max_age_sec: float = 2.0) -> Optional[WindowGeometry]`
  - `map_frame_to_desktop(frame_x, frame_y, frame_size, geom) -> tuple[float, float]`
  - `map_desktop_to_abs(desk_x, desk_y, desk_w, desk_h, max_abs=65535) -> tuple[int, int]`
  - `PointerSender` (base), `EvdevPointerSender`, `XdotoolPointerSender`, `Win32PointerSender`, `NullPointerSender`
  - `create_pointer_sender(backend: Optional[str] = None) -> PointerSender`, `get_pointer_sender()`, `close_pointer_sender()`

- [ ] **Step 1: Write failing tests in `tests/test_pointer_backend.py`**

```python
import unittest
from brautodrive.input_backend import KWinWindowFocuser, WindowGeometry
from brautodrive.pointer_backend import (
    NullPointerSender,
    create_pointer_sender,
    map_desktop_to_abs,
    map_frame_to_desktop,
)


class TestPointerBackend(unittest.TestCase):
    def test_frame_to_desktop_and_abs_mapping(self) -> None:
        geom = WindowGeometry(x=0, y=30, width=1920, height=1046, desktop_width=1920, desktop_height=1080)
        dx, dy = map_frame_to_desktop(960, 523, (1920, 1046), geom)
        self.assertAlmostEqual(dx, 960.0)
        self.assertAlmostEqual(dy, 553.0)

        ax, ay = map_desktop_to_abs(dx, dy, geom.desktop_width, geom.desktop_height)
        self.assertEqual(ax, round(0.5 * 65535))
        self.assertEqual(ay, round((553.0 / 1080.0) * 65535))

    def test_parse_kwin_geometry_line(self) -> None:
        geom = KWinWindowFocuser._parse_geometry_payload("10,30,1920,1046,3840,1080")
        self.assertEqual(geom, WindowGeometry(10.0, 30.0, 1920.0, 1046.0, 3840.0, 1080.0))
        self.assertIsNone(KWinWindowFocuser._parse_geometry_payload("invalid"))

    def test_null_pointer_sender_records_actions(self) -> None:
        p = create_pointer_sender("null")
        self.assertIsInstance(p, NullPointerSender)
        self.assertTrue(p.click(100, 200, (1920, 1046)))
        self.assertTrue(p.scroll(100, 200, -3, (1920, 1046)))
        self.assertEqual(len(p.events), 2)
        self.assertEqual(p.events[0]["action"], "click")
        self.assertEqual(p.events[1]["delta"], -3)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `PYTHONPATH=src .venv/bin/python -m unittest tests/test_pointer_backend.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'brautodrive.pointer_backend'`).

- [ ] **Step 3: Implement `WindowGeometry` + `KWinWindowFocuser.get_target_geometry()` and `src/brautodrive/pointer_backend.py`**

1. In `src/brautodrive/input_backend.py`:
   - Add `@dataclass(frozen=True) class WindowGeometry`.
   - Add `_parse_geometry_payload(raw: str) -> Optional[WindowGeometry]` and `get_target_geometry(max_age_sec: float = 2.0)` to `KWinWindowFocuser`, using a KWin 6 JS snippet that reads target window `clientGeometry` (fallback `frameGeometry`) and `workspace.virtualScreenSize`.
2. Create `src/brautodrive/pointer_backend.py`:
   - Implement `map_frame_to_desktop()`, `map_desktop_to_abs()`, `PointerSender`, `EvdevPointerSender` (uinput with `EV_ABS` `AbsInfo(0, 0, 65535, 0, 0, 0)` for `ABS_X`/`ABS_Y`, `BTN_LEFT`, `REL_WHEEL`), `XdotoolPointerSender`, `Win32PointerSender`, `NullPointerSender`, and `create_pointer_sender` / `get_pointer_sender` / `close_pointer_sender`.

- [ ] **Step 4: Run test to verify it passes**

Run: `PYTHONPATH=src .venv/bin/python -m unittest tests/test_pointer_backend.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/brautodrive/input_backend.py src/brautodrive/pointer_backend.py tests/test_pointer_backend.py
git commit -m "feat: add cross-platform PointerSender backend and KWin window geometry query"
```

---

### Task 4: `goa4_vision.py` — Screen Detection, Card Segmentation, Badge Classification & Consist Stats Parser

**Files:**
- Create: `src/brautodrive/goa4_vision.py`
- Create: `tests/test_goa4.py`

**Interfaces:**
- Produces:
  - `RouteScreen(str, Enum)`: `NONE`, `ROUTE_COMPLETED`, `CHOOSE_DESTINATION`, `CHOOSE_PATTERN`, `CONFIRM_START`
  - `RouteCard(index, bbox, center, title, service_types, coins_min, coins_max, mins_min, mins_max, stops, raw_text)`
  - `ScreenDetection(screen: RouteScreen, action_button: Optional[tuple[float, float]], cards: tuple[RouteCard, ...], origin_station: Optional[str], sidebar_center: Optional[tuple[float, float]])`
  - `ConsistStats(top_speed_mph: int, acceleration_mps2: float, braking_mps2: float, length_m: int, coaches: int, power_modes: tuple[str, ...], service_types: tuple[str, ...])`
  - `detect_screen(frame: Image.Image) -> ScreenDetection`
  - `detect_consist_stats(frame: Image.Image) -> Optional[ConsistStats]`
  - Pure parsers exposed for unit tests: `parse_card_text(title_text, body_text, badge_types)`, `parse_consist_stats_text(text)`

- [ ] **Step 1: Write failing unit tests in `tests/test_goa4.py` for vision & parsers**

Test cases:
- `parse_card_text` for destination cards (`Cuffley`, `506 - 536`, `50 - 65 mins`, badges `("Intercity", "Semifast")`), single-value cards (`Stonebrook Town`, `552`, `67 mins`), stopping-pattern cards (`Intercity (8 stops)`, `506`, `50 mins`), Regional (`Regional (12 stops)` → `"Regional"`), Shuttle (`Shuttle (4 stops)` → `"Shuttle"`), ECS (`Empty (1 stop)` → `"ECS"`).
- `parse_consist_stats_text` on Class 43 (`125 mph`, `0.7 m/s²`, `1.0 m/s²`, `126 m`, `6`, `Diesel`, `INTERCITY`, `SEMIFAST`), Class 230 (`60 mph`, `0.8 m/s²`, `1.1 m/s²`, `54 m`, `3`, `Electric (Battery)`, `REGIONAL`, `SHUTTLE`), and empty consist (`0 mph`, `0` coaches → returns `None`).
- Synthetic image detection tests for `ROUTE_COMPLETED` (green pill over red pill in center), `CONFIRM_START` (green pill at bottom center), negative test (plain dark frame / Esc-like frame → `RouteScreen.NONE`).

- [ ] **Step 2: Run test to verify it fails**

Run: `PYTHONPATH=src .venv/bin/python -m unittest tests/test_goa4.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'brautodrive.goa4_vision'`).

- [ ] **Step 3: Implement `src/brautodrive/goa4_vision.py`**

Implement:
- Proportional crop helper `_crop_frac(img, x1f, y1f, x2f, y2f)`
- Color pill finder `_find_color_pill(arr, mask, min_w, max_w, min_h, max_h)` returning `(x1, y1, x2, y2)` in full-frame coordinates
- `detect_screen(frame)`:
  1. Check center zone `(0.25, 0.15, 0.75, 0.85)` for green pill stacked above red pill → OCR verify `"route completed"` / `"choose next"` → `ROUTE_COMPLETED`.
  2. Check bottom zone `(0.30, 0.90, 0.70, 1.00)` for green pill → OCR verify `"start route"` → `CONFIRM_START`.
  3. Check left sidebar header `(0.00, 0.08, 0.20, 0.24)` via OCR for `"choose destination"` or `"choose stopping"` → segment vertical cards in `(0.004, header_y, 0.16, 0.88)` → classify circular badges (yellow `I`=`"Intercity"`, grey `E`=`"ECS"`, purple `S`=`"Shuttle"`, blue `S`/`R`=`"Semifast"`/`"Regional"` via single-char OCR `--psm 10` whitelist `SR`) → parse card title/coins/mins/stops.
  4. Otherwise return `ScreenDetection(RouteScreen.NONE, ...)`.
- `detect_consist_stats(frame)`:
  - Crop right panel `(0.85, 0.08, 1.00, 0.42)` → OCR → if `"consist stats"` present, parse via `parse_consist_stats_text()`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `PYTHONPATH=src .venv/bin/python -m unittest tests/test_goa4.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/brautodrive/goa4_vision.py tests/test_goa4.py
git commit -m "feat: add goa4_vision screen detector, card segmenter, and Consist Stats parser"
```

---

### Task 5: `goa4.py` — Route Filter/Policy Engine & `GoA4Controller` State Machine

**Files:**
- Create: `src/brautodrive/goa4.py`
- Modify: `tests/test_goa4.py`

**Interfaces:**
- Consumes: `goa4_vision.{RouteScreen, RouteCard, ScreenDetection, ConsistStats, detect_screen, detect_consist_stats}`, `pointer_backend.PointerSender`, `settings.GoA4Settings`
- Produces:
  - `GoA4Action(pause_ato: bool, reset_route_state: bool, resume_ato: bool, state: str, consist_stats: Optional[ConsistStats], log_message: Optional[str])`
  - `select_route_card(cards, settings, *, stage, visit_counts, visit_order, rng=None) -> tuple[Optional[RouteCard], str]`
  - `GoA4Controller(settings: GoA4Settings, pointer: PointerSender, detector=detect_screen, consist_detector=detect_consist_stats)`
  - `GoA4Controller.step(frame: Image.Image, hud_visible: bool, now: float, *, active: bool = False) -> GoA4Action`
  - `GoA4Controller.update_settings(settings: GoA4Settings) -> None`

- [ ] **Step 1: Write failing tests in `tests/test_goa4.py` for policy, filters, and state machine**

Test cases:
- `coins_per_min`, `highest_coins`, `shortest`, `random` scoring.
- `service_types` filter (`["Intercity"]`, `["Regional"]`, `["Shuttle"]`, `["ECS"]`).
- 2-destination shuttle (`allowed_destinations=["Pencarn", "Cuffley"]`) including fuzzy match (`"Cuffiey"` matches `"Cuffley"`).
- `excluded_destinations` blacklist.
- `spread_mode=True` picks least-visited / least-recently-visited destination.
- `min_duration_mins` / `max_duration_mins`, `min_stops` / `max_stops`.
- `filter_fallback="relax"` vs `filter_fallback="stop"`.
- `GoA4Controller.step()` full happy path (`IDLE` → `ROUTE_COMPLETED` → `CHOOSE_DESTINATION` → `CHOOSE_PATTERN` → `CONFIRM_START` → `WAIT_HUD_READY` → `IDLE` with `resume_ato=True`), verifying `NullPointerSender` clicks and session visit recording.
- `active=False` (GoA2/GoA3): pauses ATO on `ROUTE_COMPLETED` without sending any clicks.
- Esc menu / Map (`hud_visible=False` + `RouteScreen.NONE`): does not click or falsely enter `ROUTE_COMPLETED`.
- Passive `ConsistStats` read emits `consist_stats` once per unique consist and does not re-emit identical stats on subsequent frames.
- Retry cap (`max_retries`) triggers backoff without infinite spam-clicking.

- [ ] **Step 2: Run test to verify it fails**

Run: `PYTHONPATH=src .venv/bin/python -m unittest tests/test_goa4.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'brautodrive.goa4'`).

- [ ] **Step 3: Implement `src/brautodrive/goa4.py`**

Implement:
- `_fuzzy_match_station(name: str, targets: list[str]) -> bool` using normalized substring + `difflib.SequenceMatcher` (`>= 0.78`).
- `select_route_card(...)` with full filter pipeline and progressive relaxation order (`spread_mode` → `duration/stops` → `allowed_destinations` → `service_types` → first card fallback, or `None` when `filter_fallback == "stop"`).
- `GoA4Controller` state machine with poll throttling, HUD-missing grace window, click cooldown, optional scroll scan + scroll-back matching, retry cap & 10s backoff, `WAIT_HUD_READY` 2-tick confirmation + timeout re-check, and passive `ConsistStats` deduplication.

- [ ] **Step 4: Run tests to verify they pass**

Run: `PYTHONPATH=src .venv/bin/python -m unittest tests/test_goa4.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/brautodrive/goa4.py tests/test_goa4.py
git commit -m "feat: add GoA4 route filter/policy engine and state machine controller"
```

---

### Task 6: `ui.py` Integration & Settings Dialog GoA4 Tab

**Files:**
- Modify: `src/brautodrive/ui.py` (init `GoA4Controller`, `_set_goa_mode` GoA4 log, `_build_cab_telemetry` `goa4_state`, Settings notebook **GoA4 路線** tab, `_loop()` power-up `O`/`P`/`9` triggers + `goa4.step()` hook + passive `ConsistStats` ATO apply)

**Interfaces:**
- Consumes: `GoA4Controller`, `GoA4Action`, `get_pointer_sender`, `close_pointer_sender`, `GoAMode.GOA4`, `GoA4Settings`, `VALID_GOA4_POLICIES`, `VALID_SERVICE_TYPES`, `VALID_FILTER_FALLBACKS`

- [ ] **Step 1: Wire `GoA4Controller` and `goa4_state` into `BRMonitorApp.__init__`, `_set_goa_mode`, `_build_cab_telemetry`, and `_on_close`**

- Instantiate `self.goa4_ctrl = GoA4Controller(self.app_settings.goa4, get_pointer_sender())` in `__init__`.
- Log GoA4 switch in `_set_goa_mode()`.
- Pass `goa4_state=self.goa4_ctrl.state` into `CabTelemetry(...)` in `_build_cab_telemetry()`.
- Call `close_pointer_sender()` in `_on_close()`.
- Update `self.goa4_ctrl.update_settings(settings.goa4)` inside `_apply_app_settings()`.

- [ ] **Step 2: Add `GoA4 路線 (GoA4)` tab to the Settings notebook in `ui.py`**

Add clean controls inside `_open_settings_dialog()`:
- Policy combobox (`coins_per_min`, `highest_coins`, `shortest`, `random`)
- Service type checkboxes (`ECS (E)`, `Intercity (I)`, `Semifast (S)`, `Regional (R)`, `Shuttle (S)`)
- `allowed_destinations` entry (comma-separated, e.g. `Pencarn, Cuffley`)
- `excluded_destinations` entry (comma-separated)
- `spread_mode` checkbox (point-to-point spread)
- `min_duration_mins` / `max_duration_mins`, `min_stops` / `max_stops` optional integer entries
- `filter_fallback` combobox (`relax` / `stop`) and `max_scrolls` entry
- Persist into `parsed["goa4"]` on Save and reset on Reset Defaults.

- [ ] **Step 3: Wire `_loop()` power-up prompts (`o`/`p`/`9`), `goa4.step()`, and passive `ConsistStats` ATO calibration**

- In `remindUI` handling (when `self.goa_ctrl.auto_doors_enabled`):
  - If `rflags["start_engines"]` (4.0s cooldown): press `"o"`, log `remindUI 偵測到 Start Engines，已按 O 鍵啟動引擎`.
  - If `rflags["raise_pantograph"]` (4.0s cooldown): press `"p"`, log `remindUI 偵測到 Pantograph，已按 P 鍵升弓`.
  - If `rflags["enable_battery"]` (4.0s cooldown): press `"9"`, log `remindUI 偵測到 Battery，已按 9 鍵開啟電池`.
- Compute `hud_visible` from latest `spd`, `civil_lim`, `cur_hms`, `dist_mi` reads.
- Call `act = self.goa4_ctrl.step(frame, hud_visible, now, active=(self.goa_ctrl.mode == GoAMode.GOA4))`:
  - If `act.log_message`: `self._ui(alt=act.log_message)`
  - If `act.consist_stats`: apply clamped `acceleration_mps2` → `a_max_tract` and `braking_mps2` → `a_max_brake` on `self.adv_ctrl` (if active) and log consist specs.
  - If `act.pause_ato` and `self.auto_drive`: `self._set_auto_drive(False, "偵測到路線結束/選路畫面，暫停自動駕駛")`
  - If `act.reset_route_state`: reset door/platform/departure flags and `self.adv_ctrl.reset()`.
  - If `act.resume_ato` and not `self.auto_drive`: `self._set_auto_drive(True, "GoA4 已完成新路線載入，恢復自動駕駛")`.

- [ ] **Step 4: Run all unit tests to verify no regressions**

Run: `PYTHONPATH=src .venv/bin/python -m unittest tests/test_cab_display.py tests/test_settings.py tests/test_pointer_backend.py tests/test_goa4.py tests/test_status.py tests/test_region_editor.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/brautodrive/ui.py
git commit -m "feat: integrate GoA4 controller, power-up prompts, Consist Stats, and Settings tab into UI"
```

---

### Task 7: Real-Screenshot Verification & End-to-End Check

**Files:**
- Modify: `src/brautodrive/goa4_vision.py` (tune any real-pixel thresholds if needed based on the 15 user screenshots)
- Modify: `tests/test_goa4.py` (add regression assertions for any edge cases discovered)

- [ ] **Step 1: Run `goa4_vision.detect_screen()` and `detect_consist_stats()` directly against the user's captured screenshots**

Run a one-liner with `.venv/bin/python` against the 5 route-continuation screenshots and the 4 Consist Builder screenshots in `.user_uploaded/` to verify:
- Screenshot 1 → `RouteScreen.ROUTE_COMPLETED` with green `Choose Next Route` center
- Screenshot 2 → `RouteScreen.CHOOSE_DESTINATION` with 8 destination cards (`Avonhill`, `Belmond Green`, ..., `Victoria Docks`), badges, coins, mins
- Screenshot 3 → `RouteScreen.CHOOSE_PATTERN` with `Intercity (8 stops)` and `Semifast (18 stops)`
- Screenshot 4 → `RouteScreen.CHOOSE_PATTERN` with 3 cards (including both `Intercity (7 stops)` cards)
- Screenshot 5 → `RouteScreen.CONFIRM_START` with green `Start Route` center
- Consist screenshots (Class 43, Class 801/1, Class 230 FWR, Class 230 LFWR) → exact `Top Speed`, `Acceleration`, `Braking`, `Length`, `Coaches`, power modes, and service types
- Empty consist & Main Menu & Spawning modal → `RouteScreen.NONE` and `ConsistStats is None`

- [ ] **Step 2: Tune any threshold/regex edge cases discovered, re-run full test suite, and commit**

Run: `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v`
Expected: All GoA4, pointer, settings, cab_display, status, region_editor, and ocr_engine tests PASS.

```bash
git add src/brautodrive/goa4_vision.py tests/test_goa4.py
git commit -m "test: verify and tune goa4_vision against real British Railway screenshots"
```
