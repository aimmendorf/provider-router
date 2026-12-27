# Provider Router

Local Windows control plane for LLM routing and quota telemetry: a live usage
dashboard TUI, a loopback Bifrost gateway with zero-spend free-cloud failover
aliases (`free-fast`, `free-structured`, `free-balanced`), `llama-swap` local
GPU lifecycle controls (including a gaming pause lock), and a deterministic
18-case model value eval harness.

**Requirements:** Windows PowerShell 5.1 or PowerShell 7, Python 3.10+ with
SQLite (no pip packages required). Run commands from this directory.

## Quick start (full local stack)

```powershell
.\Stack.ps1 start                # starts llama-swap (:8090) + Bifrost (:8080, OfflineMetadata)
.\Stack.ps1 status -Json         # combined live health
.\Stack.ps1 restart              # clean stop + start
.\Stack.ps1 stop                 # unloads GPU models and stops both daemons
.\Stack.ps1 install-logon-task   # optional: auto-start at Windows logon (current user)
.\Stack.ps1 remove-logon-task    # remove the logon task
```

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
to sanitized snapshots.

TUI v2: [1] paid subscriptions and coupled windows; [2] Bifrost gateway,
provider vs policy 429s and local GPU lifecycle; [3] free cloud pool (wired
routes first); [4] Hermes Teammates by role, recent runs and the unified
model ledger ([S] sorts by acceptance, latency or throughput);
[5] weekly capacity, calibration and subscription totals. Press Enter for
row details. In interactive mode [G] pauses llama-swap and unloads models
(503 gaming lock), or resumes it. [B] and [L] open Bifrost and llama-swap
in Brave or the default browser. Offline mode disables the lock control.

The ledger reads only operational columns of `runs` from
`%LOCALAPPDATA%\hermes\plugin-data\hermes-teammates\data.db` in read-only
mode. Override with `--teammates-db` or `PROVIDER_ROUTER_TEAMMATES_DB`.
Final, issue-free agy-acp usage contributes to paid calibration.

Live polls atomically replace `<DataDir>/latest-snapshot.json` (schema_version: 1).
Consumers should check `observed_utc` for freshness. The bridge contains `paid`
by pool and window, `gateway` totals and routes, `local.llama_swap` state and
model names, and `teammates` counts only. No prompts, results or credentials.
`--no-network` preserves the live file unless `--write-latest` is explicit.
Use `--no-write-latest` to suppress publication on a live poll. The full CLI
snapshot also has `schema_version: 1`; `teammates.by_role` and the ten newest
`recent_runs` are local metadata, not part of the compact bridge.

When Hermes reports `unavailable_reason` without windows for Google AI Ultra
(`google-ai-ultra`, `v1alpha:getUsagePerUserQuota`),
`paid.google-ai-ultra` shows the last monthly reading as `cached` with a null
`error` only until its reset. At or after reset, or without a prior reading,
it reports `unavailable` with `error: usage_unavailable`. The bridge omits
raw provider reasons and CLI stderr; cached readings are not new observations.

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

For dashboard auth, run `.\Bifrost.ps1 copy-setup-token` after `init-tokens`.
Paste the token into the loopback setup page, finish creating the admin at
`/login`, then clear the clipboard. Run `.\Bifrost.ps1 save-admin -AdminUser admin`
with the chosen username and enter the password at the secure prompt. Use the
same `-DataDir` throughout. The username is stored in `bifrost/admin-user.txt`;
`admin-pass.dpapi` is sealed for the current Windows user. Repeat after rotation.
Provisioning, metrics and dashboard polling prefer `BIFROST_ADMIN_USERNAME` and
`BIFROST_ADMIN_PASSWORD`, then saved credentials, then the setup token for fresh
instances. Login sessions stay in memory. Avoid passwords in command history.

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
`/v1/chat/completions` by default. The ten-provider free-cloud example caps
requests at 250/hour. Google, Z.AI and Kilo use native `request_path_overrides`
for chat and streaming. OVH and Kilo use `is_key_less`: no stored provider
keys and no upstream Authorization header. Verify free eligibility before use;
the request cap is not a billing guarantee.

Both `/v1/responses` and `/anthropic/v1/messages`
require upstream Responses support; send `anthropic-version: 2023-06-01`
for the latter.

Cloudflare Workers Free (#10) uses the FreePool `cloudflare` DPAPI token.
Keep `{account_id}` in the spec. Provision reads `FreePool\cloudflare-account-id.txt`
under DataDir or `CLOUDFLARE_ACCOUNT_ID` (16-64 hex digits). The resolved URL
is stored by the gateway, not in the example. Review changes before provisioning.

## Standardized model value evaluation

    .\Eval.ps1 list
    .\Eval.ps1 run -Quick -Models groq-free/openai/gpt-oss-20b
    .\Eval.ps1 run -Runner native -Classes json_edit,code_fix
    .\Eval.ps1 scorecard -Json
    .\Eval.ps1 view

`run` uses the provisioned spec and selected tier's DPAPI virtual key. It sends
real requests: 18 synthetic cases per model (6 with `-Quick`), first allowlisted
model per provider unless selected explicitly. Local wildcards need an explicit
`local-llama-swap/<model>` plus `-Tier local-only -ApproveGpu`. The default
runner uses npx promptfoo; native needs only Python. `view` prints the viewer
command. Keep run files private; they include model replies.

Use `-Models free-fast,free-structured,free-balanced` to benchmark the
free-cloud aliases. Send these names without a provider prefix; Bifrost tries
ordered fallbacks on rate limits or server errors. `list` shows the chains.
Provisioning manages the `free-` rule namespace only on the free-cloud key;
removing an alias retires its rule. Alias scores show the serving routes, not
a fixed daily yield. The dashboard lists aliases in [2] and model grades in [4].

Promptfoo defaults to 4 concurrent cloud requests (`-Concurrency 1` through
`8`; `0` restores the default). Local runs always use one request at a time
and finish each model before loading the next, then print one scorecard.

JSON edits, Python repairs, review, tool selection, long-context retrieval and
concise operations use deterministic checks. Repairs use an AST-restricted
Python subset and a timed subprocess, not OS-level containment. Use a disposable
isolated environment for untrusted workloads. Compare like-for-like suites:
`evals/scorecard.json` keeps the latest run per route; scoring appends attempts
to `eval-results.jsonl`. Yield estimates combine quality, reliability and token
cost with nominal quotas (OpenRouter defaults to unfunded; `-Funded`
uses funded capacity). Queue-bound and local routes have no fixed yield.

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
.\LlamaSwap.ps1 copy-key         # copy API key to clipboard for /ui/ login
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
