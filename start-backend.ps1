$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'startup-common.ps1')

Push-Location -LiteralPath $PSScriptRoot
try {
    $windows = -not ($IsLinux -or $IsMacOS)
    $python = Join-Path $PSScriptRoot $(if ($windows) { '.venv/Scripts/python.exe' } else { '.venv/bin/python' })
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
        throw 'Project Python was not found. Run setup.ps1 on this computer first.'
    }
    $port = Get-BackendPort
    Assert-StartupPort 'Backend' $port

    if ($windows) { $account = [Security.Principal.WindowsIdentity]::GetCurrent().User }
    $envFile = Join-Path $PSScriptRoot '.env'
    if (Test-Path -LiteralPath $envFile) {
        $item = Get-Item -LiteralPath $envFile -Force
        if ($item.PSIsContainer) { throw 'Expected .env to be a regular file.' }
        if ($windows) { Assert-PrivateData $item $account }
        try { [IO.File]::OpenRead($envFile).Dispose() }
        catch { throw 'Backend cannot read .env. Check its file permissions.' }
    }

    $directories = @(Get-DataDirectories $PSScriptRoot)
    foreach ($directory in $directories) {
        if (-not $windows) { [void][IO.Directory]::CreateDirectory($directory) }
        if (-not (Test-Path -LiteralPath $directory -PathType Container)) {
            throw "Missing backend data directory '$directory'. Run setup-security.ps1 on Windows."
        }
        if ($windows) { Assert-PrivateData (Get-Item -LiteralPath $directory -Force) $account }
        Assert-WritableDirectory $directory
    }
    foreach ($database in 'index.sqlite3', 'cameras.sqlite3') {
        foreach ($suffix in '', '-wal', '-shm', '-journal') {
            $file = Join-Path $directories[0] ($database + $suffix)
            if (-not (Test-Path -LiteralPath $file)) { continue }
            $item = Get-Item -LiteralPath $file -Force
            if ($windows) { Assert-PrivateData $item $account }
            try { [IO.File]::Open($file, 'Open', 'ReadWrite', 'ReadWrite').Dispose() }
            catch { throw "Backend cannot read and write '$file'. Check permissions and whether it is locked." }
        }
    }

    @'
import cv2, numpy, PIL, uvicorn, xlsxwriter
from zoneinfo import ZoneInfo
ZoneInfo('Asia/Bangkok')
import backend.app
'@ | & $python -
    if ($LASTEXITCODE -ne 0) {
        throw 'Backend preflight failed. Check the Python error above, verify the process settings, and run setup.ps1 if dependencies are missing.'
    }
    Write-Host "Starting backend at http://127.0.0.1:$port/ (Ctrl+C to stop)."
    & $python -m uvicorn backend.app:app --host 127.0.0.1 --port $port
    if ($LASTEXITCODE -ne 0) { throw "Backend stopped with exit code $LASTEXITCODE. Check the server error above." }
} finally {
    Pop-Location
}
