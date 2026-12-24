param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$WatchArgs
)

$ErrorActionPreference = 'Stop'

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ProjectRoot = Split-Path -Parent $ScriptDir
$WatcherScript = Join-Path $ProjectRoot "src\chatgpt_auto_continue.py"
$LogDir = Join-Path $env:USERPROFILE ".chatgpt-auto-continue"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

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

    throw "Python 3 not found (checked PATH, py launcher, and OpenAI.CodexPrimaryRuntime)."
}

try {
    $pyw = Resolve-PythonWExe
} catch {
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -Path (Join-Path $LogDir "watcher.log") -Value "[$ts] BOOTSTRAP ERROR: $($_.Exception.Message)" -Encoding UTF8
    exit 1
}

function Quote-Arg([string]$s) {
    if ($null -eq $s -or $s -eq "") { return '""' }
    if ($s -notmatch '[\s"]') { return $s }
    return '"' + ($s -replace '(\\*)"', '$1$1\"' -replace '(\\+)$', '$1$1') + '"'
}

$argList = @("-X", "utf8", $WatcherScript, "watch") + $WatchArgs
$argLine = ($argList | ForEach-Object { Quote-Arg $_ }) -join " "

$p = Start-Process -FilePath $pyw -ArgumentList $argLine -WorkingDirectory $ProjectRoot -PassThru -Wait
exit $p.ExitCode
