# Windows PowerShell 5.1 / PowerShell 7. Manage llama-swap + Bifrost together.
[CmdletBinding()]
param(
    [ValidateSet('status','start','stop','restart','install-logon-task','remove-logon-task')]
    [string]$Action = 'status',
    [string]$DataDir = $env:PROVIDER_ROUTER_DATA_DIR,
    [string]$TaskName = 'ProviderRouterStack',
    [switch]$OnlineMetadata,
    [switch]$NoDaemon,
    [switch]$Json
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

if (!$DataDir) { $DataDir = Join-Path $env:LOCALAPPDATA 'ProviderRouter' }
$DataDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($DataDir)
$swapScript = Join-Path $PSScriptRoot 'LlamaSwap.ps1'
$bfScript = Join-Path $PSScriptRoot 'Bifrost.ps1'
$daemonScript = Join-Path $PSScriptRoot 'Daemon.ps1'

function Report($obj) {
    if ($Json) { ConvertTo-Json -InputObject $obj -Depth 12 -Compress }
    else { [pscustomobject]$obj }
}

function Get-SwapStatus {
    (& $swapScript -Action status -DataDir $DataDir -Json) | ConvertFrom-Json
}

function Get-BifrostStatus {
    (& $bfScript -Action status -DataDir $DataDir -Json) | ConvertFrom-Json
}

function Get-DaemonStatus {
    if (!$NoDaemon) { (& $daemonScript -Action status -DataDir $DataDir -Json) | ConvertFrom-Json }
}

function Test-LogonTask {
    try {
        $null = Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop
        return $true
    } catch { return $false }
}

function Start-Stack {
    $sw = Get-SwapStatus
    if (!$sw.online) {
        $null = & $swapScript -Action start -DataDir $DataDir -Json
    }
    $bf = Get-BifrostStatus
    if (!$bf.running) {
        $bfArgs = @{ Action = 'start'; DataDir = $DataDir; Json = $true }
        if (!$OnlineMetadata) { $bfArgs['OfflineMetadata'] = $true }
        $null = & $bfScript @bfArgs
    }
    if (!$NoDaemon) { $null = & $daemonScript -Action start -DataDir $DataDir -Json }
}

function Stop-Stack {
    if (!$NoDaemon) { $null = & $daemonScript -Action stop -DataDir $DataDir -Json }
    $bf = Get-BifrostStatus
    if ($bf.running) {
        $null = & $bfScript -Action stop -DataDir $DataDir -Json
    }
    $sw = Get-SwapStatus
    if ($sw.online -or $sw.pid) {
        $null = & $swapScript -Action stop -DataDir $DataDir -Json
    }
}

switch ($Action) {
    'start' { Start-Stack }
    'stop' { Stop-Stack }
    'restart' { Stop-Stack; Start-Stack }
    'install-logon-task' {
        $self = (Resolve-Path -LiteralPath $MyInvocation.MyCommand.Path).ProviderPath
        $dirArg = $DataDir -replace '(\\+)$', '$1$1'
        $argStr = "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$self`" -Action start -DataDir `"$dirArg`""
        if ($NoDaemon) { $argStr += ' -NoDaemon' }
        $act = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $argStr -WorkingDirectory $PSScriptRoot
        $trig = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
        $set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
        $null = Register-ScheduledTask -TaskName $TaskName -Action $act -Trigger $trig -Settings $set -Description 'Start Provider Router (llama-swap + Bifrost) on loopback at logon' -Force
    }
    'remove-logon-task' {
        if (Test-LogonTask) { Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false }
    }
}

$summary = [ordered]@{
    action     = $Action
    data_dir   = $DataDir
    llama_swap = (Get-SwapStatus)
    bifrost    = (Get-BifrostStatus)
    daemon     = (Get-DaemonStatus)
    logon_task = @{ name = $TaskName; registered = (Test-LogonTask) }
}
Report $summary
