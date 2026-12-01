Option Explicit
Dim fso, shell, base, exe
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
base = fso.GetParentFolderName(WScript.ScriptFullName)
exe = fso.BuildPath(base, "Alzahra-Student\Alzahra-Student.exe")
If fso.FileExists(exe) Then
  shell.Run Chr(34) & exe & Chr(34), 0, False
End If
