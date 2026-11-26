Set WshShell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
WshShell.CurrentDirectory = scriptDir
pyw = fso.BuildPath(scriptDir, ".venv\Scripts\pythonw.exe")
If fso.FileExists(pyw) Then
    command = """" & pyw & """"
Else
    command = "pythonw.exe"
End If
args = " """ & scriptDir & "\app.py"""
On Error Resume Next
WshShell.Run command & args, 1, False
If Err.Number <> 0 Then
    Err.Clear
    WshShell.Run "pyw.exe -3" & args, 1, False
End If
If Err.Number <> 0 Then MsgBox "Instale o Python e as dependencias. Consulte o README.", 48, "AI Quotas"
