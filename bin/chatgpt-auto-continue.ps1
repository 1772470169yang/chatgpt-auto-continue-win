param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$CliArgs
)

$ErrorActionPreference = 'Stop'
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ProjectRoot = Split-Path -Parent $ScriptDir
$WatcherScript = Join-Path $ProjectRoot "src\chatgpt_auto_continue.py"

function Resolve-PythonExe {
    if ($env:CHATGPT_AUTO_CONTINUE_PYTHON -and (Test-Path $env:CHATGPT_AUTO_CONTINUE_PYTHON)) {
        return $env:CHATGPT_AUTO_CONTINUE_PYTHON
    }

    # 1. Standard Python on PATH (skipping Microsoft Store execution alias stub)
    foreach ($cmd in @("python", "python3")) {
        $found = Get-Command $cmd -ErrorAction SilentlyContinue
        if ($found -and $found.Source -and ($found.Source -notlike "*\Microsoft\WindowsApps\*")) {
            return $found.Source
        }
    }

    # 2. Windows Python Launcher (py.exe)
    $pyLauncher = Get-Command "py" -ErrorAction SilentlyContinue
    if ($pyLauncher -and $pyLauncher.Source) {
        try {
            $realPy = & $pyLauncher.Source -3 -c "import sys; print(sys.executable)" 2>$null
            if ($realPy -and (Test-Path $realPy.Trim())) {
                return $realPy.Trim()
            }
        } catch {}
    }

    # 3. Fallback: OpenAI.CodexPrimaryRuntime bundled Python (ships with Windows ChatGPT Desktop)
    $regPath = "HKCU:\Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
    if (Test-Path $regPath) {
        $pkgs = Get-ChildItem $regPath -ErrorAction SilentlyContinue |
            Where-Object { $_.PSChildName -like "OpenAI.CodexPrimaryRuntime*" } |
            Sort-Object PSChildName -Descending
        foreach ($pkg in $pkgs) {
            $root = (Get-ItemProperty $pkg.PSPath -ErrorAction SilentlyContinue).PackageRootFolder
            if ($root) {
                $cand = Join-Path $root "dependencies\python\python.exe"
                if (Test-Path $cand) { return $cand }
            }
        }
    }

    throw "Python 3 not found. Install Python 3 (winget install Python.Python.3.12) or ensure Windows ChatGPT Desktop is installed."
}

$PythonExe = Resolve-PythonExe
$env:PYTHONUTF8 = "1"
& $PythonExe $WatcherScript @CliArgs
exit $LASTEXITCODE
