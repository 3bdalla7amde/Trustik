param(
    [switch]$Install,
    [switch]$Check,
    [switch]$Media,
    [ValidateRange(1, 65535)][int]$Port = 8000
)

$ErrorActionPreference = 'Stop'
$backendPath = Join-Path $PSScriptRoot 'backend_v0.3.2/backend'
$pythonPath = Join-Path $backendPath '.venv/Scripts/python.exe'
if (!(Test-Path -LiteralPath $pythonPath)) {
    if (!$Install) { throw 'Run Start-TikTrust.ps1 -Install first to prepare the v0.4 environment.' }
    & python.exe -m venv (Join-Path $backendPath '.venv')
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
$launchArgs = @('--port', $Port)
if ($Install) { $launchArgs += '--install' }
if ($Check) { $launchArgs += '--check' }
if ($Media) { $launchArgs += '--media' }
$savedRevision = $env:TIKTRUST_SOURCE_REVISION
try {
    $revision = & git.exe -C $PSScriptRoot rev-parse --verify HEAD 2>$null
    if ($LASTEXITCODE -eq 0 -and !$savedRevision) {
        $runtimeChanges = & git.exe -C $PSScriptRoot status --porcelain -- extension backend_v0.3.2/backend shared Start-TikTrust.ps1
        if ($LASTEXITCODE -eq 0 -and !$runtimeChanges) { $env:TIKTRUST_SOURCE_REVISION = $revision }
    }
    Push-Location -LiteralPath $backendPath
    try {
        & $pythonPath -m scripts.launch @launchArgs
        exit $LASTEXITCODE
    } finally { Pop-Location }
} finally {
    $env:TIKTRUST_SOURCE_REVISION = $savedRevision
}
