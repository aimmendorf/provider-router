# Provider Router

Windows PowerShell 5.1 or PowerShell 7 on Windows, Python 3.10+ with SQLite.
No pip packages required. Run commands from this directory.

## Quickstart

```powershell
# Offline registry and usage snapshot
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

## Storage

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

## Minimal provider primitives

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

## Offline tests

```powershell
python -B -m unittest discover -s . -p "test_*.py" -v
powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File .\Test.ps1
```
