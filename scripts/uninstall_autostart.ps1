param(
    [switch]$RemoveState
)

$ErrorActionPreference = 'Continue'

$TaskName = "ChatGPTAutoContinue"
$LogDir = Join-Path $env:USERPROFILE ".chatgpt-auto-continue"

# 1. Stop and unregister Scheduled Task
try {
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($task) {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
        Write-Host "Removed Scheduled Task: $TaskName"
    }
} catch {}

# 2. Remove HKCU Run fallback key if present
try {
    $runKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
    if (Get-ItemProperty -Path $runKey -Name $TaskName -ErrorAction SilentlyContinue) {
        Remove-ItemProperty -Path $runKey -Name $TaskName -ErrorAction SilentlyContinue
        Write-Host "Removed HKCU Run entry: $TaskName"
    }
} catch {}

# 3. Stop running watcher process
$pidFile = Join-Path $LogDir "watcher.pid"
if (Test-Path $pidFile) {
    try {
        $oldPid = [int](Get-Content $pidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
        if ($oldPid -gt 0) {
            Stop-Process -Id $oldPid -Force -ErrorAction SilentlyContinue
            Write-Host "Stopped watcher process PID $oldPid"
        }
    } catch {}
    Remove-Item $pidFile -Force -ErrorAction SilentlyContinue
}

if ($RemoveState) {
    if (Test-Path $LogDir) {
        Start-Sleep -Milliseconds 300
        Remove-Item -Recurse -Force $LogDir -ErrorAction SilentlyContinue
        Write-Host "Removed state & logs: $LogDir"
    }
}

Write-Host "Uninstall finished."
