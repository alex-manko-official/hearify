# Restarts the bot as a plain background process (no service).
# For persistence across reboots use install-service.ps1 instead.
#
#   .\deploy\windows\restart.ps1
#   .\deploy\windows\restart.ps1 -Stop

param(
    [switch]$Stop
)

$ErrorActionPreference = "Stop"

$ProjectRoot = (Resolve-Path "$PSScriptRoot\..\..").Path
$Python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$Script = Join-Path $ProjectRoot "app\main.py"
$DataDir = Join-Path $ProjectRoot "data"

New-Item -ItemType Directory -Force -Path $DataDir | Out-Null

function Stop-Bot {
    $procs = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -like "*app\main.py*" -and $_.CommandLine -like "*voice2text*" }
    if (-not $procs) {
        Write-Host "No running bot process."
        return
    }
    foreach ($p in $procs) {
        Write-Host "Stopping PID $($p.ProcessId)"
        Stop-Process -Id $p.ProcessId -Force
    }
    Start-Sleep -Seconds 3
}

if ($Stop) {
    Stop-Bot
    exit 0
}

Stop-Bot

$env:PYTHONIOENCODING = "utf-8"
Write-Host "Starting bot..."
Start-Process -FilePath $Python -ArgumentList $Script `
    -WorkingDirectory $ProjectRoot `
    -RedirectStandardOutput (Join-Path $DataDir "run_stdout.txt") `
    -RedirectStandardError (Join-Path $DataDir "run_stderr.txt") `
    -WindowStyle Hidden

Start-Sleep -Seconds 20
$proc = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -like "*app\main.py*" -and $_.CommandLine -like "*voice2text*" }

if ($proc) {
    Write-Host "Running, PID $($proc.ProcessId -join ', ')"
    Write-Host "Waiting for 'bot @... started' in the log takes ~20-30 s (model warmup)."
    Get-Content (Join-Path $DataDir "run_stdout.txt") -Tail 5 -Encoding UTF8 -ErrorAction SilentlyContinue
} else {
    Write-Error "Process did not start. Check $DataDir\run_stderr.txt"
}
