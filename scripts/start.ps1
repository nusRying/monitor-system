#!/usr/bin/env pwsh
# Launch the monitor worker + dashboard together using the existing
# amazon-research Conda environment.
#
# Usage:
#   .\scripts\start.ps1            # background worker + dashboard
#   .\scripts\start.ps1 -Once      # single round + exit
#   .\scripts\start.ps1 -WorkerOnly
#   .\scripts\start.ps1 -ServerOnly

[CmdletBinding()]
param(
    [switch]$Once,
    [switch]$WorkerOnly,
    [switch]$ServerOnly
)

$ErrorActionPreference = "Stop"

# Activate the existing conda environment - no new env is created.
$envName = "amazon-research"

if (-not $WorkerOnly) {
    Write-Host "==> launching dashboard on http://127.0.0.1:8765"
    $server = Start-Process -FilePath "conda" `
        -ArgumentList @("run", "-n", $envName, "monitor-server") `
        -PassThru -NoNewWindow
    Write-Host "    dashboard pid=$($server.Id)"
}

if (-not $ServerOnly) {
    Write-Host "==> launching worker"
    $workerArgs = @("run", "-n", $envName, "monitor-worker")
    if ($Once) { $workerArgs += "--once" }
    $worker = Start-Process -FilePath "conda" `
        -ArgumentList $workerArgs `
        -PassThru -NoNewWindow
    Write-Host "    worker pid=$($worker.Id)"
}

Write-Host ""
Write-Host "Tip: stop the worker with:"
Write-Host "  monitor-cli list"
Write-Host "Then Ctrl-C in this terminal or:"
Write-Host "  Get-Process -Name 'python' | Where-Object { `$_.MainWindowTitle -like '*monitor*' } | Stop-Process"
