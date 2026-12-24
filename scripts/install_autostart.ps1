param(
    [string]$Message = "Continue",
    [switch]$AllLimits,
    [switch]$WatchActiveUI,
    [switch]$AllowWhenClosed,
    [switch]$NoStart
)

$ErrorActionPreference = 'Stop'

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ProjectRoot = Split-Path -Parent $ScriptDir
$WatcherScript = Join-Path $ProjectRoot "src\chatgpt_auto_continue.py"
$LaunchVbs = Join-Path $ScriptDir "launch_watcher.vbs"
$LogDir = Join-Path $env:USERPROFILE ".chatgpt-auto-continue"
$TaskName = "ChatGPTAutoContinue"

function Resolve-PythonWExe {
    if ($env:CHATGPT_AUTO_CONTINUE_PYTHON -and (Test-Path $env:CHATGPT_AUTO_CONTINUE_PYTHON)) {
        $dir = Split-Path -Parent $env:CHATGPT_AUTO_CONTINUE_PYTHON
        $pyw = Join-Path $dir "pythonw.exe"
        if (Test-Path $pyw) { return $pyw }
        return $env:CHATGPT_AUTO_CONTINUE_PYTHON
    }

    foreach ($cmd in @("pythonw", "python", "python3")) {
        $found = Get-Command $cmd -ErrorAction SilentlyContinue
        if ($found -and $found.Source -and ($found.Source -notlike "*\Microsoft\WindowsApps\*")) {
            $dir = Split-Path -Parent $found.Source
            $pyw = Join-Path $dir "pythonw.exe"
            if (Test-Path $pyw) { return $pyw }
            return $found.Source
        }
    }

    $pyLauncher = Get-Command "py" -ErrorAction SilentlyContinue
    if ($pyLauncher -and $pyLauncher.Source) {
        try {
            $realPy = & $pyLauncher.Source -3 -c "import sys; print(sys.executable)" 2>$null
            if ($realPy -and (Test-Path $realPy.Trim())) {
                $dir = Split-Path -Parent $realPy.Trim()
                $pyw = Join-Path $dir "pythonw.exe"
                if (Test-Path $pyw) { return $pyw }
                return $realPy.Trim()
            }
        } catch {}
    }

    $regPath = "HKCU:\Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
    if (Test-Path $regPath) {
        $pkgs = Get-ChildItem $regPath -ErrorAction SilentlyContinue |
            Where-Object { $_.PSChildName -like "OpenAI.CodexPrimaryRuntime*" } |
            Sort-Object PSChildName -Descending
        foreach ($pkg in $pkgs) {
            $root = (Get-ItemProperty $pkg.PSPath -ErrorAction SilentlyContinue).PackageRootFolder
            if ($root) {
                $pyw = Join-Path $root "dependencies\python\pythonw.exe"
                if (Test-Path $pyw) { return $pyw }
                $py = Join-Path $root "dependencies\python\python.exe"
                if (Test-Path $py) { return $py }
            }
        }
    }

    throw "Python 3 not found. Install Python 3 (winget install Python.Python.3.12) or ensure Windows ChatGPT Desktop is installed."
}

# Stop any existing watcher cleanly
try {
    $existingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($existingTask) {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    }
} catch {}

$pidFile = Join-Path $LogDir "watcher.pid"
if (Test-Path $pidFile) {
    try {
        $oldPid = [int](Get-Content $pidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
        if ($oldPid -gt 0) {
            Stop-Process -Id $oldPid -Force -ErrorAction SilentlyContinue
            Start-Sleep -Milliseconds 300
        }
    } catch {}
}

New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

# Sanity-check Python is available now
$PythonWExe = Resolve-PythonWExe

# Prefer update-resilient hidden launcher (wscript.exe -> run_watcher_bg.ps1 -> latest pythonw.exe)
# so future OpenAI.CodexPrimaryRuntime version folder changes never break auto-start on reboot.
$wscriptExe = (Get-Command "wscript.exe" -ErrorAction SilentlyContinue).Source
$watchFlags = @("--message", "`"$Message`"")
if ($AllLimits) { $watchFlags += "--all-limits" }
if ($WatchActiveUI) { $watchFlags += "--watch-active-ui" }
if ($AllowWhenClosed) { $watchFlags += "--allow-when-closed" }

if ($wscriptExe -and (Test-Path $LaunchVbs)) {
    $execBin = $wscriptExe
    $argLine = (@("//B", "//NoLogo", "`"$LaunchVbs`"") + $watchFlags) -join " "
    $launchDesc = "wscript.exe -> run_watcher_bg.ps1 (dynamic Python discovery, zero console flash)"
} else {
    $execBin = $PythonWExe
    $argLine = (@("-X", "utf8", "`"$WatcherScript`"", "watch") + $watchFlags) -join " "
    $launchDesc = "$PythonWExe (windowless)"
}

$installedViaTask = $false
try {
    $action = New-ScheduledTaskAction -Execute $execBin -Argument $argLine -WorkingDirectory $ProjectRoot
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
    $settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -StartWhenAvailable `
        -MultipleInstances IgnoreNew `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -RestartCount 999 `
        -RestartInterval (New-TimeSpan -Minutes 1)
    $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

    Register-ScheduledTask `
        -TaskName $TaskName `
        -Action $action `
        -Trigger $trigger `
        -Settings $settings `
        -Principal $principal `
        -Description "Auto-continues Windows ChatGPT / Codex Desktop after 5-hour usage limit resets." `
        -Force | Out-Null

    $installedViaTask = $true
    Write-Host "Installed Windows Scheduled Task: $TaskName"

    if (-not $NoStart) {
        Start-ScheduledTask -TaskName $TaskName
        Start-Sleep -Seconds 3
        Write-Host "Started Scheduled Task: $TaskName"
    }
} catch {
    Write-Warning "Scheduled Task registration failed ($($_.Exception.Message)); falling back to HKCU Run registry key..."
    $runKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
    Set-ItemProperty -Path $runKey -Name $TaskName -Value "`"$execBin`" $argLine"
    Write-Host "Installed HKCU Startup Run entry: $TaskName"
    if (-not $NoStart) {
        Start-Process -FilePath $execBin -ArgumentList $argLine -WorkingDirectory $ProjectRoot
        Start-Sleep -Seconds 3
        Write-Host "Started background watcher via $execBin"
    }
}

Write-Host ""
Write-Host "Installation complete!"
Write-Host "  Mode:     $(if ($installedViaTask) { 'Task Scheduler (AtLogOn, Interactive)' } else { 'HKCU Run Registry Key' })"
Write-Host "  Launcher: $launchDesc"
Write-Host "  Python:   $PythonWExe"
Write-Host "  Message:  $Message"
Write-Host "  Logs:     $LogDir\watcher.log"
Write-Host ""
Write-Host "Verify with:"
Write-Host "  .\bin\chatgpt-auto-continue.cmd status"
Write-Host "  .\bin\chatgpt-auto-continue.cmd send-now --dry-run"
