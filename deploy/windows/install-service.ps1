# Registers HearifyBot as a Windows service via NSSM.
# Run from an ELEVATED PowerShell, in the project root:
#   .\deploy\windows\install-service.ps1
#
# Requires NSSM: winget install NSSM.NSSM

$ErrorActionPreference = "Stop"

$ServiceName = "HearifyBot"
$ProjectRoot = (Resolve-Path "$PSScriptRoot\..\..").Path
$Python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$Script = Join-Path $ProjectRoot "app\main.py"
$DataDir = Join-Path $ProjectRoot "data"

if (-not (Test-Path $Python)) {
    throw "Python venv not found: $Python. Run: python -m venv .venv && .\.venv\Scripts\pip install -r requirements.txt"
}
if (-not (Test-Path $Script)) {
    throw "Entry point not found: $Script"
}

$nssm = Get-Command nssm -ErrorAction SilentlyContinue
if (-not $nssm) {
    throw "NSSM not found. Install it: winget install NSSM.NSSM"
}

New-Item -ItemType Directory -Force -Path $DataDir | Out-Null

# Reinstall cleanly if the service already exists.
$existing = & nssm status $ServiceName 2>$null
if ($LASTEXITCODE -eq 0) {
    Write-Host "Service '$ServiceName' exists, reinstalling..."
    & nssm stop $ServiceName | Out-Null
    & nssm remove $ServiceName confirm | Out-Null
    Start-Sleep -Seconds 2
}

Write-Host "Installing service '$ServiceName'..."
& nssm install $ServiceName $Python $Script
& nssm set $ServiceName AppDirectory $ProjectRoot
& nssm set $ServiceName DisplayName "Hearify Telegram Bot"
& nssm set $ServiceName Description "Transcribes Telegram voice messages (guest mode + private chat)."

# stdout/stderr -> files, rotated at 10 MB
& nssm set $ServiceName AppStdout (Join-Path $DataDir "service-out.log")
& nssm set $ServiceName AppStderr (Join-Path $DataDir "service-err.log")
& nssm set $ServiceName AppRotateFiles 1
& nssm set $ServiceName AppRotateOnline 1
& nssm set $ServiceName AppRotateBytes 10485760

# Restart on crash, with backoff
& nssm set $ServiceName AppExit Default Restart
& nssm set $ServiceName AppRestartDelay 5000
& nssm set $ServiceName AppThrottle 10000

# Start with Windows, before login
& nssm set $ServiceName Start SERVICE_AUTO_START

# The model loads into RAM at startup; give it room before "start pending" fails.
& nssm set $ServiceName AppStopMethodConsole 15000

Write-Host "Starting service..."
& nssm start $ServiceName

Start-Sleep -Seconds 3
& nssm status $ServiceName
Write-Host ""
Write-Host "Done. Logs:"
Write-Host "  $DataDir\service-out.log"
Write-Host "  $DataDir\service-err.log"
Write-Host "  $DataDir\bot.log"
Write-Host ""
Write-Host "Useful commands:"
Write-Host "  nssm restart $ServiceName"
Write-Host "  nssm stop $ServiceName"
Write-Host "  nssm remove $ServiceName confirm"
