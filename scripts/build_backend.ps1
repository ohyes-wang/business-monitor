param([string]$OutputRoot)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
if ($OutputRoot) {
    $OutputRoot = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputRoot)
}
Set-Location -LiteralPath $root

$py = Join-Path $root "backend\.venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    throw "未找到后端虚拟环境: $py"
}

$sidecarName = 'monitor-backend-x86_64-pc-windows-msvc'
if ($OutputRoot) {
    $outDir = Join-Path $OutputRoot 'dist'
    $workDir = Join-Path $OutputRoot 'work'
    $specDir = Join-Path $OutputRoot 'spec'
} else {
    $outDir = Join-Path $root 'frontend\src-tauri\binaries'
    $workDir = Join-Path $root 'build\pyinstaller'
    $specDir = Join-Path $root 'build'
}
[void][System.IO.Directory]::CreateDirectory($outDir)

$previousPyInstallerConfigDir = $env:PYINSTALLER_CONFIG_DIR
try {
    # --clean 也会清理 PyInstaller 缓存，统一使用工作目录内的隔离缓存，避免写入或引用用户目录路径。
    $env:PYINSTALLER_CONFIG_DIR = if ($OutputRoot) {
        Join-Path $OutputRoot 'cache'
    } else {
        Join-Path $workDir 'cache'
    }

    & $py -m PyInstaller `
        --noconfirm `
        --clean `
        --onefile `
        --noconsole `
        --name $sidecarName `
        --distpath $outDir `
        --workpath $workDir `
        --specpath $specDir `
        --paths "." `
        --hidden-import "uvicorn.logging" `
        --hidden-import "uvicorn.loops.auto" `
        --hidden-import "uvicorn.protocols.http.auto" `
        --hidden-import "uvicorn.protocols.websockets.auto" `
        --hidden-import "uvicorn.lifespan.on" `
        --hidden-import "keyring.backends.Windows" `
        --hidden-import "socksio" `
        --hidden-import "aiosqlite" `
        --hidden-import "backend.plugin_api" `
        --hidden-import "backend.plugins.agency_demo" `
        --hidden-import "backend.plugins.demo_business" `
        --hidden-import "backend.plugins.https_probe" `
        --hidden-import "backend.plugins.mock_plugin" `
        --hidden-import "backend.plugins.server_node" `
        --hidden-import "backend.plugins.website_monitor" `
        "backend\sidecar_entry.py"

    if ($LASTEXITCODE -ne 0) {
        exit $LASTEXITCODE
    }
} finally {
    $env:PYINSTALLER_CONFIG_DIR = $previousPyInstallerConfigDir
}

Write-Output "Sidecar built: $(Join-Path $outDir "$sidecarName.exe")"
