param(
    [switch]$CoreOnly
)

$ErrorActionPreference = 'Stop'
$venv = Join-Path $PSScriptRoot '.venv'
$python = Join-Path $venv 'Scripts/python.exe'
if ($IsLinux -or $IsMacOS) { $python = Join-Path $venv 'bin/python' }
$env:UV_CACHE_DIR = "$PSScriptRoot/.cache/uv"
$env:UV_PYTHON_INSTALL_DIR = "$PSScriptRoot/.python"
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) { throw 'Install uv first: https://docs.astral.sh/uv/getting-started/installation/' }
if (Test-Path $venv) {
    if (-not (Test-Path $python -PathType Leaf)) {
        throw 'The existing .venv is incomplete or belongs to another OS. Move it aside and rerun setup.ps1.'
    }
    & $python -V
    if ($LASTEXITCODE -ne 0) {
        throw 'The existing .venv cannot run on this machine. Move it aside and rerun setup.ps1.'
    }
} else {
    uv python install --no-bin --no-registry 3.11
    if ($LASTEXITCODE -ne 0) { throw 'Could not install Python' }
    uv venv --python 3.11 $venv
    if ($LASTEXITCODE -ne 0) { throw 'Could not create the virtual environment' }
}
if ($CoreOnly) {
    uv pip install --python $python -r (Join-Path $PSScriptRoot 'backend/requirements-core.txt')
} else {
    uv pip install --python $python -r (Join-Path $PSScriptRoot 'backend/requirements.txt')
}
if ($LASTEXITCODE -ne 0) { throw 'Could not install dependencies' }
if ($CoreOnly) {
    Write-Host 'Core API/UI environment is ready (model packages and artifacts were skipped).'
    exit 0
}
if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {
    Write-Host 'NVIDIA GPU detected: installing PyTorch CUDA 12.8 runtime.'
    uv pip install --python $python --index-url https://download.pytorch.org/whl/cu128 `
        'torch==2.11.0+cu128' 'torchvision==0.26.0+cu128'
    if ($LASTEXITCODE -ne 0) { throw 'Could not install the PyTorch CUDA runtime' }
} else {
    Write-Host 'No NVIDIA GPU detected: PyTorch will use CPU.'
}
Push-Location $PSScriptRoot
try {
    & $python -m backend.download_models
    if ($LASTEXITCODE -ne 0) { throw 'Could not download the OCR base model' }
} finally {
    Pop-Location
}
Write-Host 'Ready: run start-backend.ps1 and start-frontend.ps1 in separate terminals.'
