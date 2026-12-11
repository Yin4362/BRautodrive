# BRautodrive

[English](README.md) | [繁體中文](README.zh-TW.md)

專為 **British Railway**（Roblox）打造的跨平台 **自動列車運行（ATO）** 輔助系統與駕駛室儀表 HUD，使用 Python、Tkinter、處理程序內 Tesseract OCR（`libtesseract` / `pytesseract`）、原生視窗／螢幕擷取（Windows 使用僅擷取 Roblox 的 Win32 `PrintWindow`／`mss`／`dxgi`，Linux Wayland 使用 PipeWire ScreenCast Portal）以及系統層級輸入模擬（Windows 使用 Win32 `SendInput` + `Win32WindowFocuser` 與 ViGEmBus Xbox 360 虛擬手把；Linux 使用 `evdev`/`uinput` 搭配 KWin 焦點切換）開發。

## 功能特色

- **物理模型 ATO 與雙油門模式**：
  - **街機模式（Arcade）**：以 5 mph 為單位透過 `W` / `S` 鍵進行段位控速。
  - **進階模式（Advanced）**：以 SI 單位運作的閉環縱向物理 ATO 控制器，內建 Davis 行駛阻力前饋、ATP/SSEM 速限安全緩衝、OCR 與制動器延遲補償、加加速度受限（jerk-limited）S 曲線煞車與三次方收尾停車（flare-out）、抗積分飽和 PID 速度追蹤，以及具遲滯保護的 Pontryagin 滑行死區。
  - 同時支援**單手柄**（`W`/`S`）與**雙手柄**（`W`/`S` 動力 + `A`/`D` 煞車）編組，支援各自獨立的段位式（notched）或無段連續式（timed-hold）手柄操作，並能與畫面上的油門／煞車條即時同步。
  - `profiles/trains.json` 內建 11 組列車設定檔（Class 180/80X、350、231/745/755/756、230、90、142/150/153、170/171、220/221、321、387/377、43），支援線上煞車／牽引曲線自動學習，以及介面內的 **+ 新增列車** 對話框。
- **自動化等級（`GoA2` / `GoA3`）**：
  - **GoA3（DTO）**：依發車時刻表（`Depart` / `Expt.`）與上客提示自動開關車門（`T`）並自動發車。
  - **GoA2（STO）**：由駕駛手動操作車門；列車於月台停妥後由 ATO 保持煞車，待車門關閉且駕駛按下 `ATO START`（介面按鈕或全域組合快捷鍵，預設 `LAlt+RAlt`）後發車。
- **號誌、AWS 與月台停車控制**：
  - 讀取目前車速、一般與黃色預告速限、號誌燈色（紅燈、單黃燈、雙黃燈、綠燈）、號誌距離、停車標（在距離 OCR 短暫遺失時自動以航位推算接續），並區分停靠站（`Depart`）與通過站（`Pass`）。
  - 監控 `remindUI` 提示橫幅，自動按下 `Q` 確認 `Cancel AWS`，並追蹤車門與上客狀態（`Open Doors`、`Close Doors`、`Door Closed`、`Signal Bell`）。
- **駕駛室儀表模式與彈出式 HUD**：
  - **Classic**：深色主題控制與遙測面板，提供多重即時狀態標籤與自動合併重複訊息的彩色狀態紀錄。
  - **ETCS DMI**：仿 ERA_ERTMS_015560 規格之駕駛室人機介面，配備反鋸齒圓形車速表（CSG）、監控狀態變色、對數式目標距離條與 Area F 軟鍵。
  - **E233 TIMS**：仿 JR 東日本 E233 系雙螢幕玻璃駕駛艙（計器モニタ + TIMS），包含估算軔缸（BC）壓力表與停車低軔壓防溜逸警告。
  - **彈出式儀表 HUD（Pop-Out）**：可獨立分離的置頂儀表視窗，支援 `35%–100%` 透明度滑桿、置頂切換與可拖曳無邊框 HUD 模式。
- **互動式區域設定檔編輯器（`--regions`）**：
  - 內建視覺化工具可針對任意解析度或視窗版面校準 HUD 擷取框（隨附 Linux `sober_1080p_windowed` 與 Windows `win_4k` 設定檔），提供各區域即時 OCR／號誌／手柄條預覽與雙手柄 HUD 水平偏移設定。
- **高速處理程序內 OCR 與像素差異快取**：
  - 優先透過 `ctypes` 直接載入 `libtesseract`（若無法載入則自動退回 `pytesseract`），並以區域像素差異快取（`RegionOCRCache`）跳過未變動畫面之重複辨識。
- **僅擷取 Roblox 視窗（Windows）**：
  - 預設採用 `win32_window`（透過 Win32 `PrintWindow` + `PW_CLIENTONLY | PW_RENDERFULLCONTENT`），僅擷取 `RobloxPlayerBeta.exe` 或 UWP Roblox 視窗內容；即使 Roblox 處於非焦點或被其他視窗遮擋仍可正常讀取 HUD，並於最小化或關閉時自動暫停（絕不擷取桌面或瀏覽器分頁）。
- **完整可調式持久化參數設定**：
  - 可捲動分頁式 **參數設定** 對話框，寫入 `profiles/settings.json`，完整涵蓋 **物理與煞車**、**進站與微調**（含紅燈 EOA 與停車標禁止加速安全距離）、**巡航與 PID**、**輪詢節奏**、**顯示與 GoA／快捷鍵**、**GoA4 路線自動化**（含輪詢間隔、點擊冷卻、重試次數與 HUD 逾時），以及 **擷取與輸入／焦點／OCR** 後端設定，套用後皆可即時生效無須重啟。

## 系統需求

- **Python**：3.10 以上（需含 `tkinter`）
- **Tesseract OCR**（需含 `eng` 語言資料）：
  - **Windows**：安裝 [UB-Mannheim Tesseract for Windows](https://github.com/UB-Mannheim/tesseract/wiki) 至 `C:\Program Files\Tesseract-OCR\`、放置於 `.\Tesseract-OCR\`，或加入系統 `PATH`。
  - **Linux**：安裝系統套件 `tesseract` 與 `libtesseract`（例如 `tesseract-ocr` / `tesseract-data-eng`）。
- **各平台螢幕擷取與按鍵輸入需求**：
  - **Windows 10 / 11**：原生 Win32 `PrintWindow`（僅擷取 Roblox）與 Win32 `SendInput`（硬體掃描碼 + `Win32WindowFocuser`）開箱即用，無須額外驅動（`numpy`、`mss`、`pydirectinput` 與 `tzdata` 會透過 `pyproject.toml` / `requirements.txt` 自動安裝）。選用：若使用 `vigem_x360` 虛擬手把後端需安裝 [ViGEmBus](https://github.com/ViGEm/ViGEmBus/releases) 驅動；若使用 DXGI 擷取可安裝 `pip install -e ".[dxgi]"`。若 Roblox 以系統管理員執行，本程式亦需以系統管理員權限啟動。
  - **Linux（Wayland，例如 KDE Plasma / KWin 6 下的 Sober）**：
    - 螢幕擷取：需安裝 `dbus-python`、PyGObject（`gi`）、GStreamer 1.0（含 `pipewiresrc`）與 `xdg-desktop-portal`（授權還原權杖會儲存於 `~/.config/brautodrive/portal_restore_token`）。
    - 按鍵輸入：`evdev` 並具備 `/dev/uinput` 寫入權限（例如將使用者加入 `input` 群組並設定 `/dev/uinput` udev 規則）。在 KDE KWin 6 上，送出按鍵批次時會自動透過 KWin D-Bus 腳本短暫切換焦點至遊戲視窗並在送完後還原。
  - **Linux（X11）**：安裝選用套件 `mss`（`pip install -e ".[x11]"`）與 `xdotool`。

## 安裝與使用（從原始碼執行）

1. 複製專案儲存庫：

   ```bash
   git clone https://github.com/Yin4362/BRautodrive.git
   cd BRautodrive
   ```

2. 建立虛擬環境並安裝相依套件：

   ```bash
   python -m venv .venv
   # Windows PowerShell: .\.venv\Scripts\Activate.ps1
   # Linux/macOS:        source .venv/bin/activate
   pip install -e .
   ```

   *（或者直接使用 `pip install -r requirements.txt` 安裝相依套件。）*

3. 啟動程式：

   ```bash
   python main.py
   # 若已透過 `pip install -e .` 安裝，亦可使用：
   python -m brautodrive
   brautodrive
   ```

### 區域設定檔編輯器

若您的螢幕解析度或 Roblox／Sober 視窗版面與內建設定檔（`sober_1080p_windowed`、`win_4k`）不同，可啟動互動式區域設定檔編輯器進行校準：

```bash
python main.py --regions
# 選用：預先載入截圖或指定設定檔
python main.py --regions --image screenshot.png --profile sober_1080p_windowed
```

亦可直接從主介面點擊 **編輯區域** 按鈕開啟。

## 建置 Windows 獨立執行檔（`--onefile`）

專案提供 **PyInstaller（`--onefile --windowed`）** 建置腳本，並會自動打包 `profiles/` 目錄：

### 使用命令提示字元（`build.bat`）

```bat
REM 標準建置（執行時使用系統安裝的 Tesseract-OCR）
build.bat

REM 獨立封裝建置（將 Tesseract-OCR 一併打包進 .exe）
build.bat --bundle-ocr
```

### 使用 PowerShell（`build.ps1`）

```powershell
# 標準建置
.\build.ps1

# 獨立封裝建置，一併打包 Tesseract-OCR
.\build.ps1 -BundleTesseract

# 清除先前的建置產物，並從指定路徑打包 Tesseract-OCR
.\build.ps1 -BundleTesseract -TesseractPath "C:\Program Files\Tesseract-OCR" -Clean
```

編譯完成的執行檔會輸出至 `dist\BRautodrive.exe`。

## 控制項目與快捷鍵

| 控制按鈕 / 快捷鍵 | 功能說明 |
| --- | --- |
| **暫停偵測 / 繼續偵測** | 暫停或繼續 OCR 監控、AWS 確認與車門自動化 |
| **自動駕駛: 開 / 關** | 開關自動速度／油門控制 |
| **自動設定: 開 / 關** | 開關自動速限、號誌限速與進站減速目標規則 |
| **油門: 街機 / 進階** | 切換街機模式（`W`/`S` 5 mph 段位）與進階物理 ATO 模式 |
| **列車 / + 新增列車** | 選擇目前列車設定檔，或新增並儲存自訂列車設定檔 |
| **畫面 / 編輯區域** | 選擇目前 HUD 區域設定檔，或開啟區域設定檔編輯器 |
| **Classic / ETCS DMI / E233 TIMS** | 切換內嵌駕駛室儀表顯示模式 |
| **彈出儀表** | 開啟或收回獨立彈出式駕駛室 HUD（支援透明度、置頂與無邊框切換） |
| **GoA2 / GoA3** | 切換半自動（手動車門 + `ATO START`）與無人自動（自動開關門與發車） |
| **參數設定** | 開啟分頁式 ATO 物理、進站、PID、輪詢節奏與顯示／GoA 設定視窗 |
| **測試關門/AWS** | 測試按鍵模擬（連按 `T` × 3，再按 `Q` × 1） |
| **置頂: 開 / 關** | 切換主視窗永遠置頂 |
| **全螢幕** / `F11` / `Esc` | 切換或退出全螢幕模式 |
| `LAlt+RAlt` *（可自訂）* | `GoA2` 模式下的全域 `ATO START` 發車確認快捷鍵 |

## Windows 擷取、非焦點輸入與虛擬手把（`vigem_x360`）

### 僅擷取 Roblox 視窗（`win32_window`）
在 Windows 上，`create_capturer("auto")` 預設使用 `win32_window`（`Win32WindowCapturer`），自動鎖定 `RobloxPlayerBeta.exe`（或 `ApplicationFrameHost.exe` 下的 UWP Roblox），並明確排除啟動器、Roblox Studio 與標題含 `"Roblox"` 的瀏覽器分頁。透過 Win32 `PrintWindow`，即使 Roblox 被其他視窗遮擋仍可持續讀取 HUD，最小化時則會安全暫停。

### Windows 非焦點輸入行為說明
新版 Windows `RobloxPlayerBeta.exe` 在視窗失去焦點時會主動停用**所有**遊戲輸入（包含背景 `WM_KEYDOWN`／`postmessage`、非焦點 `SendInput` 以及背景 `XInput` 手把輪詢）：
- **建議模式（`win32_sendinput`，預設）：** 於 **參數設定 → 擷取與輸入** 開啟 `auto_focus` 與 `restore_focus`。`Win32WindowFocuser` 會在送出批次按鍵前短暫切換焦點至 Roblox（`AttachThreadInput` + `SetForegroundWindow` + `SwitchToThisWindow` 後備），送完硬體掃描碼後自動還原先前的視窗。
- **真正不搶焦點的背景執行：** 將 Roblox 執行於獨立 VM 或沙盒桌面（如 Hyper-V / VMware / Windows Sandbox），讓 Roblox 在該桌面中永遠維持前景焦點，主機端即可自由操作。
- **`postmessage`（實驗性）：** 直接對 Roblox HWND 傳送 `WM_KEYDOWN`/`WM_KEYUP` 而不切換焦點，但 Roblox 遊戲內 `UserInputService` 控制會忽略背景視窗訊息。

### ViGEmBus Xbox 360 虛擬手把（`vigem_x360`）
於 **參數設定 → 擷取與輸入** 選擇 `vigem_x360`（或設定 `BRAUTODRIVE_INPUT=vigem_x360`），可直接透過 Win32 SetupAPI + `DeviceIoControl` 與已安裝的 [Nefarius ViGEmBus](https://github.com/ViGEm/ViGEmBus/releases) 核心驅動通訊並模擬有線 Xbox 360 控制器（無須 `.NET` 或 `vgamepad`）。

請依 `BRMascon` 規格將 British Railway 遊戲內的 **Controls** 手把按鍵設定對應如下：

| British Railway 動作 | 鍵盤 | BR 手把綁定 | 虛擬 Xbox 360 輸出 |
| --- | --- | --- | --- |
| Throttle Up *（單手柄：加電／鬆軔）* | `W` | `R2` | 右扳機（`bRightTrigger = 255`） |
| Throttle Down *（單手柄：減電／緊軔）* | `S` | `R1` | 右肩鍵 RB（`0x0200`） |
| Apply Brake *（雙手柄：緊軔）* | `A` | `L2` | 左扳機（`bLeftTrigger = 255`） |
| Release Brake *（雙手柄：鬆軔）* | `D` | `L1` | 左肩鍵 LB（`0x0100`） |
| AWS Acknowledge | `Q` | `B` | `B` 鍵（`0x2000`） |
| Emergency Brake | `E` | `R3` | 右搖桿按鍵 R3（`0x0080`） |
| Open/Close Doors、Signal Bell、Interact | `T` / `F` | `X` | `X` 鍵（`0x4000`） |
| Raise/Lower Pantograph | `P` | `DPadLeft` | 方向鍵左（`0x0004`） |
| Start/Stop Engine | `O` | `DPadRight` | 方向鍵右（`0x0008`） |
| Horn (High) / Horn (Low) | `H` / `B` | `DPadUp` / `DPadDown` | 方向鍵上（`0x0001`）／下（`0x0002`） |
| Toggle Battery | `9` | *（未綁定）* | 自動退回 `Win32SendInputKeySender` |

## 環境變數

以下所有擷取、輸入、焦點與 OCR 選項亦可直接於 **參數設定 → 擷取與輸入** 調整並儲存於 `profiles/settings.json`。

| 變數名稱 | 預設值 | 說明 |
| --- | --- | --- |
| `BRAUTODRIVE_CAPTURE` | `auto` | 指定擷取後端：`auto`、`win32_window`、`mss`、`dxgi` 或 `pipewire` |
| `BRAUTODRIVE_INPUT` | `auto` | 指定按鍵輸入後端：`auto`、`win32_sendinput`、`vigem_x360`、`pydirectinput`、`postmessage`、`evdev`、`xdotool` 或 `null` |
| `BRAUTODRIVE_POINTER` | `auto` | 指定 GoA4 滑鼠點擊後端：`auto`、`win32`、`evdev`、`xdotool` 或 `null` |
| `BRAUTODRIVE_OCR_BACKEND` | *（自動）* | 指定 `libtesseract` 或 `pytesseract` |
| `BRAUTODRIVE_OCR_WORKERS` | `auto`（`0`） | OCR 平行背景執行緒數量（`0` = 自動） |
| `BRAUTODRIVE_TARGET_WINDOW` | *（平台預設）* | 以逗號分隔的目標處理程序／視窗名稱（Windows：`RobloxPlayerBeta.exe,Roblox`；Linux：`org.vinegarhq.sober,sober,roblox`） |
| `BRAUTODRIVE_AUTO_FOCUS` | `1` | 設為 `1` 啟用、`0` 停用送出輸入批次前的暫時視窗焦點切換（`Win32WindowFocuser` / `KWinWindowFocuser`） |
| `BRAUTODRIVE_RESTORE_FOCUS` | `1` | 切換焦點送完輸入批次後是否還原先前的視窗與虛擬桌面 |
| `BRAUTODRIVE_FOCUS_SETTLE_MS` | `50`（Win）／`220`（Linux） | 切換至目標視窗後、送出輸入前的等待時間（毫秒） |
| `BRAUTODRIVE_RESTORE_DELAY_MS` | `35`（Win）／`100`（Linux） | 送出輸入後、還原先前視窗焦點前的等待時間（毫秒） |
| `BRAUTODRIVE_X11_DISPLAY` | *（未設定）* | 覆寫 `xdotool` 後端使用的 `DISPLAY` |
| `BRAUTODRIVE_X11_WINDOW` | *（未設定）* | 指定 `xdotool` 後端的目標 X11 視窗 ID |

## 執行測試

```bash
python -m unittest discover -s tests -v
# 若已安裝 pytest 亦可執行：
pytest
```

## 專案結構

```text
BRautodrive/
├── main.py                                  # 程式進入點（直接執行與 PyInstaller 建置目標）
├── pyproject.toml                           # 套件中繼資料與相依性設定
├── requirements.txt                         # 執行時期相依套件
├── build.bat / build.ps1                    # Windows PyInstaller --onefile 建置腳本
├── LICENSE                                  # Mozilla Public License 2.0 (MPL-2.0)
├── profiles/
│   ├── trains.json                          # 列車控制設定檔與線上學習之煞車／牽引曲線
│   ├── regions.json                         # 各螢幕解析度之 HUD 擷取區域設定檔
│   └── settings.json                        # 持久化 ATO 物理、輪詢、顯示與 GoA 設定
├── docs/
│   └── research/
│       └── ato-implementation-and-physics.md # 物理模型與 ATO 控制架構參考文件
├── tests/                                   # 單元測試（ATO、OCR、儀表顯示、設定、區域編輯器、狀態）
└── src/
    └── brautodrive/
        ├── __init__.py                      # 套件版本資訊
        ├── __main__.py                      # `python -m brautodrive` 進入點
        ├── app.py                           # CLI 參數解析（`--regions`）與應用程式啟動
        ├── ato.py                           # 物理模型 ATO 包絡線、收尾停車、PID 與曲線學習
        ├── capture.py                       # 擷取後端（Win32 PrintWindow、mss、DXGI、PipeWire Wayland）
        ├── config.py                        # 預設擷取區域、門檻與輪詢常數
        ├── controls.py                      # 按鍵模擬工作執行緒與街機控速輔助函式
        ├── goa4.py                          # GoA4 自動化路線與選單點擊狀態機
        ├── input_backend.py                 # 按鍵輸入後端（Win32 SendInput、ViGEm X360、PostMessage、DirectInput、evdev+KWin、xdotool）
        ├── ocr.py                           # HUD 影像前處理與號誌／油門條／提示解析器
        ├── ocr_engine.py                    # 處理程序內 libtesseract（ctypes）與像素差異 OCR 快取
        ├── platform_win.py                  # Win32 DPI、Roblox 視窗偵測／幾何與 Tesseract 路徑探索
        ├── pointer_backend.py               # GoA4 滑鼠後端（Win32 SendInput + 焦點切換、evdev、xdotool）
        ├── profiles.py                      # JSON 列車與區域設定檔讀寫
        ├── region_editor.py                 # 互動式 HUD 區域設定檔編輯器 GUI
        ├── settings.py                      # 參數結構、驗證與 JSON 持久化
        ├── status.py                        # 多重狀態標籤計算與去重狀態紀錄緩衝區
        ├── throttle.py                      # 進階段位／無段與雙手柄油門控制器
        ├── ui.py                            # 主 Tkinter 懸浮介面、參數設定對話框與監控迴圈
        └── cab_display/
            ├── etcs_dmi.py                  # ETCS DMI 儀表面板（ERA_ERTMS_015560 風格）
            ├── e233_tims.py                 # JR 東日本 E233 計器モニタ + TIMS 面板
            ├── goa.py                       # GoA2 / GoA3 發車授權與車門策略狀態機
            ├── hotkey.py                    # 跨平台全域組合快捷鍵監聽器
            ├── popout.py                    # 獨立彈出式駕駛室 HUD 視窗
            └── telemetry.py                 # CabTelemetry 遙測快照、GoAMode 與儀表數學輔助
```

## 授權條款

本專案採用 **Mozilla Public License 2.0 (MPL-2.0)** 授權 — 詳見 [LICENSE](LICENSE)。
