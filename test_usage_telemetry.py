"""Independent unit tests for usage_telemetry.py (dynamic coupling & token calibration)."""

import http.server
import io
import os
import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import usage_telemetry as ut
from provider_router import local_stack, pollers, snapshot, teammates


class TestLocalTelemetry(unittest.TestCase):
    origin = {"url": "http://127.0.0.1:8090"}
    metrics = ut.parse_prometheus_metrics('''
bifrost_success_requests_total{provider="foo",model="m"} 3
bifrost_input_tokens_total{provider="foo",model="m"} 101
bifrost_output_tokens_total{provider="foo",model="n"} 20
bifrost_error_requests_total{provider="foo",model="m",status_code="429",error_type="provider_rate_limited"} 1
bifrost_error_requests_total{provider="foo",model="n",status_code="429",error_type="policy_rate_limited"} 2
bifrost_error_requests_total{provider="foo",model="n",status_code="500"} 4
bifrost_upstream_latency_seconds_sum{provider="foo",model="m"} 0.3
bifrost_upstream_latency_seconds_count{provider="foo",model="m"} 3
bifrost_provider_key_up{provider="foo",key_name="hidden"} 1''')

    def test_swap_states(self):
        self.assertIsNone(ut.read_llama_swap_status(None))
        with patch.object(local_stack, "_local_get") as get:
            for live, status, detail in [
                ({"paused": True, "paused_models": {"qwen9": True}}, "paused", "PAUSED (503 lock active): qwen9"),
                ({"running": [{"model": "qwen9", "ttl": 30}]}, "loaded", "LOADED: qwen9 (TTL 30s)"),
                ({"running": []}, "idle", "idle (0 loaded)"),
                ({"online": False, "error": "private"}, "offline", "offline"),
            ]:
                result = ut.read_llama_swap_status(self.origin, {"online": True, **live})
                self.assertEqual((result["status"], result["detail"]), (status, detail))
                self.assertEqual(result["loaded_models"], ["qwen9"] if status == "loaded" else [])
                self.assertNotIn("private", str(result))
            get.assert_not_called()

    def test_gateway_states(self):
        self.assertIsNone(ut.read_bifrost_gateway(None))
        gateway = ut.read_bifrost_gateway(None, self.metrics)
        self.assertEqual(gateway, ut.read_bifrost_gateway(None, {"online": True, "metrics": self.metrics}))
        self.assertEqual(gateway["totals"], dict(success=3, input_tokens=101, output_tokens=20, keys_up=1,
            providers_count=1, provider_rate_limited_429=1, policy_rate_limited_429=2, other_errors=4))
        self.assertEqual(gateway["providers"], [dict(provider="foo", models=["m", "n"], keys_up=1,
            avg_upstream_latency_ms=100, success=3, input_tokens=101, output_tokens=20,
            provider_429=1, policy_429=2, other_errors=4)])
        self.assertNotIn("hidden", str(gateway))
        offline = ut.read_bifrost_gateway(None, {"online": False, "error": "private"})
        self.assertEqual(offline["status"], "offline")
        self.assertNotIn("private", str(offline))
        self.assertEqual(ut.read_bifrost_gateway(None, {})["detail"], "online (0 requests)")

    def test_poll_guards(self):
        with patch.object(local_stack, "_local_get") as get, patch.dict(os.environ, clear=True):
            for reader in (ut.read_llama_swap_status, ut.read_bifrost_gateway):
                self.assertEqual(reader(self.origin)["status"], "auth_required")
            os.environ.update(MAIN_SWAP_KEY="fixture", BIFROST_SETUP_TOKEN="fixture")
            for reader in (ut.read_llama_swap_status, ut.read_bifrost_gateway):
                self.assertEqual(reader(self.origin, no_network=True)["status"], "unchecked")
                for host in ("example.org", "localhost.example", "localhost@remote", "127.0.0.1/path", "[::1]:99999"):
                    self.assertEqual(reader({"url": "http://" + host})["status"], "offline")
            get.assert_not_called()

    def test_direct_snapshots(self):
        event = json.dumps({"type": "pauseChanged", "data": json.dumps({"paused": True})})
        responses = [io.BytesIO(b'{"running":[{"model":"a"}]}'),
                     io.BytesIO(('data: {"type":"ping"}\n\ndata: ' + event + '\n').encode()),
                     io.BytesIO(b'bifrost_success_requests_total{provider="p",model="a"} 3')]
        with patch.object(local_stack, "_local_get", side_effect=responses) as get, patch.dict(
                os.environ, MAIN_SWAP_KEY="fixture", BIFROST_SETUP_TOKEN="fixture"):
            self.assertEqual(ut.read_llama_swap_status(self.origin)["status"], "paused")
            self.assertEqual(ut.read_bifrost_gateway(self.origin)["totals"]["success"], 3)
            self.assertEqual([c.args[0].split('/')[-1] for c in get.call_args_list], ["running", "events", "metrics"])

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI worker")
    def test_worker_loopback_only(self):
        # Exercise the worker's local-only stage without starting paid or catalog polls.
        calls = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                calls.append((self.path, self.headers.get("Authorization") == "Bearer swap-fixture",
                              self.headers.get("X-Bifrost-Setup-Token") == "gateway-fixture"))
                body = {
                    "/running": '{"running":[{"model":"coder","ttl":30,"private":"discard"}]}',
                    "/api/events": 'data: ' + json.dumps({"type": "pauseChanged", "data": json.dumps({"paused": True})}) + '\n\n',
                    "/metrics": 'bifrost_success_requests_total{provider="p",model="a"} 3\n',
                }[self.path].encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        root = Path(__file__).resolve().parent
        script = r"""
$ErrorActionPreference = 'Stop'
$DataDir = $env:FIXTURE_DIR
$TelemetryPy = (Resolve-Path usage_telemetry.py).Path
$PythonExe = $env:FIXTURE_PYTHON
foreach ($pair in @(@('llama-swap\api-key.dpapi','swap-fixture'),@('bifrost\setup-token.dpapi','gateway-fixture'))) {
    $sealed = ConvertFrom-SecureString (ConvertTo-SecureString $pair[1] -AsPlainText -Force)
    [IO.File]::WriteAllText((Join-Path $DataDir $pair[0]),$sealed)
}
$source = Get-Content usage_dashboard.ps1 -Raw
$start = $source.IndexOf('function Read-Swap(')
$end = $source.IndexOf('$proc = New-Object System.Diagnostics.Process', $start)
$stage = [scriptblock]::Create($source.Substring($start,$end-$start))
$psi = [Diagnostics.ProcessStartInfo]::new()
$NoNetwork = $true
& $stage
if ($psi.EnvironmentVariables['PROVIDER_ROUTER_LLAMA_SWAP_LIVE_JSON'] -or $psi.EnvironmentVariables['PROVIDER_ROUTER_BIFROST_LIVE_JSON']) { throw 'Offline poll' }
$NoNetwork = $false
& $stage
$psi.EnvironmentVariables['PROVIDER_ROUTER_LLAMA_SWAP_LIVE_JSON']
$psi.EnvironmentVariables['PROVIDER_ROUTER_BIFROST_LIVE_JSON']
"""
        with tempfile.TemporaryDirectory() as tmp, http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
            entry = {"url": f"http://localhost:{server.server_port}"}
            (Path(tmp) / "llama-swap").mkdir()
            (Path(tmp) / "bifrost").mkdir()
            (Path(tmp) / "local-hosts.json").write_text(json.dumps(dict(llama_swap=entry, bifrost=entry)))
            env = dict(os.environ, FIXTURE_DIR=tmp, FIXTURE_PYTHON=sys.executable)
            for key in ("MAIN_SWAP_KEY", "BIFROST_SETUP_TOKEN", "PROVIDER_ROUTER_LLAMA_SWAP_LIVE_JSON",
                        "PROVIDER_ROUTER_BIFROST_LIVE_JSON"):
                env.pop(key, None)
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                output = subprocess.check_output(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                                                 cwd=root, env=env, timeout=20)
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(calls, [("/running", True, False), ("/api/events", True, False), ("/metrics", False, True)])
        self.assertNotIn(b"-fixture", output)
        self.assertNotIn(b"discard", output)
        swap, gateway = map(json.loads, output.splitlines())
        self.assertTrue(swap["paused"])
        self.assertEqual(swap["running"][0]["model"], "coder")
        self.assertEqual(gateway["metrics"]["p"]["a"]["success"], 3)

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell parser")
    def test_powershell_sources(self):
        root = Path(__file__).resolve().parent
        for script in root.glob("*.ps1"):
            self.assertTrue(script.read_bytes().isascii(), script.name)
        subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", r"""
$ErrorActionPreference = 'Stop'
foreach ($file in Get-ChildItem *.ps1) {
    $tokens = $errors = $null
    $null = [Management.Automation.Language.Parser]::ParseFile($file.FullName, [ref]$tokens, [ref]$errors)
    if ($errors.Count) { throw "Parse error: $file" }
}
"""], cwd=root, check=True, timeout=20)

    private = ("PRIVATE_GOAL", "PRIVATE_SUMMARY", "PRIVATE_ERROR", "PRIVATE_HANDLE", "PRIVATE_RESULT")

    def ledger(self, root):
        path = root / "team fixture.db"
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE runs(run_id, teammate, status, provider, model, requested_route,
                    created_at, completed_at, tokens_input, tokens_output, tokens_cache_read,
                    tokens_cache_write, tokens_reasoning, tokens_total, usage_source, usage_issue,
                    goal, summary, error, handle_json);
                CREATE TABLE run_results(text);
            """)
            db.execute("INSERT INTO run_results VALUES (?)", (self.private[-1],))
            for i, (provider, model, status, issue) in enumerate([
                    ("agy-acp", "gemini-carbon", "succeeded", None),
                    ("agy-acp", "claude-sonnet", "failed", None),
                    ("agy-acp", "gemini-carbon", "failed", "partial"),
                    ("openai-codex", "gpt-astra", "succeeded", None),
                    ("bifrost-free", "fixture-cloud", "succeeded", None),
                    ("bifrost-local", "fixture-local", "running", None),
                    ("agy-acp", "gemini-carbon", "running", None)]):
                db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,10,5,3,2,1,20,'final',?,?,?,?,?)",
                           (i, f"worker-{i}", status, provider, model, None, 100 + i,
                            None if status == "running" else 110 + i, issue, *self.private[:-1]))
            db.commit()
        return path

    def test_teammates_db_ingestion_privacy_and_agy_token_totals(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.ledger(Path(tmp))
            summary = ut.read_teammates_summary(path, now=datetime.fromtimestamp(120, timezone.utc))
            self.assertEqual(summary["totals"], dict(total=7, running=2, succeeded=3, failed=2, other=0,
                tokens_in=70, tokens_out=35, tokens_cache_read=21, tokens_cache_write=14,
                tokens_reasoning=7, tokens_total=140))
            self.assertEqual([r["elapsed_s"] for r in summary["active_runs"]], [14, 15])
            self.assertEqual(summary["recent"][2]["duration_s"], 10)
            self.assertEqual(summary["by_model"][0]["success_rate"], 50)
            self.assertEqual(summary["by_model"][0]["avg_duration_s"], 10)
            self.assertEqual({m["tier"] for m in summary["by_model"]}, {"local", "free", "paid"})
            self.assertEqual(len(summary["by_teammate"]), 7)
            totals = ut.read_teammates_token_totals(path)
            expected = dict(input_tokens=10, output_tokens=5, cache_read_tokens=3,
                            cache_write_tokens=2, reasoning_tokens=1, total_tokens=20)
            self.assertEqual(totals, {("agy:Gemini Models", "gemini-4-carbon"): expected,
                                     ("agy:Claude and GPT models", "claude-sonnet-5-5"): expected})
            for sentinel in self.private:
                self.assertNotIn(sentinel, json.dumps(summary))
            with closing(sqlite3.connect(path)) as db:
                db.execute("BEGIN EXCLUSIVE")
                self.assertFalse(ut.read_teammates_summary(path)["available"])
                db.rollback()
                db.execute("DROP TABLE runs")
                self.assertFalse(ut.read_teammates_summary(path)["available"])
            path.unlink()
            self.assertFalse(ut.read_teammates_summary(path)["available"])
            self.assertFalse(path.exists())

    def fixture(self, root):
        (root / "bifrost").mkdir()
        (root / "llama-swap").mkdir()
        spec = Path(__file__).parent / "configs/bifrost.example.json"
        (root / "bifrost/spec.json").write_bytes(spec.read_bytes())
        (root / "llama-swap/config.yaml").write_text(
            "keys:\n  ignored:\nmodels: # registry\n  qwen9:\n    cmd: hidden\n# comment\n"
            "  coder14: # second\n  ${env.SECRET}:\ngroups:\n  ignored:\n")
        return dict(data_dir=root, db_path=root / "watch.db", history_db=root / "history.db",
                    local_hosts_config=root / "local-hosts.json", codex_dir=root / "codex", hermes_dbs=[],
                    freepool_dir=root / "FreePool", teammates_db=self.ledger(root), bifrost_live=self.metrics,
                    llama_swap_live={"online": True}, providers_filter=["agy"])

    def test_bifrost_spec_and_llama_swap_yaml_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kwargs = self.fixture(root)
            example = Path(__file__).parent / "configs/llama-swap.example.yaml"
            self.assertEqual(ut.read_llama_swap_models(example), ["qwen9", "coder"])
            routes = ut.read_bifrost_spec_summary(root / "bifrost/spec.json")
            assert routes is not None
            self.assertEqual(list(routes["free_aliases"]), ["free-fast", "free-structured", "free-balanced"])
            self.assertEqual(routes["free_aliases"]["free-fast"][0], "groq-free/qwen/qwen3.8-27b")
            self.assertEqual(routes["freepool_ids"], ["aihubmix", "cloudflare", "cohere", "google", "groq", "kilo",
                                                     "nvidia", "openrouter", "ovh", "zai"])
            self.assertEqual(routes["virtual_keys"]["free-cloud"], dict(request_max_limit=250, request_reset_duration="1h"))
            snap = ut.collect_snapshot(**kwargs, no_network=True)
            self.assertEqual(snap["gateway"]["configured_routes"], routes)
            self.assertEqual(sorted(e["id"] for e in snap["free"] if e["bifrost_wired"]), routes["freepool_ids"])
            self.assertEqual(snap["local"][-1]["configured_models"], ["qwen9", "coder14"])
            self.assertEqual(snap["local"][-1]["detail"], "idle (0/2 loaded)")
            self.assertFalse((root / "latest-snapshot.json").exists())
            loaded = ut.read_llama_swap_status(self.origin, {"online": True, "running": [{"model": "qwen9", "ttl": 30}]},
                                               configured_models=["qwen9", "coder14"])
            self.assertEqual(loaded["detail"], "LOADED: qwen9 (1/2, TTL 30s)")

    def test_wave3_role_and_model_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kwargs = self.fixture(root)
            snap = ut.collect_snapshot(**kwargs, no_network=True)
            self.assertEqual(snap["schema_version"], 1)
            team = ut.read_teammates_db(kwargs['teammates_db'])
            self.assertEqual(team['by_role'], snap['teammates']['by_role'])
            self.assertEqual(team['totals']['usage_issues'], 1)
            self.assertEqual(team['totals']['runs'], 7)
            self.assertEqual(team['by_role'][0]['avg_duration_s'], 10)
            self.assertEqual(team['by_role'][0]['tokens_input'], 10)
            self.assertEqual(team['recent_runs'][0]['teammate'], 'worker-6')
            ledger = {m['model']: m for m in snap['model_performance']}
            self.assertEqual(ledger['gemini-carbon']['work']['accepted'], 1)
            self.assertEqual(ledger['gemini-carbon']['work']['blocked'], 1)
            self.assertEqual(ledger['fixture-cloud']['tier'], 'free')
            self.assertEqual(ledger['fixture-local']['tier'], 'local')
            self.assertEqual(ledger['gpt-astra']['tier'], 'paid')
            for value in self.private:
                self.assertNotIn(value, json.dumps(team))

    def test_swap_live_registry(self):
        event = b'data: {"type":"pauseChanged","data":{"paused":false}}'
        for response, expected in [(b'{"data":[{"id":"one"},{"id":"two"}]}', ['one','two']), (b'bad', [])]:
            with patch.object(local_stack, '_local_get', side_effect=[io.BytesIO(b'{"running":[]}'),
                    io.BytesIO(event), io.BytesIO(response)]) as get:
                live = ut._swap_snapshot('http://localhost', 'fixture')
                self.assertEqual(get.call_args.args[0], 'http://localhost/v1/models')
                self.assertEqual(ut.read_llama_swap_status(self.origin, live)['registered_models'], expected)

    def test_hermes_unavailable_bridge_privacy(self):
        now = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
        slug = "google-ai-ultra"
        stderr = "PRIVATE_HERMES_STDERR"
        for reason in ("Usage temporarily unavailable", "PRIVATE_QUOTA_REASON"):
            with self.subTest(reason=reason):
                data = dict(source="google", unavailable_reason=reason, windows=[])
                with patch.object(pollers, "run_cli_json", return_value=(0, json.dumps(data), stderr)):
                    result = ut.poll_hermes_provider("hermes", "google", slug, slug, "Google AI Ultra", now)
                self.assertEqual(result["source"], "unavailable")
                self.assertIn(reason, result["pools"][0]["note"])
                paid = ut.build_bridge_snapshot(dict(observed_utc=now.isoformat(), paid=result["pools"]))["paid"][slug]
                self.assertEqual((paid["source"], paid["error"]), ("unavailable", "usage_unavailable"))
                for private in (reason, stderr):
                    self.assertNotIn(private, json.dumps(paid))

    def test_hermes_anthropic_rate_limit_cooldown(self):
        now = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
        data = dict(unavailable_reason="rate limit retry after 2m", windows=[])
        with patch.object(pollers, "run_cli_json", return_value=(0, json.dumps(data), "")):
            result = ut.poll_hermes_provider("hermes", "anthropic", "anthropic", "anthropic", "Anthropic", now)
        self.assertEqual(result["source"], "cooldown")
        self.assertEqual(result["pools"][0]["retry_after_utc"], ut.iso_utc(now + timedelta(seconds=150)))

    def test_google_monthly_bridge_cache_expires_at_reset(self):
        slug = "google-ai-ultra"
        now = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
        reset = now + timedelta(days=10)  # Beyond the normal seven-day history cutoff.
        reason = "Usage temporarily unavailable"
        stderr = "PRIVATE_HERMES_STDERR"
        empty = dict(source="google", unavailable_reason=reason, windows=[])
        live = dict(source=empty["source"], windows=[dict(label="monthly", used_percent=25,
                                                         resets_at=reset.isoformat())])
        with (tempfile.TemporaryDirectory() as tmp, patch.object(snapshot, "utc_now") as clock,
              patch.object(snapshot, "refresh_openrouter_free_catalog"),
              patch.object(snapshot, "read_local_endpoints", return_value=[]), patch.object(pollers, "run_cli_json") as cli):
            root = Path(tmp)
            kwargs = self.fixture(root)
            kwargs.update(providers_filter=["google"], hermes_exe="fake", agy_exe="fake")
            for at, data, source, count in [
                    (now, empty, "unavailable", 0),
                    (now + timedelta(minutes=1), live, "live", 1),
                    (reset - timedelta(seconds=1), empty, "cached", 1),
                    (reset, empty, "unavailable", 0)]:
                with self.subTest(at=at, source=source):
                    clock.return_value = at
                    cli.return_value = (0, json.dumps(data), stderr)
                    snap = ut.collect_snapshot(**kwargs)
                    pool = next(p for p in snap["paid"] if p["pool"] == slug)
                    self.assertEqual(pool["source"], source)
                    raw = (root / "latest-snapshot.json").read_bytes()
                    self.assertLess(len(raw), 65536)
                    bridge = json.loads(raw)
                    self.assertEqual(bridge["schema_version"], 1)
                    paid = bridge["paid"][slug]
                    self.assertEqual(paid["source"], source)
                    for private in (reason, stderr):
                        self.assertNotIn(private, json.dumps(paid))
                    if source == "unavailable":
                        self.assertEqual(paid["error"], "usage_unavailable")
                        self.assertFalse(paid["buckets"])
                    else:
                        self.assertIsNone(paid["error"])
                        monthly = paid["buckets"]["monthly"]
                        self.assertEqual((monthly["remaining_pct"], monthly["effective_pct"]), (75, 75))
                    with closing(sqlite3.connect(kwargs["db_path"])) as db:
                        rows = db.execute("SELECT source, remaining_pct FROM poll_snapshots "
                                          "WHERE pool=? AND window='monthly'", (slug,)).fetchall()
                    self.assertEqual(rows, [("live", 75)] * count)

    def test_google_cooldown_preserves_pool_and_skips_second_poll(self):
        now = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
        data = dict(unavailable_reason="rate-limited; retry-after 2m", windows=[])
        with (tempfile.TemporaryDirectory() as tmp, patch.object(snapshot, "utc_now", return_value=now),
              patch.object(snapshot, "refresh_openrouter_free_catalog"),
              patch.object(snapshot, "read_local_endpoints", return_value=[]),
              patch.object(pollers, "run_cli_json", return_value=(0, json.dumps(data), "")) as cli):
            kwargs = self.fixture(Path(tmp))
            kwargs.update(providers_filter=["google"], hermes_exe="fake", agy_exe="fake")
            for _ in range(2):
                paid = ut.build_bridge_snapshot(ut.collect_snapshot(**kwargs))["paid"]["google-ai-ultra"]
                self.assertEqual(paid["source"], "cooldown")
                self.assertEqual(paid["retry_after_utc"], ut.iso_utc(now + timedelta(seconds=150)))
            cli.assert_called_once()

    def test_latest_snapshot_bridge_contract_and_no_network_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kwargs = self.fixture(root)
            target = root / "latest-snapshot.json"
            with (patch.object(snapshot, "poll_agy", return_value={"error": "PRIVATE_ERROR"}),
                  patch.object(snapshot, "refresh_openrouter_free_catalog"), patch.object(snapshot, "read_local_endpoints", return_value=[]),
                  patch.object(snapshot, "record_live_observations") as record, patch.object(os, "replace", wraps=os.replace) as replace):
                ut.collect_snapshot(**kwargs)
                self.assertIn(("agy:Gemini Models", "gemini-4-carbon"), record.call_args.args[2])
                source, dest = replace.call_args.args
                self.assertEqual((source.parent, dest), (root, target))
                self.assertTrue(source.name.startswith(target.stem + ".") and source.suffix == ".tmp")
                self.assertFalse(source.exists())
            raw = target.read_bytes()
            bridge = json.loads(raw)
            self.assertEqual(set(bridge), {"schema_version", "observed_utc", "paid", "gateway", "local", "teammates"})
            self.assertEqual(bridge["schema_version"], 1)
            routes = ut.read_bifrost_spec_summary(root / "bifrost/spec.json")
            assert routes is not None
            self.assertEqual(bridge["gateway"]["configured_routes"]["free_aliases"], routes["free_aliases"])
            self.assertEqual(bridge["teammates"], dict(available=True, running=2, total=7, succeeded=3, failed=2))
            self.assertLess(len(raw), 10000)
            for value in (*self.private, "hidden", "worker-", str(root)):
                self.assertNotIn(value, str(bridge))
            ut.collect_snapshot(**kwargs, no_network=True)
            self.assertEqual(target.read_bytes(), raw)
            ut.collect_snapshot(**kwargs, no_network=True, write_latest_snapshot=True)
            self.assertEqual(json.loads(target.read_bytes())["local"]["llama_swap"]["status"], "idle")
            with patch.object(os, "replace", side_effect=PermissionError), self.assertRaises(PermissionError):
                ut.write_latest_snapshot(target, dict(observed_utc="not published"))
            self.assertEqual(json.loads(target.read_bytes())["local"]["llama_swap"]["status"], "idle")

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell controls")
    def test_dashboard_controls_without_launching_services(self):
        script = r"""
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$source = Get-Content usage_dashboard.ps1 -Raw
foreach ($name in 'Get-Prop','Invoke-Control') {
    $start = $source.IndexOf("function $name(")
    $end = $source.IndexOf('function ', $start + 1)
    . ([scriptblock]::Create($source.Substring($start, $end - $start)))
}
$script:DataDir = $env:FIXTURE_DIR
$ScriptDir = $script:DataDir
$NoNetwork = $false
$swap = [pscustomobject]@{id='local-llama-swap'; status='idle'; url='http://127.0.0.1:9010'}
$pollState = @{inFlight=$false; data=[pscustomobject]@{local=@($swap); gateway=$null}}
function Start-Poll { 'refresh' }
function Test-Path { $false }
function Start-Process($FilePath, $ArgumentList, $WindowStyle, [switch]$PassThru) {
    if (-not $PassThru) { return $FilePath }
    if (-not $ArgumentList.Contains($script:DataDir)) { throw 'missing data dir' }
    $child = [pscustomobject]@{ ExitCode=0 }
    $child | Add-Member ScriptMethod WaitForExit { param($ms) $ms -gt 0 -and $ms -le 5000 }
    $child | Add-Member ScriptMethod Dispose {}
    $script:actions += [regex]::Match($ArgumentList, '-Action (\w+)').Groups[1].Value
    return $child
}
$script:actions = @()
Invoke-Control G
$swap.status = 'paused'
Invoke-Control G
$NoNetwork = $true
Invoke-Control G
$script:actions -join ','
Invoke-Control B
Invoke-Control L
"""
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.check_output(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                cwd=Path(__file__).parent, env=dict(os.environ, FIXTURE_DIR=tmp), timeout=15)
            self.assertEqual(result.splitlines(), [b"refresh", b"refresh", b"pause,unload,resume",
                                                  b"http://127.0.0.1:8080/", b"http://127.0.0.1:9010/ui/"])

    def test_offline_cli_and_dashboard(self):
        root = Path(__file__).resolve().parent
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {"llama_swap": self.origin, "bifrost": {"url": "http://[::1]:8080"}, "ollama_url": None}
            (Path(tmp) / "local-hosts.json").write_text(json.dumps(cfg), encoding="utf8")
            fixture = self.fixture(Path(tmp))
            (Path(tmp) / "evals").mkdir()
            (Path(tmp) / "evals/scorecard.json").write_text(json.dumps({
                "groq-free/test-cloud": dict(tier="S", capability_pct=95),
                "local-llama-swap/test-local": dict(tier="A", capability_pct=75)}))
            (Path(tmp) / "eval-results.jsonl").write_text("\n".join(
                json.dumps(dict(provider=p, requested=m, outcome="answered", correct=True))
                for p, m in [("groq", "test-cloud"), ("local-main", "test-local")]))
            env = dict(os.environ, LOCALAPPDATA=tmp, PROVIDER_ROUTER_TEAMMATES_DB=str(fixture["teammates_db"]))
            target = Path(tmp) / "latest-snapshot.json"
            target.write_bytes(b"preserve")
            for name in ("PROVIDER_ROUTER_LLAMA_SWAP_LIVE_JSON", "PROVIDER_ROUTER_BIFROST_LIVE_JSON"):
                env.pop(name, None)
            cli = [sys.executable, "-B", str(root / "usage_telemetry.py"), "--no-network", "--data-dir", tmp]
            snap = json.loads(subprocess.check_output(cli, env=env, timeout=40))
            self.assertEqual(snap["local"][-1]["status"], "unchecked")
            self.assertEqual(snap["gateway"]["status"], "unchecked")
            swap = json.dumps({"online": True, "paused": True})
            gateway = json.dumps(self.metrics)
            snap = json.loads(subprocess.check_output(cli + ["--llama-swap-live-json", swap,
                "--bifrost-live-json", gateway], env=env, timeout=40))
            self.assertEqual(snap["gateway"]["totals"]["success"], 3)
            self.assertEqual(snap["local"][-1]["status"], "paused")
            self.assertEqual(target.read_bytes(), b"preserve")
            for sentinel in self.private:
                self.assertNotIn(sentinel, json.dumps(snap))
            subprocess.check_output(cli + ["--no-write-latest"], env=env, timeout=40)
            self.assertEqual(target.read_bytes(), b"preserve")
            subprocess.check_output(cli + ["--write-latest"], env=env, timeout=40)
            self.assertFalse(target.with_suffix('.json.tmp').exists())
            self.assertEqual(json.loads(target.read_bytes())["schema_version"], 1)
            subprocess.check_output(cli + ["--write-latest-snapshot"], env=env, timeout=40)
            self.assertEqual(json.loads(target.read_bytes())["schema_version"], 1)
            if os.name != "nt":
                return
            env.update(PROVIDER_ROUTER_LLAMA_SWAP_LIVE_JSON=swap, PROVIDER_ROUTER_BIFROST_LIVE_JSON=gateway)
            command = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
                       str(root / "usage_dashboard.ps1"), "-DataDir", tmp, "-Once", "-NoColor", "-Ascii", "-NoNetwork"]
            output = subprocess.check_output(command, env=env, timeout=45)
            for line in output.splitlines()[:4]:
                self.assertNotIn(b"~", line)
                self.assertEqual(len(line), 114)
            for section in range(1, 6):
                self.assertIn(f"[{section}]".encode(), output)
            self.assertIn(b"Metric: Weighted eq [M]", output)
            self.assertIn(b"Model Performance & Quiz Ledger", output)
            self.assertIn(b"Aliases: free-fast, free-structured, free-balanced", output)
            for sentinel in self.private:
                self.assertNotIn(sentinel.encode(), output)
            for label in (b"PAUSED", b"Bifrost Gateway", b"Gateway: online", b"Bifrost: ONLINE", b"1 prov-429", b"2 pol-429",
                          b"[2] ROUTER GATEWAY & LOCAL GPU", b"[4] TEAMMATES & MODEL LEDGER", b"Hermes Teammates (default)", b"fixture-local",
                          b"worker-5", b"3 1/1", b"Teammates: 2 running / 7 runs", b"free-cloud", b"250/1h"):
                self.assertIn(label, output)
            expanded = subprocess.check_output(command + ["-ExpandAll"], env=env, timeout=45)
            self.assertIn(b"[S] test-cloud", expanded)
            self.assertIn(b"[A] test-local", expanded)
            for label in (b"[GW]", b"2 models: qwen9, coder14", b"worker-2", b"partial", b"Work A/P/R/B", b"[5] TOKEN-TO-QUOTA CALIBRATION MATRIX"):
                self.assertIn(label, expanded)
            for sentinel in self.private:
                self.assertNotIn(sentinel.encode(), expanded)


class TestDataPaths(unittest.TestCase):
    def test_precedence(self):
        with patch.dict(os.environ, {"PROVIDER_ROUTER_DATA_DIR": "from-env"}):
            self.assertEqual(ut.resolve_data_dir(Path("explicit")), Path("explicit"))
            self.assertEqual(ut.resolve_data_dir(), Path("from-env"))
            for value in ("", None):
                if value is None:
                    del os.environ["PROVIDER_ROUTER_DATA_DIR"]
                else:
                    os.environ["PROVIDER_ROUTER_DATA_DIR"] = value
                self.assertEqual(ut.resolve_data_dir(), ut.DEFAULT_LOCALAPPDATA / "ProviderRouter")

    def test_dynamic_profiles(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(teammates, "DEFAULT_LOCALAPPDATA", Path(tmp)):
            home = Path(tmp) / "hermes"
            expected = [("default", home / "state.db")]
            self.assertEqual(ut.discover_hermes_dbs(), expected)
            for profile in ("beta", "alpha"):
                db = home / "profiles" / profile / "state.db"
                db.parent.mkdir(parents=True)
                db.touch()
            self.assertEqual(ut.discover_hermes_dbs(), expected + [
                (p, home / "profiles" / p / "state.db") for p in ("alpha", "beta")
            ])

    def test_offline_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "fixture data"
            pool = root / "FreePool"
            pool.mkdir(parents=True)
            (pool / "groq.dpapi").touch()
            (root / "local-hosts.json").write_text(json.dumps({
                "local_servers": [{"id": "fixture"}],
            }), encoding="utf-8")
            argv = ["usage_telemetry.py", "--data-dir", str(root), "--no-network"]
            argv.extend(["--teammates-db", str(root / "missing.db")])
            with (
                patch("sys.argv", argv), patch("sys.stdout", new_callable=io.StringIO) as stdout,
                patch.object(snapshot, "DEFAULT_LOCALAPPDATA", Path(tmp)),
                patch.object(snapshot, "DEFAULT_HERMES_DBS", []),
                patch.object(snapshot, "seed_from_codex_rollouts"),
                patch.object(ut.urllib.request, "urlopen") as http,
                patch.object(ut.socket, "socket") as sock,
                patch.object(snapshot, "read_eval_summary", wraps=ut.read_eval_summary) as history,
            ):
                self.assertEqual(ut.main(), 0)
                data = json.loads(stdout.getvalue())
                http.assert_not_called()
                sock.assert_not_called()
                history.assert_called_once_with(root / "history.sqlite3")
            self.assertEqual(Path(data["db_path"]), root / "usage-watch.sqlite3")
            self.assertTrue(Path(data["db_path"]).is_file())
            self.assertTrue(next(r for r in data["free"] if r["id"] == "groq")["key_saved"])
            self.assertIn("fixture", [r["id"] for r in data["local"]])
            self.assertIn("eval_totals", data)
            self.assertNotIn("taskmaster_evals", data)
            self.assertFalse((Path(tmp) / "Taskmaster").exists())


class TestDynamicCoupling(unittest.TestCase):
    def test_weekly_capped_fake_5h_claude_case(self):
        """100% 5h + 0.41% weekly with k=2.0 -> 0.82% effective 5h, 99.18% phantom, binding=weekly."""
        pool = {
            "pool": "agy:Claude and GPT models",
            "buckets": [
                {"window": "5h", "remaining_pct": 100.0, "reset_utc": None, "stale": False},
                {"window": "weekly", "remaining_pct": 0.41, "reset_utc": "2026-12-19T01:58:54+00:00", "stale": False},
            ],
        }
        coupling = ut.apply_dynamic_coupling(
            pool,
            {"agy:Claude and GPT models": {"ratio_5h_to_wk": 2.0, "samples_n": 6, "sources": ["claude_usage_jsonl"]}},
        )
        self.assertEqual(coupling["binding"], "weekly")
        eff_5h = coupling["effective_5h_pct"]
        ph_5h = coupling["phantom_5h_pct"]
        assert isinstance(eff_5h, (int, float))
        assert isinstance(ph_5h, (int, float))
        self.assertAlmostEqual(eff_5h, 0.82, places=2)
        self.assertAlmostEqual(ph_5h, 99.18, places=2)
        self.assertEqual(coupling["binding_reset_utc"], "2026-12-19T01:58:54+00:00")
        b5 = pool["buckets"][0]
        b5_eff = b5["effective_pct"]
        b5_ph = b5["phantom_pct"]
        assert isinstance(b5_eff, (int, float))
        assert isinstance(b5_ph, (int, float))
        self.assertAlmostEqual(b5_eff, 0.82, places=2)
        self.assertAlmostEqual(b5_ph, 99.18, places=2)

    def test_5h_bound_when_weekly_has_plenty_of_headroom(self):
        """20% 5h + 80% weekly with k=4.0 -> 20% effective 5h, 0% phantom, binding=5h."""
        pool = {
            "pool": "agy:Gemini Models",
            "buckets": [
                {"window": "5h", "remaining_pct": 20.0, "reset_utc": "2026-12-19T01:10:30+00:00", "stale": False},
                {"window": "weekly", "remaining_pct": 80.0, "reset_utc": "2026-12-25T00:00:00+00:00", "stale": False},
            ],
        }
        coupling = ut.apply_dynamic_coupling(
            pool,
            {"agy:Gemini Models": {"ratio_5h_to_wk": 4.0, "samples_n": 8, "sources": ["history_sqlite"]}},
        )
        self.assertEqual(coupling["binding"], "5h")
        self.assertAlmostEqual(coupling["effective_5h_pct"], 20.0, places=2)
        self.assertAlmostEqual(coupling["phantom_5h_pct"], 0.0, places=2)
        self.assertAlmostEqual(coupling["effective_wk_now_pct"], 5.0, places=2)
        self.assertEqual(coupling["binding_reset_utc"], "2026-12-19T01:10:30+00:00")

    def test_uncalibrated_zero_weekly_still_blocks_fake_5h(self):
        """Even with no k ratio, 0% weekly must clamp effective 5h to 0%."""
        pool = {
            "pool": "unknown:pool",
            "buckets": [
                {"window": "5h", "remaining_pct": 100.0, "reset_utc": None, "stale": False},
                {"window": "weekly", "remaining_pct": 0.0, "reset_utc": "2026-12-20T00:00:00+00:00", "stale": False},
            ],
        }
        coupling = ut.apply_dynamic_coupling(pool, {})
        self.assertEqual(coupling["binding"], "weekly")
        self.assertAlmostEqual(coupling["effective_5h_pct"], 0.0, places=2)
        self.assertAlmostEqual(coupling["phantom_5h_pct"], 100.0, places=2)


class TestCalibrationAndLiveAutoPair(unittest.TestCase):
    def test_token_calibration_and_usable_remaining_uses_binding_window(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "cal.sqlite3"
            con = ut.open_db(db)
            con.execute(
                """
                INSERT INTO coupling_samples (source_key, ts_utc, pool, delta_5h, delta_wk, source)
                VALUES ('c1', '2026-12-18T00:00:00+00:00', 'agy:Claude and GPT models', 2.0, 1.0, 'test')
                """
            )
            con.execute(
                """
                INSERT INTO token_cal_samples
                (source_key, ts_utc, pool, model_hint, window, delta_pct,
                 input_tokens, output_tokens, cache_read_tokens, reasoning_tokens, total_tokens, source)
                VALUES
                ('t1', '2026-12-18T00:00:00+00:00', 'agy:Claude and GPT models', 'claude-opus-5-5', '5h', 1.0, 18000, 2000, 0, 0, 20000, 'test'),
                ('t2', '2026-12-18T00:00:00+00:00', 'agy:Claude and GPT models', 'claude-opus-5-5', 'weekly', 0.5, 18000, 2000, 0, 0, 20000, 'test')
                """
            )
            con.commit()

            paid = [
                {
                    "pool": "agy:Claude and GPT models",
                    "buckets": [
                        {"window": "5h", "remaining_pct": 100.0, "reset_utc": None, "stale": False},
                        {"window": "weekly", "remaining_pct": 0.5, "reset_utc": "2026-12-19T01:58:54+00:00", "stale": False},
                    ],
                }
            ]
            cstats = ut.compute_coupling_stats(con)
            cals = ut.compute_token_calibrations(con, paid, cstats)
            con.close()

            opus = cals["agy:Claude and GPT models"][0]
            self.assertEqual(opus["model"], "claude-opus-5-5")
            self.assertEqual(opus["windows"]["5h"]["full_100pct_tot"], 2_000_000)
            self.assertEqual(opus["windows"]["weekly"]["full_100pct_tot"], 4_000_000)
            # Raw 5h says 2,000,000 tok, but weekly 0.5% caps usable_now at 20,000 tok!
            self.assertEqual(opus["remaining_est"]["5h"]["raw_tot"], 2_000_000)
            self.assertEqual(opus["remaining_est"]["usable_now"]["tot"], 20_000)
            self.assertEqual(opus["remaining_est"]["usable_now"]["binding_window"], "weekly")

    def test_live_auto_pair_records_only_same_reset_window(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "live.sqlite3"
            con = ut.open_db(db)
            t1 = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
            t2 = t1 + timedelta(minutes=2)
            t3 = t2 + timedelta(minutes=2)

            p1 = [
                {
                    "pool": "google-ai-ultra",
                    "provider": "google",
                    "source": "live",
                    "buckets": [{"window": "monthly", "remaining_pct": 99.0, "reset_utc": "2027-01-01T08:00:00+00:00", "stale": False}],
                }
            ]
            h1 = {("google-ai-ultra", "gemini-4-neon"): {"input_tokens": 100000, "output_tokens": 10000, "cache_read_tokens": 0, "reasoning_tokens": 0, "total_tokens": 110000}}
            ut.record_live_observations(con, p1, h1, t1)

            # Same reset window, +50k tokens, -0.5% remaining -> MUST record live_auto_pair!
            p2 = [
                {
                    "pool": "google-ai-ultra",
                    "provider": "google",
                    "source": "live",
                    "buckets": [{"window": "monthly", "remaining_pct": 98.5, "reset_utc": "2027-01-01T08:00:00+00:00", "stale": False}],
                }
            ]
            h2 = {("google-ai-ultra", "gemini-4-neon"): {"input_tokens": 145000, "output_tokens": 15000, "cache_read_tokens": 0, "reasoning_tokens": 0, "total_tokens": 160000}}
            ut.record_live_observations(con, p2, h2, t2)

            rows = con.execute("SELECT delta_pct, total_tokens, source FROM token_cal_samples WHERE source='live_auto_pair'").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertAlmostEqual(rows[0][0], 0.5, places=3)
            self.assertEqual(rows[0][1], 50000)

            # Different reset window (rollover) -> must NOT record fake delta!
            p3 = [
                {
                    "pool": "google-ai-ultra",
                    "provider": "google",
                    "source": "live",
                    "buckets": [{"window": "monthly", "remaining_pct": 97.0, "reset_utc": "2027-02-01T08:00:00+00:00", "stale": False}],
                }
            ]
            h3 = {("google-ai-ultra", "gemini-4-neon"): {"input_tokens": 200000, "output_tokens": 20000, "cache_read_tokens": 0, "reasoning_tokens": 0, "total_tokens": 220000}}
            ut.record_live_observations(con, p3, h3, t3)
            rows2 = con.execute("SELECT COUNT(*) FROM token_cal_samples WHERE source='live_auto_pair'").fetchone()[0]
            self.assertEqual(rows2, 1)
            con.close()

    def test_burn_rate_ignores_refill_jumps(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "burn.sqlite3"
            con = ut.open_db(db)
            base = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
            # Old window drops to 10%, then refills to 100%, then drops 10%/h cleanly over 12 minutes
            samples = [
                (base - timedelta(minutes=20), 10.0, "r1"),
                (base - timedelta(minutes=12), 100.0, "r2"),
                (base - timedelta(minutes=6), 99.0, "r2"),
                (base, 98.0, "r2"),
            ]
            for dt, pct, rst in samples:
                con.execute(
                    "INSERT INTO poll_snapshots (ts_utc, provider, pool, window, remaining_pct, reset_utc, source) VALUES (?, 'agy', 'p', '5h', ?, ?, 'live')",
                    (ut.iso_utc(dt), pct, rst),
                )
            con.commit()
            burn = ut.compute_burn_rates(con, "p", "5h", "r2", 60, 3, 3, base)
            con.close()
            self.assertTrue(burn["ready"])
            # 2.0% over 0.2h = 10.0%/h
            self.assertAlmostEqual(burn["rate_pct_per_h"], 10.0, places=2)


class TestFreePoolAndModelPerformance(unittest.TestCase):
    def test_nvidia_nim_infinite_congestion_and_per_model_stats(self):
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "FreePool"
            fp.mkdir()
            (fp / "nvidia.dpapi").write_text("dummy", encoding="utf-8")
            (fp / "catalog-nvidia.json").write_text(
                json.dumps({"status": "public_catalog", "models": ["m/a", "m/b"], "zero_price_candidates": []}),
                encoding="utf-8",
            )
            now = datetime(2026, 12, 18, 22, 0, 0, tzinfo=timezone.utc)
            perf_rows = [
                {"utc": (now - timedelta(hours=1)).isoformat(), "provider": "nvidia", "model": "bad/id", "outcome": "HTTP_404", "elapsed_ms": 120, "input_tokens": 0, "output_tokens": 0},
                {"utc": (now - timedelta(hours=1)).isoformat(), "provider": "nvidia", "model": "m/a", "outcome": "pass", "elapsed_ms": 15000, "input_tokens": 20, "output_tokens": 30},
                {"utc": (now - timedelta(hours=1)).isoformat(), "provider": "nvidia", "model": "m/b", "outcome": "HTTP_503", "elapsed_ms": 20000, "input_tokens": 0, "output_tokens": 0},
            ]
            (fp / "performance.jsonl").write_text("\n".join(json.dumps(r) for r in perf_rows), encoding="utf-8")

            entries = ut.read_freepool_endpoints(fp, history_db=None, now=now)
            nim = next(e for e in entries if e["id"] == "nvidia")
            self.assertEqual(nim["meter_kind"], "infinite_congestion")
            # HTTP_404 excluded from valid congestion attempts -> 1 err / 2 valid = 50% -> SEVERE
            self.assertEqual(nim["valid_attempts"], 2)
            self.assertEqual(nim["congestion_errs"], 1)
            self.assertEqual(nim["congestion_level"], "SEVERE")
            self.assertIn("INF (40 RPM)", nim["est_usage_left"])
            self.assertEqual(len(nim["models"]), 3)

    def test_openrouter_funded_vs_free_tier_cap_and_congestion(self):
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "FreePool"
            fp.mkdir()
            (fp / "openrouter.dpapi").write_text("dummy", encoding="utf-8")
            (fp / "catalog-openrouter.json").write_text(
                json.dumps({"status": "public_catalog", "models": ["a:free", "b:free"], "zero_price_candidates": ["a:free", "b:free"]}),
                encoding="utf-8",
            )
            now = datetime(2026, 12, 18, 22, 0, 0, tzinfo=timezone.utc)
            perf_rows = [
                {"utc": (now - timedelta(hours=2)).isoformat(), "provider": "openrouter", "model": "a:free", "outcome": "pass", "elapsed_ms": 900, "input_tokens": 10, "output_tokens": 10},
                {"utc": (now - timedelta(hours=1)).isoformat(), "provider": "openrouter", "model": "b:free", "outcome": "HTTP_429", "elapsed_ms": 200, "input_tokens": 0, "output_tokens": 0},
            ]
            (fp / "performance.jsonl").write_text("\n".join(json.dumps(r) for r in perf_rows), encoding="utf-8")

            # $10+ funded account (is_free_tier=False) gets ~1,000/d cap (minus 2 today = 998)
            entries_funded = ut.read_freepool_endpoints(fp, history_db=None, openrouter_live={"limit": 0, "is_free_tier": False}, now=now)
            or_f = next(e for e in entries_funded if e["id"] == "openrouter")
            self.assertEqual(or_f["health"], "ready")
            self.assertIn("~998/d", or_f["est_usage_left"])
            self.assertIn("$0 cap", or_f["est_usage_left"])

            # Unfunded free-tier account (is_free_tier=True) gets ~50/d cap (minus 2 today = 48)
            entries_free = ut.read_freepool_endpoints(fp, history_db=None, openrouter_live={"limit": 0, "is_free_tier": True}, now=now)
            or_u = next(e for e in entries_free if e["id"] == "openrouter")
            self.assertEqual(or_u["health"], "ready")
            self.assertIn("~48/d", or_u["est_usage_left"])

    def test_local_hosts_config_custom_and_generic_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            gdir = tdp / "ggufs"
            gdir.mkdir()
            (gdir / "a.gguf").write_bytes(b"")
            (gdir / "b.gguf").write_bytes(b"")
            cfg = tdp / "local-hosts.json"
            cfg.write_text(
                json.dumps({
                    "ollama_url": "",
                    "local_servers": [{"id": "gpu0", "title": "Test GPU Server", "ports": [59991], "gguf_dir": str(gdir)}],
                    "passive_workers": [{"id": "lan1", "title": "LAN Box", "detail": "passive test"}],
                }),
                encoding="utf-8",
            )
            empty_evals = {"by_pool": {}, "totals": {}}
            custom = ut.read_local_endpoints(cfg, empty_evals, no_network=True)
            self.assertEqual([x["id"] for x in custom], ["gpu0", "lan1"])
            self.assertEqual(custom[0]["gguf_count"], 2)
            self.assertIn("2 GGUFs", custom[0]["detail"])
            self.assertEqual(custom[1]["status"], "passive")

            # Missing config -> clean generic defaults (no hardcoded GPU/host names)
            fallback = ut.read_local_endpoints(tdp / "nonexistent.json", empty_evals, no_network=True)
            self.assertEqual([x["id"] for x in fallback], ["local-ollama", "local-server"])
            self.assertEqual(
                [x["title"] for x in fallback],
                ["Ollama (Local 127.0.0.1:11434)", "Local OpenAI / Vulkan Server"],
            )

    def test_longcat_authenticated_catalog_shows_catalog_only_and_samples(self):
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "FreePool"
            fp.mkdir()
            (fp / "longcat.dpapi").write_text("dummy", encoding="utf-8")
            (fp / "catalog-longcat.json").write_text(
                json.dumps({"status": "catalog", "models": ["LongCat-2.5", "LongCat-2.6-Flash-Preview"], "zero_price_candidates": []}),
                encoding="utf-8",
            )
            entries = ut.read_freepool_endpoints(fp, history_db=None)
            lc = next(e for e in entries if e["id"] == "longcat")
            self.assertEqual(lc["health"], "catalog_only")
            self.assertTrue(lc["auth_verified"])
            self.assertEqual(lc["meter_kind"], "daily_tokens")
            self.assertEqual(lc["catalog_sample"], ["LongCat-2.5", "LongCat-2.6-Flash-Preview"])
            self.assertIsNotNone(lc["next_action"])

    def test_build_model_performance_aggregates_paid_and_free(self):
        with tempfile.TemporaryDirectory() as td:
            hdb = Path(td) / "history.sqlite3"
            con = sqlite3.connect(str(hdb))
            con.executescript(
                """
                CREATE TABLE events(
                    uid TEXT PRIMARY KEY, kind TEXT, utc TEXT, provider TEXT, requested TEXT, actual TEXT,
                    task TEXT, outcome TEXT, role TEXT, verification TEXT, correction TEXT, difficulty INTEGER,
                    correct INTEGER, possible INTEGER, elapsed_ms INTEGER, input_tokens INTEGER,
                    output_tokens INTEGER, total_tokens INTEGER, load_ms INTEGER, turns INTEGER
                );
                CREATE TABLE assignments(id TEXT PRIMARY KEY, opened_utc TEXT, returned_utc TEXT, spec TEXT, baseline TEXT, result TEXT, final_meter TEXT, decision TEXT, event_uid TEXT);
                INSERT INTO events VALUES
                    ('u1','work','2026-12-18T10:00:00Z','agy','gemini-4-neon-high',NULL,'t1','accepted','authorship','independent_test','none',2,NULL,NULL,20000,10000,2000,12000,NULL,1),
                    ('u2','work','2026-12-18T10:05:00Z','agy','gemini-4-neon-high',NULL,'t2','partial','authorship','reviewed','minor',3,NULL,NULL,30000,10000,2000,12000,NULL,1),
                    ('u3','quiz','2026-12-18T10:10:00Z','groq','qwen/qwen3.8-27b','qwen/qwen3.8-27b','quiz1','answered',NULL,NULL,NULL,NULL,4,6,500,300,50,350,NULL,NULL);
                """
            )
            con.commit()
            con.close()

            cals = {
                "agy:Gemini Models": [
                    {"model": "gemini-4-neon", "windows": {"weekly": {"tot_per_1pct": 1_200_000.0}}}
                ]
            }
            card = Path(td) / "evals/scorecard.json"
            card.parent.mkdir()
            card.write_text("{")
            self.assertTrue(all(r["eval_tier"] is None for r in ut.build_model_performance(hdb, Path(td), cals)))
            card.write_text(json.dumps({"groq-free/qwen/qwen3.8-27b": dict(tier="S", capability_pct=90)}))
            rows = ut.build_model_performance(hdb, Path(td), cals)
            neon = next(r for r in rows if r["model"] == "gemini-4-neon-high")
            groq = next(r for r in rows if r["model"] == "qwen/qwen3.8-27b")
            self.assertEqual(neon["tier"], "paid")
            self.assertIsNone(neon["eval_tier"])
            self.assertEqual((groq["eval_tier"], groq["eval_cap_pct"]), ("S", 90.0))
            self.assertEqual(neon["work"]["accepted"], 1)
            self.assertEqual(neon["work"]["partial"], 1)
            self.assertAlmostEqual(neon["work"]["accept_rate"], 50.0, places=1)
            # Only metered accepted tasks count in avg_tok_per_accept: 12,000 / 1 = 12,000 -> 100.0 acc / 1% wk
            self.assertEqual(neon["work"]["avg_tok_per_accept"], 12000)
            self.assertAlmostEqual(neon["work"]["est_accepts_per_1pct_wk"], 100.0, places=1)
            self.assertEqual(groq["tier"], "free")
            self.assertEqual(groq["quiz"]["correct"], 4)
            self.assertAlmostEqual(groq["tok_per_s"], 100.0, places=1)

    def test_coupling_rejects_impossible_async_lag_outlier(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "lag.sqlite3"
            con = ut.open_db(db)
            con.executemany(
                "INSERT INTO coupling_samples (source_key, ts_utc, pool, delta_5h, delta_wk, source) VALUES (?, '2026-12-18T00:00:00Z', 'agy:Gemini Models', ?, ?, 'live_poll')",
                [("k1", 0.40, 0.10), ("k2", 0.80, 0.20), ("bad_lag", 0.20, 0.80)],
            )
            con.commit()
            stats = ut.compute_coupling_stats(con)
            con.close()
            self.assertEqual(stats["agy:Gemini Models"]["samples_n"], 2)
            self.assertAlmostEqual(stats["agy:Gemini Models"]["ratio_5h_to_wk"], 4.0, places=2)

    def test_per_window_watermarks_accumulate_subticks_and_isolate_windows(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "wm.sqlite3"
            con = ut.open_db(db)
            t0 = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)

            def snap(r5, rw):
                return [{
                    "pool": "openai-codex",
                    "provider": "codex",
                    "source": "live",
                    "buckets": [
                        {"window": "5h", "remaining_pct": r5, "reset_utc": "2026-12-18T17:00:00+00:00"},
                        {"window": "weekly", "remaining_pct": rw, "reset_utc": "2026-12-25T17:00:00+00:00"},
                    ],
                }]

            def toks(tot):
                return {("openai-codex", "gpt-6.3-astra"): {
                    "input_tokens": tot, "output_tokens": 0, "cache_read_tokens": 0,
                    "cache_write_tokens": 0, "reasoning_tokens": 0, "total_tokens": tot,
                }}

            # Poll 0: bootstrap
            ut.record_live_observations(con, snap(100.0, 100.0), toks(0), t0)
            # Poll 1: sub-tick (no meter movement -> must preserve 100k!)
            ut.record_live_observations(con, snap(100.0, 100.0), toks(100_000), t0 + timedelta(minutes=1))
            # Poll 2: 5h ticks -1% (must record 180k, NOT 80k!)
            ut.record_live_observations(con, snap(99.0, 100.0), toks(180_000), t0 + timedelta(minutes=2))
            # Poll 3: 5h ticks -1% again (180k)
            ut.record_live_observations(con, snap(98.0, 100.0), toks(360_000), t0 + timedelta(minutes=3))
            # Poll 4: BOTH 5h (-1%) and weekly (-1%) tick -> weekly MUST accumulate all 540k!
            ut.record_live_observations(con, snap(97.0, 99.0), toks(540_000), t0 + timedelta(minutes=4))
            # Poll 5: external burn (5h drops -1% with ZERO Hermes token growth)
            ut.record_live_observations(con, snap(96.0, 99.0), toks(540_000), t0 + timedelta(minutes=5))
            con.commit()

            rows_5h = con.execute("SELECT total_tokens, delta_pct FROM token_cal_samples WHERE window='5h' ORDER BY id").fetchall()
            rows_wk = con.execute("SELECT total_tokens, delta_pct FROM token_cal_samples WHERE window='weekly' ORDER BY id").fetchall()
            ext = con.execute("SELECT delta_pct FROM external_burn_events").fetchall()
            con.close()

            self.assertEqual(rows_5h, [(180_000, 1.0), (180_000, 1.0), (180_000, 1.0)])
            self.assertEqual(rows_wk, [(540_000, 1.0)])
            self.assertEqual(ext, [(1.0,)])

    def test_nnls_cost_model_recovers_exact_channel_weights(self):
        # Exact synthetic linear model: delta = 1.0*(in/1M) + 0.25*(cache_read/1M) + 10.0*(out/1M)
        samples = [
            (1.0 * 0.20 + 0.25 * 1.0 + 10.0 * 0.01, 200_000, 10_000, 1_000_000, 0),
            (1.0 * 0.50 + 0.25 * 0.2 + 10.0 * 0.02, 500_000, 20_000,   200_000, 0),
            (1.0 * 0.10 + 0.25 * 2.0 + 10.0 * 0.05, 100_000, 50_000, 2_000_000, 0),
            (1.0 * 0.80 + 0.25 * 0.4 + 10.0 * 0.01, 800_000, 10_000,   400_000, 0),
            (1.0 * 0.15 + 0.25 * 3.0 + 10.0 * 0.08, 150_000, 80_000, 3_000_000, 0),
            (1.0 * 0.30 + 0.25 * 0.8 + 10.0 * 0.03, 300_000, 30_000,   800_000, 0),
            (1.0 * 0.05 + 0.25 * 4.0 + 10.0 * 0.02,  50_000, 20_000, 4_000_000, 0),
            (1.0 * 0.60 + 0.25 * 1.2 + 10.0 * 0.06, 600_000, 60_000, 1_200_000, 0),
        ]
        cm = ut.fit_nnls_cost_model(samples)
        assert cm is not None
        self.assertGreaterEqual(cm["r2"], 0.999)
        self.assertAlmostEqual(cm["pct_per_1m"]["in"], 1.0, places=3)
        self.assertAlmostEqual(cm["pct_per_1m"]["cache_read"], 0.25, places=3)
        self.assertAlmostEqual(cm["pct_per_1m"]["out"], 10.0, places=3)
        self.assertAlmostEqual(cm["ratios_vs_in"]["cache_read"], 0.25, places=2)
        self.assertAlmostEqual(cm["ratios_vs_in"]["out"], 10.0, places=2)

    def test_subscription_rollups_subdivide_monthly_and_avoid_double_counting(self):
        rows = [
            {
                "pool": "agy:Gemini Models", "model": "gemini-4-neon",
                "weekly_norm": {"cap_wk_tot": 80_000_000, "cap_wk_eq": 200_000_000, "cap_wk_io": 80_000_000, "cap_wk_out": 20_000_000},
                "remaining_est": {"usable_now": {"tot": 10_000_000, "eq": 25_000_000, "io": 10_000_000, "out": 2_500_000}},
            },
            # Two models sharing agy:Claude -> MUST only count preferred representative once!
            {
                "pool": "agy:Claude and GPT models", "model": "claude-opus-5-5",
                "weekly_norm": {"cap_wk_tot": 4_000_000, "cap_wk_eq": 6_000_000, "cap_wk_io": 4_000_000, "cap_wk_out": 350_000},
                "remaining_est": {"usable_now": {"tot": 0, "eq": 0, "io": 0, "out": 0}},
            },
            {
                "pool": "agy:Claude and GPT models", "model": "claude-sonnet-5-5",
                "weekly_norm": {"cap_wk_tot": 8_000_000, "cap_wk_eq": 12_000_000, "cap_wk_io": 8_000_000, "cap_wk_out": 800_000},
                "remaining_est": {"usable_now": {"tot": 0, "eq": 0, "io": 0, "out": 0}},
            },
            {
                "pool": "google-ai-ultra", "model": "gemini-4-neon",
                "weekly_norm": {"cap_wk_tot": 45_000_000, "cap_wk_eq": 10_000_000, "cap_wk_io": 3_000_000, "cap_wk_out": 400_000},
                "remaining_est": {"usable_now": {"tot": 160_000_000, "eq": 35_000_000, "io": 11_000_000, "out": 1_500_000}},
            },
            # Two models sharing openai-codex -> MUST pick gpt-6.3-astra only, not sum both!
            {
                "pool": "openai-codex", "model": "codex-session",
                "weekly_norm": {"cap_wk_tot": 80_000_000, "cap_wk_eq": 10_000_000, "cap_wk_io": 2_000_000, "cap_wk_out": 200_000},
                "remaining_est": {"usable_now": {"tot": 0, "eq": 0, "io": 0, "out": 0}},
            },
            {
                "pool": "openai-codex", "model": "gpt-6.3-astra",
                "weekly_norm": {"cap_wk_tot": 100_000_000, "cap_wk_eq": 16_000_000, "cap_wk_io": 4_000_000, "cap_wk_out": 500_000},
                "remaining_est": {"usable_now": {"tot": 0, "eq": 0, "io": 0, "out": 0}},
            },
        ]
        rollups = ut.build_subscription_rollups(rows)
        g = next(r for r in rollups if r["id"] == "google_ultra")
        p = next(r for r in rollups if r["id"] == "openai_plus")
        # 200M + 12M (sonnet only, not +6M opus) + 10M = 222M eq/wk
        self.assertEqual(g["cap_wk"]["eq"], 222_000_000)
        # 16M (gpt-6.3-astra only, not +10M codex-session)
        self.assertEqual(p["cap_wk"]["eq"], 16_000_000)
        self.assertAlmostEqual(g["ratio_vs_plus"]["eq"], round(222 / 16, 2), places=2)
        self.assertAlmostEqual(g["ratio_vs_plus"]["tot"], round(133 / 100, 2), places=2)

    def test_freepool_meta_excludes_payg_and_keeps_16_active(self):
        # Now 16 active: the 12 keyed providers + 4 keyless (kilo, ovh, blockrun, vlmrun).
        expected = {
            "openrouter", "groq", "google", "nvidia", "modelscope", "zai", "longcat", "cloudflare",
            "kilo", "ovh", "blockrun", "vlmrun",
            "cohere", "requesty", "aihubmix", "freeinference",
        }
        excluded = {"mistral", "ollama", "huggingface", "sambanova", "siliconflow"}
        self.assertEqual(set(ut.FREEPOOL_META.keys()), expected)
        for pid in ("kilo", "ovh", "blockrun", "vlmrun"):
            self.assertTrue(ut.FREEPOOL_META[pid].get("keyless"))
            self.assertEqual(ut.FREEPOOL_META[pid].get("meter_kind"), "keyless_congestion")
        for pid in ("cohere", "requesty", "aihubmix", "freeinference"):
            self.assertFalse(ut.FREEPOOL_META[pid].get("keyless"))
        for pid in excluded:
            self.assertNotIn(pid, ut.FREEPOOL_META)

    def test_refresh_openrouter_free_catalog_ttl_filter_and_rotation_diff(self):
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "FreePool"
            fp.mkdir()
            cat_path = fp / "catalog-openrouter.json"
            now = datetime(2026, 12, 18, 22, 0, 0, tzinfo=timezone.utc)
            fresh_cat = {
                "provider": "openrouter",
                "utc": (now - timedelta(hours=2)).isoformat(),
                "status": "public_catalog",
                "elapsed_ms": 100,
                "models": ["old/m:free", "keep/m:free"],
                "zero_price_candidates": ["old/m:free", "keep/m:free"],
            }
            cat_path.write_text(json.dumps(fresh_cat), encoding="utf-8")

            calls = 0

            def should_not_call():
                nonlocal calls
                calls += 1
                raise AssertionError("fetch_fn should not be called while catalog is fresh")

            res_fresh = ut.refresh_openrouter_free_catalog(fp, now=now, max_age_hours=6.0, fetch_fn=should_not_call)
            self.assertEqual(calls, 0)
            self.assertEqual(res_fresh, fresh_cat)

            # Mark stale (>6h) and refresh with mixed free/paid/non-:free models
            stale_cat = dict(fresh_cat, utc=(now - timedelta(hours=7)).isoformat())
            cat_path.write_text(json.dumps(stale_cat), encoding="utf-8")

            def mock_fetch():
                nonlocal calls
                calls += 1
                return {
                    "data": [
                        {"id": "keep/m:free", "pricing": {"prompt": "0", "completion": "0"}},
                        {"id": "new/m:free", "pricing": {"prompt": "0", "completion": "0"}},
                        {"id": "openrouter/free", "pricing": {"prompt": "0", "completion": "0"}},
                        {"id": "google/lyria-4", "pricing": {"prompt": "0", "completion": "0"}},
                        {"id": "paid/m:free", "pricing": {"prompt": "0.001", "completion": "0"}},
                        {"id": "bad id spaces:free", "pricing": {"prompt": "0", "completion": "0"}},
                    ]
                }

            res = ut.refresh_openrouter_free_catalog(fp, now=now, max_age_hours=6.0, fetch_fn=mock_fetch)
            self.assertEqual(calls, 1)
            assert res is not None
            self.assertEqual(res["zero_price_candidates"], ["keep/m:free", "new/m:free", "openrouter/free"])
            self.assertIn("google/lyria-4", res["models"])
            self.assertNotIn("google/lyria-4", res["zero_price_candidates"])
            self.assertNotIn("bad id spaces:free", res["models"])
            self.assertEqual(res["prev_zero_price_candidates"], ["keep/m:free", "old/m:free"])
            self.assertEqual(res["rotation_diff"]["added"], ["new/m:free", "openrouter/free"])
            self.assertEqual(res["rotation_diff"]["removed"], ["old/m:free"])
            self.assertEqual(res["rotation_diff"]["changed_utc"], ut.iso_utc(now))

            disk = json.loads(cat_path.read_text(encoding="utf-8"))
            self.assertEqual(disk, res)
            self.assertEqual([p.name for p in fp.iterdir()], ["catalog-openrouter.json"])

            # Error on stale refresh returns existing catalog without raising
            def fail_fetch():
                raise RuntimeError("network down")

            res_err = ut.refresh_openrouter_free_catalog(fp, now=now + timedelta(hours=8), max_age_hours=6.0, fetch_fn=fail_fetch)
            self.assertEqual(res_err, res)

    def test_eval_jsonl_ingestion_and_openrouter_free_rotation(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            fp = tdp / "FreePool"
            fp.mkdir()
            (fp / "openrouter.dpapi").write_text("dummy", encoding="utf-8")
            (fp / "nvidia.dpapi").write_text("dummy", encoding="utf-8")
            now = datetime(2026, 12, 18, 22, 0, 0, tzinfo=timezone.utc)
            (fp / "catalog-openrouter.json").write_text(
                json.dumps({
                    "provider": "openrouter",
                    "utc": (now - timedelta(hours=3)).isoformat(),
                    "status": "public_catalog",
                    "models": ["a:free", "b:free", "c:free"],
                    "zero_price_candidates": ["a:free", "b:free", "c:free"],
                    "rotation_diff": {
                        "added": ["c:free"],
                        "removed": ["old:free"],
                        "changed_utc": (now - timedelta(hours=3)).isoformat(),
                    },
                }),
                encoding="utf-8",
            )
            gp = tdp / "eval-results.jsonl"
            gp_rows = [
                {"utc": (now - timedelta(minutes=60)).isoformat(), "provider": "openrouter", "requested": "a:free", "outcome": "token_limit", "correct": False, "ms": 3000, "input_tokens": 80, "output_tokens": 40},
                {"utc": (now - timedelta(minutes=50)).isoformat(), "provider": "openrouter", "requested": "a:free", "outcome": "answered", "correct": True, "ms": 1000, "input_tokens": 100, "output_tokens": 50},
                {"utc": (now - timedelta(minutes=40)).isoformat(), "provider": "openrouter", "requested": "a:free", "outcome": "answered", "correct": True, "ms": 2000, "input_tokens": 120, "output_tokens": 60},
                {"utc": (now - timedelta(minutes=30)).isoformat(), "provider": "openrouter", "requested": "b:free", "outcome": "skipped", "correct": False, "ms": 0, "input_tokens": 0, "output_tokens": 0},
                {"utc": (now - timedelta(minutes=20)).isoformat(), "provider": "nvidia", "requested": "nim/m", "outcome": "answered", "correct": True, "ms": 2500, "input_tokens": 50, "output_tokens": 25},
                {"utc": (now - timedelta(minutes=10)).isoformat(), "provider": "nvidia", "requested": "nim/m", "outcome": "HTTP_429", "correct": False, "ms": 300, "input_tokens": 0, "output_tokens": 0},
            ]
            gp.write_text("\n".join(json.dumps(r) for r in gp_rows), encoding="utf-8")

            entries = ut.read_freepool_endpoints(
                fp,
                history_db=None,
                openrouter_live={"limit": 0, "is_free_tier": False},
                now=now,
                eval_jsonl_file=gp,
            )
            or_e = next(e for e in entries if e["id"] == "openrouter")
            self.assertEqual(or_e["health"], "ready")
            self.assertEqual(or_e["used_today"], 3)
            self.assertEqual(or_e["quiz_runs"], 3)
            self.assertEqual(or_e["tokens_in"], 300)
            self.assertEqual(or_e["tokens_out"], 150)
            self.assertEqual(len(or_e["models"]), 1)
            am = or_e["models"][0]
            self.assertEqual(am["model"], "a:free")
            self.assertEqual(am["quiz_runs"], 3)
            self.assertEqual(am["quiz_score"], "2/2")
            self.assertEqual(am["quiz_outcome"], "answered")
            self.assertEqual(am["last_outcome"], "answered")
            self.assertEqual(am["p50_ms"], 2000)

            rot = or_e["free_rotation"]
            self.assertEqual(rot["current"], ["a:free", "b:free", "c:free"])
            self.assertEqual(rot["current_count"], 3)
            self.assertEqual(rot["tested_count"], 1)
            self.assertEqual(rot["untested"], ["b:free", "c:free"])
            self.assertEqual(rot["added"], ["c:free"])
            self.assertEqual(rot["removed"], ["old:free"])
            self.assertEqual(rot["catalog_age_h"], 3.0)
            self.assertEqual(
                or_e["next_action"],
                "Review 2 untested OpenRouter :free model(s) before routing",
            )

            nim_e = next(e for e in entries if e["id"] == "nvidia")
            self.assertEqual(nim_e["health"], "ready")
            self.assertIsNone(nim_e["free_rotation"])
            self.assertEqual(nim_e["valid_attempts"], 2)
            self.assertEqual(nim_e["congestion_errs"], 1)

            perf_rows = ut.build_model_performance(tdp / "no_history.sqlite3", fp, {}, eval_jsonl_file=gp)
            self.assertFalse(any(r["model"] == "b:free" for r in perf_rows))
            ap = next(r for r in perf_rows if r["provider"] == "openrouter" and r["model"] == "a:free")
            self.assertEqual(ap["tier"], "free")
            self.assertEqual(ap["quiz"]["runs"], 3)
            self.assertEqual(ap["quiz"]["answered"], 2)
            self.assertEqual(ap["quiz"]["token_limit"], 1)
            self.assertEqual(ap["quiz"]["errors"], 0)
            self.assertEqual(ap["quiz"]["correct"], 2)
            self.assertEqual(ap["quiz"]["possible"], 2)
            self.assertEqual(ap["p50_ms"], 2000)
            np = next(r for r in perf_rows if r["provider"] == "nvidia" and r["model"] == "nim/m")
            self.assertEqual(np["quiz"]["runs"], 2)
            self.assertEqual(np["quiz"]["answered"], 1)
            self.assertEqual(np["quiz"]["errors"], 1)
            self.assertEqual(np["server_errs"], 1)
            self.assertEqual(np["quiz"]["correct"], 1)
            self.assertEqual(np["quiz"]["possible"], 1)

    def test_openrouter_per_model_http400_does_not_degrade_account(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            fp = tdp / "FreePool"
            fp.mkdir()
            (fp / "openrouter.dpapi").write_text("dummy", encoding="utf-8")
            now = datetime(2026, 12, 18, 22, 0, 0, tzinfo=timezone.utc)
            (fp / "catalog-openrouter.json").write_text(
                json.dumps({"provider": "openrouter", "utc": now.isoformat(), "status": "public_catalog", "models": ["a:free", "toolonly:free"], "zero_price_candidates": ["a:free", "toolonly:free"]}),
                encoding="utf-8",
            )
            gp = tdp / "eval-results.jsonl"
            gp.write_text(
                "\n".join([
                    json.dumps({"utc": (now - timedelta(minutes=10)).isoformat(), "provider": "openrouter", "requested": "a:free", "outcome": "answered", "correct": True, "ms": 1000, "input_tokens": 10, "output_tokens": 10}),
                    json.dumps({"utc": (now - timedelta(minutes=5)).isoformat(), "provider": "openrouter", "requested": "toolonly:free", "outcome": "HTTP_400", "correct": False, "ms": 120, "input_tokens": 0, "output_tokens": 0}),
                ]),
                encoding="utf-8",
            )
            entries = ut.read_freepool_endpoints(fp, history_db=None, openrouter_live={"limit": 0, "is_free_tier": False}, now=now, eval_jsonl_file=gp)
            or_e = next(e for e in entries if e["id"] == "openrouter")
            self.assertEqual(or_e["health"], "ready")

    def test_openrouter_free_attributes_to_actual_model_and_marks_router_tested(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            fp = tdp / "FreePool"
            fp.mkdir()
            (fp / "openrouter.dpapi").write_text("dummy", encoding="utf-8")
            now = datetime(2026, 12, 18, 22, 0, 0, tzinfo=timezone.utc)
            (fp / "catalog-openrouter.json").write_text(
                json.dumps({
                    "provider": "openrouter",
                    "utc": now.isoformat(),
                    "status": "public_catalog",
                    "models": ["openrouter/free", "z-ai/glm-5.3:free"],
                    "zero_price_candidates": ["openrouter/free", "z-ai/glm-5.3:free"],
                }),
                encoding="utf-8",
            )
            gp = tdp / "eval-results.jsonl"
            gp.write_text(
                json.dumps({
                    "utc": (now - timedelta(minutes=10)).isoformat(),
                    "provider": "openrouter",
                    "requested": "openrouter/free",
                    "actual": "z-ai/glm-5.3:free",
                    "outcome": "answered",
                    "correct": True,
                    "ms": 1500,
                    "input_tokens": 100,
                    "output_tokens": 45,
                }),
                encoding="utf-8",
            )
            entries = ut.read_freepool_endpoints(
                fp,
                history_db=None,
                openrouter_live={"limit": 0, "is_free_tier": False},
                now=now,
                eval_jsonl_file=gp,
            )
            or_e = next(e for e in entries if e["id"] == "openrouter")
            self.assertEqual([m["model"] for m in or_e["models"]], ["z-ai/glm-5.3:free"])
            glm = or_e["models"][0]
            self.assertEqual(glm["quiz_runs"], 1)
            self.assertEqual(glm["quiz_score"], "1/1")
            self.assertEqual(glm["p50_ms"], 1500)
            self.assertAlmostEqual(glm["tok_per_s"], 30.0, places=1)
            rot = or_e["free_rotation"]
            self.assertEqual(rot["untested"], [])
            self.assertEqual(rot["tested_count"], 2)
            self.assertIsNone(or_e["next_action"])

            perf_rows = ut.build_model_performance(tdp / "no_history.sqlite3", fp, {}, eval_jsonl_file=gp)
            self.assertFalse(any(r["model"] == "openrouter/free" for r in perf_rows))
            gp_row = next(r for r in perf_rows if r["provider"] == "openrouter" and r["model"] == "z-ai/glm-5.3:free")
            self.assertEqual(gp_row["quiz"]["runs"], 1)
            self.assertEqual(gp_row["quiz"]["answered"], 1)
            self.assertEqual(gp_row["quiz"]["correct"], 1)
            self.assertEqual(gp_row["quiz"]["possible"], 1)
            self.assertEqual(gp_row["p50_ms"], 1500)
            self.assertAlmostEqual(gp_row["tok_per_s"], 30.0, places=1)

    def test_openrouter_rolling_alias_excluded_from_untested_and_next_action(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            fp = tdp / "FreePool"
            fp.mkdir()
            (fp / "openrouter.dpapi").write_text("dummy", encoding="utf-8")
            now = datetime(2026, 12, 18, 22, 0, 0, tzinfo=timezone.utc)
            (fp / "catalog-openrouter.json").write_text(
                json.dumps({
                    "provider": "openrouter",
                    "utc": now.isoformat(),
                    "status": "public_catalog",
                    "models": ["recursive/flint-v1.1:free", "~recursive/flint-latest:free"],
                    "zero_price_candidates": ["recursive/flint-v1.1:free", "~recursive/flint-latest:free"],
                }),
                encoding="utf-8",
            )
            gp = tdp / "eval-results.jsonl"
            gp.write_text(
                json.dumps({
                    "utc": (now - timedelta(minutes=5)).isoformat(),
                    "provider": "openrouter",
                    "requested": "recursive/flint-v1.1:free",
                    "actual": "recursive/flint-v1.1:free",
                    "outcome": "answered",
                    "correct": True,
                    "ms": 1200,
                    "input_tokens": 80,
                    "output_tokens": 30,
                }),
                encoding="utf-8",
            )
            entries = ut.read_freepool_endpoints(
                fp,
                history_db=None,
                openrouter_live={"limit": 0, "is_free_tier": False},
                now=now,
                eval_jsonl_file=gp,
            )
            or_e = next(e for e in entries if e["id"] == "openrouter")
            rot = or_e["free_rotation"]
            self.assertEqual(rot["untested"], [])
            self.assertEqual(rot["aliases_skipped"], ["~recursive/flint-latest:free"])
            self.assertEqual(rot["tested_count"], 1)
            self.assertIsNone(or_e["next_action"])

    def test_cloudflare_external_account_id_catalog_only_and_masked_url(self):
        fake_acct = "0123456789abcdef0123456789abcdef"
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "FreePool"
            fp.mkdir()
            (fp / "cloudflare.dpapi").write_text("dummy", encoding="utf-8")
            (fp / "cloudflare-account-id.txt").write_text(fake_acct + "\n", encoding="utf-8")
            (fp / "catalog-cloudflare.json").write_text(
                json.dumps({
                    "provider": "cloudflare",
                    "status": "catalog",
                    "models": ["@cf/openai/gpt-oss-120b", "@cf/meta/llama-3.1-8b-instruct"],
                    "zero_price_candidates": [],
                }),
                encoding="utf-8",
            )
            entries = ut.read_freepool_endpoints(fp, history_db=None)
            cf = next(e for e in entries if e["id"] == "cloudflare")
            self.assertEqual(cf["health"], "catalog_only")
            self.assertTrue(cf["auth_verified"])
            self.assertEqual(cf["est_usage_left"], "10k neurons/d (2m catalog; 0 today)")
            self.assertEqual(cf["next_action"], "Run approved synthetic probe on Cloudflare Workers AI")
            self.assertIn("{account_id}", cf["url"])
            self.assertNotIn(fake_acct, cf["url"])
            self.assertNotIn(fake_acct, json.dumps(cf))

    def test_keyless_providers_never_no_key_with_catalog_or_answers(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            fp = tdp / "FreePool"
            fp.mkdir()
            now = datetime(2026, 12, 18, 22, 0, 0, tzinfo=timezone.utc)
            # No .dpapi files created for any keyless provider!
            (fp / "catalog-kilo.json").write_text(
                json.dumps({
                    "provider": "kilo",
                    "status": "public_catalog",
                    "models": ["kilo-auto/free", "stealth/glyph-cluster"],
                    "zero_price_candidates": ["kilo-auto/free", "stealth/glyph-cluster"],
                }),
                encoding="utf-8",
            )
            (fp / "catalog-ovh.json").write_text(
                json.dumps({
                    "provider": "ovh",
                    "status": "public_catalog",
                    "models": ["gpt-oss-120b"],
                    "zero_price_candidates": [],
                }),
                encoding="utf-8",
            )
            # blockrun: answered via eval_jsonl, then hit transient HTTP_429 -> stays ready
            gp = tdp / "eval-results.jsonl"
            gp.write_text(
                "\n".join([
                    json.dumps({"utc": (now - timedelta(minutes=20)).isoformat(), "provider": "blockrun", "requested": "poolside/laguna-xs-2.1", "outcome": "answered", "correct": True, "ms": 1200, "input_tokens": 40, "output_tokens": 20}),
                    json.dumps({"utc": (now - timedelta(minutes=10)).isoformat(), "provider": "blockrun", "requested": "poolside/laguna-xs-2.1", "outcome": "HTTP_429", "correct": False, "ms": 200, "input_tokens": 0, "output_tokens": 0}),
                ]),
                encoding="utf-8",
            )
            # kilo: passed via performance.jsonl
            (fp / "performance.jsonl").write_text(
                json.dumps({"utc": (now - timedelta(minutes=15)).isoformat(), "provider": "kilo", "model": "kilo-auto/free", "outcome": "pass", "elapsed_ms": 800, "input_tokens": 12, "output_tokens": 5}) + "\n",
                encoding="utf-8",
            )
            # vlmrun: no catalog, no runs -> untested (never no_key)

            entries = ut.read_freepool_endpoints(fp, history_db=None, now=now, eval_jsonl_file=gp)
            by_id = {e["id"]: e for e in entries}
            for pid in ("kilo", "ovh", "blockrun", "vlmrun"):
                e = by_id[pid]
                self.assertNotEqual(e["health"], "no_key")
                self.assertTrue(e["keyless"])
                self.assertFalse(e["key_saved"])
                self.assertTrue(e["has_key"])
                self.assertEqual(e["auth_mode"], "keyless")
                self.assertIn("keyless (", e["est_usage_left"])

            self.assertEqual(by_id["kilo"]["health"], "ready")
            self.assertTrue(by_id["kilo"]["auth_verified"])
            self.assertNotIn("CONG:", by_id["kilo"]["est_usage_left"])

            self.assertEqual(by_id["ovh"]["health"], "catalog_only")
            self.assertTrue(by_id["ovh"]["auth_verified"])

            self.assertEqual(by_id["blockrun"]["health"], "ready")
            self.assertTrue(by_id["blockrun"]["auth_verified"])
            self.assertIn("CONG:", by_id["blockrun"]["est_usage_left"])

            self.assertEqual(by_id["vlmrun"]["health"], "untested")
            self.assertFalse(by_id["vlmrun"]["auth_verified"])

    def test_cohere_monthly_calls_aihubmix_free_lane_and_freeinference_no_key(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            fp = tdp / "FreePool"
            fp.mkdir()
            now = datetime(2026, 12, 18, 22, 0, 0, tzinfo=timezone.utc)
            (fp / "cohere.dpapi").write_text("dummy", encoding="utf-8")
            (fp / "aihubmix.dpapi").write_text("dummy", encoding="utf-8")
            # freeinference has NO .dpapi saved

            (fp / "catalog-aihubmix.json").write_text(
                json.dumps({
                    "provider": "aihubmix",
                    "status": "catalog",
                    "models": ["coding-glm-5.4-free", "some-paid-model"],
                    "zero_price_candidates": ["coding-glm-5.4-free"],
                }),
                encoding="utf-8",
            )
            # 2 non-skipped cohere events in current UTC month (1 ping + 1 eval_jsonl),
            # plus 1 previous-month event and 1 skipped event that must NOT count.
            (fp / "performance.jsonl").write_text(
                "\n".join([
                    json.dumps({"utc": "2026-11-30T23:59:59+00:00", "provider": "cohere", "model": "north-mini-code-1.0", "outcome": "pass", "elapsed_ms": 500, "input_tokens": 10, "output_tokens": 5}),
                    json.dumps({"utc": (now - timedelta(days=5)).isoformat(), "provider": "cohere", "model": "north-mini-code-1.0", "outcome": "pass", "elapsed_ms": 600, "input_tokens": 10, "output_tokens": 5}),
                    json.dumps({"utc": (now - timedelta(hours=1)).isoformat(), "provider": "cohere", "model": "north-mini-code-1.0", "outcome": "skipped", "elapsed_ms": 0, "input_tokens": 0, "output_tokens": 0}),
                ]) + "\n",
                encoding="utf-8",
            )
            gp = tdp / "eval-results.jsonl"
            gp.write_text(
                json.dumps({"utc": (now - timedelta(minutes=30)).isoformat(), "provider": "cohere", "requested": "north-mini-code-1.0", "outcome": "answered", "correct": True, "ms": 700, "input_tokens": 20, "output_tokens": 10}) + "\n",
                encoding="utf-8",
            )

            entries = ut.read_freepool_endpoints(fp, history_db=None, now=now, eval_jsonl_file=gp)
            by_id = {e["id"]: e for e in entries}

            co = by_id["cohere"]
            self.assertEqual(co["meter_kind"], "monthly_calls")
            self.assertEqual(co["health"], "ready")
            self.assertEqual(co["used_month"], 2)
            self.assertEqual(co["est_usage_left"], "~998/mo (2 this mo, 20 RPM)")

            ah = by_id["aihubmix"]
            self.assertEqual(ah["meter_kind"], "concurrency_rpm")
            self.assertEqual(ah["health"], "catalog_only")
            self.assertIn("free lane", ah["est_usage_left"])
            self.assertNotIn("free flash tier", ah["est_usage_left"].lower())
            self.assertNotIn("glm-4.7-flash", str(ah["next_action"]).lower())
            self.assertEqual(ah["next_action"], "Run approved synthetic probe on AIHubMix (-free)")

            fi = by_id["freeinference"]
            self.assertEqual(fi["health"], "no_key")
            self.assertIn("no key saved", fi["est_usage_left"])
            self.assertEqual(fi["next_action"], "Run .\\FreePool.ps1 setup freeinference")

        with tempfile.TemporaryDirectory() as td:
            fp_empty = Path(td) / "FreePool"
            fp_empty.mkdir()
            entries_empty = ut.read_freepool_endpoints(fp_empty, history_db=None)
            co_nk = next(e for e in entries_empty if e["id"] == "cohere")
            self.assertEqual(co_nk["health"], "no_key")
            self.assertEqual(co_nk["est_usage_left"], "1,000 calls/mo (no key saved)")
            self.assertEqual(co_nk["next_action"], "Run .\\FreePool.ps1 setup cohere")

    def test_openrouter_failed_or_empty_catalog_skips_ttl_and_preserves_valid(self):
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "FreePool"
            fp.mkdir()
            cat_path = fp / "catalog-openrouter.json"
            now = datetime(2026, 12, 18, 22, 0, 0, tzinfo=timezone.utc)

            # Failed fresh catalog (HTTP_429, empty models) must NOT satisfy 6h TTL
            failed_cat = {
                "provider": "openrouter",
                "utc": (now - timedelta(minutes=10)).isoformat(),
                "status": "HTTP_429",
                "elapsed_ms": 50,
                "models": [],
                "zero_price_candidates": [],
            }
            cat_path.write_text(json.dumps(failed_cat), encoding="utf-8")
            calls = 0

            def good_fetch():
                nonlocal calls
                calls += 1
                return {"data": [{"id": "a/m:free", "pricing": {"prompt": "0", "completion": "0"}}]}

            res = ut.refresh_openrouter_free_catalog(fp, now=now, max_age_hours=6.0, fetch_fn=good_fetch)
            self.assertEqual(calls, 1)
            assert res is not None
            self.assertEqual(res["status"], "public_catalog")
            self.assertEqual(res["models"], ["a/m:free"])
            self.assertNotIn("rotation_diff", res)

            # Empty data=[] response on stale refresh must NOT clobber valid catalog
            stale_valid = dict(res, utc=(now - timedelta(hours=7)).isoformat())
            cat_path.write_text(json.dumps(stale_valid), encoding="utf-8")

            res_empty = ut.refresh_openrouter_free_catalog(fp, now=now, max_age_hours=6.0, fetch_fn=lambda: {"data": []})
            self.assertEqual(res_empty, stale_valid)
            self.assertEqual(json.loads(cat_path.read_text(encoding="utf-8")), stale_valid)

    def test_clean_checkout_no_key_messaging_and_openrouter_next_action(self):
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "FreePool"
            fp.mkdir()
            now = datetime(2026, 12, 18, 22, 0, 0, tzinfo=timezone.utc)
            (fp / "catalog-openrouter.json").write_text(
                json.dumps({
                    "provider": "openrouter",
                    "utc": now.isoformat(),
                    "status": "public_catalog",
                    "models": ["a/m:free"],
                    "zero_price_candidates": ["a/m:free"],
                }),
                encoding="utf-8",
            )
            entries = ut.read_freepool_endpoints(fp, history_db=None, now=now)
            by_id = {e["id"]: e for e in entries}

            or_e = by_id["openrouter"]
            self.assertEqual(or_e["health"], "no_key")
            self.assertEqual(or_e["next_action"], "Run .\\FreePool.ps1 setup openrouter")
            self.assertNotIn(".\\FreePool.ps1 qualify openrouter", or_e["next_action"])

            for pid in ("cloudflare", "zai", "modelscope", "longcat", "nvidia"):
                e = by_id[pid]
                self.assertEqual(e["health"], "no_key")
                self.assertEqual(e["next_action"], f"Run .\\FreePool.ps1 setup {pid}")
                self.assertIn("no key saved", e["est_usage_left"].lower())
                self.assertNotIn("(key saved", e["est_usage_left"].lower())
                self.assertNotIn("HTTP 429", e["est_usage_left"])
                self.assertNotIn("HTTP 403", e["est_usage_left"])

    def test_skipped_perf_rows_ignored_and_eval_jsonl_404_excluded_from_latency(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            fp = tdp / "FreePool"
            fp.mkdir()
            now = datetime(2026, 12, 18, 22, 0, 0, tzinfo=timezone.utc)
            (fp / "groq.dpapi").write_text("dummy", encoding="utf-8")
            (fp / "performance.jsonl").write_text(
                json.dumps({"utc": now.isoformat(), "provider": "groq", "model": "m", "outcome": "skipped", "elapsed_ms": 0, "input_tokens": 0, "output_tokens": 0}) + "\n",
                encoding="utf-8",
            )
            gp = tdp / "eval-results.jsonl"
            gp.write_text(
                "\n".join([
                    json.dumps({"utc": (now - timedelta(minutes=5)).isoformat(), "provider": "nvidia", "requested": "bad/id", "outcome": "HTTP_404", "correct": False, "ms": 120, "input_tokens": 0, "output_tokens": 0}),
                    json.dumps({"utc": (now - timedelta(minutes=2)).isoformat(), "provider": "nvidia", "requested": "good/id", "outcome": "answered", "correct": True, "ms": 1500, "input_tokens": 20, "output_tokens": 20}),
                ]) + "\n",
                encoding="utf-8",
            )
            (fp / "nvidia.dpapi").write_text("dummy", encoding="utf-8")

            entries = ut.read_freepool_endpoints(fp, history_db=None, now=now, eval_jsonl_file=gp)
            by_id = {e["id"]: e for e in entries}

            groq = by_id["groq"]
            self.assertEqual(groq["health"], "untested")
            self.assertEqual(groq["ping_runs"], 0)
            self.assertEqual(groq["valid_attempts"], 0)

            nim = by_id["nvidia"]
            self.assertEqual(nim["valid_attempts"], 1)
            self.assertEqual(nim["p50_ms"], 1500)

    def test_build_model_performance_excludes_removed_payg_providers(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            hdb = tdp / "history.sqlite3"
            con = sqlite3.connect(str(hdb))
            con.executescript(
                """
                CREATE TABLE events(
                    uid TEXT PRIMARY KEY, kind TEXT, utc TEXT, provider TEXT, requested TEXT, actual TEXT,
                    task TEXT, outcome TEXT, role TEXT, verification TEXT, correction TEXT, difficulty INTEGER,
                    correct INTEGER, possible INTEGER, elapsed_ms INTEGER, input_tokens INTEGER,
                    output_tokens INTEGER, total_tokens INTEGER, load_ms INTEGER, turns INTEGER
                );
                CREATE TABLE assignments(id TEXT PRIMARY KEY, opened_utc TEXT, returned_utc TEXT, spec TEXT, baseline TEXT, result TEXT, final_meter TEXT, decision TEXT, event_uid TEXT);
                INSERT INTO events VALUES
                    ('p1','ping','2026-12-18T10:00:00Z','mistral','mistral-small',NULL,'t1','HTTP_502',NULL,NULL,NULL,NULL,NULL,NULL,500,0,0,0,NULL,NULL),
                    ('p2','ping','2026-12-18T10:01:00Z','groq','llama-3',NULL,'t2','HTTP_504',NULL,NULL,NULL,NULL,NULL,NULL,600,0,0,0,NULL,NULL);
                INSERT INTO assignments VALUES
                    ('a1','2026-12-18T10:00:00Z',NULL,'{"provider":"siliconflow","requested":"qwen"}',NULL,NULL,NULL,'{"verdict":"blocked"}',NULL);
                """
            )
            con.commit()
            con.close()

            gp = tdp / "eval-results.jsonl"
            gp.write_text(
                json.dumps({"utc": "2026-12-18T10:02:00Z", "provider": "sambanova", "requested": "m", "outcome": "answered", "correct": True, "ms": 400, "input_tokens": 10, "output_tokens": 10}) + "\n",
                encoding="utf-8",
            )
            rows = ut.build_model_performance(hdb, tdp, {}, eval_jsonl_file=gp)
            provs = {r["provider"] for r in rows}
            self.assertEqual(provs, {"groq"})
            self.assertEqual(rows[0]["server_errs"], 1)


if __name__ == "__main__":
    unittest.main()
