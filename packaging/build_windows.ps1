# Build ban cai Windows: PyInstaller + model dong goi san + Inno Setup.
# Khong can quyen Admin (chi can Python 3.11+ cai cho user va Inno Setup 6.5+).
#
#   powershell -ExecutionPolicy Bypass -File packaging\build_windows.ps1
#   powershell -ExecutionPolicy Bypass -File packaging\build_windows.ps1 -SkipModels
param(
    [switch]$SkipModels,
    [string]$Python = "py -3.11",
    [string]$Version = ""
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

if (-not $Version) {
    $Version = (Select-String -Path imagefinder\__init__.py -Pattern '__version__ = "(.+)"').Matches[0].Groups[1].Value
}
Write-Host "== Yet Another Image Finder $Version =="

$venv = Join-Path $Root ".venv-build"
if (-not (Test-Path "$venv\Scripts\python.exe")) {
    Invoke-Expression "$Python -m venv `"$venv`""
}
$py = "$venv\Scripts\python.exe"
& $py -m pip install --upgrade pip wheel setuptools
& $py -m pip install --extra-index-url https://download.pytorch.org/whl/cpu torch torchvision -r requirements.txt -r requirements-dev.txt
if ($LASTEXITCODE -ne 0) { throw "pip install failed" }

& $py -m pytest -q tests
if ($LASTEXITCODE -ne 0) { throw "tests failed" }

& $py -m PyInstaller packaging\ImageFinder.spec --noconfirm --clean
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }
$dist = Join-Path $Root "dist\ImageFinder"

# VC++ runtime dat canh exe (app-local) -> may dich khong can cai VC++ Redistributable (can Admin).
foreach ($dll in "msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll", "vcruntime140.dll", "vcruntime140_1.dll", "concrt140.dll", "vcomp140.dll") {
    $src = Join-Path $env:WINDIR "System32\$dll"
    if ((Test-Path $src) -and -not (Test-Path (Join-Path $dist $dll))) { Copy-Item $src $dist }
}

if (-not $SkipModels) {
    & $py packaging\fetch_models.py --out "$dist\models"
    if ($LASTEXITCODE -ne 0) { throw "fetch models failed" }
}

$iscc = @(
    "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
    "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
    "$env:ProgramFiles\Inno Setup 6\ISCC.exe"
) | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $iscc) {
    Write-Warning "Khong tim thay Inno Setup 6 (ISCC.exe). Ban chay duoc nam o $dist"
    exit 0
}
& $iscc "/DAppVersion=$Version" installer\ImageFinder.iss
if ($LASTEXITCODE -ne 0) { throw "ISCC failed" }
$setup = Join-Path $Root "dist\ImageFinder-Setup-$Version.exe"
$hash = (Get-FileHash $setup -Algorithm SHA256).Hash.ToLowerInvariant()
$sums = Join-Path $Root "dist\SHA256SUMS.txt"
[System.IO.File]::WriteAllText($sums, "$hash  $(Split-Path -Leaf $setup)`n", (New-Object System.Text.UTF8Encoding $false))
Write-Host "Xong: $setup (SHA256: $hash)"
