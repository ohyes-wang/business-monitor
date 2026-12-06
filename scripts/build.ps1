$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $root

& (Join-Path $PSScriptRoot 'build_backend.ps1')
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

pnpm --dir frontend run typecheck
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$previousFlags = $env:CARGO_ENCODED_RUSTFLAGS
try {
    $remaps = @("--remap-path-prefix=$root=/jkxt")
    if ($env:USERPROFILE) { $remaps += "--remap-path-prefix=$env:USERPROFILE=/build-user" }
    if ($env:CARGO_HOME) { $remaps += "--remap-path-prefix=$env:CARGO_HOME=/cargo" }
    $env:CARGO_ENCODED_RUSTFLAGS = ($remaps -join [char]31)
    Push-Location (Join-Path $root "frontend")
    try {
        node node_modules/@tauri-apps/cli/tauri.js build --bundles nsis -- --locked
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    } finally {
        Pop-Location
    }
} finally {
    $env:CARGO_ENCODED_RUSTFLAGS = $previousFlags
}

$config = Get-Content -LiteralPath 'frontend/src-tauri/tauri.conf.json' -Raw -Encoding UTF8 | ConvertFrom-Json
$rawName = '{0}_{1}_x64-setup.exe' -f $config.productName, $config.version
$rawPackage = Join-Path $root "frontend\src-tauri\target\release\bundle\nsis\$rawName"
$releaseDir = Join-Path $root 'build\release'
[void][System.IO.Directory]::CreateDirectory($releaseDir)
$releasePackage = Join-Path $releaseDir "business-monitor_$($config.version)_x64-setup.exe"
Copy-Item -LiteralPath $rawPackage -Destination $releasePackage
Write-Output "Windows installer: $releasePackage"
