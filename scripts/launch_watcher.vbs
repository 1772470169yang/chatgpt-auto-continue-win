' Zero-flash silent launcher for Windows Task Scheduler (Smart App Control safe).
' Dynamically resolves latest Python / OpenAI.CodexPrimaryRuntime at every boot via run_watcher_bg.ps1.
Option Explicit

Dim fso, sh, scriptDir, psScript, cmd, i, arg, exitCode
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
psScript = fso.BuildPath(scriptDir, "run_watcher_bg.ps1")

cmd = "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File """ & psScript & """"
For i = 0 To WScript.Arguments.Count - 1
    arg = Replace(WScript.Arguments(i), """", "\""")
    cmd = cmd & " """ & arg & """"
Next

' WindowStyle 0 = completely hidden (no console flash), WaitOnReturn = True (so Task Scheduler tracks process lifetime)
exitCode = sh.Run(cmd, 0, True)
WScript.Quit exitCode
