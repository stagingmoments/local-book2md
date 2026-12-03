param(
    [switch]$SkipZip
)

$ErrorActionPreference = "Stop"
$appRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$tempDir = Join-Path $appRoot "temp"
$cacheDir = Join-Path $appRoot "cache"
$distDir = Join-Path $appRoot "dist"
$workDir = Join-Path $tempDir "pyinstaller_build"

New-Item -ItemType Directory -Force -Path $tempDir, $cacheDir, $distDir | Out-Null

# Keep all build temp/cache off C: drive
$env:TEMP = $tempDir
$env:TMP = $tempDir
$env:TMPDIR = $tempDir
$env:UV_CACHE_DIR = Join-Path $cacheDir "uv_win"
$env:UV_PYTHON_INSTALL_DIR = Join-Path $cacheDir "uv_python"
$env:PYINSTALLER_CONFIG_DIR = Join-Path $cacheDir "pyinstaller"

$venvPython = Join-Path $appRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPython)) {
    throw "Virtual environment python not found: $venvPython"
}

$hasPyInstaller = Test-Path (Join-Path $appRoot ".venv\Lib\site-packages\PyInstaller")
if (-not $hasPyInstaller) {
    Write-Host "[1/4] Installing PyInstaller into .venv (D: cache isolated)..."
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    & uv pip install --python $venvPython "pyinstaller>=6.10.0"
    $rc = $LASTEXITCODE
    $ErrorActionPreference = $prevEap
    if ($rc -ne 0) { throw "Failed to install PyInstaller (exit $rc)" }
}

Write-Host "[2/4] Building portable LocalBook2MD.exe (--onedir)..."
$prevEap = $ErrorActionPreference
$ErrorActionPreference = "Continue"
& $venvPython -m PyInstaller --noconfirm --clean `
    --workpath $workDir `
    --distpath $distDir `
    (Join-Path $appRoot "packaging\local_book2md.spec")
$buildRc = $LASTEXITCODE
$ErrorActionPreference = $prevEap
if ($buildRc -ne 0) { throw "PyInstaller build failed (exit $buildRc)" }

$bundleDir = Join-Path $distDir "LocalBook2MD"
$exePath = Join-Path $bundleDir "LocalBook2MD.exe"
if (-not (Test-Path $exePath)) {
    throw "Expected built executable not found: $exePath"
}

# Place user-facing README.md right next to LocalBook2MD.exe for immediate visibility
Copy-Item -Force (Join-Path $appRoot "README.md") (Join-Path $bundleDir "README.md")

Write-Host "[3/4] Running headless smoke self-test inside built LocalBook2MD.exe..."
$reportPath = Join-Path $tempDir "self_test_report.json"
if (Test-Path $reportPath) { Remove-Item -Force $reportPath }

$proc = Start-Process -FilePath $exePath `
    -ArgumentList @("--self-test", "--self-test-out", $reportPath) `
    -WorkingDirectory $bundleDir `
    -PassThru
if (-not $proc.WaitForExit(30000)) {
    try { $proc.Kill() } catch {}
    $startupLog = Join-Path $bundleDir "temp\startup_error.log"
    if (Test-Path $startupLog) { Get-Content $startupLog }
    throw "Built LocalBook2MD.exe --self-test timed out after 30s!"
}
if ($proc.ExitCode -ne 0) {
    if (Test-Path $reportPath) { Get-Content $reportPath }
    throw "Built LocalBook2MD.exe --self-test failed with exit code $($proc.ExitCode)"
}
if (-not (Test-Path $reportPath)) {
    throw "Self-test did not write report: $reportPath"
}
$reportJson = Get-Content $reportPath -Raw -Encoding UTF8 | ConvertFrom-Json
if (-not $reportJson.ok) {
    Get-Content $reportPath
    throw "Self-test reported failures!"
}
Write-Host "  Self-test PASSED: imports=$($reportJson.checks.imports), resources=$($reportJson.checks.resources), conversion=$($reportJson.checks.conversion)"

if (-not $SkipZip) {
    Write-Host "[4/4] Packaging dist\LocalBook2MD-win64.zip..."
    $zipPath = Join-Path $distDir "LocalBook2MD-win64.zip"
    if (Test-Path $zipPath) { Remove-Item -Force $zipPath }
    Compress-Archive -Path $bundleDir -DestinationPath $zipPath -CompressionLevel Optimal
    $zipMb = [math]::Round((Get-Item $zipPath).Length / 1MB, 1)
    Write-Host "DONE! Portable package ready: $zipPath ($zipMb MB)"
} else {
    Write-Host "DONE! Portable folder ready: $bundleDir"
}
