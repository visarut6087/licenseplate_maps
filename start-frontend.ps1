$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'startup-common.ps1')

$node = Get-Command node -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $node) { throw 'Node.js 22 or newer is required. Install it and open a new terminal.' }
$version = & $node.Source --version
$major = [regex]::Match([string]$version, '^v(\d+)\.').Groups[1].Value
if ($LASTEXITCODE -ne 0 -or -not $major -or [int]$major -lt 22) {
    throw 'Node.js 22 or newer is required to run the frontend.'
}
$frontend = Join-Path $PSScriptRoot 'frontend'
$entry = Join-Path $frontend 'server.mjs'
if (-not (Test-Path -LiteralPath $entry -PathType Leaf) -or
    -not (Test-Path -LiteralPath (Join-Path $frontend 'index.html') -PathType Leaf)) {
    throw "Frontend files were not found in '$frontend'. Restore server.mjs and index.html."
}

Assert-StartupPort 'Frontend' 5173
$backendPort = Get-BackendPort
$health = "http://127.0.0.1:$backendPort/api/health"
try {
    $check = Invoke-RestMethod -Uri $health -TimeoutSec 3 -UseBasicParsing
    if ($check.status -ne 'ok') { throw 'Unexpected health response.' }
    Write-Host "Backend health check passed at $health."
} catch {
    Write-Warning "Backend is not ready at $health. The frontend will start. API features become available when the backend is running."
}

& $node.Source $entry
if ($LASTEXITCODE -ne 0) { throw "Frontend stopped with exit code $LASTEXITCODE. Check the server error above." }
