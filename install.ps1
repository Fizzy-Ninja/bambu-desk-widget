# Installs Bambu Desk Widget for the current Windows user and adds a Start menu shortcut.
# Run from this folder:  powershell -ExecutionPolicy Bypass -File .\install.ps1
$ErrorActionPreference = "Stop"
$src  = $PSScriptRoot
$dest = Join-Path $env:LOCALAPPDATA "BambuDeskWidget"
$app  = Join-Path $dest "app"
$venv = Join-Path $dest "venv"

if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    Write-Host "Python 3.10+ is required. Install it from https://www.python.org/downloads/ and run this again." -ForegroundColor Red
    exit 1
}

Write-Host "Copying files to $app"
New-Item -ItemType Directory -Force (Join-Path $app "ui") | Out-Null
Copy-Item (Join-Path $src "*.py"), (Join-Path $src "requirements.txt") $app -Force
Copy-Item (Join-Path $src "ui\index.html") (Join-Path $app "ui") -Force

if (-not (Test-Path (Join-Path $venv "Scripts\python.exe"))) {
    Write-Host "Creating Python environment"
    python -m venv $venv
}
Write-Host "Installing packages (this takes a minute the first time)"
& (Join-Path $venv "Scripts\python.exe") -m pip install --quiet --disable-pip-version-check -r (Join-Path $app "requirements.txt")

$pyw = Join-Path $venv "Scripts\pythonw.exe"
$lnk = Join-Path ([Environment]::GetFolderPath("Programs")) "Bambu Desk Widget.lnk"
$sh = (New-Object -ComObject WScript.Shell).CreateShortcut($lnk)
$sh.TargetPath = $pyw
$sh.Arguments = "`"$(Join-Path $app 'app.py')`""
$sh.WorkingDirectory = $app
$sh.Description = "Live stats for your Bambu Lab printer"
$sh.Save()

Write-Host "Installed. Starting the widget..." -ForegroundColor Green
Start-Process $pyw -ArgumentList "`"$(Join-Path $app 'app.py')`"" -WorkingDirectory $app
Write-Host "Next time, open it from the Start menu: Bambu Desk Widget."
