# Windows PowerShell 5.1 / PowerShell 7. Use a dedicated DataDir.
# Copy configs/bifrost.example.json to bifrost/spec.json and review free models first.
param(
    [ValidateSet('status','install','cache-metadata','init-tokens','start','stop','provision','metrics','validate','save-admin','copy-setup-token')]
    [string]$Action = 'status',
    [string]$DataDir = $env:PROVIDER_ROUTER_DATA_DIR,
    [string]$Spec, [string]$Listen, [string]$ExePath,
    [switch]$AllowNonLoopback, [switch]$OfflineMetadata, [switch]$Json,
    [string]$Python = '', [string]$AdminUser = 'admin', [string]$AdminPass = ''
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
function Resolve-Python {
    # Skip WindowsApps Store stubs / MSIX aliases (can throw Access Denied in Process.Start)
    $preferred = @(
        (Join-Path $env:USERPROFILE 'miniconda3\python.exe'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Launcher\py.exe')
    )
    foreach ($p in $preferred) {
        if (Test-Path -LiteralPath $p) { return $p }
    }
    foreach ($cand in @('python', 'python3', 'py')) {
        $cmds = @(Get-Command $cand -CommandType Application -All -ErrorAction SilentlyContinue)
        foreach ($cmd in $cmds) {
            if ($cmd.Source -and ($cmd.Source -notlike '*WindowsApps*') -and (Test-Path -LiteralPath $cmd.Source)) {
                return $cmd.Source
            }
        }
    }
    throw 'Native Python executable not found (skipping WindowsApps stubs).'
}

if (!$Python) { $Python = Resolve-Python }
if (!$DataDir) { $DataDir = Join-Path $env:LOCALAPPDATA 'ProviderRouter' }
$root = Join-Path $DataDir 'bifrost'
$app = Join-Path $root 'app'
$cache = Join-Path $root 'cache'
$state = Join-Path $root 'process.json'
$setup = Join-Path $root 'setup-token.dpapi'
$userFile = Join-Path $root 'admin-user.txt'
$passFile = Join-Path $root 'admin-pass.dpapi'
$cli = Join-Path $PSScriptRoot 'bifrost_bootstrap.py'
if (!$Spec) { $Spec = Join-Path $root 'spec.json' }
if (!$ExePath) { $ExePath = Join-Path $DataDir 'bin\bifrost-http.exe' }
if (!$Listen) {
    $Listen = '127.0.0.1:8080'
    if ($Action -eq 'start' -and (Test-Path -LiteralPath $Spec)) {
        $Listen = '127.0.0.1:' + (Get-Content -Raw -LiteralPath $Spec | ConvertFrom-Json).gateway.port
    }
}
if ($Listen -notmatch '^(127\.0\.0\.1|0\.0\.0\.0):([1-9][0-9]{0,4})$' -or [int]$Matches[2] -gt 65535) { throw 'Invalid listener' }
$bind = $Matches[1]
$base = 'http://127.0.0.1:' + $Matches[2]
if ($bind -ne '127.0.0.1' -and !$AllowNonLoopback) { throw 'Non-loopback requires -AllowNonLoopback' }

function Invoke-Bootstrap([string[]]$Arguments) {
    $raw = & $Python -B $cli @Arguments
    if ($LASTEXITCODE -ne 0) { throw 'Bifrost bootstrap failed' }
    return ($raw | ConvertFrom-Json)
}
function Seal([string]$Path, [string]$Value) {
    if (!$Value -or $Value.Contains('*')) { throw 'Invalid token returned' }
    $secure = ConvertTo-SecureString -String $Value -AsPlainText -Force
    try { [IO.File]::WriteAllText($Path, ($secure | ConvertFrom-SecureString)) }
    finally { $secure.Dispose() }
}
function Use-Secret([string]$Name, [string]$Path) {
    $restore[$Name] = [Environment]::GetEnvironmentVariable($Name)
    $secure = ConvertTo-SecureString ([IO.File]::ReadAllText($Path))
    try {
        $plain = ([pscredential]::new('api',$secure)).GetNetworkCredential().Password
        [Environment]::SetEnvironmentVariable($Name, $plain)
    } finally { $secure.Dispose(); $plain = $null }
}
function Use-GatewayAuth {
    if ($env:BIFROST_ADMIN_USERNAME -and $env:BIFROST_ADMIN_PASSWORD) { return }
    if (!$env:BIFROST_ADMIN_PASSWORD -and (Test-Path -LiteralPath $userFile) -and (Test-Path -LiteralPath $passFile)) {
        $restore['BIFROST_ADMIN_USERNAME'] = $env:BIFROST_ADMIN_USERNAME
        $env:BIFROST_ADMIN_USERNAME = [IO.File]::ReadAllText($userFile).Trim()
        Use-Secret 'BIFROST_ADMIN_PASSWORD' $passFile
    } elseif (!$env:BIFROST_SETUP_TOKEN) { Use-Secret 'BIFROST_SETUP_TOKEN' $setup }
}
function Get-OwnedProcess {
    if (!(Test-Path -LiteralPath $state)) { return }
    $saved = Get-Content -LiteralPath $state -Raw | ConvertFrom-Json
    $proc = Get-Process -Id $saved.pid -ErrorAction SilentlyContinue
    if ($proc -and $proc.Path -eq $saved.path -and $proc.StartTime.ToFileTimeUtc().ToString() -eq $saved.created) {
        return $proc
    }
}
function Install-Gateway {
    $url = 'https://downloads.getmaxim.ai/bifrost/v2.9.2/windows/amd64/bifrost-http.exe'
    $pin = '4990c27284706bef2c6193650b7c6d7dec8b2f086e051ffccdc9aa1d16043feb'
    [void][IO.Directory]::CreateDirectory((Split-Path -Parent $ExePath))
    $tmp = $ExePath + '.' + [guid]::NewGuid().ToString()
    try {
        Invoke-WebRequest -UseBasicParsing -Uri "$url.sha256" -OutFile "$tmp.sha256"
        if (((Get-Content -Raw -LiteralPath "$tmp.sha256") -split '\s+')[0] -ne $pin) { throw 'Release checksum mismatch' }
        Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $tmp
        if ((Get-FileHash -LiteralPath $tmp -Algorithm SHA256).Hash -ne $pin) { throw 'Binary checksum mismatch' }
        Move-Item -LiteralPath $tmp -Destination $ExePath -Force
    } finally { Remove-Item -LiteralPath $tmp,"$tmp.sha256" -Force -ErrorAction SilentlyContinue }
}

$restore = @{}
$result = @{ok=$true; action=$Action}
try {
    $owned = Get-OwnedProcess
    if ($owned -and $Action -in 'metrics','provision','status') {
        $base = (Get-Content -Raw -LiteralPath $state | ConvertFrom-Json).base
    }
    switch ($Action) {
        'status' {
            $result = @{running=[bool]$owned; healthy=$false; installed=(Test-Path -LiteralPath $ExePath)}
            if ($owned) {
                $result.pid = $owned.Id
                try { $result.healthy = (Invoke-Bootstrap @('check-health','--base-url',$base)).ok }
                catch { $result.healthy = $false }
            }
        }
        'install' { Install-Gateway }
        'cache-metadata' { $result = Invoke-Bootstrap @('cache-metadata','--cache-dir',$cache) }
        'validate' { $result = Invoke-Bootstrap @('validate-spec','--spec',$Spec) }
        'copy-setup-token' {
            $secure = ConvertTo-SecureString ([IO.File]::ReadAllText($setup))
            try {
                Set-Clipboard -Value (([pscredential]::new('api',$secure)).GetNetworkCredential().Password)
                $result = @{ok=$true; copied=$true}
            } finally { $secure.Dispose() }
        }
        'save-admin' {
            if (!$AdminUser.Trim()) { throw 'Missing username' }
            $secure = if ($AdminPass) { ConvertTo-SecureString $AdminPass -AsPlainText -Force }
                      else { Read-Host -AsSecureString 'Bifrost admin password' }
            try {
                if (!$secure.Length) { throw 'Missing password' }
                [void][IO.Directory]::CreateDirectory($root)
                [IO.File]::WriteAllText($passFile, ($secure | ConvertFrom-SecureString))
                [IO.File]::WriteAllText($userFile, $AdminUser.Trim())
            } finally { $secure.Dispose(); $AdminPass = $null }
        }
        'init-tokens' {
            [void][IO.Directory]::CreateDirectory($root)
            if (!(Test-Path -LiteralPath $setup)) {
                $bytes = New-Object byte[] 32
                $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
                try { $rng.GetBytes($bytes); Seal $setup ([Convert]::ToBase64String($bytes)) }
                finally { $rng.Dispose(); [Array]::Clear($bytes,0,$bytes.Length) }
            }
        }
        'start' {
            if ($owned) { throw 'Already running' }
            Use-Secret 'BIFROST_SETUP_TOKEN' $setup
            $params = @('start','--spec',$Spec,'--app-dir',$app,'--exe',$ExePath,'--host',$bind,'--base-url',$base)
            if ($OfflineMetadata) { $params += @('--cache-dir',$cache) }
            $result = Invoke-Bootstrap $params
            $child = Get-Process -Id $result.pid
            try {
                $info = @{pid=$child.Id; path=$child.Path; created=$child.StartTime.ToFileTimeUtc().ToString(); base=$base}
                $info | ConvertTo-Json | Set-Content -LiteralPath $state -Encoding UTF8
            } catch { $child.Kill(); $child.WaitForExit(); throw }
        }
        'stop' {
            if ($owned) {
                $owned.Kill()
                if (!$owned.WaitForExit(10000)) { throw 'Gateway still running' }
                Remove-Item -LiteralPath $state
            }
        }
        'metrics' {
            Use-GatewayAuth
            $raw = (& $Python -B $cli scrape-metrics --base-url $base) -join "`n"
            if ($LASTEXITCODE -ne 0) { throw 'Bifrost metrics bootstrap failed' }
            if ($Json) { return $raw }
            $result = ($raw -replace '([,{]\s*)""(?=\s*:)', '$1"_unlabeled"') | ConvertFrom-Json
        }
        'provision' {
            [void](Invoke-Bootstrap @('validate-spec','--spec',$Spec))
            Use-GatewayAuth
            $config = Get-Content -LiteralPath $Spec -Raw | ConvertFrom-Json
            foreach ($item in $config.providers.PSObject.Properties) {
                if ($item.Value.network_config.base_url.Contains('{account_id}')) {
                    $file = Join-Path $DataDir 'FreePool\cloudflare-account-id.txt'
                    $account = $env:CLOUDFLARE_ACCOUNT_ID
                    if (Test-Path -LiteralPath $file) { $account = [IO.File]::ReadAllText($file).Trim() }
                    if (!$account -or $account -cnotmatch '\A[a-fA-F0-9]{16,64}\z') { throw 'Invalid account ID' }
                    $name = 'BIFROST_ACCOUNT_ID_' + $item.Name
                    $restore[$name] = [Environment]::GetEnvironmentVariable($name)
                    [Environment]::SetEnvironmentVariable($name, $account)
                }
                if ($item.Value.PSObject.Properties['is_key_less'] -and $item.Value.is_key_less) { continue }
                if ($item.Value.PSObject.Properties['api_key_source']) {
                    $source = $item.Value.api_key_source
                    if ($source.PSObject.Properties['freepool_dpapi']) {
                        $file = Join-Path $DataDir ('FreePool\' + $source.freepool_dpapi + '.dpapi')
                        Use-Secret ('BIFROST_DPAPI_' + $item.Name) $file
                    }
                } elseif ($item.Value.PSObject.Properties['api_key_env'] -and $item.Value.api_key_env -eq 'MAIN_SWAP_KEY' -and !$env:MAIN_SWAP_KEY) {
                    $swapKey = Join-Path $DataDir 'llama-swap\api-key.dpapi'
                    if (Test-Path -LiteralPath $swapKey) { Use-Secret 'MAIN_SWAP_KEY' $swapKey }
                }
            }
            $tokens = Invoke-Bootstrap @('provision','--spec',$Spec,'--base-url',$base,'--emit-keys-json')
            try {
                foreach ($name in 'local-only','free-cloud') { Seal (Join-Path $root "$name.dpapi") $tokens.$name }
            } finally { $tokens = $null }
        }
    }
} finally {
    foreach ($name in $restore.Keys) { [Environment]::SetEnvironmentVariable($name,$restore[$name]) }
}
if ($Json) { $result | ConvertTo-Json -Depth 12 -Compress } else { $result }
