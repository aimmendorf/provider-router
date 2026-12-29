param(
    [int]$Interval = 60,          # seconds between provider polls
    [int]$MinPoints = 3,          # samples needed before showing a burn rate
    [int]$MinMinutes = 3,         # minimum time span covered before showing a rate
    [int]$WindowMinutes = 60,     # rolling history window (minutes) for burn rate
    [string[]]$Providers = @(),   # filter paid providers: agy, codex, google, anthropic
    [switch]$NoNetwork,           # use only local history and supplied snapshots
    [switch]$Once,                # poll once, render dashboard, and exit
    [switch]$Json,                # poll once, output full telemetry JSON, and exit
    [switch]$ExpandAll,           # start with all categories & endpoint drawers expanded
    [switch]$NoColor,             # disable ANSI colors
    [switch]$Ascii,                # use ASCII borders and progress bars
    [string]$DataDir = ''
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

try {
    [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
} catch {}
try { $Host.UI.RawUI.WindowTitle = 'Provider Router Control Plane' } catch {}

$ESC = [char]27
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$TelemetryPy = Join-Path $ScriptDir 'usage_telemetry.py'
if (-not (Test-Path -LiteralPath $TelemetryPy)) {
    throw "Missing telemetry engine at $TelemetryPy"
}

function Enable-VirtualTerminal {
    if ($NoColor) { return $false }
    try { if ([Console]::IsOutputRedirected) { return $false } } catch { return $false }
    try {
        if (-not ('ProviderRouterMeter.WinConsole' -as [type])) {
            Add-Type -Namespace 'ProviderRouterMeter' -Name 'WinConsole' -MemberDefinition @'
[DllImport("kernel32.dll", SetLastError = true)]
public static extern IntPtr GetStdHandle(int nStdHandle);
[DllImport("kernel32.dll", SetLastError = true)]
public static extern bool GetConsoleMode(IntPtr hConsoleHandle, out uint lpMode);
[DllImport("kernel32.dll", SetLastError = true)]
public static extern bool SetConsoleMode(IntPtr hConsoleHandle, uint dwMode);
'@ -ErrorAction Stop
        }
        $h = [ProviderRouterMeter.WinConsole]::GetStdHandle(-11)
        [uint32]$mode = 0
        if ([ProviderRouterMeter.WinConsole]::GetConsoleMode($h, [ref]$mode)) {
            if ([ProviderRouterMeter.WinConsole]::SetConsoleMode($h, ($mode -bor 0x0004))) {
                return $true
            }
        }
    } catch {}
    try { return [bool]$Host.UI.SupportsVirtualTerminal } catch { return $false }
}

$script:UseAnsi = Enable-VirtualTerminal

# Pure ASCII source with Unicode codepoints -> zero PS 5.1 BOM/encoding issues
if ($Ascii) {
    $G = @{
        TL = '+'; TR = '+'; BL = '+'; BR = '+'; H = '-'; V = '|'
        Branch = '|-'; Last = '\-'; Full = '#'; Half = '='; Phantom = ':'; Empty = '.'
        Dot = '*'; Exp = 'v'; Col = '>'; Sel = '>'; Spin = @('|', '/', '-', '\')
    }
} else {
    $G = @{
        TL      = [string][char]0x250C
        TR      = [string][char]0x2510
        BL      = [string][char]0x2514
        BR      = [string][char]0x2518
        H       = [string][char]0x2500
        V       = [string][char]0x2502
        Branch  = ([string][char]0x251C) + ([string][char]0x2500)
        Last    = ([string][char]0x2514) + ([string][char]0x2500)
        Full    = [string][char]0x2588
        Half    = [string][char]0x258C
        Phantom = [string][char]0x2592  # medium shade for weekly-capped phantom 5h
        Empty   = [string][char]0x2591
        Dot     = [string][char]0x00B7
        Exp     = [string][char]0x25BC  # down triangle
        Col     = [string][char]0x25B6  # right triangle
        Sel     = [string][char]0x25B8  # small pointer
        Spin    = @(
            [string][char]0x280B, [string][char]0x2819, [string][char]0x2839, [string][char]0x2838,
            [string][char]0x283C, [string][char]0x2834, [string][char]0x2826, [string][char]0x2827,
            [string][char]0x2807, [string][char]0x280F
        )
    }
}

$C = if ($script:UseAnsi) {
    @{
        Reset   = "$ESC[0m"
        Bold    = "$ESC[1m"
        Dim     = "$ESC[90m"
        Text    = "$ESC[37m"
        Bright  = "$ESC[97m"
        Cyan    = "$ESC[96m"
        Blue    = "$ESC[94m"
        Green   = "$ESC[92m"
        Yellow  = "$ESC[93m"
        Red     = "$ESC[91m"
        Magenta = "$ESC[95m"
        Phantom = "$ESC[35m"
        BgSel   = "$ESC[48;5;236m"
        BgRed   = "$ESC[41;97m"
        BgWarn  = "$ESC[43;30m"
    }
} else {
    @{
        Reset = ''; Bold = ''; Dim = ''; Text = ''; Bright = ''
        Cyan = ''; Blue = ''; Green = ''; Yellow = ''; Red = ''
        Magenta = ''; Phantom = ''; BgSel = ''; BgRed = ''; BgWarn = ''
    }
}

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

$script:PythonExe = Resolve-Python
$script:DataDir = if ($DataDir) { $DataDir }
elseif ($env:PROVIDER_ROUTER_DATA_DIR) { $env:PROVIDER_ROUTER_DATA_DIR }
else { Join-Path $env:LOCALAPPDATA 'ProviderRouter' }
$script:FreePoolDir = Join-Path $script:DataDir 'FreePool'

# ---------------------------------------------------------------------------
# Async Poll Worker (RunspacePool -> zero UI freeze while polling!)
# Reads OpenRouter read-only /api/v1/key directly in PS (DPAPI key never leaves PS)
# and invokes usage_telemetry.py for all CLI/SQLite/calibration aggregation.
# ---------------------------------------------------------------------------
$PollWorkerScript = @'
param($PythonExe, $TelemetryPy, $ProvidersCsv, $WindowMinutes, $MinPoints, $MinMinutes, $FreePoolDir, $DataDir, $RateSinceUtc, $ForceCooldown, $NoNetwork)

$ErrorActionPreference = 'Stop'
$sw = [System.Diagnostics.Stopwatch]::StartNew()

# Optional zero-cost read-only OpenRouter key metadata check (never sends inference, discards key immediately)
$orLiveJson = $null
$orKeyFile = Join-Path $FreePoolDir 'openrouter.dpapi'
if (!$NoNetwork -and (Test-Path -LiteralPath $orKeyFile)) {
    $cred = $null
    try {
        $cred = [pscredential]::new('api', (ConvertTo-SecureString ([IO.File]::ReadAllText($orKeyFile))))
        $resp = Invoke-RestMethod -Method Get -Uri 'https://openrouter.ai/api/v1/key' `
            -Headers @{ Authorization = ('Bearer ' + $cred.GetNetworkCredential().Password) } `
            -MaximumRedirection 0 -TimeoutSec 6 -UseBasicParsing
        $d = $resp.data
        if ($d) {
            $safe = [ordered]@{
                is_free_tier    = [bool]$d.is_free_tier
                limit           = $d.limit
                limit_remaining = $d.limit_remaining
                usage           = $d.usage
                usage_daily     = $d.usage_daily
                usage_weekly    = $d.usage_weekly
                usage_monthly   = $d.usage_monthly
            }
            $orLiveJson = ($safe | ConvertTo-Json -Compress)
        }
    } catch {
        $orLiveJson = (@{ error = [string]$_.Exception.Message } | ConvertTo-Json -Compress)
    } finally {
        if ($cred) { $cred.Password.Dispose() }
        $cred = $null
    }
}

$argList = New-Object System.Collections.Generic.List[string]
$argList.Add('-B')
$argList.Add("`"$TelemetryPy`"")
if ($NoNetwork) { $argList.Add('--no-network') }
$argList.Add('--data-dir')
# Double terminal backslashes before the closing Windows argument quote.
$argList.Add('"' + ($DataDir -replace '(\\+)$', '$1$1') + '"')
if ($env:PROVIDER_ROUTER_TEAMMATES_DB) {
    $argList.Add('--teammates-db'); $argList.Add('"' + $env:PROVIDER_ROUTER_TEAMMATES_DB + '"')
}
$argList.Add('--window-minutes'); $argList.Add([string]$WindowMinutes)
$argList.Add('--min-points'); $argList.Add([string]$MinPoints)
$argList.Add('--min-minutes'); $argList.Add([string]$MinMinutes)
if (-not [string]::IsNullOrWhiteSpace($ProvidersCsv)) {
    $argList.Add('--providers'); $argList.Add($ProvidersCsv)
}
if (-not [string]::IsNullOrWhiteSpace($RateSinceUtc)) {
    $argList.Add('--rate-since'); $argList.Add($RateSinceUtc)
}
if ($ForceCooldown) {
    $argList.Add('--force-cooldown')
}

$psi = New-Object System.Diagnostics.ProcessStartInfo
$psi.FileName = $PythonExe
$psi.Arguments = ($argList -join ' ')
$psi.UseShellExecute = $false
$psi.RedirectStandardOutput = $true
$psi.RedirectStandardError = $true
$psi.CreateNoWindow = $true
$psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
$psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8
if ($orLiveJson) {
    $psi.EnvironmentVariables['PROVIDER_ROUTER_OPENROUTER_LIVE_JSON'] = $orLiveJson
}

function Read-Swap($origin, $path, $key, $clock) {
    $request = [Net.HttpWebRequest]::Create($origin + $path)
    $request.Proxy = $null
    $request.AllowAutoRedirect = $false
    $remaining = [math]::Max(1, 800 - [int]$clock.ElapsedMilliseconds)
    $request.Timeout = $remaining
    $request.ReadWriteTimeout = $remaining
    $request.Headers['Authorization'] = 'Bearer ' + $key
    $response = $request.GetResponse()
    try {
        if ([int]$response.StatusCode -ne 200) { throw 'Unexpected status' }
        $reader = [IO.StreamReader]::new($response.GetResponseStream())
        try {
            if ($path -ne '/api/events') { return ConvertFrom-Json $reader.ReadToEnd() }
            while ($clock.ElapsedMilliseconds -lt 800) {
                $lineTask = $reader.ReadLineAsync()
                if (!$lineTask.Wait([Math]::Max(1, 800 - [int]$clock.ElapsedMilliseconds))) { break }
                $line = $lineTask.Result
                if ($null -eq $line) { break }
                if (!$line.StartsWith('data:')) { continue }
                $eventData = ConvertFrom-Json $line.Substring(5)
                if ($eventData.type -eq 'pauseChanged') {
                    if ($eventData.data -is [string]) { return ConvertFrom-Json $eventData.data }
                    return $eventData.data
                }
            }
            throw 'No pause snapshot'
        } finally { $reader.Dispose() }
    } finally { $response.Dispose() }
}

function Read-Gateway($origin, $token, $adminName) {
    $bootstrapPy = Join-Path (Split-Path -Parent $TelemetryPy) 'bifrost_bootstrap.py'
    $info = [Diagnostics.ProcessStartInfo]::new()
    $info.FileName = $PythonExe
    $info.Arguments = "-B `"$bootstrapPy`" scrape-metrics --base-url $origin"
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $info.EnvironmentVariables.Remove('MAIN_SWAP_KEY')
    foreach ($name in 'BIFROST_ADMIN_USERNAME','BIFROST_ADMIN_PASSWORD','BIFROST_SETUP_TOKEN') {
        $info.EnvironmentVariables.Remove($name)
    }
    if ($adminName) {
        $info.EnvironmentVariables['BIFROST_ADMIN_USERNAME'] = $adminName
        $info.EnvironmentVariables['BIFROST_ADMIN_PASSWORD'] = $token
    } else { $info.EnvironmentVariables['BIFROST_SETUP_TOKEN'] = $token }
    $child = [Diagnostics.Process]::Start($info)
    try {
        $outputTask = $child.StandardOutput.ReadToEndAsync()
        $errors = $child.StandardError.ReadToEndAsync()
        if (!$child.WaitForExit(3500)) {
            $child.Kill(); $child.WaitForExit()
            throw 'Metrics timeout'
        }
        if ($child.ExitCode) {
            if ($errors.GetAwaiter().GetResult() -match 'HTTP (401|403)') { throw 'auth_required' }
            throw 'Metrics unavailable'
        }
        return $outputTask.GetAwaiter().GetResult().Trim()
    } finally { $child.Dispose() }
}

function Set-LocalSnapshot($entry, $isSwap) {
    if (!$entry) { return }
    $adminName = ''
    if ($isSwap) {
        $variable = 'PROVIDER_ROUTER_LLAMA_SWAP_LIVE_JSON'
        $secretPath = 'llama-swap\api-key.dpapi'
        $key = $env:MAIN_SWAP_KEY
    } else {
        $variable = 'PROVIDER_ROUTER_BIFROST_LIVE_JSON'
        $secretPath = 'bifrost\setup-token.dpapi'
        $key = $env:BIFROST_SETUP_TOKEN
        $userPath = Join-Path $DataDir 'bifrost\admin-user.txt'
        if ($env:BIFROST_ADMIN_USERNAME -and $env:BIFROST_ADMIN_PASSWORD) {
            $adminName = $env:BIFROST_ADMIN_USERNAME
            $key = $env:BIFROST_ADMIN_PASSWORD
        } elseif ((Test-Path -LiteralPath $userPath) -and (Test-Path -LiteralPath (Join-Path $DataDir 'bifrost\admin-pass.dpapi'))) {
            $adminName = [IO.File]::ReadAllText($userPath).Trim()
            if (!$adminName) { return }
            $secretPath = 'bifrost\admin-pass.dpapi'
            $key = $null
        }
    }
    if ($psi.EnvironmentVariables[$variable]) { return }
    $origin = [string]$entry.url
    if ($origin -cmatch '[^\x00-\x7F]') { return }
    if ($origin -notmatch '\Ahttp://(127\.0\.0\.1|localhost|\[::1\])(?::([0-9]{1,5}))?/?\z') { return }
    if ($Matches[2] -and ([int]$Matches[2] -lt 1 -or [int]$Matches[2] -gt 65535)) { return }
    $origin = $origin.TrimEnd('/').ToLowerInvariant().Replace('localhost','127.0.0.1')
    $cred = $null
    try {
        if (!$key) {
            $file = Join-Path $DataDir $secretPath
            if (!(Test-Path -LiteralPath $file)) { return }
            $cred = [pscredential]::new('api', (ConvertTo-SecureString ([IO.File]::ReadAllText($file))))
            $key = $cred.GetNetworkCredential().Password
        }
        if (!$key) { return }
        $live = @{online=$true; url=$origin; title=$entry.title}
        if ($isSwap) {
            $clock = [Diagnostics.Stopwatch]::StartNew()
            $state = Read-Swap $origin '/running' $key $clock
            $pause = Read-Swap $origin '/api/events' $key $clock
            $live.registered_models = @()
            if (!$pause.paused -and $clock.ElapsedMilliseconds -lt 800) {
                try {
                    $registry = Read-Swap $origin '/v1/models' $key $clock
                    $live.registered_models = @(foreach ($m in $registry.data) { if ($m.id) { $m.id } })
                } catch { $live.registered_models = @() }
            }
            $live.running = @(foreach ($model in $state.running) {
                if ($model -is [string]) { $model }
                else { $model | Select-Object model,id,name,ttl,ttl_seconds }
            })
            $live.paused = [bool]$pause.paused
            $live.paused_models = @(foreach ($property in $pause.models.PSObject.Properties) {
                if ($property.Value -eq $true) { $property.Name }
            })
            $json = ConvertTo-Json $live -Compress -Depth 6
        } else {
            # Preserve empty model labels, which ConvertFrom-Json rejects on PS 5.1.
            $metrics = Read-Gateway $origin $key $adminName
            $json = (ConvertTo-Json $live -Compress).TrimEnd('}') + ',"metrics":' + $metrics + '}'
        }
        $psi.EnvironmentVariables[$variable] = $json
    } catch {
        $reason = if ($_.Exception.Message -eq 'auth_required') { 'auth_required' } else { 'offline' }
        $psi.EnvironmentVariables[$variable] = (@{online=$false; url=$origin; title=$entry.title; error=$reason} | ConvertTo-Json -Compress)
    } finally {
        if ($cred) { $cred.Password.Dispose() }
        $key = $null
    }
}

$psi.EnvironmentVariables.Remove('MAIN_SWAP_KEY')
$psi.EnvironmentVariables.Remove('BIFROST_SETUP_TOKEN')
$psi.EnvironmentVariables.Remove('BIFROST_ADMIN_USERNAME')
$psi.EnvironmentVariables.Remove('BIFROST_ADMIN_PASSWORD')
$hostsFile = Join-Path $DataDir 'local-hosts.json'
if (!$NoNetwork -and (Test-Path -LiteralPath $hostsFile)) {
    try { $config = ConvertFrom-Json ([IO.File]::ReadAllText($hostsFile)) }
    catch { $config = $null }
    if ($config) {
        Set-LocalSnapshot $config.llama_swap $true
        Set-LocalSnapshot $config.bifrost $false
    }
}

$proc = New-Object System.Diagnostics.Process
$proc.StartInfo = $psi
[void]$proc.Start()
$outTask = $proc.StandardOutput.ReadToEndAsync()
$errTask = $proc.StandardError.ReadToEndAsync()
$exited = $proc.WaitForExit(35000)
if (-not $exited) {
    try { $proc.Kill(); $proc.WaitForExit() } catch {}
    $sw.Stop()
    return @{ ok = $false; data = $null; raw = ''; err = 'telemetry poll timed out after 35s'; elapsedMs = [int]$sw.ElapsedMilliseconds }
}
$stdout = $outTask.GetAwaiter().GetResult()
$stderr = $errTask.GetAwaiter().GetResult()
$sw.Stop()
if ($proc.ExitCode -ne 0 -or [string]::IsNullOrWhiteSpace($stdout)) {
    $msg = if ($stderr) { $stderr.Trim() } else { "usage_telemetry.py exited $($proc.ExitCode)" }
    return @{ ok = $false; data = $null; raw = $stdout; err = $msg; elapsedMs = [int]$sw.ElapsedMilliseconds }
}
try {
    $parsed = $stdout | ConvertFrom-Json
    return @{ ok = $true; data = $parsed; raw = $stdout; err = $null; elapsedMs = [int]$sw.ElapsedMilliseconds }
} catch {
    return @{ ok = $false; data = $null; raw = $stdout; err = "JSON parse error: $($_.Exception.Message)"; elapsedMs = [int]$sw.ElapsedMilliseconds }
}
'@

# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------
function Get-Prop($obj, [string]$name) {
    if ($null -eq $obj) { return $null }
    $p = $obj.PSObject.Properties[$name]
    if ($null -ne $p) { return $p.Value }
    return $null
}

function To-Local([string]$iso) {
    if ([string]::IsNullOrWhiteSpace($iso)) { return $null }
    try {
        return ([datetimeoffset]::Parse($iso, [Globalization.CultureInfo]::InvariantCulture)).LocalDateTime
    } catch { return $null }
}

function Fmt-Span([timespan]$s) {
    if ($s.TotalSeconds -le 0) { return 'now' }
    if ($s.TotalDays -ge 1) { return '{0}d {1:00}h' -f $s.Days, $s.Hours }
    $h = [int][math]::Floor($s.TotalHours)
    if ($h -gt 0) { return '{0}h {1:00}m' -f $h, $s.Minutes }
    return '{0}m {1:00}s' -f $s.Minutes, $s.Seconds
}

function Fmt-ResetAt([datetime]$dt, [datetime]$now) {
    if (($dt - $now).TotalHours -lt 24) { return $dt.ToString('HH:mm') }
    return $dt.ToString('MMM d')
}

function Fmt-Pct([double]$v) {
    if ($v -ge 99.95) { return '100.0%' }
    if ($v -le 0.0) { return '  0.0%' }
    return ('{0,5:N1}%' -f $v)
}

function Fmt-Tokens($val) {
    if ($null -eq $val) { return '-' }
    $n = [double]$val
    if ($n -le 0) { return '0' }
    if ($n -ge 1e9) { return ('{0:N2}B' -f ($n / 1e9)) }
    if ($n -ge 1e6) { return ('{0:N1}M' -f ($n / 1e6)) }
    if ($n -ge 1e3) { return ('{0:N1}k' -f ($n / 1e3)) }
    return ('{0:N0}' -f $n)
}

function Get-HealthColor([double]$pct) {
    if ($pct -ge 50.0) { return $C.Green }
    if ($pct -ge 20.0) { return $C.Yellow }
    return $C.Red
}

function Build-CoupledBar([double]$effPct, [double]$phantomPct, [int]$width) {
    if ($width -lt 8) { $width = 8 }
    $eff = [math]::Max(0.0, [math]::Min(100.0, $effPct))
    $ph  = [math]::Max(0.0, [math]::Min(100.0 - $eff, $phantomPct))

    $effExact = ($eff / 100.0) * $width
    $effFull  = [int][math]::Floor($effExact)
    $effHalf  = ($effFull -lt $width) -and ((($effExact - $effFull) -ge 0.25) -or ($eff -gt 0.0 -and $effFull -eq 0))
    $effCells = $effFull + $(if ($effHalf) { 1 } else { 0 })

    $rawTotal = [math]::Min(100.0, $eff + $ph)
    $rawCells = [int][math]::Round(($rawTotal / 100.0) * $width)
    $phCells  = [math]::Max(0, [math]::Min($width - $effCells, $rawCells - $effCells))
    if ($ph -gt 0.5 -and $phCells -eq 0 -and ($width - $effCells) -gt 0) { $phCells = 1 }
    $emptyCells = [math]::Max(0, $width - $effCells - $phCells)

    $col = Get-HealthColor $eff
    $sEff = ($G.Full * $effFull) + $(if ($effHalf) { $G.Half } else { '' })
    $sPh  = $G.Phantom * $phCells
    $sEmp = $G.Empty * $emptyCells
    return "${col}${sEff}$($C.Phantom)${sPh}$($C.Dim)${sEmp}$($C.Reset)"
}

function Strip-Ansi([string]$s) {
    if ([string]::IsNullOrEmpty($s)) { return '' }
    return [regex]::Replace($s, "$([char]27)\[[0-9;?]*[A-Za-z]", '')
}

function Clip-Visible([string]$s, [int]$maxCols) {
    if ($maxCols -le 0) { return '' }
    $plain = Strip-Ansi $s
    if ($plain.Length -le $maxCols) { return $s }
    $sb = New-Object System.Text.StringBuilder
    $vis = 0; $i = 0; $len = $s.Length
    while ($i -lt $len -and $vis -lt ($maxCols - 1)) {
        if ($s[$i] -eq [char]27 -and ($i + 1) -lt $len -and $s[$i + 1] -eq '[') {
            $j = $i + 2
            while ($j -lt $len -and -not (($s[$j] -ge 'A' -and $s[$j] -le 'Z') -or ($s[$j] -ge 'a' -and $s[$j] -le 'z'))) { $j++ }
            if ($j -lt $len) { $j++ }
            [void]$sb.Append($s.Substring($i, $j - $i))
            $i = $j
        } else {
            [void]$sb.Append($s[$i]); $vis++; $i++
        }
    }
    if ($script:UseAnsi) { [void]$sb.Append($C.Reset) }
    [void]$sb.Append('~')
    return $sb.ToString()
}

function Get-ConsoleSize {
    $w = 116; $h = 44
    try {
        if (-not [Console]::IsOutputRedirected) {
            $w = [Console]::WindowWidth
            $h = [Console]::WindowHeight
        }
    } catch {}
    if ($w -lt 74) { $w = 74 }
    if ($h -lt 14) { $h = 14 }
    return @{ Width = $w; Height = $h }
}

function Get-MetricProp([string]$mode, [string]$prefix) {
    switch ($mode) {
        'eq'  { return "${prefix}eq" }
        'out' { return "${prefix}out" }
        'io'  { return "${prefix}io" }
        default { return "${prefix}tot" }
    }
}

function Get-MetricLabel([string]$mode) {
    switch ($mode) {
        'eq'  { return 'Weighted eq' }
        'out' { return 'Output' }
        'io'  { return 'Uncached IO' }
        default { return 'Total' }
    }
}

# ---------------------------------------------------------------------------
# Interactive UI state (collapsible categories + expandable endpoint drawers!)
# ---------------------------------------------------------------------------
$catExpanded = @{
    paid   = $true
    free   = [bool]$ExpandAll
    stack  = $true
    matrix = $true
    team   = [bool]$ExpandAll
}
$nodeExpanded = @{}   # nodeId -> $true/$false
$metricMode = 'eq'    # 'eq' (Weighted apples-to-apples default) -> 'tot' -> 'io' -> 'out'
$perfSort = 'default' # 'default' -> 'accept' -> 'latency' -> 'tps'
$inlineTokens = $true # toggled with [D]
$paused = $false
$selectedIdx = 0
$scrollTop = 0
$tick = 0
$rateSinceUtc = $null
$script:LastLineCount = 0
$script:SelectableIds = New-Object System.Collections.ArrayList

$pollState = @{
    inFlight   = $false
    ps         = $null
    handle     = $null
    data       = $null
    rawJson    = ''
    err        = $null
    lastUpdate = $null
    elapsedMs  = 0
    nextPoll   = [datetime]::MinValue
    resetNudged = @{}
}

$pool = [runspacefactory]::CreateRunspacePool(1, 2)
$pool.Open()
$providersCsv = if ($Providers.Count -gt 0) { ($Providers -join ',') } else { '' }

$script:notice = ''
$script:noticeUntil = [datetime]::MinValue
$script:pollAgain = $false

function Expand-Drawers($data) {
    foreach ($id in 'gw:bifrost','local:llama-swap','perf:evals') { $nodeExpanded[$id] = $true }
    $nodeExpanded['team:recent'] = $true
    foreach ($m in $data.teammates.by_model) { $nodeExpanded["team:$($m.route):$($m.model)"] = $true }
    foreach ($p in @($data.paid)) { $nodeExpanded["paid:$($p.pool)"] = $true }
    foreach ($f in @($data.free)) { $nodeExpanded["free:$($f.id)"] = $true }
    foreach ($x in @($data.calibration_matrix)) { $nodeExpanded["mat:$($x.pool):$($x.model)"] = $true }
    foreach ($m in @($data.model_performance)) { $nodeExpanded["perf:$($m.provider):$($m.model)"] = $true }
}

function Invoke-Control([string]$key) {
    $data = $pollState.data
    $swap = (Get-Prop $data 'local') | Where-Object id -eq 'local-llama-swap' | Select-Object -First 1
    try {
        if ($key -eq 'G') {
            if ($NoNetwork -or -not $swap -or $swap.status -notin 'paused','idle','loaded') {
                $script:notice = '[G] Gaming lock unavailable (check live status)'
                return
            }
            $resume = $swap.status -eq 'paused'
            $actions = if ($resume) { 'resume' } else { 'pause','unload' }
            $file = Join-Path $ScriptDir 'LlamaSwap.ps1'
            $dir = $script:DataDir -replace '(\\+)$', '$1$1'
            try {
                foreach ($action in $actions) {
                    $cmd = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$file`" -Action $action -DataDir `"$dir`""
                    $child = Start-Process powershell.exe -ArgumentList $cmd -WindowStyle Hidden -PassThru
                    try {
                        if (-not $child.WaitForExit(5000)) { $child.Kill(); throw 'Timeout' }
                        if ($child.ExitCode -ne 0) { throw 'Control failed' }
                    } finally { $child.Dispose() }
                }
                $script:notice = if ($resume) { '[G] Gaming lock RELEASED' } else { '[G] Gaming lock ENABLED (503 + unloaded)' }
            } finally {
                if ($pollState.inFlight) { $script:pollAgain = $true } else { Start-Poll }
            }
        } else {
            if ($key -eq 'B') {
                $label = 'Bifrost'; $url = Get-Prop (Get-Prop $data 'gateway') 'url'
                if (-not $url) { $url = 'http://127.0.0.1:8080' }
                $url += '/'
            } else {
                $label = 'llama-swap'; $url = Get-Prop $swap 'url'
                if (-not $url) { $url = 'http://127.0.0.1:8090' }
                $url += '/ui/'
            }
            if ($url -notmatch '\Ahttp://(127\.0\.0\.1|localhost|\[::1\])(:[0-9]{1,5})?/(ui/)?\z') { throw 'Loopback required' }
            $brave = 'C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe'
            if (Test-Path -LiteralPath $brave) { Start-Process $brave -ArgumentList $url; $label += ' UI in Brave' }
            else { Start-Process $url; $label += ' UI' }
            $script:notice = "[$key] Opened $label"
        }
    } catch { $script:notice = "[$key] Control failed; check service status" }
    finally { $script:noticeUntil = (Get-Date).AddSeconds(8) }
}

function Start-Poll([switch]$ForceCooldown) {
    if ($pollState.inFlight) { return }
    $ps = [powershell]::Create()
    $ps.RunspacePool = $pool
    [void]$ps.AddScript($PollWorkerScript)
    [void]$ps.AddArgument($script:PythonExe)
    [void]$ps.AddArgument($TelemetryPy)
    [void]$ps.AddArgument($providersCsv)
    [void]$ps.AddArgument($WindowMinutes)
    [void]$ps.AddArgument($MinPoints)
    [void]$ps.AddArgument($MinMinutes)
    [void]$ps.AddArgument($script:FreePoolDir)
    [void]$ps.AddArgument($script:DataDir)
    [void]$ps.AddArgument($rateSinceUtc)
    [void]$ps.AddArgument([bool]$ForceCooldown)
    [void]$ps.AddArgument([bool]$NoNetwork)
    $pollState.ps = $ps
    $pollState.handle = $ps.BeginInvoke()
    $pollState.inFlight = $true
}

function Collect-Poll([datetime]$now) {
    if (-not $pollState.inFlight) { return $false }
    if (-not $pollState.handle.IsCompleted) { return $false }
    $res = $null
    try {
        $items = $pollState.ps.EndInvoke($pollState.handle)
        if ($items -and $items.Count -gt 0) { $res = $items[$items.Count - 1] }
    } catch {
        $res = @{ ok = $false; data = $null; raw = ''; err = [string]$_.Exception.Message; elapsedMs = 0 }
    } finally {
        try { $pollState.ps.Dispose() } catch {}
        $pollState.ps = $null
        $pollState.handle = $null
        $pollState.inFlight = $false
    }
    $pollState.lastUpdate = $now
    $pollState.nextPoll = $now.AddSeconds([math]::Max(15, $Interval))
    if ($res) {
        $pollState.elapsedMs = [int]$res.elapsedMs
        if ($res.ok -and $res.data) {
            if (-not $pollState.data -and -not $ExpandAll) {
                $t = $res.data.teammates
                $nodeExpanded['perf:evals'] = $false
                $catExpanded.team = $t.available -and ($t.totals.total -gt 0 -or $t.totals.running -gt 0)
            }
            if ($ExpandAll -and -not $pollState.data) { Expand-Drawers $res.data }
            $pollState.data = $res.data
            $pollState.rawJson = [string]$res.raw
            $pollState.err = $null
        } else {
            $pollState.err = [string]$res.err
        }
    }
    return $true
}

function Toggle-Node([string]$id) {
    if ($id -like 'cat:*') {
        $k = $id.Substring(4)
        $catExpanded[$k] = -not $catExpanded[$k]
    } else {
        $cur = $false
        if ($nodeExpanded.ContainsKey($id)) { $cur = [bool]$nodeExpanded[$id] }
        $nodeExpanded[$id] = -not $cur
    }
}

function Set-NodeExpanded([string]$id, [bool]$val) {
    if ($id -like 'cat:*') {
        $catExpanded[$id.Substring(4)] = $val
    } else {
        $nodeExpanded[$id] = $val
    }
}

function Render-Dashboard([datetime]$now) {
    $sz = Get-ConsoleSize
    $winW = $sz.Width
    $boxW = [math]::Min([math]::Max(72, $winW - 2), 124)
    $barW = if ($boxW -lt 88) { 14 } elseif ($boxW -lt 104) { 18 } else { 20 }
    $data = $pollState.data

    # Header lines (pinned above scrollable body)
    $hdrLines = New-Object System.Collections.Generic.List[string]
    $dash = if ($Ascii) { '-' } else { [char]0x2014 }
    $title = " Provider Router $dash Control Plane "
    $sync = if ($paused) { 'PAUSED' } elseif ($pollState.inFlight) { 'SYNCING' } else { 'SYNC' }
    $clock = ' ' + $now.ToString('yyyy-MM-dd HH:mm:ss') + "  $sync "
    $dashFill = [math]::Max(1, $boxW - 3 - $title.Length - $clock.Length)
    $hdrLines.Add("$($C.Cyan)$($G.TL)$($G.H)$($C.Bold)$($C.Bright)$title$($C.Reset)$($C.Cyan)$($G.H * $dashFill)$($C.Dim)$clock$($C.Cyan)$($G.TR)$($C.Reset)")

    $pollTxt = if ($paused) {
        "$($C.Yellow)PAUSED$($C.Reset)"
    } elseif ($pollState.inFlight) {
        "$($C.Cyan)$($G.Spin[$tick % $G.Spin.Count]) syncing...$($C.Reset)"
    } elseif ($pollState.nextPoll -gt $now) {
        $sLeft = [math]::Max(0, [int][math]::Ceiling(($pollState.nextPoll - $now).TotalSeconds))
        "next $($C.Bright)${sLeft}s$($C.Reset)"
    } else { 'ready' }

    $paidArr  = @()
    $freeArr  = @()
    $localArr = @()
    $matArr   = @()
    $subArr   = @()
    $perfArr  = @()
    if ($null -ne $data) {
        if ($null -ne $data.paid)  { $paidArr  = @($data.paid) }
        if ($null -ne $data.free)  { $freeArr  = @($data.free) }
        if ($null -ne $data.local) { $localArr = @($data.local) }
        if ($null -ne $data.calibration_matrix) { $matArr = @($data.calibration_matrix) }
        if ($null -ne $data.subscription_rollups) { $subArr = @($data.subscription_rollups) }
        if ($null -ne $data.model_performance)  { $perfArr = @($data.model_performance) }
    }

    $paidOk = 0; $paidCool = 0; $wkCappedCnt = 0
    foreach ($p in $paidArr) {
        if (@($p.buckets).Count -gt 0) { $paidOk++ }
        elseif ($p.note) { $paidCool++ }
        $cp = Get-Prop $p 'coupling'
        if ($cp -and $cp.binding -eq 'weekly') { $wkCappedCnt++ }
    }
    $freeReady = @($freeArr | Where-Object { $_.health -eq 'ready' }).Count
    $mLbl = Get-MetricLabel $metricMode

    $gateway = Get-Prop $data 'gateway'
    $team = Get-Prop $data 'teammates'
    $swap = $localArr | Where-Object id -eq 'local-llama-swap' | Select-Object -First 1
    $gwColor = $C.Dim; $gwStatus = 'UNCHECKED'; $gwStats = ''
    if ($gateway) {
        $gwStatus = $gateway.status.ToUpper().Replace('AUTH_REQUIRED','AUTH_REQ')
        if ($gwStatus -eq 'ONLINE') {
            $gt = $gateway.totals
            $gwColor = $C.Green
            $gwStats = " ($($gt.success) ok, $($gt.provider_rate_limited_429 + $gt.policy_rate_limited_429) 429$(if ((Get-Prop $gt 'other_errors') -gt 0) { ", $($gt.other_errors) err" }))"
        } elseif ($gwStatus -eq 'OFFLINE') { $gwColor = $C.Red }
        elseif ($gwStatus -eq 'AUTH_REQ') { $gwColor = $C.Yellow }
    }
    $gpuColor = $C.Dim; $gpuText = 'UNCHECKED'; $registry = @()
    if ($swap) {
        $registry = @($swap.registered_models)
        if (!$registry.Count) { $registry = @($swap.configured_models) }
        switch ($swap.status) {
            'idle' { $gpuColor = $C.Cyan; $gpuText = 'IDLE'; if ($registry.Count) { $gpuText += " (0/$($registry.Count))" } }
            'loaded' { $gpuColor = $C.Green; $gpuText = 'LOADED: ' + $swap.loaded_models[0] }
            'paused' { $gpuColor = $C.Bold + $C.BgWarn; $gpuText = 'PAUSED (503 LOCK)' }
            'offline' { $gpuColor = $C.Red; $gpuText = 'OFFLINE' }
            'auth_required' { $gpuText = 'AUTH_REQ' }
        }
    }
    $runningCount = 0; $runCount = 0
    if ($team) { $runningCount = $team.totals.running; $runCount = $team.totals.runs }
    $keyed = @($freeArr | Where-Object key_saved).Count
    $sep = " $($G.Dot) "
    $infra = "${gwColor}Bifrost: $gwStatus$gwStats$($C.Reset)${sep}${gpuColor}GPU Swap: $gpuText$($C.Reset)${sep}Teammates: $runningCount running / $runCount runs"
    $quota = "Paid: $paidOk ok $paidCool cool${sep}$wkCappedCnt wk-capped${sep}FreePool: $keyed/$($freeArr.Count) keyed${sep}Metric: $mLbl [M]${sep}$pollTxt"
    if ((Strip-Ansi $infra).Length -gt $boxW - 4) {
        $infra = "${gwColor}Bifrost: $gwStatus$($C.Reset)${sep}${gpuColor}GPU: $gpuText$($C.Reset)${sep}Teammates: $runningCount/$runCount"
        if ((Strip-Ansi $infra).Length -gt $boxW - 4 -and $gpuText.StartsWith('LOADED:')) { $infra = $infra.Replace($gpuText,'LOADED') }
    }
    if ((Strip-Ansi $quota).Length -gt $boxW - 4) {
        $quota = "Paid: $paidOk ok $paidCool cool $wkCappedCnt wk${sep}FreePool: $keyed/$($freeArr.Count)${sep}$mLbl [M]${sep}$pollTxt"
    }
    foreach ($line in $infra,$quota) {
        $pad = ' ' * [math]::Max(0, $boxW - 3 - (Strip-Ansi $line).Length)
        $hdrLines.Add("$($C.Cyan)$($G.V)$($C.Reset) $line$pad$($C.Cyan)$($G.V)$($C.Reset)")
    }
    $hdrLines.Add("$($C.Cyan)$($G.BL)$($G.H * ($boxW - 2))$($G.BR)$($C.Reset)")
    if ($now -lt $script:noticeUntil) { $hdrLines.Add("  $($C.Cyan)$script:notice$($C.Reset)") }

    # Build scrollable rows: each item = @{ text; nodeId }
    $rows = New-Object System.Collections.Generic.List[object]
    $script:SelectableIds = New-Object System.Collections.ArrayList

    function Add-Row([string]$text, [string]$nodeId = '') {
        if ($nodeId) { [void]$script:SelectableIds.Add($nodeId) }
        $rows.Add(@{ text = $text; nodeId = $nodeId })
    }

    if ($null -eq $data) {
        Add-Row ''
        if ($pollState.err) {
            Add-Row "  $($C.Red)Telemetry error: $($pollState.err)$($C.Reset)"
        } else {
            Add-Row "  $($C.Cyan)$($G.Spin[$tick % $G.Spin.Count]) Polling paid CLIs, reading FreePool & calibrating tokens...$($C.Reset)"
        }
    } else {
        if ($pollState.err) {
            Add-Row "  $($C.Yellow)Last refresh warning: $($pollState.err)$($C.Reset)"
        }

        # ===================================================================
        # CATEGORY 1: PAID SUBSCRIPTIONS
        # ===================================================================
        $c1Open = [bool]$catExpanded['paid']
        $c1Arrow = if ($c1Open) { $G.Exp } else { $G.Col }
        $c1Hint = if ($c1Open) { "($($paidArr.Count) pools - Enter on a pool for token & eval drill-down)" } else { "($paidOk ok, $wkCappedCnt weekly-capped)" }
        Add-Row ''
        Add-Row ("$($C.Bold)$($C.Cyan)[1] PAID SUBSCRIPTIONS $c1Arrow$($C.Reset)  $($C.Dim)$c1Hint$($C.Reset)") 'cat:paid'

        if ($c1Open) {
            $detailedReset = $boxW -ge 94
            $resetW = if ($detailedReset) { 21 } else { 12 }

            foreach ($p in $paidArr) {
                $nid = "paid:$($p.pool)"
                $isOpen = $nodeExpanded.ContainsKey($nid) -and [bool]$nodeExpanded[$nid]
                $nArrow = if ($isOpen) { $G.Exp } else { $G.Col }
                $cp = Get-Prop $p 'coupling'
                $cals = @(Get-Prop $p 'calibrations' | Where-Object { $null -ne $_ })
                $ev = Get-Prop $p 'evals'
                $bks = @(Get-Prop $p 'buckets' | Where-Object { $null -ne $_ })

                # Source tag
                $srcTag = if ($p.error) { "$($C.Red)[$($p.provider) $($G.Dot) err]$($C.Reset)" }
                          elseif ($bks.Count -eq 0 -and $p.note) { "$($C.Yellow)[$($p.provider) $($G.Dot) cooldown]$($C.Reset)" }
                          elseif ($p.source -eq 'log') { "$($C.Yellow)[$($p.provider) $($G.Dot) log]$($C.Reset)" }
                          else { "$($C.Cyan)[$($p.provider) $($G.Dot) live]$($C.Reset)" }

                # Coupling / dynamic cap badge
                $capBadge = ''
                if ($cp -and $null -ne $cp.ratio_5h_to_wk) {
                    $kTxt = "k=$([math]::Round([double]$cp.ratio_5h_to_wk, 2))x"
                    if ($cp.binding -eq 'weekly') {
                        $capBadge = "  $($C.Magenta)WK-CAP ($kTxt)$($C.Reset)"
                    } elseif ($cp.binding -eq '5h') {
                        $capBadge = "  $($C.Cyan)5H-BOUND ($kTxt)$($C.Reset)"
                    } elseif ($cp.binding -eq 'exhausted') {
                        $capBadge = "  $($C.BgRed) EXHAUSTED $($C.Reset)"
                    } else {
                        $capBadge = "  $($C.Dim)($kTxt)$($C.Reset)"
                    }
                }

                # Inline usable token summary (dynamic min across coupled windows!)
                $tokBadge = ''
                if ($inlineTokens -and $cals.Count -gt 0) {
                    $mKey = Get-MetricProp $metricMode ''
                    $vals = @()
                    foreach ($cal in $cals) {
                        $un = Get-Prop (Get-Prop $cal 'remaining_est') 'usable_now'
                        if ($un) { $vals += [double](Get-Prop $un $mKey) }
                    }
                    if ($vals.Count -eq 1) {
                        $tokBadge = "  $($C.Bright)~$(Fmt-Tokens $vals[0])$($C.Reset)$($C.Dim) $mLbl left$($C.Reset)"
                    } elseif ($vals.Count -gt 1) {
                        $mn = ($vals | Measure-Object -Minimum).Minimum
                        $mx = ($vals | Measure-Object -Maximum).Maximum
                        $tokBadge = "  $($C.Bright)~$(Fmt-Tokens $mn)-$(Fmt-Tokens $mx)$($C.Reset)$($C.Dim) $mLbl left$($C.Reset)"
                    }
                }

                Add-Row ("  $($C.Dim)$nArrow$($C.Reset) $($C.Bold)$($C.Bright)$($p.title)$($C.Reset)  $srcTag$capBadge$tokBadge") $nid

                if ($p.error) {
                    Add-Row ("    $($C.Red)$($G.Last) $($p.error)$($C.Reset)")
                    continue
                }
                if ($bks.Count -eq 0) {
                    $ra = To-Local ([string](Get-Prop $p 'retry_after_utc'))
                    $msg = if ($ra -and $ra -gt $now) {
                        "rate-limited - auto-retry at $($ra.ToString('HH:mm')) (in $(Fmt-Span ($ra - $now)))"
                    } elseif ($p.note) { [string]$p.note } else { 'no active quota windows' }
                    Add-Row ("    $($C.Dim)$($G.Last) $msg$($C.Reset)")
                    continue
                }

                for ($bi = 0; $bi -lt $bks.Count; $bi++) {
                    $b = $bks[$bi]
                    $isLastB = ($bi -eq ($bks.Count - 1)) -and (-not $isOpen)
                    $tc = if ($isLastB) { $G.Last } else { $G.Branch }
                    $winCol = '{0,-7}' -f $b.window
                    $rawPct = [double]$b.remaining_pct
                    $effPct = if ($null -ne (Get-Prop $b 'effective_pct')) { [double]$b.effective_pct } else { $rawPct }
                    $phPct  = if ($null -ne (Get-Prop $b 'phantom_pct')) { [double]$b.phantom_pct } else { 0.0 }

                    $hCol = Get-HealthColor $effPct
                    $pctTxt = "${hCol}$(Fmt-Pct $effPct)$($C.Reset)"
                    $barTxt = Build-CoupledBar $effPct $phPct $barW

                    # Reset / phantom info column
                    $rstDt = To-Local ([string](Get-Prop $b 'reset_utc'))
                    if ($phPct -gt 0.5) {
                        $phTxt = "raw $("{0:N0}" -f $rawPct)% (wk-cap)"
                        $rstCol = "$($C.Magenta)$($phTxt.PadRight($resetW))$($C.Reset)"
                    } elseif ($null -eq $rstDt) {
                        $t = if ($rawPct -ge 99.95) { 'full (idle)' } else { 'no timer' }
                        $rstCol = "$($C.Dim)$($t.PadRight($resetW))$($C.Reset)"
                    } else {
                        $sp = $rstDt - $now
                        if ($sp.TotalSeconds -le 0) {
                            $rstCol = "$($C.Green)$('resetting...'.PadRight($resetW))$($C.Reset)"
                        } else {
                            $sTxt = Fmt-Span $sp
                            $comb = if ($detailedReset) { "in $sTxt (@ $(Fmt-ResetAt $rstDt $now))" } else { "in $sTxt" }
                            $rstCol = "$($C.Text)$($comb.PadRight($resetW))$($C.Reset)"
                        }
                    }

                    # Burn rate & status column
                    $burn = Get-Prop $b 'burn'
                    $statusCol = ''
                    if ($effPct -le 0.01) {
                        $statusCol = "$($C.BgRed) DEPLETED $($C.Reset)"
                    } elseif ($burn -and $burn.ready -and [double]$burn.rate_pct_per_h -gt 0.05) {
                        $rt = [double]$burn.rate_pct_per_h
                        $etaHrs = $effPct / $rt
                        $etaSpan = [timespan]::FromHours([math]::Min($etaHrs, 24 * 365))
                        $bindRst = To-Local ([string](Get-Prop $cp 'binding_reset_utc'))
                        if (-not $bindRst) { $bindRst = $rstDt }
                        $rtStr = '{0:N1}%/h' -f $rt
                        if ($bindRst -and $bindRst -gt $now -and $etaSpan -lt ($bindRst - $now)) {
                            $statusCol = "$($C.Red)$rtStr  empty $(Fmt-Span $etaSpan) (!)$($C.Reset)"
                        } else {
                            $statusCol = "$($C.Green)$rtStr  safe ($(Fmt-Span $etaSpan))$($C.Reset)"
                        }
                    } else {
                        $low = if ($effPct -lt 15.0) { "$($C.Red)LOW$($C.Reset) " } else { '' }
                        $dStr = ''
                        if ($burn -and [math]::Abs([double]$burn.delta_pct) -ge 0.05) {
                            $dv = [double]$burn.delta_pct
                            $sgn = if ($dv -lt 0) { '' } else { '+' }
                            $dStr = " ($sgn$('{0:N1}' -f $dv)%)"
                        }
                        if ($Once) {
                            $statusCol = "${low}$($C.Dim)snapshot$($C.Reset)"
                        } elseif ($burn -and $burn.ready) {
                            $statusCol = "${low}$($C.Dim)idle$dStr$($C.Reset)"
                        } else {
                            $pts = if ($burn) { $burn.points } else { 1 }
                            $statusCol = "${low}$($C.Dim)warm $pts/$MinPoints$dStr$($C.Reset)"
                        }
                    }

                    Add-Row ("    $($C.Dim)$tc$($C.Reset) $($C.Bright)$winCol$($C.Reset) $pctTxt  $barTxt  $rstCol $statusCol")
                }

                # Expanded technical drawer for this paid pool
                if ($isOpen) {
                    if ($p.subtitle) {
                        Add-Row ("    $($C.Dim)$($G.V)  Models   : $($p.subtitle)$($C.Reset)")
                    }
                    if ($cp -and $null -ne $cp.ratio_5h_to_wk) {
                        $bRst = To-Local ([string](Get-Prop $cp 'binding_reset_utc'))
                        $bRstTxt = if ($bRst) { " (@ $(Fmt-ResetAt $bRst $now), in $(Fmt-Span ($bRst - $now)))" } else { '' }
                        Add-Row ("    $($C.Dim)$($G.V)  Coupling : $($C.Bright)5h/wk = $([math]::Round([double]$cp.ratio_5h_to_wk,2))x$($C.Reset)$($C.Dim) (n=$($cp.samples_n)) $($G.Dot) Binding: $($C.Magenta)$($cp.binding)$bRstTxt$($C.Reset)")
                        if ([double]$cp.phantom_5h_pct -gt 0.05) {
                            Add-Row ("    $($C.Dim)$($G.V)  Real 5h  : $($C.Bright)$("{0:N2}" -f $cp.effective_5h_pct)% usable$($C.Reset)$($C.Dim) | $($C.Magenta)$("{0:N2}" -f $cp.phantom_5h_pct)% phantom (blocked by weekly)$($C.Reset)")
                        }
                    }
                    foreach ($cal in $cals) {
                        $w5 = Get-Prop $cal.windows '5h'
                        $ww = Get-Prop $cal.windows 'weekly'
                        $wm = Get-Prop $cal.windows 'monthly'
                        $un = Get-Prop $cal.remaining_est 'usable_now'
                        $bits = New-Object System.Collections.Generic.List[string]
                        if ($w5) { $bits.Add("5h: $(Fmt-Tokens $w5.tot_per_1pct)/1% (100%=$(Fmt-Tokens $w5.full_100pct_tot))") }
                        if ($ww) { $bits.Add("wk: $(Fmt-Tokens $ww.tot_per_1pct)/1% (100%=$(Fmt-Tokens $ww.full_100pct_tot))") }
                        if ($wm) { $bits.Add("mo: $(Fmt-Tokens $wm.tot_per_1pct)/1% (100%=$(Fmt-Tokens $wm.full_100pct_tot))") }
                        $remLine = if ($un) { "Rem: $(Fmt-Tokens $un.tot) tot / $(Fmt-Tokens $un.eq) eq / $(Fmt-Tokens $un.io) io / $(Fmt-Tokens $un.out) out" } else { '' }
                        $confTag = [string](Get-Prop $cal 'confidence')
                        $cm = Get-Prop $cal 'cost_model'
                        $r2Tag = if ($cm -and $null -ne $cm.r2) { " R2=$($cm.r2)" } else { '' }
                        Add-Row ("    $($C.Dim)$($G.V)  Cal [$($C.Cyan)$($cal.model)$($C.Reset)$($C.Dim) $confTag$r2Tag]: $($bits -join ' | ')$($C.Reset)")
                        if ($remLine) {
                            Add-Row ("    $($C.Dim)$($G.V)       -> $($C.Bright)$remLine$($C.Reset)$($C.Dim) [bound by $($un.binding_window)]$($C.Reset)")
                        }
                    }
                    if ($ev) {
                        $avgT = if ($ev.avg_tok_per_accept) { "$(Fmt-Tokens $ev.avg_tok_per_accept) tok/accept" } else { 'n/a' }
                        $avgM = if ($ev.avg_ms) { "$([math]::Round([double]$ev.avg_ms / 1000.0, 1))s avg" } else { 'n/a' }
                        Add-Row ("    $($C.Dim)$($G.Last)  Ledger   : $($C.Green)$($ev.accepted) acc$($C.Reset)$($C.Dim) / $($ev.partial) part / $($ev.rejected) rej / $($ev.blocked) blk $($G.Dot) $avgT $($G.Dot) $avgM$($C.Reset)")
                    } else {
                        Add-Row ("    $($C.Dim)$($G.Last)  Poll     : $($p.elapsed_ms)ms $($G.Dot) source=$($p.source)$($C.Reset)")
                    }
                }
            }
        }

        $arrow = if ($catExpanded.stack) { $G.Exp } else { $G.Col }
        Add-Row ''
        Add-Row "$($C.Bold)$($C.Cyan)[2] ROUTER GATEWAY & LOCAL GPU $arrow$($C.Reset)" 'cat:stack'
        if ($catExpanded.stack) {
            if ($gateway) {
                $open = $nodeExpanded['gw:bifrost'] -or ($Once -and $gateway.providers.Count)
                $arrow = if ($open) { $G.Exp } else { $G.Col }
                $routes = $gateway.configured_routes
                $hint = ''
                if ($routes) {
                    $hint = 'VKs: ' + (@($routes.virtual_keys.PSObject.Properties | ForEach-Object { $_.Name }) -join ', ')
                    $vk = Get-Prop $routes.virtual_keys 'free-cloud'
                    if (Get-Prop $vk 'request_max_limit') { $hint += " ($($vk.request_max_limit)/$(Get-Prop $vk 'request_reset_duration'))" }
                }
                $port = if ($gateway.url) { ([uri]$gateway.url).Port } else { 8080 }
                $rowText = "  $arrow Bifrost Gateway (:$port)  $gwColor$gwStatus$($C.Reset)  $($gateway.detail -replace '^online ','')"
                if ((Strip-Ansi $rowText).Length + $hint.Length + 4 -gt $boxW) {
                    Add-Row $rowText 'gw:bifrost'
                    Add-Row "    $($C.Dim)$hint$($C.Reset)"
                } else { Add-Row "$rowText  $($C.Dim)$hint$($C.Reset)" 'gw:bifrost' }
                $aliases = Get-Prop $routes 'free_aliases'
                if ($aliases) {
                    $names = @($aliases.PSObject.Properties | ForEach-Object { $_.Name })
                    if ($names.Count) { Add-Row ("    Aliases: " + ($names -join ', ')) }
                }
                if ($open) {
                    Add-Row "    Gateway: $($gateway.status)  |  provider breakdown"
                    foreach ($row in @($gateway.providers)) {
                        $ms = if ($null -eq $row.avg_upstream_latency_ms) { '-' } else { [math]::Round($row.avg_upstream_latency_ms, 1) }
                        Add-Row ("    $($row.provider): $($row.success) ok, $($row.provider_429) prov-429, $($row.policy_429) pol-429, $($row.other_errors) err, $($row.input_tokens + $row.output_tokens) tok, $ms avg ms, $($row.keys_up) keys up")
                    }
                    if ($routes) {
                        Add-Row "    local: $($routes.local_providers -join ', ')"
                        Add-Row "    free-cloud: $($routes.free_providers -join ', ')"
                    }
                }
            } else { Add-Row '  Bifrost Gateway  UNCONFIGURED' }
            if ($swap) {
                $open = $nodeExpanded['local:llama-swap']
                $arrow = if ($open) { $G.Exp } else { $G.Col }
                $swapPort = if ($swap.url) { ([uri]$swap.url).Port } else { 8090 }
                $detail = if ($swap.status -eq 'paused') { $gpuText } else { $swap.detail }
                Add-Row "  $arrow llama-swap (:$swapPort)  $gpuColor$detail$($C.Reset)  [G] Gaming Lock" 'local:llama-swap'
                if ($open) {
                    Add-Row "    $($registry.Count) models: $($registry -join ', ')"
                    Add-Row "    $($swap.url)"
                }
            } else { Add-Row '  llama-swap  UNCONFIGURED' }
            foreach ($l in $localArr) {
                if ($l.id -ne 'local-llama-swap') { Add-Row "    $($C.Dim)$($l.title)  $($l.status)  $($l.detail)$($C.Reset)" }
            }
        }

        # ===================================================================
        # CATEGORY 3: FREE CLOUD ENDPOINTS (FreePool)
        # ===================================================================
        $c2Open = [bool]$catExpanded['free']
        $c2Arrow = if ($c2Open) { $G.Exp } else { $G.Col }
        $fpDegr = @($freeArr | Where-Object { $_.health -eq 'degraded' }).Count
        $fpCat  = @($freeArr | Where-Object { $_.health -eq 'catalog_only' }).Count
        $fpBlk  = @($freeArr | Where-Object { $_.health -in @('blocked', 'needs_setup', 'suspended', 'no_key') }).Count
        $c2Hint = "($freeReady ready, $fpDegr degraded, $fpCat catalog-only, $fpBlk blocked/setup - Press 3 or Enter)"
        Add-Row ''
        Add-Row ("$($C.Bold)$($C.Green)[3] FREE CLOUD POOL $c2Arrow$($C.Reset)  $($C.Dim)$c2Hint$($C.Reset)") 'cat:free'

        if ($c2Open) {
            $order = @{ ready=0; degraded=1; catalog_only=2; untested=3; no_key=4 }
            $sortedFree = $freeArr | Sort-Object { -[int]$_.bifrost_wired }, { if ($order.ContainsKey($_.health)) { $order[$_.health] } else { 5 } }, id
            foreach ($f in $sortedFree) {
                $nid = "free:$($f.id)"
                $isOpen = $nodeExpanded.ContainsKey($nid) -and [bool]$nodeExpanded[$nid]
                $nArrow = if ($isOpen) { $G.Exp } else { $G.Col }
                $hColor = switch ($f.health) {
                    'ready'        { $C.Green }
                    'degraded'     { $C.Yellow }
                    'catalog_only' { $C.Cyan }
                    'suspended'    { $C.Red }
                    default        { $C.Dim }
                }
                $hBadge = "${hColor}$('{0,-10}' -f $f.health.ToUpper())$($C.Reset)"
                $estLeft = [string](Get-Prop $f 'est_usage_left')
                $estCol = if ($f.congestion_level -in @('HIGH', 'SEVERE') -or $f.health -in @('suspended', 'blocked')) { $C.Yellow }
                          elseif ($f.health -eq 'ready') { $C.Text } else { $C.Dim }
                $nameCol = '{0,-21}' -f $f.title
                if ($f.bifrost_wired) { $nameCol += " $($C.Cyan)[GW]$($C.Reset)" }
                $mCnt = if ([int]$f.free_model_count -gt 0) { "$($f.model_count)m/$($f.free_model_count):f" }
                        elseif ([int]$f.model_count -gt 0) { "$($f.model_count)m" } else { '-' }
                Add-Row ("  $($C.Dim)$nArrow$($C.Reset) $($C.Bright)$nameCol$($C.Reset) $hBadge $($C.Dim)$('{0,7}' -f $mCnt)$($C.Reset)  ${estCol}$estLeft$($C.Reset)") $nid

                if ($isOpen) {
                    $authMode = Get-Prop $f 'auth_mode'
                    $keyStr = if ($authMode -eq 'keyless') { 'keyless (no key)' } elseif ($f.has_key) { 'DPAPI saved' } else { 'missing' }
                    $p50Txt = if ($null -ne $f.p50_ms) { "p50 $([math]::Round([double]$f.p50_ms / 1000.0, 2))s" } else { 'no lat' }
                    $p95Txt = if ($null -ne $f.p95_ms) { "p95 $([math]::Round([double]$f.p95_ms / 1000.0, 2))s" } else { '' }
                    $tpsTxt = if ($null -ne $f.avg_tok_per_s) { "$($f.avg_tok_per_s) tok/s" } else { '' }
                    $latSummary = (@($p50Txt, $p95Txt, $tpsTxt) | Where-Object { $_ }) -join ' | '
                    Add-Row ("    $($C.Dim)$($G.Branch) Endpoint : $($f.url)  (key: $keyStr, kind: $($f.meter_kind))$($C.Reset)")
                    Add-Row ("    $($C.Dim)$($G.Branch) Doc Cap  : $($f.doc_limit)$($C.Reset)")
                    Add-Row ("    $($C.Dim)$($G.Branch) Health   : pings $($f.ping_passes)/$($f.ping_runs), quiz $($f.quiz_runs), err $($f.congestion_errs)/$($f.valid_attempts) $($G.Dot) $latSummary$($C.Reset)")
                    $lk = Get-Prop $f 'live_key'
                    if ($lk -and $null -eq (Get-Prop $lk 'error')) {
                        if ($f.id -eq 'openrouter') {
                            Add-Row ("    $($C.Cyan)$($G.Branch) Live Key : free_tier=$($lk.is_free_tier) limit=$($lk.limit) rem=$($lk.limit_remaining) day=$($lk.usage_daily) wk=$($lk.usage_weekly) mo=$($lk.usage_monthly)$($C.Reset)")
                        }
                    }
                    $fr = Get-Prop $f 'free_rotation'
                    if ($fr) {
                        $frCur = Get-Prop $fr 'current_count'
                        $frTested = Get-Prop $fr 'tested_count'
                        $frAge = Get-Prop $fr 'catalog_age_h'
                        $frAdded = @(Get-Prop $fr 'added' | Where-Object { $null -ne $_ })
                        $frRemoved = @(Get-Prop $fr 'removed' | Where-Object { $null -ne $_ })
                        $frUntested = @(Get-Prop $fr 'untested' | Where-Object { $null -ne $_ })
                        $frAliases = @(Get-Prop $fr 'aliases_skipped' | Where-Object { $null -ne $_ })
                        $frEvalTotal = [int]$frCur - $frAliases.Count
                        $frAgeTxt = if ($null -ne $frAge) { "${frAge}h" } else { 'n/a' }
                        $frAliasTxt = if ($frAliases.Count -gt 0) { ", $($frAliases.Count) alias" } else { '' }
                        $frDiff = if ($frAdded.Count -gt 0 -or $frRemoved.Count -gt 0) { " +$($frAdded.Count)/-$($frRemoved.Count)" } else { '' }
                        Add-Row ("    $($C.Cyan)$($G.Branch) Rotation : $frCur :free ($frTested/$frEvalTotal tested$frAliasTxt; age $frAgeTxt)$frDiff$($C.Reset)")
                        if ($frUntested.Count -gt 0) {
                            $uShow = @($frUntested | Select-Object -First 5)
                            $uMore = if ($frUntested.Count -gt 5) { " +$($frUntested.Count - 5) more" } else { '' }
                            Add-Row ("    $($C.Yellow)$($G.Branch) Untested : $($uShow -join ', ')$uMore$($C.Reset)")
                        }
                    }
                    $nextAct = Get-Prop $f 'next_action'
                    if ($nextAct) {
                        Add-Row ("    $($C.Yellow)$($G.Branch) Next Step: $nextAct$($C.Reset)")
                    }
                    $fModels = @()
                    if ($null -ne (Get-Prop $f 'models')) { $fModels = @($f.models) }
                    if ($fModels.Count -gt 0) {
                        Add-Row ("    $($C.Dim)$($G.Branch) Models tested ($($fModels.Count)):$($C.Reset)")
                        for ($mi = 0; $mi -lt $fModels.Count; $mi++) {
                            $fm = $fModels[$mi]
                            $mtc = if ($mi -eq $fModels.Count - 1) { $G.Last } else { $G.Branch }
                            $mName = [string]$fm.model
                            if ($mName.Length -gt 34) { $mName = $mName.Substring(0, 33) + '~' }
                            $qStr = if ($fm.quiz_score) { "quiz:$($fm.quiz_score)" } elseif ($fm.quiz_outcome) { "quiz:$($fm.quiz_outcome)" } else { '-' }
                            $lStr = if ($null -ne $fm.p50_ms) { "$([math]::Round([double]$fm.p50_ms / 1000.0, 2))s" } else { '-' }
                            $tStr = if ($null -ne $fm.tok_per_s) { "$([math]::Round([double]$fm.tok_per_s)) t/s" } else { '-' }
                            $mCol = if ($fm.server_errs -gt 0) { $C.Yellow } elseif ($fm.ping_passes -gt 0) { $C.Green } else { $C.Dim }
                            Add-Row ("      $($C.Dim)$mtc$($C.Reset) ${mCol}$('{0,-34}' -f $mName)$($C.Reset) ping $($fm.ping_passes)/$($fm.ping_runs)  $('{0,-14}' -f $qStr)  $('{0,6}' -f $lStr)  $('{0,7}' -f $tStr)  $($C.Dim)$($fm.last_outcome)$($C.Reset)")
                        }
                    } else {
                        $cSamp = @()
                        if ($null -ne (Get-Prop $f 'catalog_sample')) { $cSamp = @($f.catalog_sample) }
                        $sTxt = if ($cSamp.Count -gt 0) { " | sample: " + ($cSamp -join ', ') } else { '' }
                        Add-Row ("    $($C.Dim)$($G.Last) Telemetry: 0 probes logged yet ($($f.catalog_status))$sTxt$($C.Reset)")
                    }
                }
            }
        }

        $arrow = if ($catExpanded.team) { $G.Exp } else { $G.Col }
        $hint = if ($team.available) { "$($team.totals.total) runs" } else { 'unavailable' }
        Add-Row ''
        Add-Row "$($C.Bold)$($C.Magenta)[4] TEAMMATES & MODEL LEDGER $arrow$($C.Reset)  $hint" 'cat:team'
        if ($catExpanded.team) {
            Add-Row "  $($C.Bold)Hermes Teammates (default)  $runningCount running$($C.Reset)"
            $roleFmt = '    {0,-18} {1,-33} {2,14} {3,9} {4,8}  {5}'
            Add-Row ($roleFmt -f 'Role','Route / Model','Runs (OK/Fail)','Tokens','Avg Dur','Last Status')
            foreach ($role in $team.by_role) {
                $dur = if ($null -eq $role.avg_duration_s) { '-' } else { '{0:0.#}s' -f $role.avg_duration_s }
                $stats = "$($role.runs) ($($role.succeeded)/$($role.failed))"
                $route = "$($role.route) / $($role.model)"
                Add-Row ($roleFmt -f (Clip-Visible $role.teammate 18),(Clip-Visible $route 33),$stats,(Fmt-Tokens $role.tokens_total),$dur,$role.last_status)
            }
            $arrow = if ($nodeExpanded['team:recent']) { $G.Exp } else { $G.Col }
            Add-Row "  $arrow Recent runs ($($team.recent_runs.Count))" 'team:recent'
            if ($nodeExpanded['team:recent']) {
                foreach ($recent in $team.recent_runs) {
                    Add-Row "    $($recent.created_utc)  $($recent.run_id)  $($recent.teammate)  $($recent.status)  $(Fmt-Tokens $recent.tokens_total) tok"
                }
            }
            foreach ($run in $team.active_runs) {
                $elapsed = if ($null -ne $run.elapsed_s) { Fmt-Span ([timespan]::FromSeconds($run.elapsed_s)) } else { '-' }
                Add-Row "  $($C.Cyan)RUNNING  $($run.teammate)  $($run.model)  $($run.route)  $elapsed$($C.Reset)"
            }
            $fmt = '{0,-23} {1,-22} {2,12} {3,6} {4,8}  {5}'
            if ($team.by_model.Count) {
                Add-Row ('    ' + ($fmt -f 'Model','Route/Tier','Runs ok/fail','Rate','Avg Dur','Tokens tot (in/out/cache)'))
            }
            foreach ($m in $team.by_model) {
                $id = "team:$($m.route):$($m.model)"
                $arrow = if ($nodeExpanded[$id]) { $G.Exp } else { $G.Col }
                $rate = if ($null -ne $m.success_rate) { "$($m.success_rate)%" } else { '-' }
                $dur = if ($null -ne $m.avg_duration_s) { '{0:0.#}s' -f $m.avg_duration_s } else { '-' }
                $tokens = "$(Fmt-Tokens $m.tokens_total) ($(Fmt-Tokens $m.tokens_in)/$(Fmt-Tokens $m.tokens_out)/$(Fmt-Tokens $m.tokens_cache_read))"
                $stats = "$($m.runs) $($m.succeeded)/$($m.failed)"
                Add-Row ("  $arrow " + ($fmt -f $m.model,"$($m.route)/$($m.tier)",$stats,$rate,$dur,$tokens)) $id
                if ($nodeExpanded[$id]) {
                    foreach ($r in $team.recent) {
                        if ($r.route -ne $m.route -or $r.provider -ne $m.provider -or $r.model -ne $m.model) { continue }
                        $dur = if ($null -ne $r.duration_s) { '{0:0.#}s' -f $r.duration_s } else { '-' }
                        Add-Row "      $($r.teammate)  $($r.status)  $($r.outcome)  $dur  $(Fmt-Tokens $r.tokens_total) tok  $($r.usage_issue)"
                    }
                }
            }
        }
        if ($catExpanded.team -and $perfArr.Count) {
            $arrow = if ($nodeExpanded['perf:evals']) { $G.Exp } else { $G.Col }
            $evTot = Get-Prop $data 'eval_totals'
            $evSummaryTxt = if ($evTot) { "$($evTot.accepted) acc / $($evTot.partial) part / $($evTot.rejected) rej / $($evTot.blocked) blk" } else { '' }
            Add-Row "  $($C.Dim)$($G.H * ($boxW - 6))$($C.Reset)"
            Add-Row "  $arrow Model Performance & Quiz Ledger ($($perfArr.Count) models)  $evSummaryTxt  sort:$perfSort [S]" 'perf:evals'
        }
        if ($catExpanded.team -and $nodeExpanded['perf:evals'] -and $perfArr.Count) {
            $sortedPerf = switch ($perfSort) {
                'accept'  { @($perfArr | Sort-Object { if ($null -eq $_.work.accept_rate) { -1 } else { -1 * [double]$_.work.accept_rate } }, { -1 * [int]$_.work.accepted }) }
                'latency' { @($perfArr | Sort-Object { if ($null -eq $_.p50_ms) { 1e9 } else { [double]$_.p50_ms } }) }
                'tps'     { @($perfArr | Sort-Object { if ($null -eq $_.tok_per_s) { -1 } else { -1 * [double]$_.tok_per_s } }) }
                default   { $perfArr }
            }

            Add-Row ("    $($C.Dim)$('{0,-31}' -f 'Model') $('{0,-12}' -f 'Prov/Tier')  $('{0,-14}' -f 'Work A/P/R/B')  $('{0,-11}' -f 'Quiz')  $('{0,-6}' -f 'Ping')  $('{0,6}' -f 'p50')  $('{0,7}' -f 'Tok/s')$($C.Reset)")
            Add-Row ("    $($C.Dim)$($G.H * ([math]::Min($boxW - 6, 102)))$($C.Reset)")

            foreach ($mp in $sortedPerf) {
                $mid = "perf:$($mp.provider):$($mp.model)"
                $mOpen = $nodeExpanded.ContainsKey($mid) -and [bool]$nodeExpanded[$mid]
                $mArr = if ($mOpen) { $G.Exp } else { $G.Col }

                $modelLabel = [string]$mp.model
                $grade = Get-Prop $mp 'eval_tier'
                if ($grade -in @('S','A','B','C','Drop')) { $modelLabel = "[$grade] $modelLabel" }
                if ($modelLabel.Length -gt 31) { $modelLabel = $modelLabel.Substring(0, 30) + '~' }
                $pt = "$($mp.provider)/$($mp.tier)"
                if ($pt.Length -gt 12) { $pt = $pt.Substring(0, 12) }

                $w = $mp.work
                $wTot = [int]$w.accepted + [int]$w.partial + [int]$w.rejected + [int]$w.blocked
                $wStr = if ($wTot -gt 0) {
                    $pctS = if ($null -ne $w.accept_rate) { " $([int][math]::Round([double]$w.accept_rate))%" } else { '' }
                    "$($w.accepted)/$($w.partial)/$($w.rejected)/$($w.blocked)$pctS"
                } else { '-' }

                $q = $mp.quiz
                $qStr = if ([int]$q.possible -gt 0) { "$($q.correct)/$($q.possible) ans" }
                        elseif ([int]$q.token_limit -gt 0) { 'tok_limit' }
                        elseif ([int]$q.errors -gt 0) { 'err/503' }
                        else { '-' }

                $pg = $mp.ping
                $pgStr = if ([int]$pg.runs -gt 0) { "$($pg.passes)/$($pg.runs)" } else { '-' }
                $latS = if ($null -ne $mp.p50_ms) { "$([math]::Round([double]$mp.p50_ms / 1000.0, 2))s" } else { '-' }
                $tpsS = if ($null -ne $mp.tok_per_s) { "$([math]::Round([double]$mp.tok_per_s)) t/s" } else { '-' }

                $wCol = if ($null -ne $w.accept_rate -and [double]$w.accept_rate -ge 75) { $C.Green }
                        elseif ($null -ne $w.accept_rate -and [double]$w.accept_rate -ge 40) { $C.Yellow }
                        elseif ($wTot -gt 0) { $C.Red } else { $C.Dim }
                $tCol = switch ($mp.tier) { 'paid' { $C.Cyan } 'free' { $C.Green } default { $C.Blue } }

                Add-Row ("  $($C.Dim)$mArr$($C.Reset) $($C.Bright)$('{0,-31}' -f $modelLabel)$($C.Reset) ${tCol}$('{0,-12}' -f $pt)$($C.Reset)  ${wCol}$('{0,-14}' -f $wStr)$($C.Reset)  $('{0,-11}' -f $qStr)  $('{0,-6}' -f $pgStr)  $('{0,6}' -f $latS)  $('{0,7}' -f $tpsS)") $mid

                if ($mOpen) {
                    $rolesTxt = if (@($mp.roles).Count -gt 0) { (@($mp.roles) -join ', ') } else { 'ping/quiz only' }
                    $tokAcc = if ($null -ne $w.avg_tok_per_accept) { "$(Fmt-Tokens $w.avg_tok_per_accept) tok/acc" } else { 'n/a' }
                    $qEff = if ($null -ne $w.est_accepts_per_1pct_wk) { "~$($w.est_accepts_per_1pct_wk) acc / 1% wk" } else { '' }
                    $extra = (@("roles: $rolesTxt", "checked: $($w.checked)", "major-corr: $($w.major_corr)", "avg: $tokAcc", $qEff) | Where-Object { $_ }) -join " $($G.Dot) "
                    Add-Row ("    $($C.Dim)$($G.Branch) Metrics: $extra$($C.Reset)")
                    $tList = @()
                    if ($null -ne (Get-Prop $mp 'tasks')) { $tList = @($mp.tasks) }
                    if ($tList.Count -gt 0) {
                        for ($ti = 0; $ti -lt $tList.Count; $ti++) {
                            $tk = $tList[$ti]
                            $ttc = if ($ti -eq $tList.Count - 1) { $G.Last } else { $G.Branch }
                            $tTok = if ($null -ne $tk.tokens) { "$(Fmt-Tokens $tk.tokens) tok" } else { '' }
                            $tMs  = if ($null -ne $tk.ms) { "$([math]::Round([double]$tk.ms / 1000.0, 1))s" } else { '' }
                            $oCol = if ($tk.outcome -eq 'accepted') { $C.Green } elseif ($tk.outcome -eq 'partial') { $C.Yellow } else { $C.Red }
                            Add-Row ("    $($C.Dim)$ttc$($C.Reset) $($tk.task) [$($tk.role)] -> ${oCol}$($tk.outcome)$($C.Reset) $($C.Dim)($($tk.verif), corr=$($tk.corr)) $tTok $tMs$($C.Reset)")
                        }
                    } else {
                        Add-Row ("    $($C.Dim)$($G.Last) Last ping: $($pg.last) $($G.Dot) server/congestion errs: $($mp.server_errs)$($C.Reset)")
                    }
                }
            }
        }

        # ===================================================================
        # CATEGORY 5: TOKEN-TO-QUOTA CALIBRATION MATRIX (Weekly-Normalized!)
        # ===================================================================
        $c4Open = [bool]$catExpanded['matrix']
        $c4Arrow = if ($c4Open) { $G.Exp } else { $G.Col }
        $c4Hint = "($($matArr.Count) routes $($G.Dot) $mLbl tok $($G.Dot) weekly-norm *mo/4.35 $($G.Dot) [M] Eq/Tot/IO/Out)"
        Add-Row ''
        Add-Row ("$($C.Bold)$($C.Yellow)[5] TOKEN-TO-QUOTA CALIBRATION MATRIX $c4Arrow$($C.Reset)  $($C.Dim)$c4Hint$($C.Reset)") 'cat:matrix'

        if ($c4Open) {
            $perKey  = Get-MetricProp $metricMode ''
            $p1Key   = "${perKey}_per_1pct"
            $wkP1Key = "per_1pct_wk_${perKey}"
            $wkCapKey = "cap_wk_${perKey}"

            Add-Row ("    $($C.Dim)$('{0,-28}' -f 'Pool / Model') $('{0,5}' -f '5h/wk') $('{0,6}' -f 'Cache')  $('{0,11}' -f 'per 1% wk')  $('{0,11}' -f 'Cap / wk')  $('{0,17}' -f 'Usable Now')  $('{0,-8}' -f 'Conf(n)')$($C.Reset)")
            Add-Row ("    $($C.Dim)$($G.H * ([math]::Min($boxW - 6, 108)))$($C.Reset)")

            foreach ($row in $matArr) {
                $mid = "mat:$($row.pool):$($row.model)"
                $mOpen = $nodeExpanded.ContainsKey($mid) -and [bool]$nodeExpanded[$mid]
                $mArr = if ($mOpen) { $G.Exp } else { $G.Col }

                $shortPool = ($row.pool -replace '^agy:', 'agy:' -replace ' and GPT models', '' -replace ' Models', '')
                $lbl = "$shortPool / $($row.model)"
                if ($lbl.Length -gt 28) { $lbl = $lbl.Substring(0, 27) + '~' }
                $kStr = if ($null -ne $row.ratio_5h_to_wk) { '{0:N1}x' -f [double]$row.ratio_5h_to_wk } else { '-' }
                $chPct = [double](Get-Prop $row 'cache_hit_pct')
                $chStr = '{0:N0}%' -f $chPct
                $chCol = if ($chPct -ge 80.0) { $C.Cyan } elseif ($chPct -ge 20.0) { $C.Yellow } else { $C.Dim }

                $w5 = Get-Prop $row.windows '5h'
                $ww = Get-Prop $row.windows 'weekly'
                $wm = Get-Prop $row.windows 'monthly'
                $wn = Get-Prop $row 'weekly_norm'
                $star = if ($wn -and $wn.subdivided_month) { '*' } else { '' }

                $sWk = if ($wn) { "$(Fmt-Tokens (Get-Prop $wn $wkP1Key))$star" } else { '-' }
                $cap = if ($wn) { "$(Fmt-Tokens (Get-Prop $wn $wkCapKey))/wk$star" } else { '-' }

                $un = Get-Prop $row.remaining_est 'usable_now'
                $usStr = if ($un) { "$(Fmt-Tokens (Get-Prop $un $perKey)) ($($un.binding_window))" } else { '-' }
                $nCnt = if ($w5 -and ($ww -or $wm)) { [math]::Max([int]$w5.samples_n, [int]$(if ($ww) { $ww.samples_n } else { $wm.samples_n })) }
                        elseif ($ww) { [int]$ww.samples_n }
                        elseif ($wm) { [int]$wm.samples_n }
                        elseif ($w5) { [int]$w5.samples_n } else { 0 }
                $conf = [string](Get-Prop $row 'confidence')
                if (-not $conf) { $conf = 'LOW' }
                $cTag = "$conf($nCnt)"
                $cCol = switch ($conf) { 'HIGH' { $C.Green } 'MED' { $C.Yellow } default { $C.Dim } }
                $uCol = if ($un -and $un.binding_window -eq 'weekly') { $C.Magenta } else { $C.Green }

                Add-Row ("  $($C.Dim)$mArr$($C.Reset) $($C.Bright)$('{0,-28}' -f $lbl)$($C.Reset) $($C.Cyan)$('{0,5}' -f $kStr)$($C.Reset) ${chCol}$('{0,6}' -f $chStr)$($C.Reset)  $('{0,11}' -f $sWk)  $($C.Text)$('{0,11}' -f $cap)$($C.Reset)  ${uCol}$('{0,17}' -f $usStr)$($C.Reset)  ${cCol}$('{0,-8}' -f $cTag)$($C.Reset)") $mid

                if ($mOpen) {
                    $pw = if ($wm) { $wm } elseif ($w5 -and -not $w5.derived) { $w5 } elseif ($ww) { $ww } else { $w5 }
                    $pwName = if ($wm) { 'mo' } elseif ($w5 -and -not $w5.derived) { '5h' } elseif ($ww) { 'wk' } else { '5h' }
                    if ($pw) {
                        $srcTxt = (@($pw.sources) -join ', ')
                        $iqrTxt = if ($null -ne $row.iqr_pct) { "IQR +/-$($row.iqr_pct)%" } else { 'IQR n/a' }
                        $cacheTxt = "cache_hit $($row.cache_hit_pct)%"
                        $extBurn = [double](Get-Prop $row 'ext_burn_pct_24h')
                        $extTxt = if ($extBurn -gt 0.0) { " | $($C.Yellow)ext-burn 24h: $extBurn%$($C.Reset)$($C.Dim)" } else { '' }
                        Add-Row ("    $($C.Dim)$($G.Branch) Quality   : $conf (n=$($pw.samples_n), sum=$($pw.sum_delta_pct)% $pwName) $($G.Dot) $iqrTxt $($G.Dot) $cacheTxt $($G.Dot) src: $srcTxt$extTxt$($C.Reset)")
                        Add-Row ("    $($C.Dim)$($G.Branch) Per 1% $pwName : Eq $(Fmt-Tokens $pw.eq_per_1pct) | Tot $(Fmt-Tokens $pw.tot_per_1pct) | IO $(Fmt-Tokens $pw.io_per_1pct) | Out $(Fmt-Tokens $pw.out_per_1pct)$($C.Reset)")
                    }
                    if ($wm -and $wn) {
                        Add-Row ("    $($C.Dim)$($G.Branch) Mo -> Wk* : Full mo = Eq $(Fmt-Tokens $wm.full_100pct_eq) / Tot $(Fmt-Tokens $wm.full_100pct_tot) -> /4.35 = Eq $(Fmt-Tokens $wn.cap_wk_eq)/wk / Tot $(Fmt-Tokens $wn.cap_wk_tot)/wk$($C.Reset)")
                    }
                    if ($un) {
                        Add-Row ("    $($C.Dim)$($G.Branch) Usable Now: Eq $(Fmt-Tokens $un.eq) | Tot $(Fmt-Tokens $un.tot) | IO $(Fmt-Tokens $un.io) | Out $(Fmt-Tokens $un.out) [bound: $($un.binding_window)]$($C.Reset)")
                    }
                    $cm = Get-Prop $row 'cost_model'
                    if ($cm -and $null -ne $cm.r2) {
                        $pm = $cm.pct_per_1m
                        $cp = $cm.pure_100pct_cap
                        $rt = $cm.ratios_vs_in
                        $chMap = @{ in = 'in'; cache_read = 'cr'; cache_write = 'cw'; out = 'out' }
                        $parts = New-Object System.Collections.Generic.List[string]
                        foreach ($ch in @('in', 'cache_read', 'cache_write', 'out')) {
                            $wVal = Get-Prop $pm $ch
                            if ($null -ne $wVal) {
                                $capV = Get-Prop $cp $ch
                                $rVal = Get-Prop $rt $ch
                                $rStr = if ($null -ne $rVal) { " ${rVal}x" } else { '' }
                                $parts.Add("$($chMap[$ch])=$('{0:N2}' -f [double]$wVal)%/M (~$(Fmt-Tokens $capV)$rStr)")
                            }
                        }
                        Add-Row ("    $($C.Cyan)$($G.Last) Cost Model: R2=$($cm.r2) $($G.Dot) $($parts -join ' | ')$($C.Reset)")
                    } elseif ($nCnt -ge 6) {
                        Add-Row ("    $($C.Dim)$($G.Last) Cost Model: high cross-session variance (R2 < 0.35; using ratio-of-sums)$($C.Reset)")
                    } else {
                        Add-Row ("    $($C.Dim)$($G.Last) Cost Model: collecting >=6 multi-channel ticks for NNLS fit$($C.Reset)")
                    }
                }
            }

            if ($subArr.Count -gt 0) {
                Add-Row ("    $($C.Dim)$($G.H * ([math]::Min($boxW - 6, 108)))$($C.Reset)")
                Add-Row ("    $($C.Bold)$($C.Text)BY SUBSCRIPTION BILL (weekly-normalized, 1 rep/pool - $mLbl tok):$($C.Reset)")
                foreach ($sr in $subArr) {
                    $cVal = Fmt-Tokens (Get-Prop $sr.cap_wk $perKey)
                    $uVal = Fmt-Tokens (Get-Prop $sr.usable_now $perKey)
                    $rat = Get-Prop (Get-Prop $sr 'ratio_vs_plus') $perKey
                    $ratStr = if ($null -ne $rat -and $sr.id -ne 'openai_plus') { "($('{0:N1}' -f [double]$rat)x vs Plus)" } else { '(baseline 1.0x)' }
                    $compStr = (@($sr.components) -join ' + ')
                    Add-Row ("    $($C.Dim)$($G.Dot)$($C.Reset) $($C.Bright)$('{0,-31}' -f $sr.title)$($C.Reset) $($C.Cyan)$('{0,9}' -f "$cVal/wk")$($C.Reset)  $($C.Yellow)$('{0,-16}' -f $ratStr)$($C.Reset) $($C.Dim)usable: $uVal  [$compStr]$($C.Reset)")
                }
            }
        }
    }

    # Clamp selection index
    $selCount = $script:SelectableIds.Count
    if ($selCount -eq 0) {
        $script:selectedIdx = 0
    } else {
        if ($script:selectedIdx -ge $selCount) { $script:selectedIdx = $selCount - 1 }
        if ($script:selectedIdx -lt 0) { $script:selectedIdx = 0 }
    }
    $activeNodeId = if ($selCount -gt 0 -and -not $Once) { [string]$script:SelectableIds[$script:selectedIdx] } else { '' }

    # Decorate selected row & compute viewport slice
    $bodyLines = New-Object System.Collections.Generic.List[string]
    $selectedLineIdx = 0
    for ($ri = 0; $ri -lt $rows.Count; $ri++) {
        $rObj = $rows[$ri]
        $txt = [string]$rObj.text
        if ($activeNodeId -and $rObj.nodeId -eq $activeNodeId) {
            $selectedLineIdx = $ri
            if ($script:UseAnsi) {
                $bodyLines.Add("$($C.BgSel)$($C.Cyan)$($G.Sel)$($C.Reset)$($C.BgSel) $txt$($C.Reset)")
            } else {
                $bodyLines.Add("$($G.Sel) $txt")
            }
        } else {
            $bodyLines.Add("  $txt")
        }
    }

    # Footer
    $ftrLines = New-Object System.Collections.Generic.List[string]
    if (-not $Once) {
        $ftrLines.Add("$($C.Dim)$($G.H * $boxW)$($C.Reset)")
        $ftrLines.Add("$($C.Cyan)[Up/Dn J/K] Move  [Enter/Space] Toggle  [Left/Right] Fold  [1-5] Panels  [E/X] All  [Q/Esc] Quit$($C.Reset)")
        $ftrLines.Add("$($C.Cyan)[G] GPU Lock  [B] Bifrost  [L] SwapUI  [M] Metric  [S] Sort  [D] Detail  [R] Refresh  [P] Pause$($C.Reset)")
    }

    $maxCols = $winW - 1
    if ($Once) {
        $sb = New-Object System.Text.StringBuilder
        foreach ($l in $hdrLines) { [void]$sb.AppendLine((Clip-Visible $l $maxCols)) }
        foreach ($l in $bodyLines) { [void]$sb.AppendLine((Clip-Visible $l $maxCols)) }
        [Console]::Write($sb.ToString())
        return
    }

    # Scrollable viewport calculation
    $availBody = [math]::Max(4, $sz.Height - $hdrLines.Count - $ftrLines.Count - 2)
    if ($selectedLineIdx -lt $script:scrollTop) { $script:scrollTop = $selectedLineIdx }
    if ($selectedLineIdx -ge ($script:scrollTop + $availBody)) { $script:scrollTop = $selectedLineIdx - $availBody + 1 }
    $maxScroll = [math]::Max(0, $bodyLines.Count - $availBody)
    if ($script:scrollTop -gt $maxScroll) { $script:scrollTop = $maxScroll }
    if ($script:scrollTop -lt 0) { $script:scrollTop = 0 }

    $frame = New-Object System.Collections.Generic.List[string]
    foreach ($l in $hdrLines) { $frame.Add($l) }
    if ($script:scrollTop -gt 0) {
        $frame.Add("  $($C.Dim)... $($script:scrollTop) lines above (Up/PgUp) ...$($C.Reset)")
        $availBody = [math]::Max(2, $availBody - 1)
    }
    $endIdx = [math]::Min($bodyLines.Count, $script:scrollTop + $availBody)
    $below = $bodyLines.Count - $endIdx
    if ($below -gt 0) { $endIdx = [math]::Max($script:scrollTop + 1, $endIdx - 1); $below = $bodyLines.Count - $endIdx }
    for ($bi = $script:scrollTop; $bi -lt $endIdx; $bi++) { $frame.Add($bodyLines[$bi]) }
    if ($below -gt 0) {
        $frame.Add("  $($C.Dim)... $below lines below (Down/PgDn) ...$($C.Reset)")
    }
    foreach ($l in $ftrLines) { $frame.Add($l) }

    $sb = New-Object System.Text.StringBuilder
    if ($script:UseAnsi) {
        [void]$sb.Append("$ESC[H")
        $limit = [math]::Min($frame.Count, $sz.Height - 1)
        for ($i = 0; $i -lt $limit; $i++) {
            [void]$sb.Append((Clip-Visible $frame[$i] $maxCols))
            [void]$sb.Append("$ESC[K`r`n")
        }
        [void]$sb.Append("$ESC[J")
        [Console]::Write($sb.ToString())
    } else {
        try { [Console]::SetCursorPosition(0, 0) } catch {}
        $total = [math]::Max($frame.Count, $script:LastLineCount)
        for ($i = 0; $i -lt $total; $i++) {
            $cl = if ($i -lt $frame.Count) { Clip-Visible $frame[$i] $maxCols } else { '' }
            Write-Host ($cl.PadRight($maxCols))
        }
        $script:LastLineCount = $frame.Count
    }
}

# ---------------------------------------------------------------------------
# Main execution loop
# ---------------------------------------------------------------------------
try {
    if ($Once -or $Json) {
        Start-Poll
        while ($pollState.inFlight) {
            [void](Collect-Poll (Get-Date))
            Start-Sleep -Milliseconds 50
        }
        if ($Json) {
            if ($pollState.rawJson) { Write-Output $pollState.rawJson }
            elseif ($pollState.err) { throw $pollState.err }
        } else {
            Render-Dashboard (Get-Date)
        }
        return
    }

    if ($script:UseAnsi) { [Console]::Write("$ESC[?25l$ESC[2J$ESC[H") } else { try { Clear-Host } catch {} }

    $running = $true
    $lastRender = [datetime]::MinValue
    Start-Poll

    while ($running) {
        $now = Get-Date
        $dirty = Collect-Poll $now
        if ($script:pollAgain -and -not $pollState.inFlight) { $script:pollAgain = $false; Start-Poll }

        # Scheduled poll + early one-shot poll when any active reset timer crosses 0
        if (-not $paused -and -not $pollState.inFlight) {
            $due = $now -ge $pollState.nextPoll
            if (-not $due -and $pollState.data) {
                foreach ($p in @($pollState.data.paid)) {
                    foreach ($b in @($p.buckets)) {
                        $rDt = To-Local ([string](Get-Prop $b 'reset_utc'))
                        if ($rDt -and (-not $b.stale) -and $now -ge $rDt.AddSeconds(4)) {
                            $rk = "$($p.pool)|$($b.window)|$($rDt.Ticks)"
                            if (-not $pollState.resetNudged.ContainsKey($rk)) {
                                $pollState.resetNudged[$rk] = $true
                                $due = $true
                            }
                        }
                    }
                }
            }
            if ($due) { Start-Poll; $dirty = $true }
        }

        # Responsive non-blocking keyboard navigation & collapsible controls
        try {
            if (-not [Console]::IsInputRedirected) {
                while ([Console]::KeyAvailable) {
                    $k = [Console]::ReadKey($true)
                    $dirty = $true
                    switch ($k.Key) {
                        'Q'          { $running = $false }
                        'Escape'     { $running = $false }
                        'UpArrow'    { if ($script:SelectableIds.Count -gt 0) { $script:selectedIdx = ($script:selectedIdx - 1 + $script:SelectableIds.Count) % $script:SelectableIds.Count } }
                        'K'          { if ($script:SelectableIds.Count -gt 0) { $script:selectedIdx = ($script:selectedIdx - 1 + $script:SelectableIds.Count) % $script:SelectableIds.Count } }
                        'DownArrow'  { if ($script:SelectableIds.Count -gt 0) { $script:selectedIdx = ($script:selectedIdx + 1) % $script:SelectableIds.Count } }
                        'J'          { if ($script:SelectableIds.Count -gt 0) { $script:selectedIdx = ($script:selectedIdx + 1) % $script:SelectableIds.Count } }
                        'PageUp'     { $script:selectedIdx = [math]::Max(0, $script:selectedIdx - 6) }
                        'PageDown'   { if ($script:SelectableIds.Count -gt 0) { $script:selectedIdx = [math]::Min($script:SelectableIds.Count - 1, $script:selectedIdx + 6) } }
                        'Enter'      { if ($script:SelectableIds.Count -gt 0) { Toggle-Node ([string]$script:SelectableIds[$script:selectedIdx]) } }
                        'Spacebar'   { if ($script:SelectableIds.Count -gt 0) { Toggle-Node ([string]$script:SelectableIds[$script:selectedIdx]) } }
                        'RightArrow' { if ($script:SelectableIds.Count -gt 0) { Set-NodeExpanded ([string]$script:SelectableIds[$script:selectedIdx]) $true } }
                        'LeftArrow'  { if ($script:SelectableIds.Count -gt 0) { Set-NodeExpanded ([string]$script:SelectableIds[$script:selectedIdx]) $false } }
                        'D1'         { $catExpanded['paid']   = -not $catExpanded['paid'] }
                        'D2'         { Toggle-Node 'cat:stack' }
                        'D3'         { Toggle-Node 'cat:free' }
                        'D4'         { Toggle-Node 'cat:team' }
                        'D5'         { Toggle-Node 'cat:matrix' }
                        'G'          { Invoke-Control 'G' }
                        'B'          { Invoke-Control 'B' }
                        'L'          { Invoke-Control 'L' }
                        'S'          {
                            $perfSort = switch ($perfSort) { 'default' { 'accept' } 'accept' { 'latency' } 'latency' { 'tps' } default { 'default' } }
                        }
                        'E'          {
                            foreach ($ck in @($catExpanded.Keys)) { $catExpanded[$ck] = $true }
                            if ($pollState.data) { Expand-Drawers $pollState.data }
                        }
                        'X'          {
                            foreach ($ck in @($catExpanded.Keys)) { $catExpanded[$ck] = $false }
                            $nodeExpanded.Clear()
                        }
                        'M'          {
                            $metricMode = switch ($metricMode) { 'eq' { 'tot' } 'tot' { 'io' } 'io' { 'out' } default { 'eq' } }
                        }
                        'D'          { $inlineTokens = -not $inlineTokens }
                        'P'          { $paused = -not $paused }
                        'H'          { $rateSinceUtc = [datetime]::UtcNow.ToString('o'); Start-Poll }
                        'R'          { Start-Poll }
                        default      { $dirty = $false }
                    }
                }
            }
        } catch {}

        $refreshMs = if ($pollState.inFlight) { 120 } else { 1000 }
        if ($dirty -or (($now - $lastRender).TotalMilliseconds -ge $refreshMs)) {
            $tick++
            Render-Dashboard $now
            $lastRender = $now
        }

        Start-Sleep -Milliseconds 50
    }
} finally {
    if ($pollState.ps) {
        try { $pollState.ps.Stop() } catch {}
        try { $pollState.ps.Dispose() } catch {}
    }
    try { $pool.Close(); $pool.Dispose() } catch {}
    if ($script:UseAnsi -and -not $Once -and -not $Json) {
        [Console]::Write("$ESC[0m$ESC[?25h`r`n")
    }
}
