' run-hidden.vbs
' Chạy start-app.ps1 hoàn toàn ẩn (không có cửa sổ PowerShell nào nhấp nháy).
' Run(..., 0, True): 0 = cửa sổ ẩn, True = chờ script xong. Phải chờ: task chỉ được
' coi là còn chạy khi wscript còn sống, nhờ vậy lượt đăng nhập và lượt watchdog
' không chạy chồng nhau trong lúc script đang chờ SQL Server.
Set fso = CreateObject("Scripting.FileSystemObject")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
ps1 = scriptDir & "\start-app.ps1"
Set sh = CreateObject("WScript.Shell")
sh.Run "powershell.exe -NoProfile -ExecutionPolicy Bypass -File """ & ps1 & """", 0, True
