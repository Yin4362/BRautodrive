# Trainset Length Detection, ETCS Train Data Entry, Virtual Platform-Stop Braking Curve & GoA4 Cursor Parking

**Date:** 2026-12-15  
**Status:** Draft for User Review  
**Target Stack:** Pure Python + Tkinter + existing OCR / ATO / Cab Display architecture (zero new dependencies)

---

## 1. Overview & Goals

When approaching a station platform in British Railway (Roblox) that has **no visible stop mark** (or before a stop mark is read by OCR), ATO currently only knows it has crossed the platform start (`at_plat = True`) and falls back to a blind time/distance creep (`20 mph → 5 mph`) without knowing how long the train is or when the rear coach has entered the platform.

This design adds four cohesive capabilities:
1. **Consist Length Detection (Passive OCR):** Wire the `length_m` and `coaches` values already parsed by `detect_consist_stats()` from BR's Consist Builder right-hand panel directly into active train data, ATO, and cab telemetry.
2. **ETCS-Style Train Data & Unified Formation Entry Panel:** Add an authentic `ERA_ERTMS_015560`-styled Train Data Entry panel (in-place over ETCS DMI Areas D + G via Area F `DATA` soft-key, and as a shared popup dialog from Classic UI / E233 TIMS) supporting direct numeric keypad entry, a **unified BR rolling-stock formation builder** (composable EMUs, DMUs, locomotives, coaches, and DVT), OCR auto-fill with manual lock, and ETCS `YES` validation.
3. **ATO Virtual Platform-Stop Braking Curve:** When `at_plat` is `True` with `stop_dist_m is None` and `train_length_m` is known, compute a virtual remaining distance `virt_stop_m = max(0, train_length_m + plat_clear_margin_m - plat_dist_m)` and feed it into the existing `braking_envelope_mps()` so ATO smoothly brakes along a real deceleration curve to a standstill once the entire train is on the platform — yielding immediately if a real stop mark appears.
4. **GoA4 Cursor Parking:** Move the pointer out of the bottom HUD region immediately after GoA4 clicks **Start Route** (or guard request buttons) so the cursor never lingers over the signal/speedometer mark.

---

## 2. Architecture & Module Boundaries

Two new focused modules keep `ui.py`, `ato.py`, and `etcs_dmi.py` clean and independently testable:

```text
src/brautodrive/
├── train_data.py                     # NEW: TrainData model, BR rolling-stock catalog, unified formation calculator
├── goa4_vision.py                    # MOD: tolerant length/coaches extraction in parse_consist_stats_text()
├── goa4.py                           # MOD: cursor parking after Start Route click
├── ato.py                            # MOD: virtual platform-stop braking curve when at_plat & no stop mark
├── settings.py                       # MOD: persist TrainData & plat_clear_margin_m in AppSettings
├── ui.py                             # MOD: wire ConsistStats length, TrainData callbacks, guard-click parking
└── cab_display/
    ├── telemetry.py                  # MOD: TrainData + virtual-stop fields on CabTelemetry & CabActions
    ├── train_data_panel.py           # NEW: ETCSDataEntryView (Frame) & open_train_data_dialog (Toplevel)
    ├── etcs_dmi.py                   # MOD: Area F DATA soft-key, in-place D+G swap, virtual-stop indication
    └── e233_tims.py                  # MOD: compact Train Data button & platform-entry progress display
```

### Data Flow
```text
Consist Builder OCR (goa4_vision.detect_consist_stats)
        │  length_m, coaches (if not locked)
        ▼
  BRMonitorApp (active TrainData + last OCR snapshot) ◄── ETCSDataEntryView (Keypad / Formation Builder / YES)
        │
        ├──► AppSettings (profiles/settings.json persistence)
        ├──► ATOController.params (train_length_m, plat_clear_margin_m)
        │         └──► virt_stop_m → braking_envelope_mps() → smooth deceleration & standstill hold
        └──► CabTelemetry (train_length_m, train_coaches, plat_dist_m, virt_stop_m, virt_stop_active)
                  └──► ETCSDMIPanel / E233TIMSPanel
```

---

## 3. Section 1 — `train_data.py` & Passive Consist Stats OCR

### 3.1 `TrainData` Model
```python
TrainDataSource = Literal["none", "consist_ocr", "preset", "manual"]

@dataclass(frozen=True)
class TrainData:
    length_m: Optional[int] = None      # Valid range 15..600 m; None = unknown
    coaches: Optional[int] = None       # Valid range 1..24; None = unknown
    source: TrainDataSource = "none"
    preset_label: str = ""              # e.g. "Class 80X 5c ×2", "Class 43 ×2 + Mk3 ×8", "Consist OCR"
    validated: bool = False             # True once OCR-applied or driver-confirmed via YES
    locked: bool = False                # True prevents passive OCR from overwriting manual/preset entry
```
- Helper `clamp_train_length(val) -> Optional[int]` enforces `15 <= length_m <= 600` (returning `None` for invalid/empty input).
- Helper `clamp_coaches(val) -> Optional[int]` enforces `1 <= coaches <= 24`.

### 3.2 Unified British Railway Rolling-Stock Catalog & Formation Builder
Both EMUs/DMUs and loco-hauled trains are modeled uniformly as composable `StockUnit` items so players can stack arbitrary consists (e.g. `350 4-car × 2`, `158 2-car + 158 3-car`, `80X 5-car × 2`, `Class 43 × 2 + Mk3 × 8`, or light engine `Class 43 × 1`):

```python
@dataclass(frozen=True)
class StockUnit:
    id: str
    label: str
    category: Literal["emu", "dmu", "loco", "coach"]
    coaches: int
    length_m: float
    profile_ids: tuple[str, ...] = ()   # Matches profiles/trains.json TrainProfile.id for quick-pick filtering
```

Initial BR rolling-stock catalog (real UK over-buffers dimensions matching British Railway Consist Stats):

| Unit ID | Label | Category | Coaches | Length (m) | Matching `profile_ids` |
|---|---|---|---:|---:|---|
| `80x_5` | Class 80X (5-car) | `emu` | 5 | 130.0 | `class_800` |
| `80x_9` | Class 80X (9-car) | `emu` | 9 | 234.0 | `class_800` |
| `180_5` | Class 180 (5-car) | `dmu` | 5 | 116.5 | `class_800` |
| `142_2` | Class 142 (2-car) | `dmu` | 2 | 30.2 | `class_153` |
| `150_2` | Class 150 (2-car) | `dmu` | 2 | 39.8 | `class_153` |
| `153_1` | Class 153 (1-car) | `dmu` | 1 | 23.2 | `class_153` |
| `158_2` | Class 158 (2-car) | `dmu` | 2 | 45.1 | `class_153`, `class_170` |
| `158_3` | Class 158 (3-car) | `dmu` | 3 | 67.7 | `class_153`, `class_170` |
| `170_2` | Class 170/171 (2-car) | `dmu` | 2 | 47.2 | `class_170` |
| `170_3` | Class 170/171 (3-car) | `dmu` | 3 | 70.8 | `class_170` |
| `220_4` | Class 220 (4-car) | `dmu` | 4 | 93.3 | `class_221` |
| `221_5` | Class 221 (5-car) | `dmu` | 5 | 118.7 | `class_221` |
| `230_2` | Class 230 (2-car) | `emu` | 2 | 37.3 | `class_230` |
| `230_3` | Class 230 (3-car) | `emu` | 3 | 55.7 | `class_230` |
| `231_4` | Class 231/755/756 (4-car) | `emu` | 4 | 80.7 | `class_231` |
| `755_3` | Class 755/756 (3-car) | `emu` | 3 | 65.0 | `class_231` |
| `745_12` | Class 745 (12-car) | `emu` | 12 | 236.6 | `class_231` |
| `321_4` | Class 321 (4-car) | `emu` | 4 | 80.1 | `class_321` |
| `350_4` | Class 350 (4-car) | `emu` | 4 | 81.4 | `class_350` |
| `387_4` | Class 377/387 (4-car) | `emu` | 4 | 81.6 | `class_387_377` |
| `377_3` | Class 377 (3-car) | `emu` | 3 | 61.2 | `class_387_377` |
| `43_loco` | Class 43 Power Car | `loco` | 1 | 17.8 | `class_43` |
| `90_loco` | Class 90 Loco | `loco` | 1 | 18.8 | `class_90` |
| `mk3` | Mk3 Coach | `coach` | 1 | 23.0 | `class_43`, `class_90` |
| `mk4` | Mk4 Coach | `coach` | 1 | 23.0 | `class_90` |
| `dvt` | Mk3/Mk4 DVT | `coach` | 1 | 19.0 | `class_90` |

- Pure helper `compute_formation(items: Sequence[tuple[str, int]]) -> tuple[int, int, str]` returns `(rounded_length_m, total_coaches, label)` for any list of `(unit_id, count)` pairs (ignoring zero/negative counts).
- Pure helper `quick_presets_for_profile(profile_id: str) -> tuple[FormationPreset, ...]` returns 2–4 common formations for the active `TrainProfile` (e.g. for `class_800`: `80X 5c`, `80X 9c`, `80X 5+5`, `180 5c`; for `class_43`: `43 ×2 + 5 Mk3`, `43 ×2 + 8 Mk3`, `43 ×2 + 9 Mk3`; for `class_350`: `350 4c`, `350 4+4`, `350 4+4+4`).

### 3.3 Passive Consist Stats OCR Wiring
- In `goa4_vision.py`:
  - `ConsistStats` already stores `length_m: int` and `coaches: int` and remains strictly typed for backwards compatibility.
  - Add a lightweight `ConsistLength(length_m: int, coaches: Optional[int])` dataclass and `parse_consist_length_text(text: str) -> Optional[ConsistLength]` helper so that if `parse_consist_stats_text()` rejects a frame due to transient `accel`/`brake` OCR flicker, `GoA4Controller` can still surface the detected `length_m` (and `coaches` when present) cleanly.
- In `ui.py`:
  - `_apply_consist_stats(stats)` always caches `self._last_ocr_train_data = TrainData(length_m=stats.length_m, coaches=stats.coaches, source="consist_ocr", preset_label="Consist OCR", validated=True, locked=False)`.
  - If `not self.train_data.locked`, automatically apply `_last_ocr_train_data` to `self.train_data`, push `train_length_m` to `ATOController`, persist to `AppSettings`, and log the detected length (`長度 {stats.length_m} m、{stats.coaches} 節`).
  - If `self.train_data.locked`, keep the driver's manual entry active and expose the detected OCR reading on the ETCS panel's `USE OCR ({length_m}m)` button.

---

## 4. Section 2 — ATO Virtual Platform-Stop Braking Curve

### 4.1 Parameters & State
- Add to `ATOParams` (`src/brautodrive/ato.py`):
  - `train_length_m: Optional[float] = None` (live-updated from `TrainData.length_m` when `validated` is True)
  - `plat_clear_margin_m: float = 5.0` (persisted in `AppSettings`, editable in Settings under `進站與微調`, clamped `0.0–30.0 m`)
- Add to `ATODecision`:
  - `plat_dist_m: float = 0.0`
  - `virt_stop_m: Optional[float] = None`

### 4.2 Braking Curve Logic (`ATOController.step`)
When `at_plat` is `True` and `stop_dist_m is None`:
1. Continue integrating distance traveled past platform start:
   ```python
   if self._plat_entered_t is None:
       self._plat_entered_t = now_t
       self._plat_dist_m = 0.0
   else:
       self._plat_dist_m += v_mps * dt
   ```
2. **Case A — Known `train_length_m` (`p.train_length_m is not None and p.train_length_m > 0`):**
   - Compute target entry distance and virtual remaining distance:
     ```python
     target_entry_m = float(p.train_length_m) + max(0.0, float(p.plat_clear_margin_m))
     virt_stop_m = max(0.0, target_entry_m - self._plat_dist_m)
     ```
   - Cap in-platform speed at `p.plat_in_start_mph` (default `20.0 mph`).
   - Compute a virtual braking envelope using the existing physics curve:
     ```python
     v_virt_mps = braking_envelope_mps(
         virt_stop_m,
         a_decel=eff_service,
         margin_m=p.stop_mark_margin_m,
         t_delay=p.t_delay,
     )
     ```
   - Combine `v_virt_mps` into `v_env_mps` (`min(v_env_mps, v_virt_mps)` if a signal envelope is already active, else `v_virt_mps`) so the existing deceleration controller, `on_brake_curve` detection, and braking-curve PID/feedforward track it smoothly all the way to `0 mph`.
   - **Standstill & anti-surge rules:**
     - Once `virt_stop_m <= 1.5` and `now_speed_mph <= 1.0`, or `virt_stop_m <= 0.5`: engage standstill hold (same path as stop-mark arrival) so the train stops cleanly and waits for doors.
     - Once `virt_stop_m <= 30.0`: set `eff_no_accel = True` if `v_mps >= v_virt_mps - 0.5` (prevents late throttle surges while still allowing gentle creep if the train entered the platform very slowly far from the stop point).
3. **Case B — Unknown `train_length_m` (`None`):**
   - Preserve the existing time/distance decay creep (`plat_in_start_mph → plat_creep_min_mph`) unchanged.
4. **Real Stop Mark Precedence:**
   - Whenever `stop_dist_m is not None` (a real stop mark or buffer stop is detected), immediately clear `virt_stop_m = None`, reset `_plat_entered_t` / `_plat_dist_m`, and let the real stop-mark braking curve control the stop.

### 4.3 Edge Cases
- **Very short train (`15–30 m`, e.g. Class 153):** Entering at `20 mph` (`8.94 m/s`) needs ~`35–40 m` at `1.0 m/s²` to stop, so `v_virt_mps` will immediately command smooth full-service braking on platform entry and halt with minimal overshoot.
- **Train length changed mid-platform:** `virt_stop_m` recalculates immediately from the new `train_length_m` and current `_plat_dist_m`.
- **Station departure (`at_plat` becomes `False`):** `_plat_entered_t` and `_plat_dist_m` reset to `None` / `0.0` as before.

---

## 5. Section 3 — ETCS Train Data Entry Panel & Cab Display Integration

### 5.1 Telemetry & Action Wiring
- **`CabTelemetry` additions (`cab_display/telemetry.py`):**
  - `train_length_m: Optional[int] = None`
  - `train_coaches: Optional[int] = None`
  - `train_data_source: str = "none"`
  - `train_data_label: str = ""`
  - `train_data_validated: bool = False`
  - `train_data_locked: bool = False`
  - `ocr_length_m: Optional[int] = None`
  - `ocr_coaches: Optional[int] = None`
  - `plat_dist_m: float = 0.0`
  - `virt_stop_m: Optional[float] = None`
  - `train_profile_id: str = "class_800"`
- **`CabActions` additions:**
  - `apply_train_data: Callable[[TrainData], None]`
  - `open_train_data: Callable[[], None]` (used by E233 TIMS / Classic UI to open the popup; ETCS DMI handles in-place toggle natively)

### 5.2 `ETCSDataEntryView` (`src/brautodrive/cab_display/train_data_panel.py`)
Styled with official `ERA_ERTMS_015560` colors (`ETCS_DARK_BLUE #031122`, `ETCS_SHADOW #081839`, `ETCS_GREY #c3c3c3`, `ETCS_WHITE #ffffff`, `ETCS_YELLOW #dfdf00`, `ETCS_ORANGE #ea9100`):

1. **Header & Active Fields:**
   - Title bar: `TRAIN DATA ENTRY` + source pill (`OCR` / `PRESET` / `MANUAL` / `UNSET`) + `LOCK` toggle + `✕` close button.
   - Two clickable value rows (ERA data-entry style — active field highlighted in white on dark blue):
     - `LENGTH (m)` — e.g. `130 m`
     - `COACHES` — e.g. `5`
   - If `ocr_length_m` is available, shows a one-tap **`USE OCR (130m / 5c)`** button.
2. **Mode Tabs (`KEYPAD` | `CONSIST`):**
   - **`KEYPAD` tab:** 3×4 ETCS numeric keypad (`1–9`, `CLR`, `0`, `DEL`) plus `-10`, `-5`, `+5`, `+10` quick-adjust buttons acting on whichever field (`LENGTH` or `COACHES`) is currently focused.
   - **`CONSIST` tab (Unified Formation Builder):**
     - **Quick Presets row:** 1-tap chips for the active `train_profile_id` (e.g., `80X 5c`, `80X 9c`, `80X 5+5`).
     - **Unit selector + `+ ADD`:** Dropdown/filterable selector covering all EMU, DMU, Loco, and Coach entries from `train_data.py`.
     - **Active Formation list:** Compact list of stacked units with `−`, `×N`, `+`, and `CLR`, live-updating draft `LENGTH (m)` and `COACHES`.
3. **Validation Footer:**
   - **`YES — VALIDATE`** button: framed in `ETCS_YELLOW` when draft edits differ from active validated data; commits `TrainData(..., validated=True, locked=(source != "consist_ocr"))` via `on_confirm` callback and closes the entry view.
   - **`CLEAR`** button: resets `TrainData` to unset (`length_m=None, coaches=None, source="none"`).

### 5.3 ETCS DMI, E233 TIMS & Classic UI Integration
- **ETCS DMI (`etcs_dmi.py`):**
  - Add a 7th soft-key in Area F: **`DATA\n130m`** (or **`DATA\n---m`** tinted `ETCS_ORANGE` when unset).
  - Clicking `DATA` toggles `ETCSDataEntryView` in-place over `mid_col` (Areas D + G), keeping Area A (distance bar), Area B (live speedometer), Area C (indicators), and Area E (messages) fully visible and live.
  - When `virt_stop_m is not None` during a no-stop-mark platform entry:
    - Area A displays the virtual target distance (`virt_stop_m` rounded to 10 m) with `EST` in Area A4.
    - Area B CSG uses `v_env_mph` so the yellow/white braking curve hook and target arc animate live during the virtual stop.
    - Area D header shows `PLAT {plat_dist_m:.0f}/{train_length_m}m (EST)`.
- **E233 TIMS (`e233_tims.py`) & Classic UI (`ui.py`):**
  - Add a compact **`Train Data: 130m (5c)`** button (shows `Train Data: --` when unset) that opens `open_train_data_dialog()` hosting the same `ETCSDataEntryView` inside an ETCS-styled `tk.Toplevel`.
  - In E233 TIMS, show `PLAT {plat_dist_m:.0f}/{train_length_m}m` in the station/status readout during virtual-stop platform entry.

---

## 6. Section 4 — GoA4 Cursor Parking

### 6.1 Problem
In `goa4.py`, clicking **Start Route** (`goa4_start_btn`, `[576, 920, 1344, 1046]` at 1080p) leaves the mouse cursor at the bottom-center of the Roblox window — directly over the driving HUD signal aspect / stop-mark box once the train spawns. Similarly, clicking the guard request button can leave the cursor near the bottom HUD.

### 6.2 Fix
- Define a shared safe parking coordinate constant in `goa4.py`:
  ```python
  CURSOR_PARK_FRAC: tuple[float, float] = (0.12, 0.28)
  ```
  At 1920×1080 this maps to `(230, 302)` — upper-left open sky/cab area, clear of Roblox's top bar (`y < 60`), `remindUI` (top-center), `consist_stats` (top-right), and the entire bottom driving HUD (`y > 880`).
- Add helper `_park_cursor(pointer, frame_size) -> None` that calls `pointer.move(w * 0.12, h * 0.28, frame_size)` inside a `try/except` (best-effort; never fails a click transition).
- Call `_park_cursor()` immediately after:
  1. Successful **Start Route** click in `GoA4Controller.step()` (`RouteScreen.CONFIRM_START`).
  2. Successful guard request click in `ui.py`.

---

## 7. Settings Persistence (`settings.py`)

Add optional fields to `AppSettings` (serialized in `profiles/settings.json` with safe defaults for existing configs):
- `plat_clear_margin_m: float = 5.0` (exposed in Settings UI under `進站與微調`, range `0.0–30.0 m`)
- `train_length_m: Optional[int] = None`
- `train_coaches: Optional[int] = None`
- `train_data_source: str = "none"`
- `train_data_label: str = ""`
- `train_data_locked: bool = False`

---

## 8. Testing & Verification Plan

1. **`tests/test_train_data.py` (new):**
   - `TrainData` validation & clamping (`15–600 m`, `1–24` coaches).
   - Unified formation math for EMUs (`80X 5c`, `80X 5+5`, `350 4+4`, `158 2c+3c`), DMUs (`153 ×3`), and loco-hauled consists (`Class 43 ×2 + 8 Mk3`, `Class 43 ×1`, `Class 90 + 6 Mk4 + DVT`).
   - Quick-preset lookup per `TrainProfile.id`.
   - `AppSettings` round-trip persistence for `TrainData` fields and `plat_clear_margin_m`.
2. **`tests/test_ato_and_input.py` (extend):**
   - Virtual platform-stop braking curve: when `at_plat=True`, `stop_dist_m=None`, and `train_length_m=130.0`, ATO produces a finite decreasing `v_env_mph` as `_plat_dist_m` advances and enters standstill hold at `130 + plat_clear_margin_m`.
   - Immediate yield to real `stop_dist_m` when a stop mark appears mid-platform.
   - Fallback to existing creep decay when `train_length_m is None`.
3. **`tests/test_cab_display.py` (extend):**
   - Area F `DATA` soft-key toggles in-place `ETCSDataEntryView` over Areas D + G and restores Planning Area on close.
   - Keypad entry, unified consist builder stacking, `USE OCR` restore, and `YES — VALIDATE` callback invocation.
   - Area A/B virtual-stop telemetry rendering (`virt_stop_m`, `EST` indicator).
4. **`tests/test_goa4.py` (extend):**
   - Verify `pointer.move(w * 0.12, h * 0.28, frame_size)` is invoked immediately after clicking **Start Route**, keeping the cursor out of the bottom HUD region.
   - Verify `parse_consist_stats_text()` / length extraction handles complete and partial Consist Stats OCR text safely.
