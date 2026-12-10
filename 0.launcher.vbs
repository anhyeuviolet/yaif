' Chay Yet Another Image Finder khong hien cua so console (ban chay tu source).
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = dir
If fso.FileExists(dir & "\.venv\Scripts\pythonw.exe") And fso.FileExists(dir & "\.venv\.requirements.stamp") Then
  sh.Run """" & dir & "\.venv\Scripts\pythonw.exe"" """ & dir & "\ImageFinder.pyw""", 0, False
Else
  ' Lan dau: can cai thu vien -> hien console de theo doi.
  sh.Run "cmd /c """ & dir & "\run_portable.bat""", 1, False
End If
