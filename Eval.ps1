[CmdletBinding()]
param(
    [Parameter(Position=0)][ValidateSet('list','run','scorecard','view')][string]$Action = 'list',
    [ValidateSet('free-cloud','local-only')][string]$Tier = 'free-cloud',
    [string[]]$Models = @(), [string[]]$Classes = @(), [switch]$Quick,
    [ValidateSet('promptfoo','native')][string]$Runner = 'promptfoo',
    [int]$Concurrency = 0,
    [switch]$ApproveGpu, [switch]$Funded, [string]$DataDir = $env:PROVIDER_ROUTER_DATA_DIR,
    [string]$Python = '', [switch]$Json
)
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

$effConc = 1
if ($Tier -eq 'free-cloud') {
    if ($Concurrency -lt 0 -or $Concurrency -gt 8) { throw 'Concurrency must be 0 (default) or 1..8' }
    $effConc = if ($Concurrency) { $Concurrency } else { 4 }
}
if (!$Python) { $Python = Resolve-Python }
if (!$DataDir) { $DataDir = Join-Path $env:LOCALAPPDATA 'ProviderRouter' }
$engine = Join-Path $PSScriptRoot 'eval_scorecard.py'
$common = @('--data-dir',$DataDir)
$selection = @('--tier',$Tier)
if ($Classes.Count) { $selection += @('--classes',($Classes -join ',')) }
if ($Quick) { $selection += '--quick' }
if ($ApproveGpu) { $selection += '--approve-gpu' }
if ($Models.Count) { $selection += @('--models',($Models -join ',')) }
if ($Json) { $common += '--json' }
function Invoke-Engine([string]$Command, [string[]]$Extra) {
    & $Python -B $engine $Command @common @Extra
    if ($LASTEXITCODE -ne 0) { throw "Evaluation command failed: $Command" }
}
if ($Action -eq 'view') { 'npx --yes promptfoo view -p 15500'; return }
if ($Action -eq 'list') { Invoke-Engine 'list' $selection; return }
function Invoke-Batch([string[]]$BatchArgs) {
    if ($Runner -eq 'promptfoo') {
        $dir = Invoke-Engine 'generate-promptfoo' $BatchArgs
        $config = Join-Path $dir 'promptfooconfig.yaml'
        $results = Join-Path $dir 'results.json'
    }
    $file = Join-Path $DataDir "bifrost\$Tier.dpapi"
    $secure = ConvertTo-SecureString ([IO.File]::ReadAllText($file).Trim())
    $oldPython = $env:PROMPTFOO_PYTHON
    try {
        $env:EVAL_BIFROST_VK = ([pscredential]::new('vk',$secure)).GetNetworkCredential().Password
        if ($Runner -eq 'native') {
            $dir = Invoke-Engine 'run-native' $BatchArgs
            $results = Join-Path $dir 'results.json'
        } else {
            $env:PROMPTFOO_PYTHON = $Python
            if ($Json) {
                & npx.cmd --yes promptfoo eval -c $config -o $results --no-cache --max-concurrency $effConc | Out-Null
            } else {
                & npx.cmd --yes promptfoo eval -c $config -o $results --no-cache --max-concurrency $effConc | Out-Host
            }
            if ($LASTEXITCODE -notin @(0,100) -or !(Test-Path -LiteralPath $results)) { throw 'promptfoo failed' }
        }
    } finally {
        $env:EVAL_BIFROST_VK = $null
        $env:PROMPTFOO_PYTHON = $oldPython
        $secure.Dispose()
    }
    $scoreArgs = @('--results',$results)
    if ($Funded) { $scoreArgs += '--funded' }
    Invoke-Engine 'score' $scoreArgs
}
if ($Action -eq 'run') {
    if ($Tier -eq 'local-only' -and !$ApproveGpu) { throw 'Local runs require -ApproveGpu' }
    if ($Tier -eq 'local-only' -and $Runner -eq 'promptfoo' -and $Models.Count) {
        # Accept both PowerShell arrays and comma-delimited arguments from -File.
        $routes = @($Models -split ',' | ForEach-Object { $_.Trim() } | Where-Object { $_ } | Select-Object -Unique)
        if (!$routes.Count) { throw 'Specify a local model' }
        foreach ($route in $routes) {
            $batch = $selection.Clone()
            $batch[-1] = $route
            Invoke-Batch $batch
        }
    } else { Invoke-Batch $selection }
}
Invoke-Engine 'render' @()
