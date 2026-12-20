[CmdletBinding()]
param(
    [ValidateSet('status','running','pause','resume','unload','start','stop','validate','install','init-key','copy-key')]
    [string]$Action = 'status',
    [string]$DataDir = '',
    [string]$Config = '',
    [string]$Listen = '127.0.0.1:8090',
    [string]$Model = '',
    [string]$ExePath = '',
    [switch]$AllowNonLoopback,
    [switch]$Json
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
if ([Environment]::OSVersion.Platform -ne 'Win32NT') { throw 'Requires Windows DPAPI.' }
if (!$DataDir) { $DataDir = $env:PROVIDER_ROUTER_DATA_DIR }
if (!$DataDir) { $DataDir = Join-Path $env:LOCALAPPDATA 'ProviderRouter' }
$DataDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($DataDir)
$root = Join-Path $DataDir 'llama-swap'
$bin = Join-Path $DataDir 'bin'
$keyFile = Join-Path $root 'api-key.dpapi'
$pidFile = Join-Path $root 'llama-swap.pid'
if (!$Config) { $Config = Join-Path $root 'config.yaml' }
if (!$ExePath) { $ExePath = Join-Path $bin 'llama-swap.exe' }
$ExePath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($ExePath)
$Action = $Action.ToLowerInvariant()
if ($Listen -notmatch '^(localhost|[0-9.]+|\[[0-9a-f:]+\]):([0-9]{1,5})$' -or
    [int]$Matches[2] -lt 1 -or [int]$Matches[2] -gt 65535) { throw 'Expected IP:port or localhost:port.' }
$address = $Matches[1].Trim('[]')
if ($address -ne 'localhost' -and ![Net.IPAddress]::IsLoopback([Net.IPAddress]::Parse($address)) -and !$AllowNonLoopback) {
    throw 'Non-loopback address requires -AllowNonLoopback.'
}
$url = "http://$Listen"

function Report($result) {
    if ($Json) { ConvertTo-Json -InputObject $result -Depth 15 -Compress }
    else { [pscustomobject]$result }
}

function Install-Swap {
    $uri = 'https://github.com/mostlygeek/llama-swap/releases/download/v285/llama-swap_285_windows_amd64.zip'
    $hash = '58d7b1c8b2942c3ceec7cd4fb7b65cd89a6f98ba8410178909cb9a5943db2f06'
    [void][IO.Directory]::CreateDirectory($bin)
    $target = Join-Path $bin 'llama-swap.exe'
    $zip = Join-Path $bin ([guid]::NewGuid().ToString() + '.zip')
    try {
        Invoke-WebRequest -UseBasicParsing -Uri $uri -OutFile $zip -TimeoutSec 120
        if ((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -ne $hash) { throw 'Archive SHA-256 mismatch.' }
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        $archive = [IO.Compression.ZipFile]::OpenRead($zip)
        try {
            [IO.Compression.ZipFileExtensions]::ExtractToFile($archive.GetEntry('llama-swap.exe'), $target, $true)
        } finally { $archive.Dispose() }
        Report @{ installed = $target; version = 285 }
    } finally { [IO.File]::Delete($zip) }
}

function Initialize-Key {
    [void][IO.Directory]::CreateDirectory($root)
    $bytes = New-Object byte[] 32
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $rng.GetBytes($bytes)
        $secret = ConvertTo-SecureString ([BitConverter]::ToString($bytes).Replace('-','').ToLowerInvariant()) -AsPlainText -Force
        try {
            $blob = ConvertFrom-SecureString $secret
            $file = [IO.File]::Open($keyFile, 'CreateNew', 'Write', 'None')
            try { $file.Write([Text.Encoding]::ASCII.GetBytes($blob), 0, $blob.Length) }
            finally { $file.Dispose() }
        } finally { $secret.Dispose() }
    } finally { $rng.Dispose(); [Array]::Clear($bytes,0,$bytes.Length) }
    Report @{ saved = $keyFile }
}

function Get-ManagedProcess {
    if (![IO.File]::Exists($pidFile)) { return }
    $number = [IO.File]::ReadAllText($pidFile).Trim()
    if ($number -notmatch '^[1-9][0-9]{0,8}$') { return }
    $proc = Get-Process -Id ([int]$number) -ErrorAction SilentlyContinue
    if ($proc -and $proc.ProcessName -eq 'llama-swap' -and $proc.StartTime.ToUniversalTime() -le [IO.File]::GetLastWriteTimeUtc($pidFile)) { $proc }
}

function Invoke-Swap($path, $method = 'GET', $timeout = 3000) {
    if (!$key) { throw 'Set MAIN_SWAP_KEY or run init-key.' }
    $request = [Net.HttpWebRequest]::Create("$url$path")
    $request.Proxy = $null
    $request.AllowAutoRedirect = $false
    $request.Timeout = $timeout
    $request.ReadWriteTimeout = $timeout
    $request.Method = $method
    $request.Headers['Authorization'] = "Bearer $key"
    if ($method -eq 'POST') { $request.ContentLength = 0 }
    $response = $request.GetResponse()
    try {
        if ([int]$response.StatusCode -ne 200) { throw 'Unexpected HTTP status.' }
        $reader = [IO.StreamReader]::new($response.GetResponseStream())
        try {
            # v285 exposes the initial pause snapshot on SSE, not GET /api/models/pause.
            if ($path -eq '/api/events') {
                $clock = [Diagnostics.Stopwatch]::StartNew()
                while ($clock.ElapsedMilliseconds -lt $timeout -and $null -ne ($line = $reader.ReadLine())) {
                    if ($line.StartsWith('data:')) {
                        $eventData = ConvertFrom-Json $line.Substring(5)
                        if ($eventData.type -eq 'pauseChanged') { return ConvertFrom-Json $eventData.data }
                    }
                }
                throw 'No pause snapshot.'
            }
            $body = $reader.ReadToEnd()
            if ($body.Trim() -eq 'OK') { return @{ msg = 'OK' } }
            ConvertFrom-Json $body
        } finally { $reader.Dispose() }
    } finally { $response.Dispose() }
}

function Stop-Swap($proc) {
    if ($proc -and !$proc.HasExited) {
        # Drain local workers before closing the hidden Windows process.
        try { $null = Invoke-Swap '/api/models/unload' 'POST' 15000 }
        catch { [Console]::Error.WriteLine('Could not unload through the API.') }
        if (!$proc.HasExited -and (!$proc.CloseMainWindow() -or !$proc.WaitForExit(5000))) {
            $proc.Kill()
        }
        if (!$proc.WaitForExit(5000)) { throw 'llama-swap did not exit.' }
    }
    [IO.File]::Delete($pidFile)
}

function Start-Swap {
    if ($managed) { throw 'Already running.' }
    # Do not send a readiness token to a pre-existing listener.
    $endpoint = [uri]$url
    $ip = if ($address -eq 'localhost') { [Net.IPAddress]::Loopback } else { [Net.IPAddress]::Parse($address) }
    $probe = [Net.Sockets.TcpListener]::new($ip, $endpoint.Port)
    $probe.ExclusiveAddressUse = $true
    try { $probe.Start() } finally { $probe.Stop() }
    $logs = Join-Path $root 'logs'
    [void][IO.Directory]::CreateDirectory($logs)
    $proc = Start-Process -FilePath $ExePath -ArgumentList @('-config', ('"' + $Config + '"'), '-listen', $Listen) `
        -WorkingDirectory $root -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput (Join-Path $logs 'stdout.log') -RedirectStandardError (Join-Path $logs 'stderr.log')
    $ready = $false
    try {
        [IO.File]::WriteAllText($pidFile, [string]$proc.Id)
        $clock = [Diagnostics.Stopwatch]::StartNew()
        while (!$proc.HasExited -and $clock.ElapsedMilliseconds -lt 5000) {
            try {
                $null = (Invoke-Swap '/running' 'GET' 500).running
                if (!$proc.HasExited) { $ready = $true; break }
            } catch { Start-Sleep -Milliseconds 100 }
        }
        if (!$ready) { throw "Startup failed; check $logs" }
        Report @{ pid = $proc.Id; url = $url }
    } finally {
        if (!$ready) {
            if (!$proc.HasExited) { $proc.Kill(); [void]$proc.WaitForExit(5000) }
            [IO.File]::Delete($pidFile)
        }
    }
}

if ($Action -eq 'install') { Install-Swap; return }
if ($Action -eq 'init-key') { Initialize-Key; return }
$managed = Get-ManagedProcess
$cred = $null
$key = $env:MAIN_SWAP_KEY
$oldStore = $env:LLAMA_SWAP_STORE_PATH
try {
    if (!$key -and [IO.File]::Exists($keyFile)) {
        $cred = [pscredential]::new('api', (ConvertTo-SecureString ([IO.File]::ReadAllText($keyFile))))
        $key = $cred.GetNetworkCredential().Password
    }
    switch ($Action) {
        'status' {
            $info = [ordered]@{ exe = $ExePath; installed = [IO.File]::Exists($ExePath); url = $url
                pid = $null; online = $false; running = @(); paused = $null; models = $null }
            if ($managed) { $info.pid = $managed.Id }
            try {
                $info.running = (Invoke-Swap '/running').running
                $info.online = $true
                $snapshot = Invoke-Swap '/api/events'
                $info.paused = $snapshot.paused
                $info.models = $snapshot.models
            } catch { $info['detail'] = $_.Exception.GetType().Name }
            Report $info
        }
        'copy-key' {
            if (!$key) { throw 'Set MAIN_SWAP_KEY or run init-key.' }
            Set-Clipboard -Value $key
            Report @{ copied = $true }
        }
        'stop' { Stop-Swap $managed; Report @{ stopped = $true } }
        'running' { Report (Invoke-Swap '/running') }
        { $_ -in 'start','validate' } {
            if (!$key) { throw 'Set MAIN_SWAP_KEY or run init-key.' }
            if (![IO.File]::Exists($ExePath)) { throw "Missing $ExePath" }
            $Config = (Resolve-Path -LiteralPath $Config).ProviderPath
            [void][IO.Directory]::CreateDirectory($root)
            if (!$oldStore) { $env:LLAMA_SWAP_STORE_PATH = (Join-Path $root 'store.sqlite').Replace('\','/') }
            $env:MAIN_SWAP_KEY = $key
            if ($Action -eq 'start') { Start-Swap }
            else {
                $null = & $ExePath -config $Config -validate 2>&1
                if ($LASTEXITCODE) { throw 'Config validation failed.' }
                Report @{ valid = $true; config = $Config }
            }
        }
        default {
            $path = "/api/models/$Action"
            if ($Model) {
                if ($Model -match '(^|/)[.]{1,2}(/|$)') { throw 'Invalid model path.' }
                $path += '/' + [uri]::EscapeDataString($Model)
            }
            Report (Invoke-Swap $path 'POST' 15000)
        }
    }
} finally {
    if ($cred) { $env:MAIN_SWAP_KEY = $null; $cred.Password.Dispose() }
    $env:LLAMA_SWAP_STORE_PATH = $oldStore
    $key = $null
}
