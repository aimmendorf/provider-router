param([ValidateSet('status','setup','selftest','probe','catalog','nimcheck','qualify')][string]$Action='status',[string]$Provider,[switch]$Preview,[switch]$Remaining,[string]$DataDir='')
$ErrorActionPreference='Stop';$VerbosePreference='SilentlyContinue';$DebugPreference='SilentlyContinue'
$pool=[ordered]@{
 zai='https://api.z.ai/api/paas/v4'; nvidia='https://integrate.api.nvidia.com/v1'; openrouter='https://openrouter.ai/api/v1'; groq='https://api.groq.com/openai/v1'; google='https://generativelanguage.googleapis.com/v1beta/openai'; longcat='https://api.longcat.chat/openai/v1'; modelscope='https://api-inference.modelscope.cn/v1'; cloudflare='https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1'; kilo='https://api.kilo.ai/api/gateway'; ovh='https://oai.endpoints.kepler.ai.cloud.ovh.net/v1'; blockrun='https://blockrun.ai/api/v1'; vlmrun='https://gateway.vlm.run/v1/openai'; cohere='https://api.cohere.com/compatibility/v1'; requesty='https://router.requesty.ai/v1'; aihubmix='https://aihubmix.com/v1'; freeinference='https://freeinference.org/v1'
}
$keyless=@('kilo','ovh','blockrun','vlmrun')
$probes=@{openrouter='openrouter/free';zai='glm-4.7-flash';modelscope='Qwen/Qwen4-35B-A3B';nvidia='nvidia/nemotron-3.5-lightning-30b-a3b';groq='openai/gpt-oss-20b';google='gemini-3.5-flash-lite';cloudflare='@cf/openai/gpt-oss-120b';kilo='kilo-auto/free';ovh='gpt-oss-120b';blockrun='poolside/laguna-xs-2.1';vlmrun='qwen/qwen3.5-0.8b';cohere='north-mini-code-1.0';requesty='nvidia/nemotron-3.5-lightning-30b-a3b';aihubmix='coding-glm-5.4-free';freeinference='deepseek-v4-flash'}
$dataRoot = if ($DataDir) { $DataDir }
elseif ($env:PROVIDER_ROUTER_DATA_DIR) { $env:PROVIDER_ROUTER_DATA_DIR }
else { Join-Path $env:LOCALAPPDATA 'ProviderRouter' }
$store = Join-Path $dataRoot 'FreePool'
$cfAcct=$null;$cfAcctFile=Join-Path $store 'cloudflare-account-id.txt'
if(Test-Path -LiteralPath $cfAcctFile){
 $raw=[string](Get-Content -Raw -LiteralPath $cfAcctFile)
 $raw=$raw.Trim()
 if($raw -match '^[a-fA-F0-9]{16,64}$'){$cfAcct=$raw}
}
if(!$cfAcct -and $env:CLOUDFLARE_ACCOUNT_ID){
 $raw=([string]$env:CLOUDFLARE_ACCOUNT_ID).Trim()
 if($raw -match '^[a-fA-F0-9]{16,64}$'){$cfAcct=$raw}
}
function Seal([securestring]$value){ ConvertFrom-SecureString -SecureString $value }
function Record($file,$id,$model,$result,$ms,$usage){
 [ordered]@{utc=[DateTime]::UtcNow.ToString('o');provider=$id;model=$model;task='synthetic_ping';outcome=$result;elapsed_ms=$ms;input_tokens=$usage.prompt_tokens;output_tokens=$usage.completion_tokens}|ConvertTo-Json -Compress|Add-Content -Encoding UTF8 -LiteralPath $file
}
function Invoke-Ping($id,$m,$file,$cap=96,$seconds=35){
 $body=@{model=$m;messages=@(@{role='user';content='Reply with only PONG.'});max_tokens=$cap;stream=$false}|ConvertTo-Json -Depth 5
 if($id -eq 'zai'){$body=($body|ConvertFrom-Json|Add-Member -NotePropertyName thinking -NotePropertyValue @{type='disabled'} -PassThru)|ConvertTo-Json -Depth 5}
 $clock=[Diagnostics.Stopwatch]::StartNew();$cred=$null;$result='failed';$usage=$null
 try{
  $headers=@{}
  if($id -notin $keyless){
   $cred=[pscredential]::new('api',(ConvertTo-SecureString ([IO.File]::ReadAllText($file))))
   $headers.Authorization='Bearer '+$cred.GetNetworkCredential().Password
  }
  $reqBase=if($id -eq 'cloudflare' -and $cfAcct){$pool['cloudflare'].Replace('{account_id}',$cfAcct)}else{$pool[$id]}
  $response=Invoke-RestMethod -Method Post -Uri ($reqBase+'/chat/completions') -ContentType 'application/json' -Headers $headers -Body $body -MaximumRedirection 0 -TimeoutSec $seconds
  $usage=$response.usage;$result='unexpected';if($response.choices[0].finish_reason -eq 'length'){$result='token_limit'};if(([string]$response.choices[0].message.content).Trim() -ceq 'PONG'){$result='pass'}
 }catch{
  if($_.Exception.Response.StatusCode){$result='HTTP_'+[int]$_.Exception.Response.StatusCode}
  if($_.Exception.Status -eq 'Timeout'){$result='timeout'}
  $detail=[string]$_.ErrorDetails.Message
  if($detail -match '\u5b9e\u540d\u8ba4\u8bc1|real.name|identity verification'){$result+='_identity_required'}elseif($detail -match '\u624b\u673a\u7ed1\u5b9a|phone number|\u624b\u673a\u53f7\u7801'){$result+='_phone_required'}elseif($detail -match 'quota|\u989d\u5ea6'){$result+='_quota'}elseif($detail -match 'rate.limit|\u9891\u7387'){$result+='_rate_limit'}
 }finally{if($cred){$cred.Password.Dispose()};$cred=$null;$headers=$null;Record (Join-Path $store 'performance.jsonl') $id $m $result $clock.ElapsedMilliseconds $usage}
 [pscustomobject]@{Provider=$id;Model=$m;Outcome=$result;Ms=$clock.ElapsedMilliseconds}
}
if($Action -eq 'qualify'){
 $plan=[ordered]@{
  groq=@('openai/gpt-oss-120b','qwen/qwen3.8-27b')
  google=@('gemini-4-helium','gemini-4-hydrogen','gemini-3.8-flash')
  nvidia=@('nvidia/nemotron-3.5-lightning-30b-a3b','moonshotai/kimi-k3.1-pro')
  zai=@('glm-4.7-flash','glm-4.5-flash')
  # LongCat suspended after HTTP 402; pure PAYG providers removed.
  openrouter=@('google/gemma-4-26b-a4b-it:free','nvidia/nemotron-3.5-lightning:free','z-ai/glm-5.3:free')
 }
 $history=@(Get-Content -LiteralPath (Join-Path $store 'performance.jsonl')|ForEach-Object {$_|ConvertFrom-Json})
 $jobs=foreach($p in $plan.Keys){
  if($Provider -and $Provider -ne $p){continue}
  $cat=Get-Content -Raw -LiteralPath (Join-Path $store "catalog-$p.json")|ConvertFrom-Json
  if(!(Test-Path -LiteralPath (Join-Path $store "$p.dpapi"))){throw "Missing credential: $p"}
  foreach($name in $plan[$p]){
   if($history|Where-Object {$_.provider -eq $p -and $_.model -eq $name -and $_.outcome -eq 'pass'}){continue}
   # Z.AI's /models omits its documented free flash models (glm-4.7-flash, glm-4.5-flash) even though /chat/completions serves them free.
   if($p -ne 'zai' -and $name -cnotin $cat.models -and !($p -eq 'google' -and "models/$name" -cin $cat.models)){throw "Not listed: $name"}
   if($p -eq 'openrouter' -and $name -cnotin $cat.zero_price_candidates){throw 'Not free'}
   [pscustomobject]@{P=$p;M=$name;Cap=$(if($p -eq 'nvidia'){512}else{256});Seconds=$(if($name -like '*kimi*'){105}else{40})}
  }
 }
 if(!$jobs){'No remaining tests';return}
 if($Preview){$jobs;return}
 Add-Type -AssemblyName System.Windows.Forms
 $msg="One PONG test per listed route. Approve only if paid usage is disabled on ALL listed accounts. No retries or fallback.`n`n"+(($jobs|ForEach-Object {"$($_.P): $($_.M) (max $($_.Cap))"}) -join "`n")
 if([Windows.Forms.MessageBox]::Show($msg,'Provider Router approval','YesNo','Question','Button2') -ne 'Yes'){return}
 $blocked=@()
 foreach($job in $jobs){
  if($job.P -in $blocked){continue}
  $row=Invoke-Ping $job.P $job.M (Join-Path $store ($job.P+'.dpapi')) $job.Cap $job.Seconds
  $row
  if($row.Outcome -match '^HTTP_(401|402|403|429)'){$blocked+=$job.P}
 }
 return
}
if($Action -eq 'nimcheck'){
 $models=@('nvidia/nemotron-3.5-lightning-30b-a3b','nvidia/nemotron-3-ultra-550b-a55b','moonshotai/kimi-k3.1-pro','z-ai/glm-5.3-flash','minimaxai/minimax-m3.1-flash','qwen/qwen4-35b-a3b')
 if($Remaining){
  $seen=@(Get-Content -LiteralPath (Join-Path $store 'performance.jsonl') | ForEach-Object {$_|ConvertFrom-Json} | Where-Object {$_.provider -eq 'nvidia'} | ForEach-Object {$_.model})
  $models=@($models | Where-Object {$_ -notin $seen})
  if(!$models.Count){Write-Output 'No untested models';return}
 }
 $available=(Get-Content -Raw -LiteralPath (Join-Path $store 'catalog-nvidia.json')|ConvertFrom-Json).models
 foreach($name in $models){if($name -cnotin $available){throw "Not in current catalog: $name"}}
 if($Preview){$models;return}
 $keyfile=Join-Path $store 'nvidia.dpapi'
 if(!(Test-Path -LiteralPath $keyfile)){throw 'Missing NVIDIA credential'}
 Add-Type -AssemblyName System.Windows.Forms
 $msg="Free-only NVIDIA test: one PONG prompt per model, 96 output tokens max each. Approve only if paid usage is disabled.`n`n"+($models -join "`n")
 if([Windows.Forms.MessageBox]::Show($msg,'Provider Router approval','YesNo','Question','Button2') -ne 'Yes'){return}
 foreach($name in $models){
  $row=Invoke-Ping 'nvidia' $name $keyfile
  $row
  if($row.Outcome -match '^HTTP_(401|402|403|429)|^failed'){break}
 }
 return
}
if($Preview){throw 'Preview only supported for nimcheck'}
if($Action -eq 'selftest'){
 $s=[guid]::NewGuid().ToString();$blob=Seal (ConvertTo-SecureString $s -AsPlainText -Force);$back=ConvertTo-SecureString $blob
 try{if($blob.Contains($s) -or ([pscredential]::new('fixture',$back)).GetNetworkCredential().Password -ne $s){throw 'DPAPI test failed'}}finally{$back.Dispose()}
 [void][IO.Directory]::CreateDirectory($store)
 $tmp=Join-Path $store ([guid]::NewGuid().ToString()+'.test');try{Record $tmp 'fixture' 'fixture' 'offline' 0 $null;$r=Get-Content $tmp|ConvertFrom-Json;if($r.outcome -ne 'offline' -or $r.PSObject.Properties.Count -gt 8){throw 'ledger test failed'}}finally{Remove-Item $tmp -ErrorAction SilentlyContinue};return
}
if($Provider -and !$pool.Contains($Provider)){throw 'Unknown provider'}
if($Action -eq 'probe' -and (!$Provider -or !$probes.ContainsKey($Provider))){throw 'Provider not enabled for synthetic probes. No fallback.'}
foreach($id in $pool.Keys){
 if($Provider -and $Provider -ne $id){continue};$file=Join-Path $store "$id.dpapi"
 if($Action -eq 'status'){[pscustomobject]@{Provider=$id;Saved=$(if($id -in $keyless){'keyless'}else{Test-Path -LiteralPath $file});SyntheticProbe=$probes.ContainsKey($id);BaseURL=$pool[$id]};continue}
 [void][IO.Directory]::CreateDirectory($store)
 if($Action -eq 'setup'){
  if($id -in $keyless){Write-Output "$id is keyless $([char]0x2014) no API key needed (do NOT add a billing key).";continue}
  $v=Read-Host "$id ($($pool[$id])) key - Enter skips/keeps existing" -AsSecureString
  try{if($v.Length){$blob=Seal $v; $check=ConvertTo-SecureString $blob;try{if($check.Length -ne $v.Length){throw 'Encryption failed'}}finally{$check.Dispose()}; [IO.File]::WriteAllText($file,$blob); Write-Host "Saved $id locally"}}finally{$v.Dispose()};continue
 }
 if($Action -eq 'catalog'){
  $cred=$null;$state='not_checked';$ids=@();$free=@();$clock=[Diagnostics.Stopwatch]::StartNew()
  $catFile=Join-Path $store "catalog-$id.json";$existingCat=$null
  if(Test-Path -LiteralPath $catFile){try{$existingCat=Get-Content -Raw -LiteralPath $catFile | ConvertFrom-Json}catch{$existingCat=$null}}
  try{
   $isKeyless=($id -in $keyless)
   if($id -eq 'cloudflare' -and !$cfAcct){$state='account_id_required'}elseif(!$isKeyless -and !(Test-Path -LiteralPath $file)){$state='missing'}else{
    $reqBase=if($id -eq 'cloudflare' -and $cfAcct){$pool['cloudflare'].Replace('{account_id}',$cfAcct)}else{$pool[$id]}
    $url=$reqBase+'/models';$headers=@{};$state='request_failed'
    if(!$isKeyless -and $id -notin 'nvidia','openrouter'){
     $cred=[pscredential]::new('api',(ConvertTo-SecureString ([IO.File]::ReadAllText($file))))
     $headers.Authorization='Bearer '+$cred.GetNetworkCredential().Password
    }
    $idPattern=if($id -eq 'cloudflare'){'^[a-zA-Z0-9@~_./:+-]{1,150}\z'}else{'^[a-zA-Z0-9~_./:+-]{1,150}\z'}
    try{
     $reply=Invoke-RestMethod -Method Get -Uri $url -Headers $headers -MaximumRedirection 0 -TimeoutSec 12 -UseBasicParsing
     $ids=@($reply.data | ForEach-Object {$_.id} | Where-Object {$_ -cmatch $idPattern} | Sort-Object -Unique)
    }catch{
     if(($id -ne 'cloudflare' -or !$cfAcct) -and $id -ne 'cohere'){throw}
     $ids=@()
    }
    if($id -eq 'cloudflare' -and $cfAcct -and !$ids.Count){
     $searchUrl="https://api.cloudflare.com/client/v4/accounts/$cfAcct/ai/models/search?per_page=100"
     $reply=Invoke-RestMethod -Method Get -Uri $searchUrl -Headers $headers -MaximumRedirection 0 -TimeoutSec 12 -UseBasicParsing
     $ids=@($reply.result | ForEach-Object {$_.name} | Where-Object {$_ -cmatch $idPattern} | Sort-Object -Unique)
    }
    if($id -eq 'cohere' -and !$ids.Count){
     $reply=Invoke-RestMethod -Method Get -Uri 'https://api.cohere.com/v1/models?page_size=100' -Headers $headers -MaximumRedirection 0 -TimeoutSec 12 -UseBasicParsing
     $ids=@($reply.models | ForEach-Object {$_.name} | Where-Object {$_ -cmatch $idPattern} | Sort-Object -Unique)
    }
    if($ids.Count){$state=if($headers.Count){'catalog'}else{'public_catalog'}}else{$state='no_model_list'}
    if($id -eq 'openrouter'){$free=@($reply.data | Where-Object {$_.id -in $ids -and ($_.id -like '*:free' -or $_.id -eq 'openrouter/free') -and [string]$_.pricing.prompt -eq '0' -and [string]$_.pricing.completion -eq '0'} | ForEach-Object {$_.id})}
    if($id -eq 'kilo'){$free=@($reply.data | Where-Object {$_.id -in $ids -and ($_.id -like '*:free' -or $_.id -like '*-free' -or $_.id -eq 'kilo-auto/free' -or $_.id -eq 'stealth/glyph-cluster')} | ForEach-Object {$_.id})}
    if($id -eq 'aihubmix'){$free=@($reply.data | Where-Object {$_.id -in $ids -and $_.id -like '*-free'} | ForEach-Object {$_.id})}
   }
  }catch{if($_.Exception.Response.StatusCode){$state='HTTP_'+[int]$_.Exception.Response.StatusCode}else{$state=$_.Exception.GetType().Name}}finally{if($cred){$cred.Password.Dispose()};$cred=$null;$headers=$null;$reply=$null}
  if($ids.Count -eq 0 -and $existingCat -and @($existingCat.models | Where-Object {$null -ne $_ -and [string]$_ -ne ''}).Count -gt 0){
   Write-Output "$id $state models=0 ms=$($clock.ElapsedMilliseconds) (kept existing catalog)";continue
  }
  $entry=[ordered]@{provider=$id;utc=[DateTime]::UtcNow.ToString('o');status=$state;elapsed_ms=$clock.ElapsedMilliseconds;models=$ids;zero_price_candidates=$free}
  if($id -eq 'openrouter' -and $ids.Count -gt 0 -and $existingCat){
   if($existingCat.PSObject.Properties.Name -contains 'prev_zero_price_candidates' -and $null -ne $existingCat.prev_zero_price_candidates){$entry['prev_zero_price_candidates']=$existingCat.prev_zero_price_candidates}
   if($existingCat.PSObject.Properties.Name -contains 'rotation_diff' -and $null -ne $existingCat.rotation_diff){$entry['rotation_diff']=$existingCat.rotation_diff}
  }
  $tmp=$catFile+'.tmp'
  $entry|ConvertTo-Json -Depth 4 | Set-Content -Encoding UTF8 -LiteralPath $tmp
  Move-Item -LiteralPath $tmp -Destination $catFile -Force
  Write-Output "$id $state models=$($ids.Count) ms=$($clock.ElapsedMilliseconds)";continue
 }
 if($id -eq 'cloudflare' -and !$cfAcct){throw 'Set cloudflare-account-id.txt or CLOUDFLARE_ACCOUNT_ID first.'}
 if($id -notin $keyless -and !(Test-Path -LiteralPath $file)){throw 'No saved key. Use setup first.'}
 $m=$probes[$id];Add-Type -AssemblyName System.Windows.Forms
 $confirmMsg=if($id -in $keyless){"Send only a fixed synthetic ping to keyless provider $id ($m)? No API key is sent."}else{"Send only a fixed synthetic ping to $id ($m)? Confirm this account has no paid usage enabled."}
 if([Windows.Forms.MessageBox]::Show($confirmMsg,'Provider Router approval','YesNo','Question','Button2') -ne 'Yes'){return}
 Invoke-Ping $id $m $file
}
