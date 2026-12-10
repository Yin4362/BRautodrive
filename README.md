# BRautodrive

[English](README.md) | [繁體中文](README.zh-TW.md)

An automated driving assistant for **British Railway** (Roblox), built with Python, Tkinter, screen capture (`mss`), OCR (`pytesseract`), and DirectInput key simulation (`pydirectinput`).

## Features

- **Departure Timetable & Auto Door Close**: Monitors the `Depart` / `Expt.` target time against the in-game clock and automatically presses `T` (3×) when departure time arrives.
- **AWS & Door Closed Prompts**: Watches the reminder banner (`remindUI`) to acknowledge `Cancel AWS` (`Q`) and automatically engage/resume acceleration when `Door Closed` appears.
- **Speed Limit & Signal Aspect Control**:
  - Reads current speed (`now_speed`) and speed limit (`speed_limit`), including yellow cautionary speed limits.
  - Detects signal aspects (red, single yellow, double yellow/light, green) and signal distance to enforce signal speed caps (e.g., 45 mph on single yellow, 60 mph on double yellow, braking to 0 on red).
  - Automatically adjusts speed in 5 mph increments using `W` (accelerate) and `S` (brake).
- **Station Approach & Platform Stopping**:
  - Tracks next-stop distance (`arrsta`), steps down speed on approach (`60 mph` / `50 mph`), disables acceleration inside `0.20 mi`, brakes to a stop at the platform, and presses `T` to open doors once stopped.
- **Desktop Overlay UI**: Dark-mode Tkinter control panel with toggles for monitoring, auto speed limit, auto drive, always-on-top, fullscreen (`F11` / `Esc`), and a door/AWS key test button.

## Requirements

- **OS**: Windows 10 / 11 (uses Win32 DPI/console APIs and `pydirectinput`)
- **Python**: 3.10+
- **Tesseract OCR**: [UB-Mannheim Tesseract for Windows](https://github.com/UB-Mannheim/tesseract/wiki) installed at `C:\Program Files\Tesseract-OCR\tesseract.exe`, placed in `.\Tesseract-OCR\tesseract.exe`, or available on `PATH`
- **Display Resolution**: The default capture coordinates in `RAW_REGIONS` ([src/brautodrive/config.py](src/brautodrive/config.py)) are calibrated for **3840×2160 (4K)**. If you play at a different resolution or UI scale, adjust the bounding boxes there.

## Installation & Usage (From Source)

1. Clone the repository:

   ```bash
   git clone https://github.com/Yin4362/BRautodrive.git
   cd BRautodrive
   ```

2. Create a virtual environment and install dependencies:

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -e .
   ```

   *(Alternatively, install dependencies directly with `pip install -r requirements.txt`.)*

3. Run the application:

   ```powershell
   python main.py
   # or, if installed with `pip install -e .`:
   python -m brautodrive
   brautodrive
   ```

> **Note:** Depending on your system configuration, you may need to run the script or built executable with Administrator privileges if the game window does not receive simulated DirectInput keystrokes.

## Building a Standalone Executable (`--onefile`)

Build scripts are provided for **PyInstaller (`--onefile --windowed`)**:

### Using Command Prompt (`build.bat`)

```bat
REM Standard build (uses system-installed Tesseract-OCR at runtime)
build.bat

REM Self-contained build (bundles Tesseract-OCR inside the .exe)
build.bat --bundle-ocr
```

### Using PowerShell (`build.ps1`)

```powershell
# Standard build
.\build.ps1

# Self-contained build bundling Tesseract-OCR
.\build.ps1 -BundleTesseract

# Clean previous build artifacts and bundle from a custom path
.\build.ps1 -BundleTesseract -TesseractPath "C:\Program Files\Tesseract-OCR" -Clean
```

The compiled executable will be output to `dist\BRautodrive.exe`.

## Controls

| Control / Key | Action |
| --- | --- |
| **暫停偵測 / 繼續偵測** | Pause or resume all OCR monitoring, AWS, and auto door closing |
| **自動設定: 開 / 關** | Toggle automatic speed-limit and station-approach speed rules |
| **自動駕駛: 開 / 關** | Toggle automatic `W` / `S` speed control |
| **測試關門/AWS** | Test key simulation (`T` × 3, then `Q` × 1) |
| **置頂: 開 / 關** | Toggle window always-on-top |
| **全螢幕** / `F11` / `Esc` | Toggle or exit fullscreen mode |

## Project Structure

```text
BRautodrive/
├── main.py                        # Entry point (direct run & PyInstaller target)
├── pyproject.toml                 # Package metadata and dependencies
├── requirements.txt               # Direct runtime dependencies
├── build.bat                      # Windows CMD PyInstaller --onefile build script
├── build.ps1                      # Windows PowerShell PyInstaller --onefile build script
├── LICENSE                        # Mozilla Public License 2.0 (MPL-2.0)
├── .gitignore                     # Git ignore rules for Python & PyInstaller artifacts
├── README.md                      # Project documentation (English)
├── README.zh-TW.md                # Project documentation (Traditional Chinese)
└── src/
    └── brautodrive/
        ├── __init__.py            # Package version
        ├── __main__.py            # `python -m brautodrive` entry point
        ├── app.py                 # Application bootstrap
        ├── config.py              # Capture regions & driving/OCR constants
        ├── controls.py            # Key simulation & speed/tier helpers
        ├── ocr.py                 # Screen capture, dot detection, OCR & parsers
        ├── platform_win.py        # Win32 DPI/console setup & Tesseract discovery
        └── ui.py                  # Tkinter overlay UI & monitoring loop
```

## License

This project is licensed under the **Mozilla Public License 2.0 (MPL-2.0)** — see the [LICENSE](LICENSE) file for details.
