param(
    [switch]$DryRun,
    [switch]$Force
)

$ErrorActionPreference = "Stop"
$appRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$cliArgs = @("--setup-engine")
if ($DryRun) { $cliArgs += "--dry-run" }
if ($Force) { $cliArgs += "--force" }

$portableExe = Join-Path $appRoot "LocalBook2MD.exe"
$venvPython = Join-Path $appRoot ".venv\Scripts\python.exe"

if (Test-Path $venvPython) {
    & $venvPython -m pdf_to_md.cli @cliArgs
    exit $LASTEXITCODE
} elseif (Test-Path $portableExe) {
    & $portableExe @cliArgs
    exit $LASTEXITCODE
} else {
    Write-Error "실행 가능한 Python(.venv) 또는 LocalBook2MD.exe를 찾지 못했습니다: $appRoot"
    exit 1
}
