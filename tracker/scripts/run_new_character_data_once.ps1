$ErrorActionPreference = "Stop"

$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$reportsDir = Join-Path $projectRoot "reports"
$logPath = Join-Path $reportsDir "new-character-data.log"
$python = "C:\Python314\python.exe"
$runScript = Join-Path $projectRoot "master.py"
$outputDir = Join-Path $projectRoot "fallback_dist"

New-Item -ItemType Directory -Force -Path $reportsDir | Out-Null
Add-Content -LiteralPath $logPath -Value ("`n[{0:yyyy-MM-dd HH:mm:ss zzz}] scheduled new-character data run" -f (Get-Date))

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw "Python executable not found: $python"
}
if (-not (Test-Path -LiteralPath $runScript -PathType Leaf)) {
    throw "Master export script not found: $runScript"
}

Push-Location $projectRoot
try {
    & $python $runScript --auto-update --output $outputDir *>> $logPath
    $exitCode = $LASTEXITCODE
} finally {
    Pop-Location
}

Add-Content -LiteralPath $logPath -Value ("[{0:yyyy-MM-dd HH:mm:ss zzz}] exit code {1}" -f (Get-Date), $exitCode)
exit $exitCode
