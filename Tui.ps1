[CmdletBinding()]
param(
    [string]$DaemonUrl = 'http://127.0.0.1:8085',
    [string]$DataDir = (Join-Path $env:LOCALAPPDATA 'ProviderRouter'),
    [switch]$Rebuild
)
$ErrorActionPreference = 'Stop'
$crate = Join-Path $PSScriptRoot 'tui'
$exe = Join-Path $crate 'target\release\provider-router-tui.exe'
if ($Rebuild -or -not (Test-Path -LiteralPath $exe -PathType Leaf)) {
    Push-Location -LiteralPath $crate
    try {
        & cargo build --release
        if ($LASTEXITCODE -ne 0) { throw "Cargo failed ($LASTEXITCODE)" }
    } finally {
        Pop-Location
    }
}
& $exe --daemon-url $DaemonUrl --data-dir $DataDir
exit $LASTEXITCODE
