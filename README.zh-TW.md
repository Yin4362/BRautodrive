# BRautodrive

[English](README.md) | [繁體中文](README.zh-TW.md)

專為 **British Railway**（Roblox）打造的自動駕駛輔助工具，使用 Python、Tkinter、螢幕擷取（`mss`）、OCR（`pytesseract`）與 DirectInput 按鍵模擬（`pydirectinput`）開發。

## 功能特色

- **發車時刻表與自動關門**：監控 `Depart` / `Expt.` 目標發車時間並與遊戲內時鐘比對，到達發車時間時自動按下 `T` 鍵（3 次）。
- **AWS 與車門關閉提示**：監控提示橫幅（`remindUI`），偵測到 `Cancel AWS` 時自動按下 `Q` 確認，並在出現 `Door Closed` 時自動啟動或恢復加速。
- **速限與號誌燈色控制**：
  - 讀取目前車速（`now_speed`）與速限（`speed_limit`），包含黃色預告速限。
  - 偵測號誌燈色（紅燈、單黃燈、雙黃燈／亮燈、綠燈）與號誌距離，依號誌自動套用限速（例如單黃燈限速 45 mph、雙黃燈限速 60 mph、紅燈煞車至 0）。
  - 以 5 mph 為單位，透過 `W`（加速）與 `S`（煞車）自動調整車速。
- **進站減速與月台停車**：
  - 追蹤距離下一站的距離（`arrsta`），進站前分段降速（`60 mph` / `50 mph`），進入 `0.20 mi` 範圍內停用加速，於月台煞停後自動按下 `T` 開門。
- **桌面懸浮控制介面**：深色主題 Tkinter 控制面板，提供偵測開關、自動速限、自動駕駛、視窗置頂、全螢幕（`F11` / `Esc`）以及關門／AWS 按鍵測試功能。

## 系統需求

- **作業系統**：Windows 10 / 11（使用 Win32 DPI／主控台 API 與 `pydirectinput`）
- **Python**：3.10 以上
- **Tesseract OCR**：安裝 [UB-Mannheim Tesseract for Windows](https://github.com/UB-Mannheim/tesseract/wiki) 至 `C:\Program Files\Tesseract-OCR\tesseract.exe`、放置於 `.\Tesseract-OCR\tesseract.exe`，或加入系統 `PATH`
- **螢幕解析度**：`RAW_REGIONS`（[src/brautodrive/config.py](src/brautodrive/config.py)）中的預設擷取座標是針對 **3840×2160（4K）** 校準。若您使用其他解析度或 UI 縮放比例，請於該檔案調整擷取區域座標。

## 安裝與使用（從原始碼執行）

1. 複製專案儲存庫：

   ```bash
   git clone https://github.com/Yin4362/BRautodrive.git
   cd BRautodrive
   ```

2. 建立虛擬環境並安裝相依套件：

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -e .
   ```

   *（或者直接使用 `pip install -r requirements.txt` 安裝相依套件。）*

3. 啟動程式：

   ```powershell
   python main.py
   # 若已透過 `pip install -e .` 安裝，亦可使用：
   python -m brautodrive
   brautodrive
   ```

> **注意：** 視系統設定而定，若遊戲視窗無法接收模擬的 DirectInput 按鍵輸入，您可能需要以系統管理員身分執行腳本或建置好的執行檔。

## 建置獨立執行檔（`--onefile`）

專案提供 **PyInstaller（`--onefile --windowed`）** 建置腳本：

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

## 控制項目

| 控制按鈕 / 快捷鍵 | 功能說明 |
| --- | --- |
| **暫停偵測 / 繼續偵測** | 暫停或繼續所有 OCR 監控、AWS 確認與自動關門 |
| **自動設定: 開 / 關** | 開關自動速限與進站減速規則 |
| **自動駕駛: 開 / 關** | 開關自動 `W` / `S` 車速控制 |
| **測試關門/AWS** | 測試按鍵模擬（連按 `T` × 3，再按 `Q` × 1） |
| **置頂: 開 / 關** | 切換視窗是否永遠置頂 |
| **全螢幕** / `F11` / `Esc` | 切換或退出全螢幕模式 |

## 專案結構

```text
BRautodrive/
├── main.py                        # 程式進入點（直接執行與 PyInstaller 建置目標）
├── pyproject.toml                 # 套件中繼資料與相依性設定
├── requirements.txt               # 執行時期相依套件
├── build.bat                      # Windows CMD PyInstaller --onefile 建置腳本
├── build.ps1                      # Windows PowerShell PyInstaller --onefile 建置腳本
├── LICENSE                        # Mozilla Public License 2.0 (MPL-2.0)
├── .gitignore                     # Python 與 PyInstaller 產物之 Git 忽略規則
├── README.md                      # 專案說明文件（英文）
├── README.zh-TW.md                # 專案說明文件（繁體中文）
└── src/
    └── brautodrive/
        ├── __init__.py            # 套件版本資訊
        ├── __main__.py            # `python -m brautodrive` 進入點
        ├── app.py                 # 應用程式啟動程序
        ├── config.py              # 擷取區域座標與駕駛／OCR 常數設定
        ├── controls.py            # 按鍵模擬與車速／檔位輔助函式
        ├── ocr.py                 # 螢幕擷取、號誌偵測、OCR 與解析器
        ├── platform_win.py        # Win32 DPI／主控台設定與 Tesseract 路徑探索
        └── ui.py                  # Tkinter 懸浮介面與監控迴圈
```

## 授權條款

本專案採用 **Mozilla Public License 2.0 (MPL-2.0)** 授權 — 詳見 [LICENSE](LICENSE)。
