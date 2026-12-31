' Clearway launcher: starts the app without showing any console window.
' TUN mode needs administrator rights, so the batch file checks the configuration.
Option Explicit
On Error Resume Next

Dim fso, root, shell
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("Shell.Application")
root = fso.GetParentFolderName(WScript.ScriptFullName)

shell.ShellExecute "cmd.exe", "/c """"" & root & "\Clearway.bat""""", root, "open", 0

If Err.Number <> 0 Then
    WScript.Echo "Clearway was not started: launcher error."
End If
