# BRautodrive

[English](README.md) | [繁體中文](README.zh-TW.md)

A cross-platform **Automatic Train Operation (ATO)** assistant and cab display HUD for **British Railway** (Roblox). Built with Python, Tkinter, in-process Tesseract OCR, native window/screen capture, and OS-level keyboard, mouse, and virtual gamepad simulation.

## Features

### Physics-Based ATO & Throttle Control
- **Arcade Mode**: Step-based `W` / `S` speed control in 5 mph increments.
- **Advanced Mode**: Closed-loop longitudinal physics ATO controller in SI units with Davis running-resistance feedforward, ATP/SSEM speed buffers, OCR/actuator lag compensation, jerk-limited S-curve braking with cubic flare-out for station/red-signal stops, anti-windup PID speed tracking, and Pontryagin coasting hysteresis.
- **Combined & Two-Handle Consists**: Supports both combined-handle (`W`/`S`) and two-handle (`W`/`S` power + `A`/`D` brake) trains with independent notched or continuous (timed-hold) actuation and live HUD gauge synchronization.
- **Train Profiles & Online Learning**: Ships with 11 built-in presets in `profiles/trains.json` (Class 180/80X, 350, 231/745/755/756, 230, 90, 142/150/153, 170/171, 220/221, 321, 387/377, 43), online brake/traction curve learning, and an in-app **+ 新增列車** (Add Train) dialog.

### Grades of Automation (`GoA2` / `GoA3` / `GoA4`)
- **GoA2 (STO)**: Manual door operation; ATO holds the train at platforms until doors are closed and the driver confirms departure via `ATO START` (UI button or global chord hotkey, default `LAlt+RAlt`).
- **GoA3 (DTO)**: Automatic door opening/closing (`T`) and automatic departure based on timetable (`Depart` / `Expt.`) and boarding prompts.
- **GoA4 (UTO — End-of-Route Auto-Continuation)**: Unattended route continuation across `Route Completed`, `Choose Destination`, `Choose Pattern`, and `Confirm & Start` screens using visual card segmentation (`goa4_vision`) and cross-platform pointer automation (`win32`, `evdev`, `xdotool`).
  - Supports route selection policies (`coins_per_min`, `highest_coins`, `shortest`, `random`), service type filters (`ECS`, `Intercity`, `Semifast`, `Regional`, `Shuttle`), fuzzy-matched destination allow/exclude lists, **Spread Mode** (prefers least-visited routes), duration/stop-count bounds, automatic sidebar scrolling, and `relax` / `stop` fallback.
  - Automatically parses **Consist Stats** (top speed, acceleration, braking, length, coaches, power modes, service types) during route selection and waits for the driving HUD to become ready before resuming ATO.

### Signals, AWS, Doors & Power-Up Automation
- **HUD Telemetry & Signal Reading**: Reads current speed, civil & cautionary yellow speed limits, signal aspects (red, single yellow, double yellow, green), UK Position Light Shunt Signals (distinguished from stop boards), signal distance, stop marks (with dead-reckoning fallback on brief OCR dropouts), and `Depart` vs `Pass` station status.
- **AWS, Door & Power-Up Prompts (`remindUI`)**: Automatically acknowledges `Cancel AWS` (`Q`), tracks door/boarding states (`Open Doors`, `Close Doors`, `Door Closed`, `Signal Bell`), and handles train power-up prompts (`[O] Start Engines`, `[P] Raise Pantograph`, `[9] Enable Battery`) — holding the key until the on-screen progress bar fills.

### Cab Display Modes & Pop-Out HUD
- **Classic**: Dark-mode telemetry panel with multi-status badges and a deduplicated, color-coded status log.
- **ETCS DMI**: ERA_ERTMS_015560-style Driver Machine Interface with antialiased Circular Speed Gauge (CSG), supervision state coloring, logarithmic distance-to-target bar, and soft-keys.
- **E233 TIMS**: JR East E233-style dual-monitor glass cockpit (計器モニタ + TIMS) with estimated Brake Cylinder pressure and standstill rollback warning.
- **Pop-Out Cab HUD**: Detachable always-on-top instrument window with `35%–100%` opacity slider, pin toggle, and draggable borderless mode.

### Capture, Input, OCR & Calibration
- **Fast Concurrent In-Process OCR**: Loads `libtesseract` directly via `ctypes` with a configurable worker pool (`1–4` threads, falling back to `pytesseract`) and skips unchanged HUD crops via a per-region pixel-diff cache (`RegionOCRCache`).
- **Roblox-Only Window Capture (Windows)**: Defaults to `roblox` (`Win32WindowCapturer` via Win32 `PrintWindow` with `PW_CLIENTONLY | PW_RENDERFULLCONTENT`), capturing only `RobloxPlayerBeta.exe` / UWP Roblox even when unfocused or occluded, and pausing cleanly when minimized or closed.
- **Interactive Region Profile Editor (`--regions`)**: Visual calibration tool for any resolution or window layout with live OCR, signal, and gauge preview plus two-handle HUD X-offset support. Ships with `sober_1080p_windowed` (Linux), `win_1080p_f` (Windows 1080p), and `win_4k` (Windows 4K).
- **Live Persistent Settings**: Scrollable tabbed **參數設定** (Settings) dialog persisted to `profiles/settings.json` covering **Physics/Braking**, **Station/Platform Creep** (including EOA & stop-mark no-accel safety margins), **Cruise/PID**, **Polling Timing**, **Display/GoA/Hotkey**, **GoA4 Route Automation**, and **Capture/Input/Focus/OCR** backends — all hot-applied without restarting.

## Requirements

- **Python**: 3.10+ (with `tkinter`)
- **Tesseract OCR** (`eng` language data):
  - **Windows**: [UB-Mannheim Tesseract for Windows](https://github.com/UB-Mannheim/tesseract/wiki) installed at `C:\Program Files\Tesseract-OCR\`, placed in `.\Tesseract-OCR\`, or on `PATH`.
  - **Linux**: System `tesseract` + `libtesseract` (e.g. `tesseract-ocr` / `tesseract-data-eng`).
- **Platform-specific capture & input**:
  - **Windows 10 / 11**: Native Win32 `PrintWindow` (Roblox-only capture) and Win32 `SendInput` (hardware scan codes + `Win32WindowFocuser`) work out of the box with no extra drivers. Optional: [ViGEmBus](https://github.com/ViGEm/ViGEmBus/releases) driver for the `vigem_x360` virtual Xbox 360 controller backend; `pip install -e ".[dxgi]"` (`bettercam`) for DXGI capture. Administrator privileges may be needed if Roblox runs elevated.
  - **Linux (Wayland — e.g. Sober on KDE Plasma / KWin 6)**:
    - Screen capture: `dbus-python`, PyGObject (`gi`), GStreamer 1.0 with `pipewiresrc`, and `xdg-desktop-portal` (restore token saved to `~/.config/brautodrive/portal_restore_token`).
    - Input: `evdev` with write permission to `/dev/uinput` (e.g. user in the `input` group with a `/dev/uinput` udev rule). On KDE KWin 6, BRautodrive automatically focuses the game window via KWin D-Bus scripting during input batches and restores focus afterward.
  - **Linux (X11)**: Install optional `mss` (`pip install -e ".[x11]"`) and `xdotool`.

## Installation & Usage

1. Clone the repository:

   ```bash
   git clone https://github.com/Yin4362/BRautodrive.git
   cd BRautodrive
   ```

2. Create a virtual environment and install dependencies:

   ```bash
   python -m venv .venv
   # Windows PowerShell: .\.venv\Scripts\Activate.ps1
   # Linux/macOS:        source .venv/bin/activate
   pip install -e .
   ```

   *(Alternatively, install dependencies directly with `pip install -r requirements.txt`.)*

3. Launch the application:

   ```bash
   python main.py
   # or, if installed with `pip install -e .`:
   python -m brautodrive
   brautodrive
   ```

### Region Profile Editor

If your screen resolution or Roblox/Sober window layout differs from the bundled profiles (`sober_1080p_windowed`, `win_1080p_f`, `win_4k`), launch the interactive Region Profile Editor:

```bash
python main.py --regions
# Optional: preload a screenshot or specific profile
python main.py --regions --image screenshot.png --profile sober_1080p_windowed
```

You can also open it directly from the main window via the **編輯區域** button.

## Building a Standalone Windows Executable

PyInstaller (`--onefile --windowed`) build scripts are included and automatically bundle `profiles/`:

### Command Prompt (`build.bat`)

```bat
REM Standard build (uses system-installed Tesseract-OCR at runtime)
build.bat

REM Self-contained build (bundles Tesseract-OCR inside the .exe)
build.bat --bundle-ocr
```

### PowerShell (`build.ps1`)

```powershell
# Standard build
.\build.ps1

# Self-contained build bundling Tesseract-OCR
.\build.ps1 -BundleTesseract

# Clean previous build artifacts and bundle from a custom path
.\build.ps1 -BundleTesseract -TesseractPath "C:\Program Files\Tesseract-OCR" -Clean
```

Output binary: `dist\BRautodrive.exe`.

## Controls & Shortcuts

| Control / Shortcut | Action |
| --- | --- |
| **暫停偵測 / 繼續偵測** | Pause or resume OCR monitoring, AWS acknowledgement, power-up, and door automation |
| **自動駕駛: 開 / 關** | Toggle automatic speed/throttle control |
| **自動設定: 開 / 關** | Toggle automatic speed-limit, signal-cap, and station-approach target rules |
| **油門: 街機 / 進階** | Switch between Arcade (`W`/`S` 5 mph steps) and Advanced physics ATO mode |
| **列車 / + 新增列車** | Select active train profile or create/save a custom train profile |
| **畫面 / 編輯區域** | Select active HUD region profile or open the Region Profile Editor |
| **Classic / ETCS DMI / E233 TIMS** | Switch embedded cab display mode |
| **彈出儀表** | Open or dock the standalone pop-out Cab Display HUD (with opacity, pin, and borderless toggles) |
| **GoA2 / GoA3 / GoA4** | Switch between semi-automatic (`GoA2`), driverless (`GoA3`), and unattended route continuation (`GoA4`) |
| **參數設定** | Open the tabbed ATO physics, station, PID, timing, GoA4, display, and capture/input settings dialog |
| **測試關門/AWS** | Test key simulation (`T` × 3, then `Q` × 1) |
| **置頂: 開 / 關** | Toggle main window always-on-top |
| **全螢幕** / `F11` / `Esc` | Toggle or exit fullscreen mode |
| `LAlt+RAlt` *(configurable)* | Global `ATO START` departure confirmation hotkey in `GoA2` mode |

## Windows Capture, Unfocused Input & Virtual Gamepad

### Roblox-Only Capture (`roblox` / `win32_window`)
On Windows, `create_capturer("auto")` defaults to `Win32WindowCapturer`. It targets `RobloxPlayerBeta.exe` (or UWP Roblox under `ApplicationFrameHost.exe`) while rejecting launchers, Roblox Studio, and browser tabs containing `"Roblox"`. Because it uses Win32 `PrintWindow`, OCR keeps reading the Roblox HUD even while other windows cover Roblox, and pauses cleanly if Roblox is minimized.

### Unfocused Input Behavior on Windows
Modern `RobloxPlayerBeta.exe` builds ignore background game input while unfocused — including `WM_KEYDOWN` (`postmessage`), unfocused `SendInput`, and background `XInput` polling:
- **Recommended (`win32_sendinput`, default):** Enable `auto_focus` + `restore_focus` in **Settings → 擷取與輸入 (Capture/Input)**. `Win32WindowFocuser` briefly focuses Roblox (`AttachThreadInput` + `SetForegroundWindow` + `SwitchToThisWindow` fallback), delivers the batched input via hardware scan codes, and restores your previous window.
- **True hands-off background operation:** Run Roblox in a separate VM or sandboxed desktop (Hyper-V, VMware, Windows Sandbox) so Roblox remains the foreground window of its own desktop.
- **`postmessage` (experimental):** Sends `WM_KEYDOWN`/`WM_KEYUP` directly to Roblox's HWND without stealing focus, though Roblox `UserInputService` controls generally ignore background window messages.

### ViGEmBus Xbox 360 Virtual Controller (`vigem_x360`)
Select `vigem_x360` in **Settings → 擷取與輸入 (Capture/Input)** (or set `BRAUTODRIVE_INPUT=vigem_x360`) to emulate a wired Xbox 360 controller directly against the [Nefarius ViGEmBus](https://github.com/ViGEm/ViGEmBus/releases) kernel driver via Win32 SetupAPI + `DeviceIoControl` (no `.NET` or `vgamepad` required).

Configure British Railway's in-game **Controls** to match `BRMascon`:

| British Railway Action | Keyboard | BR Gamepad | Virtual Xbox 360 Control |
| --- | --- | --- | --- |
| Throttle Up *(Combined: Power Up / Release Brake)* | `W` | `R2` | Right Trigger (`bRightTrigger = 255`) |
| Throttle Down *(Combined: Power Down / Apply Brake)* | `S` | `R1` | Right Shoulder / RB (`0x0200`) |
| Apply Brake *(Two-handle)* | `A` | `L2` | Left Trigger (`bLeftTrigger = 255`) |
| Release Brake *(Two-handle)* | `D` | `L1` | Left Shoulder / LB (`0x0100`) |
| AWS Acknowledge | `Q` | `B` | `B` button (`0x2000`) |
| Emergency Brake | `E` | `R3` | Right Thumb / R3 (`0x0080`) |
| Open/Close Doors, Signal Bell, Interact | `T` / `F` | `X` | `X` button (`0x4000`) |
| Raise/Lower Pantograph | `P` | `DPadLeft` | D-Pad Left (`0x0004`) |
| Start/Stop Engine | `O` | `DPadRight` | D-Pad Right (`0x0008`) |
| Horn (High) / Horn (Low) | `H` / `B` | `DPadUp` / `DPadDown` | D-Pad Up (`0x0001`) / Down (`0x0002`) |
| Toggle Battery | `9` | *(unbound)* | Falls back to `Win32SendInputKeySender` |

## Environment Variables

All capture, input, focus, and OCR options below can also be configured in **參數設定 → 擷取與輸入** and persisted in `profiles/settings.json`.

| Variable | Default | Description |
| --- | --- | --- |
| `BRAUTODRIVE_CAPTURE` | `auto` | Force capture backend: `auto`, `roblox` (`win32_window`), `dxgi`, `mss`, or `pipewire` |
| `BRAUTODRIVE_INPUT` | `auto` | Force input backend: `auto`, `win32_sendinput`, `vigem_x360`, `pydirectinput`, `postmessage`, `evdev`, `xdotool`, or `null` |
| `BRAUTODRIVE_POINTER` | `auto` | Force pointer backend for GoA4 clicks: `auto`, `win32`, `evdev`, `xdotool`, or `null` |
| `BRAUTODRIVE_OCR_BACKEND` | `auto` | Set to `auto`, `libtesseract`, or `pytesseract` |
| `BRAUTODRIVE_OCR_WORKERS` | `2` | Parallel `libtesseract` worker thread count (`1–4`) |
| `BRAUTODRIVE_TARGET_WINDOW` | *(platform default)* | Comma-separated target process/window names (Windows: `RobloxPlayerBeta.exe,Roblox`; Linux: `org.vinegarhq.sober,sober,roblox`) |
| `BRAUTODRIVE_AUTO_FOCUS` | `1` | Enable (`1`) or disable (`0`) temporary target window focus before sending input batches (`Win32WindowFocuser` / `KWinWindowFocuser`) |
| `BRAUTODRIVE_RESTORE_FOCUS` | `1` | Restore previously active window/desktop after focus-switched input batches |
| `BRAUTODRIVE_FOCUS_SETTLE_MS` | `50` (Win) / `220` (Linux) | Delay (ms) after focusing target window before sending inputs |
| `BRAUTODRIVE_RESTORE_DELAY_MS` | `35` (Win) / `100` (Linux) | Delay (ms) after sending inputs before restoring previous window focus |
| `BRAUTODRIVE_X11_DISPLAY` | *(unset)* | Override `DISPLAY` for `xdotool` backend |
| `BRAUTODRIVE_X11_WINDOW` | *(unset)* | Target X11 window ID for `xdotool` backend |

## Running Tests

```bash
python -m unittest discover -s tests -v
# or with pytest:
pytest
```

## Project Structure

```text
BRautodrive/
├── main.py                                  # Entry point (direct run & PyInstaller target)
├── pyproject.toml                           # Package metadata and dependencies
├── requirements.txt                         # Direct runtime dependencies
├── build.bat / build.ps1                    # Windows PyInstaller --onefile build scripts
├── LICENSE                                  # Mozilla Public License 2.0 (MPL-2.0)
├── profiles/
│   ├── trains.json                          # Train control profiles & learned brake/traction curves
│   ├── regions.json                         # Screen-resolution HUD capture region profiles
│   ├── electrification.json                 # Station OHLE / boundary / non-electrified map for bi/tri-mode trains
│   └── settings.json                        # Local runtime ATO physics, timing, display, GoA4 & IO settings (gitignored)
├── scripts/
│   └── sober-x11.sh                         # Optional nested Xwayland/gamescope launcher for Sober on Linux
├── docs/
│   └── research/
│       └── ato-implementation-and-physics.md # Physics & control architecture reference
├── tests/                                   # Unit tests (ATO, GoA4, OCR, HUD pipeline, power mode, cab displays, settings, capture/input)
└── src/
    └── brautodrive/
        ├── __init__.py                      # Package version
        ├── __main__.py                      # `python -m brautodrive` entry point
        ├── app.py                           # CLI arg parsing (`--regions`) & app bootstrap
        ├── ato.py                           # Physics-based ATO envelope, flare-out, PID & curve learning
        ├── capture.py                       # Capture backends (Win32 PrintWindow, DXGI, mss, PipeWire Wayland)
        ├── config.py                        # Default regions, thresholds & timing constants
        ├── controls.py                      # Key simulation workers & Arcade speed helpers
        ├── digit_templates.py               # Fast template-matching digit recognizer for HUD speed/limit crops
        ├── goa4.py                          # GoA4 route filter/policy engine & continuation state machine
        ├── goa4_vision.py                   # GoA4 screen detector, route card segmenter & Consist Stats OCR
        ├── hud_pipeline.py                  # Headless HUD jump/teleport filters, occlusion guard & per-route loop state
        ├── input_backend.py                 # Input backends (Win32 SendInput, ViGEm X360, PostMessage, DirectInput, evdev+KWin, xdotool)
        ├── ocr.py                           # HUD preprocessing, signal/shunt/gauge/power-bar/prompt parsers
        ├── ocr_engine.py                    # In-process libtesseract worker pool (ctypes) & pixel-diff OCR cache
        ├── platform_win.py                  # Win32 DPI, Roblox window discovery/geometry & Tesseract discovery
        ├── pointer_backend.py               # Pointer backends for GoA4 (Win32 SendInput + focuser, evdev, xdotool)
        ├── power_mode.py                    # Bi-mode / tri-mode proactive & reactive power changeover controller
        ├── profiles.py                      # JSON train & region profile persistence
        ├── region_editor.py                 # Interactive HUD Region Profile Editor GUI
        ├── settings.py                      # Settings schema, validation & JSON persistence
        ├── status.py                        # Multi-status badge computation & deduplicated log buffer
        ├── throttle.py                      # Advanced notched/continuous & two-handle throttle controller
        ├── ui.py                            # Main Tkinter overlay UI, settings dialog & monitoring loop
        └── cab_display/
            ├── etcs_dmi.py                  # ETCS DMI instrument panel (ERA_ERTMS_015560 style)
            ├── e233_tims.py                 # JR East E233 glass cockpit + TIMS panel
            ├── goa.py                       # GoA2/GoA3/GoA4 departure authorization & door policy controller
            ├── hotkey.py                    # Cross-platform global chord hotkey listener
            ├── popout.py                    # Standalone detachable Cab Display HUD window
            └── telemetry.py                 # CabTelemetry snapshot, GoAMode & gauge math helpers
```

## License

Licensed under the **Mozilla Public License 2.0 (MPL-2.0)** — see [LICENSE](LICENSE) for details.
