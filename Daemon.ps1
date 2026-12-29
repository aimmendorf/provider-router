# Windows PowerShell 5.1 / PowerShell 7. Manage only this directory's daemon.
[CmdletBinding()]
param(
    [ValidateSet('status','start','stop','init-token')][string]$Action = 'status',
    [string]$DataDir = $env:PROVIDER_ROUTER_DATA_DIR,
    [string]$Listen = '127.0.0.1:8085',
    [ValidateRange(1,86400)][int]$FastInterval = 3,
    [ValidateRange(1,86400)][int]$SlowInterval = 60,
    [string]$Python,
    [switch]$Json
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
if (!$DataDir) { $DataDir = Join-Path $env:LOCALAPPDATA 'ProviderRouter' }
$DataDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($DataDir)
$base = Join-Path $DataDir 'daemon'
$record = Join-Path $base 'process.json'
$logs = Join-Path $base 'logs'

function Find-Python {
    $names = if ($Python) { $Python } else { @("$HOME\miniconda3\python.exe", 'python.exe', 'python3.exe') }
    foreach ($name in $names) {
        foreach ($cmd in @(Get-Command $name -CommandType Application -All -ErrorAction SilentlyContinue)) {
            if ($cmd.Source -notmatch '\\WindowsApps\\') { return $cmd.Source }
        }
    }
    throw 'Native Python not found; pass -Python'
}

function Get-Owned {
    if (!(Test-Path -LiteralPath $record)) { return }
    $info = Get-Content -LiteralPath $record -Raw -Encoding UTF8 | ConvertFrom-Json
    $proc = Get-Process -Id $info.pid -ErrorAction SilentlyContinue
    try {
        $matchesOwner = $proc -and $proc.StartTime.ToUniversalTime().Ticks.ToString() -eq $info.started -and
            $proc.Path -eq $info.exe -and $info.data_dir -eq $DataDir
    } catch { return }
    if ($matchesOwner) {
        if (($Action -in 'status','stop' -or ($Action -eq 'start' -and !$script:PSBoundParameters.ContainsKey('Listen'))) -and
            $info.PSObject.Properties['listen']) {
            $script:Listen = [string]$info.listen
        }
        return $proc
    }
}

function Test-Ready($proc) {
    if (!$proc -or $proc.HasExited) { return $false }
    try {
        $req = [Net.WebRequest]::Create("http://$Listen/health")
        $req.Proxy = $null
        $req.AllowAutoRedirect = $false
        $req.Timeout = $req.ReadWriteTimeout = 500
        $resp = $req.GetResponse()
        try {
            $health = [IO.StreamReader]::new($resp.GetResponseStream()).ReadToEnd() | ConvertFrom-Json
            return ($health.ok -and $health.pid -eq $proc.Id)
        } finally { $resp.Close() }
    } catch { return $false }
}

$owned = Get-Owned
if ($Listen -cnotmatch '^(127\.0\.0\.1|localhost|\[::1\]|::1):([0-9]{1,5})\z' -or
    [int]$Matches[2] -lt 1 -or [int]$Matches[2] -gt 65535) { throw 'Invalid loopback address' }
$Listen = $Listen -replace '^localhost:', '127.0.0.1:' -replace '^::1:', '[::1]:'
if ($Action -eq 'start' -and $owned -and !(Test-Ready $owned)) { throw 'Owned daemon not ready on requested address' }
if ($Action -eq 'init-token') {
    Push-Location $PSScriptRoot
    try {
        & (Find-Python) -B -m provider_router.daemon --data-dir $DataDir --init-token
        if ($LASTEXITCODE) { throw 'Token initialization failed' }
    } finally { Pop-Location }
}
if ($Action -eq 'start' -and !$owned) {
    $null = [IO.Directory]::CreateDirectory($logs)
    $dirArg = $DataDir -replace '(\\+)$', '$1$1'
    $py = Find-Python
    $launch = @{
        FilePath = $py
        WorkingDirectory = $PSScriptRoot
        ArgumentList = "-B -m provider_router.daemon --data-dir `"$dirArg`" --listen $Listen --fast-interval $FastInterval --slow-interval $SlowInterval"
        WindowStyle = 'Hidden'
        RedirectStandardOutput = Join-Path $logs 'stdout.log'
        RedirectStandardError = Join-Path $logs 'stderr.log'
        PassThru = $true
    }
    $proc = Start-Process @launch
    try {
        $timer = [Diagnostics.Stopwatch]::StartNew()
        while (!(Test-Ready $proc)) {
            if ($proc.HasExited -or $timer.Elapsed.TotalSeconds -ge 10) { throw "Daemon not ready; check $logs" }
            Start-Sleep -Milliseconds 100
        }
        $live = Get-Process -Id $proc.Id
        $exePath = if ($live.Path) { $live.Path } else { $py }
        $info = @{pid=$proc.Id; exe=$exePath; started=$live.StartTime.ToUniversalTime().Ticks.ToString(); data_dir=$DataDir; listen=$Listen}
        $info | ConvertTo-Json | Set-Content -LiteralPath "$record.tmp" -Encoding UTF8
        Move-Item -LiteralPath "$record.tmp" -Destination $record -Force
        $owned = Get-Owned
        if (!$owned) { throw 'Daemon ownership check failed' }
    } catch {
        if (!$proc.HasExited) { $proc.Kill() }
        throw
    }
}
if ($Action -eq 'stop' -and $owned) {
    if (!(Test-Ready $owned)) { throw 'Cannot confirm daemon PID at requested address' }
    [IO.File]::WriteAllText((Join-Path $base 'stop'), 'stop')
    if (!$owned.WaitForExit(12000)) { throw 'Daemon shutdown timed out' }
    Remove-Item -LiteralPath $record -Force
    $owned = $null
}
$result = [ordered]@{action=$Action; running=[bool]$owned; online=(Test-Ready $owned); listen=$Listen; pid=$null}
if ($owned) { $result.pid = $owned.Id }
if ($Json) { $result | ConvertTo-Json -Compress } else { [pscustomobject]$result }