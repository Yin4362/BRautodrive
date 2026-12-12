@echo off
setlocal enabledelayedexpansion

REM Build standalone Windows executable for BRautodrive using PyInstaller (--onefile)
REM Usage:
REM   build.bat                  Build without bundling Tesseract-OCR (uses system install)
REM   build.bat --bundle-ocr     Also bundle local .\Tesseract-OCR or C:\Program Files\Tesseract-OCR

set "ROOT_DIR=%~dp0"
if "%ROOT_DIR:~-1%"=="\" set "ROOT_DIR=%ROOT_DIR:~0,-1%"
pushd "%ROOT_DIR%" >nul

set "APP_NAME=BRautodrive"
set "ENTRY_SCRIPT=%ROOT_DIR%\main.py"
set "BUNDLE_OCR=0"
set "OCR_DIR="

if /i "%~1"=="--bundle-ocr" set "BUNDLE_OCR=1"

where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python was not found in PATH.
    popd >nul
    exit /b 1
)

python -m PyInstaller --version >nul 2>&1
if errorlevel 1 (
    echo [INFO] PyInstaller not found. Installing PyInstaller...
    python -m pip install --upgrade pyinstaller
    if errorlevel 1 (
        echo [ERROR] Failed to install PyInstaller.
        popd >nul
        exit /b 1
    )
)

set "EXTRA_ARGS="
if "%BUNDLE_OCR%"=="1" (
    if exist "%ROOT_DIR%\Tesseract-OCR\tesseract.exe" (
        set "OCR_DIR=%ROOT_DIR%\Tesseract-OCR"
    ) else if exist "C:\Program Files\Tesseract-OCR\tesseract.exe" (
        set "OCR_DIR=C:\Program Files\Tesseract-OCR"
    ) else (
        echo [ERROR] --bundle-ocr specified, but Tesseract-OCR was not found in .\Tesseract-OCR or C:\Program Files\Tesseract-OCR.
        popd >nul
        exit /b 1
    )
    echo [INFO] Bundling Tesseract-OCR from "!OCR_DIR!"
    set "EXTRA_ARGS=--add-data "!OCR_DIR!;Tesseract-OCR""
)

echo [INFO] Building %APP_NAME%.exe (--onefile --windowed)...
python -m PyInstaller ^
    --noconfirm ^
    --clean ^
    --onefile ^
    --windowed ^
    --name "%APP_NAME%" ^
    --paths "%ROOT_DIR%\src" ^
    --add-data "%ROOT_DIR%\profiles\trains.json;profiles" ^
    --add-data "%ROOT_DIR%\profiles\regions.json;profiles" ^
    --add-data "%ROOT_DIR%\profiles\electrification.json;profiles" ^
    --collect-data tzdata ^
    --hidden-import=PIL._tkinter_finder ^
    !EXTRA_ARGS! ^
    "%ENTRY_SCRIPT%"

if errorlevel 1 (
    echo [ERROR] Build failed.
    popd >nul
    exit /b 1
)

echo.
echo [SUCCESS] Output binary: dist\%APP_NAME%.exe
popd >nul
endlocal
