Option Explicit
If WScript.Arguments.Count < 1 Then WScript.Quit 1
Dim sh, ps1, cmd
ps1 = WScript.Arguments(0)
Set sh = CreateObject("WScript.Shell")
cmd = "powershell.exe -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File """ & ps1 & """"
WScript.Quit sh.Run(cmd, 0, True)