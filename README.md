# Provider Router

Windows PowerShell 5.1 or PowerShell 7 on Windows, Python 3.10+ with SQLite.
No pip packages required. Run commands from this directory.

## Track 1: usage dashboard

```powershell
# Offline registry and usage snapshot
.\usage_dashboard.ps1 -Once -NoColor -Ascii -NoNetwork
.\usage_dashboard.ps1 -Json -NoNetwork
.\FreePool.ps1 status
python -B .\usage_telemetry.py --no-network

# Online usage polling (not inference)
.\usage_dashboard.ps1 -Once -NoColor -Ascii
.\usage_dashboard.ps1 -Interval 60 -ExpandAll
```

The dashboard combines usage windows, burn rates, token estimates, free endpoint
health and local inventory. Use `-Json` for one machine-readable poll or
`-Providers agy,codex` to filter paid meters. Online mode can call installed
agy and Hermes CLIs, OpenRouter and local status endpoints. Offline telemetry
skips those checks but can still read local Codex and Hermes usage history.

The optional `llama_swap` and `bifrost` blocks in `local-hosts.json` enable
loopback HTTP status checks only. Omit either to disable it. The dashboard
uses `MAIN_SWAP_KEY` and `BIFROST_SETUP_TOKEN` or the corresponding user-bound
DPAPI files. Direct Python polling requires the environment variables.
`-NoNetwork` skips polling, including local services. For offline replay use
`--llama-swap-live-json` and `--bifrost-live-json` in Python, or set
`PROVIDER_ROUTER_LLAMA_SWAP_LIVE_JSON` and `PROVIDER_ROUTER_BIFROST_LIVE_JSON`
to sanitized snapshots. Section 3 shows loaded models, TTL and the pause lock.
Section 2 distinguishes provider and policy 429s; latency is the mean of
reported model averages and key health is counted once per provider.

### Storage

Start fresh under `%LOCALAPPDATA%\ProviderRouter`. Set `PROVIDER_ROUTER_DATA_DIR`
to change the root, or override it for one invocation:

```powershell
$dir = Join-Path $env:LOCALAPPDATA 'My Provider Data'
python -B .\usage_telemetry.py --data-dir $dir --no-network
.\FreePool.ps1 status -DataDir $dir
.\usage_dashboard.ps1 -DataDir $dir -Once
```

Telemetry writes `usage-watch.sqlite3`. Optional inputs are `history.sqlite3`,
`eval-results.jsonl` and `local-hosts.json` (copy `local-hosts.example.json`
into the data directory and edit it). Python accepts `--db`, `--history-db`,
`--freepool-dir` and `--local-hosts-config` for individual paths. Keep data
outside Git. `FreePool` holds catalogs, performance records and Windows
user-bound DPAPI credentials.

## Track 2: local Bifrost gateway

`Bifrost.ps1 install` verifies SHA-256 for v2.9.2. Run `init-tokens`, copy
`configs/bifrost.example.json` to `<DataDir>\bifrost\spec.json`, review
free eligibility and configure the referenced FreePool credentials. Supply
`MAIN_SWAP_KEY` securely in the provisioning environment for the local route.

```powershell
.\Bifrost.ps1 cache-metadata   # downloads pricing and model parameters
.\Bifrost.ps1 validate
.\Bifrost.ps1 start -OfflineMetadata
.\Bifrost.ps1 provision
.\Bifrost.ps1 metrics
.\Bifrost.ps1 status -Json
.\Bifrost.ps1 stop
```

Offline metadata uses the populated cache; it does not disable cloud routes.
Use separate `local-only` and `free-cloud` Virtual Keys, stored with DPAPI.
Never configure fallback across tiers or use the setup token as a client key.
Use a bare origin without `/v1` for llama-swap. Preserve required provider
prefixes such as `/api` for OpenRouter and `/openai` for Groq: Bifrost appends
`/v1/chat/completions`. Both `/v1/responses` and `/anthropic/v1/messages`
require upstream Responses support; send `anthropic-version: 2023-06-01`
for the latter.

## Track 3: local GPU lifecycle

`LlamaSwap.ps1 install` checks the pinned v285 Windows download against its
SHA-256. Run `init-key`, then copy `configs/llama-swap.example.yaml` to
`<DataDir>\llama-swap\config.yaml`. Set `LLAMA_SERVER_EXE` and `GGUF_DIR`,
review the model files and keep the store on persistent disk. Use the same
`-DataDir` for all three tracks.

```powershell
.\LlamaSwap.ps1 validate
.\LlamaSwap.ps1 start
.\LlamaSwap.ps1 status -Json
.\LlamaSwap.ps1 pause
.\LlamaSwap.ps1 unload
.\LlamaSwap.ps1 resume
.\LlamaSwap.ps1 stop
```

For gaming, leave the persistent HTTP 503 lock in place after `pause` and
`unload`; only `resume` when inference is wanted again. Unloading alone
allows a new request to reload a model.

## FreePool and primitives

`Test.ps1` checks the registry and masking in a temporary directory.

- `FreePool.ps1` manages 16 provider entries, including keyless kilo, ovh,
  blockrun and vlmrun. `setup <provider>` saves a key; `catalog <provider>`
  requests model metadata. Live tests are opt-in with no paid fallback.
  Disable billing on the account before authorizing any inference. A registry
  entry does not guarantee current free availability.
- `python -B .\capacity.py --agy (Get-Command agy).Source` queries account
  meters. Missing readings are unknown, not zero; exit 2 means incomplete.
- `python -B .\local_eval.py --help` describes a bounded text trial. Running
  a trial starts llama-server from PATH locally or uses `--host` with SSH and
  remote PowerShell. Use forward-slash Windows paths without spaces for the
  model and optional `--remote-server` (default: llama-server.exe beside the
  remote model). Trials consume compute; they are not part of the tests.

## Full offline verification

```powershell
python -B -m unittest discover -s . -p "test_*.py" -v
powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File .\Test.ps1
```
