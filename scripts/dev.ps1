$ErrorActionPreference = 'Stop'
Set-Location (Split-Path -Parent $PSScriptRoot)

if (-not (Test-Path 'backend/.venv/Scripts/python.exe')) {
    python -m venv backend/.venv
    if ($LASTEXITCODE -ne 0) { throw 'Python 虚拟环境初始化失败' }
}

& backend/.venv/Scripts/python.exe -m pip install -r backend/requirements-build.txt
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
pnpm --dir frontend install --frozen-lockfile
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

& (Join-Path $PSScriptRoot 'build_backend.ps1')
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
pnpm --dir frontend tauri dev
exit $LASTEXITCODE
