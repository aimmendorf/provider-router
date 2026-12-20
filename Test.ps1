$ErrorActionPreference='Stop'
$router=Join-Path $PSScriptRoot 'FreePool.ps1'
if(!(Test-Path $router)){throw 'Missing endpoint manager'}
$tmpDataDir = Join-Path ([IO.Path]::GetTempPath()) ("pr-test-" + [guid]::NewGuid().ToString('N'))
try {
    $store = Join-Path $tmpDataDir 'FreePool'
    [void][IO.Directory]::CreateDirectory($store)
    $rows=@(& $router status -DataDir $tmpDataDir)
    foreach($id in 'zai','nvidia','openrouter','groq','google','longcat','modelscope','cloudflare','kilo','ovh','blockrun','vlmrun','cohere','requesty','aihubmix','freeinference'){
     if(@($rows|Where-Object Provider -eq $id).Count -ne 1){throw "Missing $id"}
    }
    foreach($id in 'kilo','ovh','blockrun','vlmrun'){
     $row=$rows|Where-Object Provider -eq $id
     if($row.Saved -ne 'keyless'){throw "Expected keyless status for $id, got $($row.Saved)"}
    }
    foreach($id in 'mistral','ollama','huggingface','sambanova','siliconflow'){
     if(@($rows|Where-Object Provider -eq $id).Count -ne 0){throw "Unexpected PAYG provider $id"}
    }
    if($rows[0].PSObject.Properties.Name -contains 'Key'){throw 'Secret in status schema'}
    $cfRow=$rows|Where-Object Provider -eq 'cloudflare'
    if($cfRow.BaseURL -notlike '*{account_id}*'){throw "Cloudflare BaseURL leaked account_id: $($cfRow.BaseURL)"}
    foreach($id in 'nvidia','google','groq','openrouter','zai','cloudflare','kilo','ovh','blockrun','vlmrun','cohere','requesty','aihubmix','freeinference'){if(!($rows|Where-Object Provider -eq $id).SyntheticProbe){throw "Missing probe: $id"}}
    if ($rows.Count -ne 16) { throw 'Unexpected provider count' }
    $fakeId = [guid]::NewGuid().ToString('N')
    [IO.File]::WriteAllText((Join-Path $store 'cloudflare-account-id.txt'), $fakeId)
    $masked = @(& $router status -DataDir $tmpDataDir)
    $cf = $masked | Where-Object Provider -eq 'cloudflare'
    if ($cf.BaseURL -notlike '*{account_id}*' -or ($masked | ConvertTo-Json) -match $fakeId) {
        throw 'Cloudflare account masking failed'
    }
    & $router selftest -DataDir $tmpDataDir
} finally {
    if (Test-Path -LiteralPath $tmpDataDir) {
        Remove-Item -LiteralPath $tmpDataDir -Recurse -Force
    }
}
'PASS registry and offline checks'
