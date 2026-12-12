<#
.SYNOPSIS
    Build a standalone Windows executable for BRautodrive using PyInstaller (--onefile).

.PARAMETER BundleTesseract
    Bundle Tesseract-OCR into the single-file executable.

.PARAMETER TesseractPath
    Optional custom path to the Tesseract-OCR directory (used with -BundleTesseract).

.PARAMETER Clean
    Remove previous build/ and dist/ directories before building.

.EXAMPLE
    .\build.ps1
    .\build.ps1 -BundleTesseract
    .\build.ps1 -BundleTesseract -TesseractPath "C:\Program Files\Tesseract-OCR" -Clean
#>

param(
    [switch]$BundleTesseract,
    [string]$TesseractPath = "",
    [switch]$Clean
)

$ErrorActionPreference = "Stop"

$RootDir = $PSScriptRoot
$AppName = "BRautodrive"
$EntryScript = Join-Path $RootDir "main.py"

Push-Location $RootDir
try {
    if ($Clean) {
        foreach ($dir in @("build", "dist")) {
            if (Test-Path $dir) {
                Remove-Item -Recurse -Force $dir
            }
        }
        if (Test-Path "$AppName.spec") {
            Remove-Item -Force "$AppName.spec"
        }
    }

    $python = Get-Command python -ErrorAction SilentlyContinue
    if (-not $python) {
        Write-Error "Python was not found in PATH."
        exit 1
    }

    & python -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('PyInstaller') else 1)"
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[INFO] PyInstaller not found. Installing PyInstaller..."
        & python -m pip install --upgrade pyinstaller
        if ($LASTEXITCODE -ne 0) {
            Write-Error "Failed to install PyInstaller (exit code $LASTEXITCODE)."
            exit $LASTEXITCODE
        }
    }

    $pyiArgs = @(
        "-m", "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--name", $AppName,
        "--paths", (Join-Path $RootDir "src"),
        "--add-data", "$(Join-Path $RootDir 'profiles\trains.json');profiles",
        "--add-data", "$(Join-Path $RootDir 'profiles\regions.json');profiles",
        "--add-data", "$(Join-Path $RootDir 'profiles\electrification.json');profiles",
        "--collect-data", "tzdata",
        "--hidden-import=PIL._tkinter_finder"
    )

    if ($BundleTesseract) {
        if ([string]::IsNullOrWhiteSpace($TesseractPath)) {
            $localTess = Join-Path $RootDir "Tesseract-OCR"
            if (Test-Path (Join-Path $localTess "tesseract.exe")) {
                $TesseractPath = (Resolve-Path $localTess).Path
            } elseif (Test-Path "C:\Program Files\Tesseract-OCR\tesseract.exe") {
                $TesseractPath = "C:\Program Files\Tesseract-OCR"
            } else {
                Write-Error "Tesseract-OCR not found. Install it or specify -TesseractPath."
                exit 1
            }
        } elseif (-not (Test-Path (Join-Path $TesseractPath "tesseract.exe"))) {
            Write-Error "tesseract.exe not found in '$TesseractPath'."
            exit 1
        }

        Write-Host "[INFO] Bundling Tesseract-OCR from $TesseractPath"
        $pyiArgs += @("--add-data", "${TesseractPath};Tesseract-OCR")
    }

    $pyiArgs += $EntryScript

    Write-Host "[INFO] Building $AppName.exe (--onefile --windowed)..."
    & python @pyiArgs

    if ($LASTEXITCODE -ne 0) {
        Write-Error "PyInstaller build failed with exit code $LASTEXITCODE."
        exit $LASTEXITCODE
    }

    Write-Host ""
    Write-Host "[SUCCESS] Output binary: dist\$AppName.exe"
} finally {
    Pop-Location
}
