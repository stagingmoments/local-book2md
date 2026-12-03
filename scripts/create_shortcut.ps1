$ErrorActionPreference = "Stop"
$appRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if ((Split-Path $appRoot -Leaf) -eq "_internal" -and (Test-Path (Join-Path (Split-Path $appRoot -Parent) "LocalBook2MD.exe"))) {
    $appRoot = Split-Path $appRoot -Parent
}
$desktop = [Environment]::GetFolderPath("Desktop")
$lnkPath = Join-Path $desktop "PDF to Markdown 변환기.lnk"

$portableExe = Join-Path $appRoot "LocalBook2MD.exe"
if (Test-Path $portableExe) {
    $targetExec = $portableExe
    $targetArgs = ""
} else {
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

    $targetExec = $guiPythonCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $targetExec) {
        throw "Could not locate LocalBook2MD.exe or pythonw.exe under $appRoot"
    }
    $targetArgs = '"' + (Join-Path $appRoot "launch_gui.pyw") + '"'
}

$iconPath = Join-Path $appRoot "assets\app_icon.ico"
if (-not (Test-Path $iconPath)) {
    $altIcon = Join-Path $appRoot "_internal\assets\app_icon.ico"
    if (Test-Path $altIcon) { $iconPath = $altIcon }
}

$wsh = New-Object -ComObject WScript.Shell
$sc = $wsh.CreateShortcut($lnkPath)
$sc.TargetPath = $targetExec
$sc.Arguments = $targetArgs
$sc.WorkingDirectory = $appRoot
$sc.WindowStyle = 1
$sc.IconLocation = $iconPath
$sc.Description = "PDF, 스캔북, 이미지 폴더, Word(.docx)를 Markdown으로 변환"
$sc.Save()
Write-Output "Created shortcut: $lnkPath -> $targetExec"
