#requires -Version 5.1
# Build the Windows GUI bundle (PyInstaller) and the Inno Setup installer.
# Usage:  .\build_win.ps1
# Requires: Python 3.12 in PATH and Inno Setup 6 installed.

$ErrorActionPreference = 'Stop'
Set-Location -Path $PSScriptRoot

Write-Host '== Inventarizer: Windows build =='

# --- version from the tag, pyproject.toml as fallback ---
$ver = $null
try {
    $desc = (git describe --tags --always --dirty 2>$null)
    if ($desc -match '^v?([0-9]+\.[0-9]+\.[0-9]+)') { $ver = $Matches[1] }
    elseif ($desc -match '^v?([0-9]+\.[0-9]+)') { $ver = $Matches[1] }
} catch { }
if (-not $ver) {
    $line = Select-String -Path 'pyproject.toml' -Pattern '^version\s*=\s*"([^"]+)"' | Select-Object -First 1
    if ($line) { $ver = $line.Matches[0].Groups[1].Value }
}
if (-not $ver) { $ver = '0.0.0' }
$parts = @($ver.Split('.'))
$fileParts = @()
for ($i = 0; $i -lt 4; $i++) {
    if ($i -lt $parts.Count -and $parts[$i] -match '^\d+$') { $fileParts += $parts[$i] } else { $fileParts += '0' }
}
$verFile = $fileParts -join '.'
Write-Host "Version: $ver (file version: $verFile)"

# --- venv + deps ---
if (-not (Get-Command python -ErrorAction SilentlyContinue)) { throw 'python not found in PATH' }
if (-not (Test-Path '.venv-build')) { python -m venv .venv-build }
$vpy = Join-Path $PWD '.venv-build\Scripts\python.exe'
if (-not (Test-Path $vpy)) { $vpy = Join-Path $PWD '.venv-build\bin\python' }
& $vpy -m pip install --upgrade pip
& $vpy -m pip install -e ".[gui,scan]" pyinstaller==6.11.1

# --- PyInstaller (one-dir: dist\Inventarizer\) ---
& $vpy -m PyInstaller --noconfirm --clean packaging\windows\inventarizer.spec
if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed' }

# --- Inno Setup ---
$iscc = Get-Command ISCC.exe -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source
if (-not $iscc) {
    $iscc = @(
        "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
        'C:\Program Files (x86)\Inno Setup 6\ISCC.exe',
        'C:\Program Files\Inno Setup 6\ISCC.exe'
    ) | Where-Object { Test-Path $_ } | Select-Object -First 1
}
if (-not $iscc) { throw 'ISCC.exe not found. Install Inno Setup 6 (https://jrsoftware.org/isinfo.php).' }
Write-Host "Using ISCC: $iscc"
& $iscc "/DMyAppVersion=$ver" "/DMyAppVerFile=$verFile" 'packaging\windows\inventarizer.iss'
if ($LASTEXITCODE -ne 0) { throw 'Inno Setup failed' }

Write-Host "Done: packaging\windows\Output\Inventarizer-$ver-setup.exe"
