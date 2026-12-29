import http.client
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from datetime import timedelta
from unittest.mock import patch, call

from provider_router import daemon, dpapi, history
from provider_router.timeutil import iso_utc, utc_now


class Offline(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / 'usage-watch.sqlite3'

    @unittest.skipUnless(os.name == 'nt', 'Windows DPAPI')
    def test_powershell_interop_and_parser(self):
        key = self.root / 'test.dpapi'
        dpapi.seal_ps_dpapi(key, 'fixture-λ')
        self.assertEqual(dpapi.unprotect_ps_dpapi(key), 'fixture-λ')
        script = self.root / 'verify.ps1'
        script.write_text(r"""$ErrorActionPreference = 'Stop'
foreach ($name in 'Daemon.ps1','Stack.ps1') {
    $errs = $null
    $null = [System.Management.Automation.Language.Parser]::ParseFile((Resolve-Path $name).Path,[ref]$null,[ref]$errs)
    if ($errs) { throw $errs[0] }
}
$p = Join-Path $PSScriptRoot 'test.dpapi'
$s = Get-Content -LiteralPath $p | ConvertTo-SecureString
if ([Net.NetworkCredential]::new('', $s).Password -cne ('fixture-' + [char]955)) { throw 'interop' }
$s | ConvertFrom-SecureString | Set-Content -LiteralPath $p -Encoding Unicode
""", encoding='ascii')
        subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                        '-File', script], check=True, cwd=Path(__file__).parent)
        self.assertEqual(dpapi.unprotect_ps_dpapi(key), 'fixture-λ')

    def test_history(self):
        now = utc_now()
        self.assertFalse(history.query_quota_history(self.db)['series'])
        con = sqlite3.connect(self.db)
        con.execute('CREATE TABLE poll_snapshots(ts_utc,pool,window,remaining_pct,reset_utc)')
        con.executemany("INSERT INTO poll_snapshots VALUES (?, 'p','5h',?,NULL)",
                        [(iso_utc(now - timedelta(minutes=i)), 0 if i == 47 else i + 1) for i in range(-1, 102)])
        con.commit()
        con.close()
        data = history.query_quota_history(self.db, hours=999, max_points=2, now=now)
        vals = [p['remaining_pct'] for p in data['series']['p|5h']]
        self.assertEqual((data['hours'], len(vals), vals[0], min(vals), vals[-1]), (168, 10, 102, 0, 1))

    def test_pace(self):
        now = utc_now()
        for pct, status in [(75, 'under'), (50, 'on_pace'), (40, 'over'), (25, 'critical'), (8, 'critical')]:
            b = dict(window='5h', effective_pct=pct, reset_utc=iso_utc(now + timedelta(seconds=9000)))
            pool = dict(pool='p', buckets=[b])
            result = history.compute_pace_metrics([pool], now)['p|5h']
            self.assertEqual((result['pace_status'], result['pace_ratio']), (status, (100-pct)/50))
            b['stale'] = True
            self.assertFalse(history.compute_pace_metrics([pool], now))

        for raw, eff, used, ratio, status in [(97.9, 35.4, 2.1, .04, 'under'), (95, 8, 5, .1, 'critical')]:
            with self.subTest(remaining_pct=raw, effective_pct=eff):
                b = dict(window='5h', remaining_pct=raw, effective_pct=eff,
                         reset_utc=iso_utc(now + timedelta(seconds=9000)))
                result = history.compute_pace_metrics([dict(pool='p', buckets=[b])], now)['p|5h']
                self.assertAlmostEqual(result['quota_used_pct'], used)
                self.assertEqual((result['pace_ratio'], result['pace_status']), (ratio, status))

    def test_gateway(self):
        raw = {'metrics': {'a': {'': dict(other_errors=8), 'm': dict(success=2, input_tokens=60,
                                                       provider_rate_limited_429=1, other_errors=1)}}}
        d = history.compute_gateway_deltas({'totals': {}}, raw, 30)
        self.assertEqual((d['inference_totals']['success'], d['control_errors']), (2, 8))
        self.assertEqual((d['req_per_min'], d['tok_per_s'], d['rate_limit_429_per_min'], d['err_per_min']),
                         (24, 2, 2, 18))
        self.assertEqual(history.compute_gateway_deltas(raw, {'totals': {}}, 2)['req_per_min'], 0)

    def test_boundaries(self):
        with self.assertRaises(ValueError):
            daemon.TelemetryDaemon(self.root, host='0.0.0.0', port=0)
        with self.assertRaises(ValueError):
            dpapi.swap_action('http://127.0.0.1', self.root, 'unload', '../x')
        for fn in (dpapi.poll_bifrost_live, dpapi.poll_swap_live):
            with self.assertRaises(ValueError):
                fn('http://***@attacker.invalid', self.root)


class Server(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.release = threading.Event()
        self.started = threading.Event()
        self.enterContext(patch.dict(os.environ, PROVIDER_ROUTER_DAEMON_TOKEN='fixture'))
        for name in ('poll_swap_live', 'poll_bifrost_live', 'read_teammates_db'):
            self.enterContext(patch.object(daemon, name, return_value={}))
        self.enterContext(patch.object(daemon, 'read_herdr_state', return_value=({}, {})))
        self.collect = self.enterContext(patch.object(daemon, 'collect_snapshot', side_effect=self.snapshot))
        self.swap = self.enterContext(patch.object(daemon, 'swap_action', return_value={'ok': True}))
        self.server = daemon.TelemetryDaemon(self.root, port=0, fast_interval=60)
        self.server.start()
        self.addCleanup(self.server.stop)
        self.addCleanup(self.release.set)
        self.assertTrue(self.started.wait(2))

    def snapshot(self, **kw):
        if not kw['no_network']:
            self.started.set()
            self.release.wait(5)
            return dict(cached=False, paid=[], gateway={'configured_routes': {'count': 2}},
                        local=[dict(id='local-llama-swap', configured_models=['tiny'])])
        return dict(cached=kw['no_network'], paid=[], local=[])

    def request(self, path, body=None, token='fixture', status=200, **extra_headers):
        c = http.client.HTTPConnection('127.0.0.1', self.server.port, timeout=3)
        self.addCleanup(c.close)
        headers = {'Authorization': 'Bearer ' + token} if token else {}
        headers.update(extra_headers)
        c.request('POST' if '/action/' in path else 'GET', path, json.dumps(body) if body else None, headers)
        r = c.getresponse()
        self.addCleanup(r.close)
        self.assertEqual(r.status, status)
        return r if path.endswith('events') else json.load(r)

    def test_csrf(self):
        for headers in ({'Host': 'outside.invalid'}, {'Origin': 'https://outside.invalid'}):
            self.request('/api/snapshot', status=403, **headers)
            self.request('/api/action/refresh', status=403, **headers)

    def test_nonfinite_history(self):
        for hours in ('nan', 'Inf', '-Infinity', '1e999'):
            with self.subTest(hours=hours):
                self.request('/api/history?hours=' + hours, status=400)

    def test_overlapping_polls(self):
        state = self.server.state
        cached = state.snapshot()
        self.assertEqual(cached['llama_swap'], {})
        self.assertIsNone(cached['bifrost'])
        # The startup poll has already sampled, but is blocked in collect_snapshot.
        state.poll(False)
        fast = state.snapshot()
        self.release.set()
        deadline = time.monotonic() + 2
        while state.health()['poll_in_flight'] and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertIsNotNone(state.health()['last_full_utc'])
        full = state.snapshot()
        self.assertFalse(full['cached'])
        self.assertEqual(full['bifrost'], dict(fast['bifrost'], configured_routes={'count': 2}))
        self.assertEqual(full['llama_swap'], dict(fast['llama_swap'], configured_models=['tiny']))
        self.assertIs(full['gateway_deltas'], fast['gateway_deltas'])
        self.assertIsNone(fast['bifrost']['configured_routes'])
        self.assertFalse(fast['llama_swap']['configured_models'])

    def test_lease_contention(self):
        with self.assertRaises(OSError):
            daemon._lease(self.server.base).close()
        self.release.set()
        self.server.stop()
        with daemon._lease(self.server.base) as lease:
            self.assertFalse(lease.closed)

    def test_stream(self):
        self.assertTrue(self.request('/health')['poll_in_flight'])
        start = time.perf_counter()
        self.assertTrue(self.request('/api/snapshot')['cached'])
        self.assertLess(time.perf_counter() - start, .05)
        self.assertEqual(self.request('/api/history?hours=2')['hours'], 2)
        stream = self.request('/api/events')
        self.assertEqual(stream.readline(), b'event: snapshot\n')
        self.assertTrue(json.loads(stream.readline()[6:])['cached'])
        stream.readline()
        self.release.set()
        self.assertEqual(stream.readline(), b'event: full\n')
        data = json.loads(stream.readline()[6:])
        self.assertFalse(data['cached'])
        self.assertTrue({'daemon', 'pace', 'gateway_deltas'} <= data.keys())
        self.assertTrue(self.collect.call_args.kwargs['write_latest_snapshot'])
        self.assertFalse(self.request('/api/snapshot')['cached'])
        self.request('/api/action/unload-model')
        self.assertEqual(stream.readline(), b'\n')
        self.assertEqual(stream.readline(), b'event: fast\n')
        self.server.stop()
        self.assertFalse((self.root / 'daemon/daemon.pid').exists())

    def test_actions(self):
        def post(name, *args, **kw):
            return self.request('/api/action/' + name, *args, **kw)
        for token in ('', 'wrong'):
            post('refresh', token=token, status=401)
        post('unknown', status=404)
        post('gaming-lock', {'enable': 1}, status=400)
        self.assertTrue(post('refresh')['queued'])
        for enabled in (True, False):
            self.assertIs(post('gaming-lock', {'enable': enabled})['enabled'], enabled)
        self.assertTrue(post('unload-model', {'model': 'tiny'})['ok'])
        url = 'http://127.0.0.1:8090'
        self.assertEqual(self.swap.call_args_list, [call(url, self.root, a) for a in ('pause','unload','resume')]
                         + [call(url, self.root, 'unload', 'tiny')])
        con = sqlite3.connect(self.root / 'usage-watch.sqlite3')
        self.addCleanup(con.close)
        con.execute('CREATE TABLE provider_cooldowns(provider)')
        con.execute("INSERT INTO provider_cooldowns VALUES ('agy')")
        con.commit()
        post('clear-cooldown', {'provider': 'bad'}, status=400)
        self.assertTrue(post('clear-cooldown', {'provider': 'agy'})['ok'])
        self.assertFalse(con.execute('SELECT * FROM provider_cooldowns').fetchall())