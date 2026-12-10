# BRautodrive Cab Display (ETCS DMI & E233 TIMS), Pop-Out HUD, Transparency & GoA2 ATO Start Design Spec

**Date:** 2026-12-11  
**Status:** Draft for User Review  
**Reference Mockup:** `cab_display_mockup.html` (interactive visual reference)  
**Target Stack:** Pure Python + Tkinter (`tk.Canvas`) + `Pillow` (zero new required dependencies)

---

## 1. Overview & Goals

Add two authentic railway cab instrument displays — **ETCS DMI (`ERA_ERTMS_015560`)** and **JR East E233 Glass Cockpit + TIMS (JRETS / E233-3000)** — alongside the existing **Classic** UI in BRautodrive.

Key capabilities:
1. **In-window mode switching:** Switch seamlessly between `Classic`, `ETCS DMI`, and `E233 TIMS` inside the main `BRMonitorApp` window.
2. **Standalone Pop-Out Cab HUD:** Pop out the active cab display (`ETCS DMI` or `E233 TIMS`) into a standalone `tk.Toplevel` window containing all primary driving controls so the user can minimize the main window or place the cab display on a second monitor / over the game.
3. **Window Transparency:** Adjustable opacity (`35%–100%`) via native Tk `-alpha` on both the main window and pop-out HUD, plus always-on-top pinning and optional frameless HUD mode.
4. **GoA2 vs. GoA3 Operation & Dual `ATO START`:** Support **GoA2 (Semi-Automatic Train Operation / STO)** where **doors are operated manually by the driver** (automatic door open/close key presses are disabled, while OCR still tracks door state) and ATO holds the train at platforms until the driver closes the doors and confirms departure via either illuminated `ATO START` UI button (single click) or a global 2-key keyboard chord (**`LAlt + RAlt`** by default). Preserve **GoA3** automatic door operation and automatic departure, and structure the mode enum cleanly for future **GoA4** (auto route selection and turnaround).

---

## 2. Architecture & Module Boundaries

To avoid expanding `src/brautodrive/ui.py` (currently ~2,000 lines), all cab display logic lives in a dedicated subpackage `src/brautodrive/cab_display/`:

```text
src/brautodrive/cab_display/
├── __init__.py          # Public exports
├── telemetry.py         # CabTelemetry dataclass, GoAMode enum, CSG & E233 math helpers
├── goa.py               # GoADepartureController (GoA2 hold / ready / release state machine)
├── hotkey.py            # Global chord listener (default: LAlt + RAlt) with Win32/evdev/Tk fallback
├── etcs_dmi.py          # ETCSDMIPanel(tk.Frame) — ERA_ERTMS_015560 Zones A–G + Area F soft-keys
├── e233_tims.py         # E233TIMSPanel(tk.Frame) — E233 Monitor 1 (計器) + Monitor 2 (TIMS)
└── popout.py            # CabDisplayWindow(tk.Toplevel) — standalone pop-out HUD with alpha/topmost/dock
```

### Interface Contract
- **`BRMonitorApp`** remains the single source of truth for OCR, ATO control, key sending, and profile/settings persistence.
- On each UI refresh tick (throttled to ~10 Hz for canvas redraws when values change), `BRMonitorApp` builds an immutable **`CabTelemetry`** snapshot and pushes `panel.update_telemetry(tel)` to the active embedded panel and/or open pop-out window.
- Every cab panel receives a **`CabActions`** callback bundle:
  - `toggle_auto_drive()`
  - `toggle_monitoring()`
  - `toggle_throttle_mode()`
  - `test_door_aws()`
  - `open_settings()`
  - `cycle_display_mode()` / `set_display_mode(mode)`
  - `toggle_popout()`
  - `set_goa_mode(mode)`
  - `set_alpha(alpha)`
  - `trigger_ato_start()`

This guarantees embedded and pop-out views share 100% identical state and controls with zero duplicated business logic.

---

## 3. Data Model (`telemetry.py`)

### `GoAMode`
```python
class GoAMode(str, Enum):
    GOA2 = "GoA2"  # Semi-automatic (STO): driver operates doors manually & presses ATO START to depart
    GOA3 = "GoA3"  # Driverless (DTO): automatic door open/close & automatic departure (existing behavior)
    # GOA4 = "GoA4"  # Reserved for future unattended auto-route & turnaround
```

### `CabTelemetry` (frozen dataclass)
| Field | Type | Source in `BRMonitorApp` |
|---|---|---|
| `now_speed_mph` | `Optional[float]` | `prev_spd` |
| `civil_limit_mph` | `Optional[int]` | `last_white_lim` / active speed limit |
| `yellow_limit_mph` | `Optional[int]` | `last_yel_lim` |
| `sig_cap_mph` | `Optional[int]` | `_live_flags["sig_cap"]` |
| `v_ref_mph` | `Optional[float]` | `adv_ctrl.last_decision.v_ref_mph` |
| `v_env_mph` | `Optional[float]` | `adv_ctrl.last_decision.v_env_mph` |
| `a_hat_mps2` | `float` | `adv_ctrl.last_decision.a_hat` |
| `a_cmd_mps2` | `float` | `adv_ctrl.last_decision.a_cmd` |
| `regime` | `str` | `adv_ctrl.last_decision.regime` (`tract`/`cruise`/`coast`/`brake`/`flare`/`hold`/`creep`) |
| `handle_pos` | `float` | `adv_ctrl.actual_handle` or `last_decision.handle` (`-1.0..+1.0`) |
| `handle_label` | `str` | `adv_ctrl.format_handle()` (e.g. `P2`, `N`, `B4`, `EB`) |
| `signal_aspect` | `str` | `"RED"`, `"Y"`, `"YY"`, `"GREEN"`, `"UNKNOWN"` |
| `target_dist_m` | `Optional[float]` | Nearest of `stop_dist_m`, `red_dist_m`, or `arr_mi * 1609.344` |
| `arr_mi` | `Optional[float]` | `_live_flags["arr_mi"]` |
| `at_plat` | `bool` | `_live_flags["at_plat"]` |
| `stop_mark` | `bool` | `_live_flags["stop_mark"]` |
| `is_pass_station` | `bool` | `_is_pass_station` |
| `doors_closed` | `bool` | `not doors_open` |
| `door_state` | `str` | `"closed"` / `"open_ready"` / `"open"` / `"close_ready"` / `"bell"` |
| `aws_trig` | `bool` | `aws_trig` |
| `monitoring` | `bool` | `monitoring` |
| `auto_drive` | `bool` | `auto_drive` |
| `auto_limit` | `bool` | `auto_limit` |
| `throttle_mode` | `str` | `"arcade"` / `"advanced"` |
| `goa_mode` | `GoAMode` | `app_settings.goa_mode` |
| `ready_to_depart` | `bool` | `goa_ctrl.ready_to_depart` |
| `depart_hm` | `str` | `target_v` (e.g. `"14:25"` or `"--:--"`) |
| `current_hms` | `str` | `curr_v` (e.g. `"14:24:18"`) |
| `train_name` | `str` | `train_profile.name` |
| `power_notches` | `int` | `train_profile.power_notches` |
| `brake_notches` | `int` | `train_profile.brake_notches` |
| `recent_logs` | `tuple[str, ...]` | Last 3 formatted entries from `_status_log` |

### Pure Helper Functions (Unit-Tested)
- `etcs_supervision_state(tel) -> Literal["normal", "indication", "warning", "overspeed", "intervention"]`
  - Returns hub/needle/A1 color strictly matching ERA RGB values (`#c3c3c3`, `#dfdf00`, `#ea9100`, `#bf0002`).
- `log_distance_ratio(dist_m: Optional[float], max_m: float) -> float`
  - Logarithmic bar mapping (`0..max_m` -> `0.0..1.0`, `0` when `dist_m <= 0` or `None`).
- `e233_bc_kpa(handle_pos: float, brake_notches: int) -> int`
  - Maps normalized brake handle (`0..-1.0`) to realistic `0..450 kPa` service brake cylinder pressure (and `520+ kPa` on EB / red intervention) for the vertical `BC kPa` bar and `BC < 200 kPa` standstill warning.

---

## 4. Visual Specifications (Tkinter + Pillow)

Both displays use **2× Pillow supersampling (`PIL.Image` + `ImageDraw` + `ImageTk.PhotoImage`)** for static circular dial rings/ticks (cached per canvas size, redrawn only on resize) and native `tk.Canvas` primitives for fast, zero-flicker 10 Hz dynamic needles, arcs, bars, and text.

### 4.1 ETCS DMI (`etcs_dmi.py` — `ERA_ERTMS_015560`)
- **Palette:** Dark Blue `#031122`, Shadow `#081839`, Border `#000000`, Grey `#c3c3c3`, Medium Grey `#969696`, Dark Grey `#555555`, White `#ffffff`, Yellow `#dfdf00`, Orange `#ea9100`, Red `#bf0002`, PASP Light Blue `#294a6b`, PASP Dark Blue `#1a3352`.
- **Flat sharp-cornered grid (640×480 proportional ratio):**
  - **Area A (left):** `A1` supervision warning square, `A2` digital target distance (m), `A3` logarithmic vertical bar (`0–1000 m`), `A4` target/release speed.
  - **Area B (center-left):** Circular Speed Gauge (`0–125 mph`, `-144°` to `+144°`), outer permitted/target speed rings, iconic **inward permitted-speed hook**, cyan ATO `v_ref` marker triangle, speed needle with **filled supervision-colored central hub** (black digits, or white digits on red intervention), `B6` civil limit, `B7` mode (`FS`/`SB`), and `ATO · GoA2/GoA3` tag.
  - **Area C (mid-left):** 7 flat supervision cells (`L2`, `ATO`, `AWS` blinking on alert, `DOOR`, `PLAT`, `STOP`, active notch).
  - **Area D (center-right — Planning Area):** Vertical logarithmic `0–2000 m` scale, live Signal / Stop Mark / Red EOA marker moving along the track, **PASP** stepped speed profile, and **Dual `ATO START L` / `ATO START R`** departure confirmation bar at the bottom of D.
  - **Area E (bottom-left):** `E1` monitoring status dot + 3-line timestamped message box (`E2–E4`).
  - **Area G (bottom-right):** Depart time, UK clock, live acceleration (`m/s²`), handle notch, and ATO regime.
  - **Area F (far-right vertical soft-key column):** 6 flat beveled touch buttons (`ATO`, `MON`, `ADV`, `AWS/DOOR`, `SET`, `DMI/TIMS`).

### 4.2 E233 Glass Cockpit + TIMS (`e233_tims.py` — JRETS / E233-3000)
- **Palette:** Matte charcoal-grey `#2b2f34` screen panels, `#22262b` recessed sub-boxes, `#4e545b` light-grey TIMS route card, `#141619` outer bezel, matte silver-grey beveled TIMS buttons (`#6e747c` / `#50565e`).
- **Left Monitor (`計器モニタ`):**
  - Top-left: `戸閉`, `ATO`, `定速` (cruise lamp) + two mini half-moon dials (`m/s²` acceleration & handle notch).
  - Top-right: 7 vertical-text security lamp columns (`ＡＴＯ`, `パタ接近`, `ブレ動作`, `ブレ開放`, `定位置`, `停目`, `ＡＷＳ`).
  - Bottom-left: `非常`, `抑速`, active notch badge (`P1–P4 / N / B1–B7`), vertical **`BC kPa` (0–800)** bar with dashed `200 kPa` line + `BC<200!` warning, and vertical **`MR kPa` (700–1000)** bar with red marker.
  - Bottom-right: Clean flat matte speedometer (`0–125 mph`, `-135°` to `+110°`), outer D-ATC green/amber arc, cyan `v_ref` triangle, crisp white needle, bold italic digital speed tucked into the open bottom-right dial gap, and `LIM / REF` readout.
- **Right Monitor (`TIMS 運転画面`):**
  - Top black status strip (`current_hms`, `now_speed`, `target_dist`, cyan `ATO GoA2/GoA3` pill).
  - Train header (`train_name`, signal aspect, `depart_hm`).
  - Light-grey route/station progress card with horizontal green progress bar + moving train dot + 1-line status log.
  - Car-by-car `ドア` (`閉`/`開`) row + white 8-car consist silhouette with forward arrow (`▶`) + `主回` (`Unit_Car`) motor unit strip (green under traction, cyan under regen braking, dark under coast/hold).
  - **GoA2 Dual `ATO START L` / `ATO START R`** beveled illuminated pushbuttons (pulses green when `ready_to_depart`).
  - Bottom 6-key matte grey beveled TIMS function strip (`自動駕駛`, `偵測中`, `進階油門`, `AWS/關門`, `參數設定`, `切換ETCS`).

---

## 5. Pop-Out HUD & Transparency (`popout.py`)

- `CabDisplayWindow(tk.Toplevel)` hosts either `ETCSDMIPanel` or `E233TIMSPanel`.
- **Top compact HUD bar** (can stay thin or hide in borderless mode via double-click / toggle):
  - Mode toggle (`ETCS DMI` / `E233 TIMS`)
  - GoA selector (`GoA2` / `GoA3`)
  - Opacity slider (`35%–100%` -> `win.attributes("-alpha", val)`)
  - Always-on-Top (`PIN`) toggle
  - Borderless (`overrideredirect`) toggle + drag-to-move binding on the header/bezel
  - `Dock` button (closes pop-out and restores embedded display in main window)
- Because `ETCSDMIPanel` and `E233TIMSPanel` both include the primary action buttons (Auto Drive, Pause Monitoring, Throttle Mode, AWS/Door Test, Settings, Mode Switch, Dual `ATO START`), the user can minimize the main window completely while driving.
- **Main window transparency:** The main window also honors `window_alpha` via an opacity control in its top/bottom bar.

---

## 6. GoA2 Departure State Machine (`goa.py`) & Global Hotkey (`hotkey.py`)

### `GoADepartureController`
Tracks station departure authorization cleanly without tangling `ui.py`:

1. **In `GoA3`:** `is_holding_departure()` is always `False`, `ready_to_depart` is always `False`, and `auto_doors_enabled` is `True`. Existing automatic door open/close and automatic departure behavior is 100% unchanged.
2. **In `GoA2`:**
   - **Manual Doors (`auto_doors_enabled = False`):** Automatic `T` key presses for opening doors, closing doors, and signal-bell door-close triggers are **disabled**. OCR still reads `remindUI` so the cab display accurately shows `Open Doors` / `Doors Open` / `Close Doors` / `Doors Closed` status and knows when the driver has closed the doors. (AWS acknowledgement `Q` remains active.)
   - **Arm Hold:** When `auto_drive` is enabled and the train comes to a standstill (`speed <= 0.5 mph`) at a platform (`at_plat` or `doors_open` or `open_doors_ready` or `close_doors_ready` or `signal_bell_ready`), set `departure_hold = True`.
   - **Ready to Depart (`ready_to_depart = True`):** While `departure_hold` is `True`, `auto_drive` is `True`, `doors_closed` is `True` (and not `open_doors_ready`/`doors_open`), and no red signal is blocking (`not has_red and not red_hold`):
     - `ready_to_depart` becomes `True`.
     - Both `ATO START L` and `ATO START R` buttons illuminate/pulse green.
     - ATO remains in `force_stop = True` (`hold` regime) until confirmed.
   - **Confirm Departure (`confirm_departure()`):**
     - Triggered by **single click** on either `ATO START L` or `ATO START R` (in embedded or pop-out window), **OR** by pressing the global keyboard chord (**`LAlt + RAlt`** by default).
     - Clears `departure_hold = False`, `ready_to_depart = False`, logs `"GoA2 ATO START 已確認，解除停車保持並出發"`, and allows ATO to immediately accelerate away (releasing `door_closed_fast_start` / normal traction).
   - **Reset:** Turning off `auto_drive`, switching to `GoA3`, or departing past `speed >= 3.0 mph` clears any stale hold state.

### Global Chord Hotkey (`hotkey.py`)
- Default chord: **`LAlt+RAlt`** (stored in `AppSettings.ato_start_hotkey`, configurable in Settings as a `+`-separated key list, e.g. `LAlt+RAlt`, `LCtrl+RCtrl`, `Space`).
- **Backend selection:**
  - **Windows (`win32`):** Polls `ctypes.windll.user32.GetAsyncKeyState` at 50 ms in a daemon thread (distinguishes `VK_LMENU` `0xA4` vs `VK_RMENU` `0xA5`, works globally while Roblox has focus, zero extra packages).
  - **Linux (`linux`):** Reads keyboard `evdev` devices if accessible (tracking `KEY_LEFTALT` + `KEY_RIGHTALT`), silently falling back to Tk focus bindings if `/dev/input` lacks read permission.
  - **Tkinter fallback (always active):** Tracks `<KeyPress>` / `<KeyRelease>` keysyms (`Alt_L`, `Alt_R`, etc.) on both main and pop-out windows.
- **Edge-triggered:** Fires `on_trigger()` once when all keys in the chord are simultaneously down; must release at least one key before firing again.

---

## 7. Settings Persistence (`settings.py`)

Add 4 persistent fields to `AppSettings` (saved in `profiles/settings.json`):
- `display_mode: str = "classic"` — `"classic" | "etcs" | "e233"`
- `window_alpha: float = 0.95` — clamped to `[0.35, 1.0]`
- `goa_mode: str = "GoA3"` — `"GoA2" | "GoA3"` (defaults to `"GoA3"` so existing users' behavior doesn't unexpectedly pause at stations until they switch to `GoA2`)
- `ato_start_hotkey: str = "LAlt+RAlt"` — chord string parsed by `parse_hotkey_chord()`

Update `AppSettings.from_dict()` and `to_dict()` to handle both numeric (`SETTING_SPECS`) and string/enum fields cleanly without breaking existing numeric validation or `tests/test_settings.py`. Add a `"display"` tab (`顯示與 GoA (Display/GoA)`) to the Settings dialog for editing `display_mode`, `window_alpha`, `goa_mode`, and `ato_start_hotkey`.

---

## 8. Error Handling & Edge Cases

- **Missing/None OCR telemetry:** All gauges handle `None` speed/limit/distance gracefully (`--` text, needle parked at `0`, empty target bar, no crashes).
- **Platform alpha support:** Wrap `attributes("-alpha", val)` in `try/except tk.TclError` in case a minimal Linux window manager without a compositor rejects window transparency.
- **Pop-out window closed via OS `[X]`:** Gracefully nulls `_popout_win` reference and restores embedded mode without raising `TclError` on background loop callbacks.
- **Thread safety:** Background `_loop` thread never touches Tk widgets directly; it builds an immutable `CabTelemetry` snapshot and dispatches updates via `root.after(0, ...)`.
- **Pulse animation timer:** Uses a single lightweight `root.after(500, ...)` toggle only while `ready_to_depart` or `aws_trig` is active.

---

## 9. Testing Strategy (`tests/test_cab_display.py`)

Pure-Python unit tests (headless, no display server required):
1. **Telemetry & Math:** `etcs_supervision_state` transitions (`normal`, `indication`, `warning`, `overspeed`, `intervention`), `log_distance_ratio` edge cases (`None`, `0`, `100`, `1000`, `5000`), `e233_bc_kpa` mapping and `BC < 200` standstill warning logic.
2. **GoA2 State Machine:** `auto_doors_enabled` is `False` in `GoA2` and `True` in `GoA3`; holding at platform when `GoA2` + doors closed + green signal -> `ready_to_depart == True`; single `confirm_departure()` releases hold; red signal suppresses `ready_to_depart`; `GoA3` never holds departure; toggling `auto_drive` resets state.
3. **Hotkey Chord Parser & Edge-Trigger:** `parse_hotkey_chord("LAlt+RAlt")`, simultaneous key-down fires once, holding does not re-fire, releasing one key and pressing again re-fires.
4. **Settings Round-Trip:** `AppSettings` serialization/deserialization of `display_mode`, `window_alpha` clamping, `goa_mode`, and `ato_start_hotkey`, plus backwards compatibility with existing `profiles/settings.json` files lacking the new keys.
5. **Existing Test Suite:** All existing tests (`pytest`) continue to pass.
