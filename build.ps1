# Build a portable, windowed TokenStep with PyInstaller and package it for sharing.
# Output:
#   dist\TokenStep\TokenStep.exe    no-console system-tray app (onedir layout)
#   dist\TokenStep\_internal\       Python runtime + dependencies, loaded in place
#   dist\TokenStep-<ver>-win64.zip  shareable portable package (app folder + README)
#
# Why onedir and not onefile: a onefile exe unpacks its whole 32 MB payload into
# %TEMP% on every launch -- 1600+ files, each one scanned by endpoint security --
# which measured 15-17 s just to reach main(). The onedir layout loads those files
# in place and starts in ~1.0 s, exactly the cost of importing the app in plain
# Python. The download stays the same size (the zip compresses to ~32 MB either
# way); only the extracted footprint grows.
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

# Read version from the package.
$version = (python -c "import tokenstep,sys; sys.stdout.write(tokenstep.__version__)")
if (-not $version) { Write-Error "Could not read version"; exit 1 }
Write-Host "Building TokenStep $version ..."

# pip and PyInstaller both write progress/warnings to stderr, and with
# $ErrorActionPreference = "Stop" PowerShell turns any native stderr line into a
# terminating NativeCommandError -- aborting a perfectly healthy build. Run native
# tools with the preference relaxed and judge them by their exit code instead.
function Invoke-Native {
    param([string]$What, [scriptblock]$Command)
    $previousPreference = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    & $Command
    $code = $LASTEXITCODE
    $ErrorActionPreference = $previousPreference
    if ($code -ne 0) { Write-Error "$What failed (exit $code)"; exit 1 }
}

Write-Host "Installing build dependencies..."
Invoke-Native "pip install" { python -m pip install --quiet --upgrade pyinstaller pystray Pillow tzdata }

Write-Host "Generating application icon (app.ico) from the v0.1.5 design..."
Invoke-Native "icon generation" { python -c "from tokenstep import appicon; appicon.save_ico('app.ico')" }

Write-Host "Running PyInstaller (onedir)..."
Invoke-Native "PyInstaller" {
    python -m PyInstaller --noconfirm --clean --onedir --windowed `
      --name TokenStep `
      --icon app.ico `
      --collect-submodules tokenstep `
      --collect-submodules pystray `
      --hidden-import pystray._win32 `
      tokenstep_app.py
}

$appDir = Join-Path $root "dist\TokenStep"
$exe = Join-Path $appDir "TokenStep.exe"
if (-not (Test-Path $exe)) { Write-Error "Build finished but $exe is missing"; exit 1 }
if (-not (Test-Path (Join-Path $appDir "_internal"))) {
    Write-Error "Build finished but $appDir\_internal is missing (not a onedir build?)"; exit 1
}
$appMb = [math]::Round(((Get-ChildItem $appDir -Recurse -File | Measure-Object -Property Length -Sum).Sum) / 1MB, 1)
Write-Host "Built $appDir ($appMb MB on disk)"

# Package a shareable portable zip: the app folder plus the README beside it, so
# extracting drops one tidy TokenStep\ directory rather than 1600 loose files.
Write-Host "Packaging portable zip..."
$stage = Join-Path $root "dist\TokenStep-$version-win64"
if (Test-Path $stage) { Remove-Item -Recurse -Force $stage }
New-Item -ItemType Directory -Path $stage | Out-Null
Copy-Item $appDir (Join-Path $stage "TokenStep") -Recurse
Copy-Item (Join-Path $root "README.md") (Join-Path $stage "README.md")

$zip = Join-Path $root "dist\TokenStep-$version-win64.zip"
if (Test-Path $zip) { Remove-Item -Force $zip }
Compress-Archive -Path (Join-Path $stage "*") -DestinationPath $zip

# LL-032: never trust a package by construction -- read the artifact back and
# assert the layout the updater and the user both depend on. Compress-Archive
# writes backslash entry separators on Windows PowerShell, so normalize first.
Add-Type -AssemblyName System.IO.Compression.FileSystem
$archive = [System.IO.Compression.ZipFile]::OpenRead($zip)
try {
    $entries = $archive.Entries | ForEach-Object { $_.FullName.Replace('\', '/') }
} finally {
    $archive.Dispose()
}
foreach ($required in @("TokenStep/TokenStep.exe", "README.md")) {
    if ($entries -notcontains $required) {
        Write-Error "Packaged zip is missing $required"; exit 1
    }
}
if (-not ($entries | Where-Object { $_ -like "TokenStep/_internal/*" })) {
    Write-Error "Packaged zip has no TokenStep/_internal payload -- the app would not start"; exit 1
}
Write-Host "Verified zip layout: TokenStep/TokenStep.exe + _internal ($($entries.Count) entries)"

$zipMb = [math]::Round((Get-Item $zip).Length / 1MB, 1)
Write-Host "Packaged $zip ($zipMb MB)"
Write-Host "Done. Share dist\TokenStep-$version-win64.zip with the community."
