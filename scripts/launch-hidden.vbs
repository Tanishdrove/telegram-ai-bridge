Set fso = CreateObject("Scripting.FileSystemObject")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
startPs1 = fso.BuildPath(scriptDir, "start-bridge.ps1")
cmd = "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File """ & startPs1 & """"
Set shell = CreateObject("WScript.Shell")
exitCode = shell.Run(cmd, 0, True)
WScript.Quit exitCode
