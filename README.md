# BRautodrive

[English](README.md) | [繁體中文](README.zh-TW.md)

A cross-platform **Automatic Train Operation (ATO)** assistant and cab display HUD for **British Railway** (Roblox), built with Python, Tkinter, in-process Tesseract OCR (`libtesseract` / `pytesseract`), native screen capture (`mss` on Windows/X11, PipeWire ScreenCast Portal on Linux Wayland), and OS-level key simulation (`pydirectinput` on Windows, `evdev`/`uinput` + KWin focus routing on Linux).

## Features

- **Physics-Based ATO & Dual Throttle Modes**:
  - **Arcade Mode**: Step-based `W` / `S` speed control in 5 mph increments.
  - **Advanced Mode**: Closed-loop longitudinal physics ATO controller in SI units with Davis running-resistance feedforward, ATP/SSEM speed buffers, OCR/actuator lag compensation, jerk-limited S-curve braking with cubic flare-out for station/red-signal stops, PID speed tracking with anti-windup, and Pontryagin coasting hysteresis.
  - Supports both **combined-handle** (`W`/`S`) and **two-handle** (`W`/`S` power + `A`/`D` brake) consists, with independent notched or continuous (timed-hold) actuation and live HUD gauge synchronization.
  - Includes 11 built-in train presets in `profiles/trains.json` (Class 180/80X, 350, 231/745/755/756, 230, 90, 142/150/153, 170/171, 220/221, 321, 387/377, 43), online brake/traction curve learning, and an in-app **+ 新增列車** (Add Train) dialog.
- **Grades of Automation (`GoA2` / `GoA3`)**:
  - **GoA3 (DTO)**: Automatic door opening/closing (`T`) and automatic departure based on timetable (`Depart` / `Expt.`) and boarding prompts.
  - **GoA2 (STO)**: Manual door operation; ATO holds the train at platforms until doors are closed and the driver confirms departure with `ATO START` (UI button or global chord hotkey, default `LAlt+RAlt`).
- **Signals, AWS & Station Stopping**:
  - Reads current speed, civil & cautionary yellow speed limits, signal aspects (red, single yellow, double yellow, green), signal distance, stop marks/boards (with dead-reckoning fallback on brief OCR dropouts), and `Depart` vs `Pass` station status.
  - Watches `remindUI` to acknowledge `Cancel AWS` (`Q`) and track door/boarding states (`Open Doors`, `Close Doors`, `Door Closed`, `Signal Bell`).
- **Cab Display Modes & Pop-Out HUD**:
  - **Classic**: Dark-mode telemetry panel with multi-status badges and a deduplicated, color-coded status log.
  - **ETCS DMI**: ERA_ERTMS_015560-style Driver Machine Interface with antialiased Circular Speed Gauge (CSG), supervision state coloring, logarithmic distance-to-target bar, and soft-keys.
  - **E233 TIMS**: JR East E233-style dual-monitor glass cockpit (計器モニタ + TIMS) with estimated Brake Cylinder pressure and standstill rollback warning.
  - **Pop-Out Cab HUD**: Detachable always-on-top instrument window with `35%–100%` opacity slider, pin toggle, and draggable borderless mode.
- **Interactive Region Profile Editor (`--regions`)**:
  - Visual tool for calibrating HUD capture boxes on any resolution/layout (ships with `sober_1080p_windowed` for Linux and `win_4k` for Windows), complete with live OCR/signal/gauge preview and two-handle HUD X-offset support.
- **Fast In-Process OCR & Caching**:
  - Loads `libtesseract` directly via `ctypes` (automatically falling back to `pytesseract`) and skips unchanged HUD crops via a per-region pixel-diff cache (`RegionOCRCache`).
- **Tunable Persistent Settings**:
  - Tabbed **參數設定** (Settings) dialog persisted to `profiles/settings.json` covering Physics/Braking, Station/Platform Creep, Cruise/PID, Polling Timing, and Display/GoA/Hotkey options.

## Requirements

- **Python**: 3.10+ (with `tkinter`)
- **Tesseract OCR** (`eng` language data):
  - **Windows**: [UB-Mannheim Tesseract for Windows](https://github.com/UB-Mannheim/tesseract/wiki) installed at `C:\Program Files\Tesseract-OCR\`, placed in `.\Tesseract-OCR\`, or on `PATH`.
  - **Linux**: System `tesseract` + `libtesseract` (e.g. `tesseract-ocr` / `tesseract-data-eng`).
- **Platform-specific capture & input**:
  - **Windows 10 / 11**: `mss` and `pydirectinput` (installed automatically via `pyproject.toml`). Administrator privileges may be needed if Roblox ignores simulated DirectInput keystrokes.
  - **Linux (Wayland — e.g. Sober on KDE Plasma / KWin 6)**:
    - Screen capture: `dbus-python`, PyGObject (`gi`), GStreamer 1.0 with `pipewiresrc`, and `xdg-desktop-portal` (restore token is saved to `~/.config/brautodrive/portal_restore_token`).
    - Input: `evdev` with write permission to `/dev/uinput` (e.g. user in the `input` group with a udev rule for `/dev/uinput`). On KDE KWin 6, BRautodrive automatically focuses the game window via KWin D-Bus scripting during key batches and restores focus afterward.
  - **Linux (X11)**: Install optional `mss` (`pip install -e ".[x11]"`) and `xdotool`.

## Installation & Usage (From Source)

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

3. Run the application:

   ```bash
   python main.py
   # or, if installed with `pip install -e .`:
   python -m brautodrive
   brautodrive
   ```

### Region Profile Editor

If your screen resolution or Roblox/Sober window layout differs from the bundled profiles (`sober_1080p_windowed` and `win_4k`), launch the interactive Region Profile Editor:

```bash
python main.py --regions
# Optional: preload a screenshot or specific profile
python main.py --regions --image screenshot.png --profile sober_1080p_windowed
```

You can also open it directly from the main window via the **編輯區域** button.

## Building a Standalone Windows Executable (`--onefile`)

Build scripts are provided for **PyInstaller (`--onefile --windowed`)** and bundle `profiles/` automatically:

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
| **暫停偵測 / 繼續偵測** | Pause or resume OCR monitoring, AWS acknowledgement, and door automation |
| **自動駕駛: 開 / 關** | Toggle automatic speed/throttle control |
| **自動設定: 開 / 關** | Toggle automatic speed-limit, signal-cap, and station-approach target rules |
| **油門: 街機 / 進階** | Switch between Arcade (`W`/`S` 5 mph steps) and Advanced physics ATO mode |
| **列車 / + 新增列車** | Select active train profile or create/save a custom train profile |
| **畫面 / 編輯區域** | Select active HUD region profile or open the Region Profile Editor |
| **Classic / ETCS DMI / E233 TIMS** | Switch embedded cab display mode |
| **彈出儀表** | Open or dock the standalone pop-out Cab Display HUD (with opacity, pin, and borderless frame toggles) |
| **GoA2 / GoA3** | Switch between semi-automatic (manual doors + `ATO START`) and driverless (auto doors & departure) |
| **參數設定** | Open the tabbed ATO physics, station, PID, timing, and display/GoA settings dialog |
| **測試關門/AWS** | Test key simulation (`T` × 3, then `Q` × 1) |
| **置頂: 開 / 關** | Toggle main window always-on-top |
| **全螢幕** / `F11` / `Esc` | Toggle or exit fullscreen mode |
| `LAlt+RAlt` *(configurable)* | Global `ATO START` departure confirmation hotkey in `GoA2` mode |

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `BRAUTODRIVE_CAPTURE` | `auto` | Force screen capture backend: `auto`, `pipewire`, or `mss` |
| `BRAUTODRIVE_INPUT` | `auto` | Force keyboard backend: `auto`, `evdev`, `xdotool`, `pydirectinput`, or `null` |
| `BRAUTODRIVE_OCR_BACKEND` | *(auto)* | Set to `pytesseract` to bypass in-process `libtesseract` (`ctypes`) |
| `BRAUTODRIVE_TARGET_WINDOW` | `org.vinegarhq.sober,sober,roblox` | Comma-separated window classes/captions for KWin auto-focus on Wayland |
| `BRAUTODRIVE_AUTO_FOCUS` | `1` | Enable (`1`) or disable (`0`) KWin temporary window focus before sending `evdev` keys |
| `BRAUTODRIVE_RESTORE_FOCUS` | `1` | Restore previously active window/desktop after KWin focus-switched key batches |
| `BRAUTODRIVE_FOCUS_SETTLE_MS` | `220` | Delay (ms) after focusing target window before sending keys |
| `BRAUTODRIVE_RESTORE_DELAY_MS` | `100` | Delay (ms) after sending keys before restoring previous window focus |
| `BRAUTODRIVE_X11_DISPLAY` | *(unset)* | Override `DISPLAY` for `xdotool` backend |
| `BRAUTODRIVE_X11_WINDOW` | *(unset)* | Target X11 window ID for `xdotool` backend |

## Running Tests

```bash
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
│   └── settings.json                        # Persisted ATO physics, timing, display & GoA settings
├── docs/
│   └── research/
│       └── ato-implementation-and-physics.md # Physics & control architecture reference
├── tests/                                   # Unit tests (ATO, OCR, cab displays, settings, region editor, status)
└── src/
    └── brautodrive/
        ├── __init__.py                      # Package version
        ├── __main__.py                      # `python -m brautodrive` entry point
        ├── app.py                           # CLI arg parsing (`--regions`) & app bootstrap
        ├── ato.py                           # Physics-based ATO envelope, flare-out, PID & curve learning
        ├── capture.py                       # Screen capture backends (PipeWire Wayland & mss)
        ├── config.py                        # Default regions, thresholds & timing constants
        ├── controls.py                      # Key simulation workers & Arcade speed helpers
        ├── input_backend.py                 # Keyboard backends (DirectInput, evdev/uinput + KWin, xdotool)
        ├── ocr.py                           # HUD preprocessing, signal/gauge/prompt parsers
        ├── ocr_engine.py                    # In-process libtesseract (ctypes) & pixel-diff OCR cache
        ├── platform_win.py                  # Win32 DPI/console setup & Tesseract discovery
        ├── profiles.py                      # JSON train & region profile persistence
        ├── region_editor.py                 # Interactive HUD Region Profile Editor GUI
        ├── settings.py                      # Settings schema, validation & JSON persistence
        ├── status.py                        # Multi-status badge computation & deduplicated log buffer
        ├── throttle.py                      # Advanced notched/continuous & two-handle throttle controller
        ├── ui.py                            # Main Tkinter overlay UI, settings dialog & monitoring loop
        └── cab_display/
            ├── etcs_dmi.py                  # ETCS DMI instrument panel (ERA_ERTMS_015560 style)
            ├── e233_tims.py                 # JR East E233 glass cockpit + TIMS panel
            ├── goa.py                       # GoA2/GoA3 departure authorization & door policy controller
            ├── hotkey.py                    # Cross-platform global chord hotkey listener
            ├── popout.py                    # Standalone detachable Cab Display HUD window
            └── telemetry.py                 # CabTelemetry snapshot, GoAMode & gauge math helpers
```

## License

This project is licensed under the **Mozilla Public License 2.0 (MPL-2.0)** — see the [LICENSE](LICENSE) file for details.
