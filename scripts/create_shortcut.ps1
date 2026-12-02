$ErrorActionPreference = "Stop"
$appRoot = "D:\AI_Tools\pdf_to_markdown_app"
$desktop = [Environment]::GetFolderPath("Desktop")
$lnkPath = Join-Path $desktop "PDF to Markdown 변환기.lnk"

# Use true Windows GUI-subsystem pythonw.exe from managed Python so uv's console shim never spawns a black window.
$guiPythonCandidates = @()
$preferredGuiPython = Join-Path $appRoot ".uv_python\cpython-3.11-windows-x86_64-none\pythonw.exe"
if (Test-Path $preferredGuiPython) {
    $guiPythonCandidates += $preferredGuiPython
}
$managedGuiPythons = Get-ChildItem (Join-Path $appRoot ".uv_python") -Directory -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -like "cpython-3.11*-windows-x86_64-none" } |
    ForEach-Object { Join-Path $_.FullName "pythonw.exe" } |
    Where-Object { Test-Path $_ }
$guiPythonCandidates += $managedGuiPythons
$guiPythonCandidates += (Join-Path $appRoot ".venv\Scripts\pythonw.exe")

$targetPythonw = $guiPythonCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $targetPythonw) {
    throw "Could not locate pythonw.exe under $appRoot"
}

$wsh = New-Object -ComObject WScript.Shell
$sc = $wsh.CreateShortcut($lnkPath)
$sc.TargetPath = $targetPythonw
$sc.Arguments = '"' + (Join-Path $appRoot "launch_gui.pyw") + '"'
$sc.WorkingDirectory = $appRoot
$sc.WindowStyle = 1
$sc.IconLocation = Join-Path $appRoot "assets\app_icon.ico"
$sc.Description = "PDF, 스캔북, 이미지 폴더, Word(.docx)를 Markdown으로 변환"
$sc.Save()
Write-Output "Created shortcut: $lnkPath -> $targetPythonw"
