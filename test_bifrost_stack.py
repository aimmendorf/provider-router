"""Offline contract tests. No installed gateway, provider credentials or downloads."""
from contextlib import redirect_stdout, redirect_stderr
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import bifrost_bootstrap as bf

ROOT = Path(__file__).resolve().parent
EXAMPLE = ROOT / 'configs/bifrost.example.json'
SCRIPT = ROOT / 'Bifrost.ps1'


class StackTests(unittest.TestCase):
    def setUp(self):
        self.spec = json.loads(EXAMPLE.read_bytes())
        self.providers = self.spec['providers']
        self.local = self.providers['local-llama-swap']

    def test_origins(self):
        bf.validate_spec(self.spec)
        for url in ('https://api.groq.com/openai', 'http://127.0.0.1:8090', 'https://openrouter.ai/api'):
            self.assertEqual(bf.normalize_bare_origin(url + '/'), url)
        for url in ('', 'host', 'https://', 'http://external', 'http://127.0.0.1.evil',
                    'https://x/api/v1/', 'https://x/v1', 'https://x/v1beta/openai',
                    'https://user@host', 'https://x/?q=1', 'https://x:99999'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                bf.normalize_bare_origin(url)

    def test_alias_validation(self):
        aliases = self.spec['routing_aliases']
        self.assertEqual(set(aliases), {'free-fast', 'free-structured', 'free-balanced'})
        rule = aliases['free-fast']
        for name in ('fast', 'free-a/b', 'free-A'):
            with patch.dict(aliases, {name: rule}), self.assertRaises(ValueError):
                bf.validate_spec(self.spec)
        for change in (dict(primary='local-llama-swap/m'), dict(fallbacks=['local-llama-swap/m']),
                       dict(virtual_key='local-only'), dict(primary='groq-free/unknown'),
                       dict(fallbacks=[rule['primary']]), dict(priority=True), dict(priority=1001),
                       dict(description='x'*201), dict(fallbacks=None), dict(enabled=False)):
            with self.subTest(change=change), patch.dict(rule, change), self.assertRaises(ValueError):
                bf.validate_spec(self.spec)
        with patch.dict(rule, fallbacks=[]):
            bf.validate_spec(self.spec)
        del self.spec['routing_aliases']
        bf.validate_spec(self.spec)

    def test_tier_isolation(self):
        for key, bad in [('local-only', 'groq-free'), ('free-cloud', 'local-llama-swap')]:
            providers = self.spec['virtual_keys'][key]['allowed_providers']
            providers.append(bad)
            with self.assertRaises(ValueError):
                bf.validate_spec(self.spec)
            providers.pop()
        self.local['network_config']['base_url'] = 'https://external'
        with self.assertRaises(ValueError):
            bf.validate_spec(self.spec)

    def test_reject_unsafe_fields(self):
        for obj, changes in [(self.spec['gateway'], {'disable_content_logging': False}),
                             (self.providers['groq-free'], {'allowed_models': ['*']}),
                             (self.local, {'api_key': 'fixture'}),
                             (self.local, {'api_key_env': 'BIFROST_SETUP_TOKEN'}),
                             (self.spec['virtual_keys']['free-cloud'], {'request_max_limit': 0}),
                             (self.spec['virtual_keys']['local-only'], {'fallbacks': ['groq-free']})]:
            with patch.dict(obj, changes), self.assertRaises(ValueError):
                bf.validate_spec(self.spec)

    def test_path_overrides(self):
        field = 'request_path_overrides'
        self.local[field] = {'responses': '/api/responses', 'responses_stream': '/v2/responses',
                             'list_models': '/models'}
        bf.validate_spec(self.spec)
        for bad in ({}, [], {'unknown': '/ok'}, *({'chat_completion': v} for v in
                    ('../x', '/a/../x', '/a//b', '//host', 'http://host', '/a?q', '/a#b', '', 1))):
            with self.subTest(paths=bad), patch.dict(self.local, {field: bad}), self.assertRaises(ValueError):
                bf.validate_spec(self.spec)

    def test_keyless_spec(self):
        ovh = self.providers['ovh-free']
        self.local.pop('api_key_env')
        self.local['is_key_less'] = True
        with self.assertRaises(ValueError):
            bf.validate_spec(self.spec)
        self.local.update(is_key_less=False, api_key_env='MAIN_SWAP_KEY')
        bf.validate_spec(self.spec)
        for provider, changes in [(self.local, dict(freepool_id='local')), (ovh, dict(freepool_id='bad/id')),
                                  (ovh, dict(freepool_id=1)), (ovh, dict(is_key_less=1)),
                                  (ovh, dict(is_key_less=False)), (ovh, dict(api_key_env='KEY')),
                                  (ovh, dict(api_key_source={'freepool_dpapi': 'ovh'}))]:
            with self.subTest(changes=changes), patch.dict(provider, changes), self.assertRaises(ValueError):
                bf.validate_spec(self.spec)

    def test_render(self):
        url = 'http://127.0.0.1:9123'
        config = bf.render_bifrost_config(self.spec, url)
        self.assertEqual(config['client'], dict(
            disable_content_logging=True, enable_logging=True, enforce_governance_header=True,
            allowed_origins=['http://127.0.0.1:8080', 'http://localhost:8080']))
        self.assertEqual(config['framework']['pricing'], dict(pricing_url=url + '/pricing.json',
            model_parameters_url=url + '/params.json', mcp_library_sync_interval=0, live_models_sync_interval=0))
        self.assertNotIn('MAIN_SWAP_KEY', json.dumps(config))

    def test_protocol_and_identity(self):
        self.assertEqual(bf.protocol(self.local, '/anthropic/v1/messages')['anthropic-version'], '2023-06-01')
        self.assertEqual(bf.protocol(self.local, '/v1/responses'), {})
        self.assertEqual(bf.protocol({}, '/v1/chat/completions'), {})
        with self.assertRaises(ValueError):
            bf.protocol(self.local, '/v1/messages')
        with self.assertRaises(ValueError):
            bf.protocol({}, '/v1/responses')
        self.assertTrue(bf.verify_served_model('demo', {'model': 'served-v2'})['substituted'])
        self.assertIsNone(bf.verify_served_model('demo', {})['substituted'])

    @unittest.skipUnless(shutil.which('powershell.exe'), 'Windows PowerShell')
    def test_metrics_empty_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copy(SCRIPT, tmp)
            raw = '{"groq-free": {"": {"key_up": 1}, "test": {"success": 2}}}'
            (Path(tmp) / 'bifrost_bootstrap.py').write_text(f'print({raw!r})')
            cmd = ['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-Command']
            call = "& './Bifrost.ps1' -Action metrics -DataDir . -Python $env:TEST_PYTHON"
            for suffix in (' -Json', ' | ConvertTo-Json -Depth 8'):
                with self.subTest(suffix=suffix):
                    out = subprocess.check_output(cmd + [call + suffix], cwd=tmp, text=True, timeout=15,
                        env=dict(os.environ, TEST_PYTHON=sys.executable, BIFROST_SETUP_TOKEN='fixture'))
                    if suffix == ' -Json':
                        self.assertEqual(out.strip(), raw)
                    else:
                        self.assertEqual(json.loads(out), json.loads(raw.replace('"":', '"_unlabeled":')))

    def test_metrics(self):
        metrics = bf.parse_prometheus_metrics(r'''# TYPE bifrost_success_requests_total counter
bifrost_success_requests_total{provider="p",model="x\"y",selected_key_id="hidden",fallback_index="0"} 2
bifrost_success_requests_total{provider="p",model="x\"y",fallback_index="1"} 1
bifrost_input_tokens_total{provider="p",model="x\"y"} 21
bifrost_output_tokens_total{provider="p",model="x\"y"} 12
bifrost_error_requests_total{provider="p",model="x\"y",error_type="provider_rate_limited",status_code="429"} 2
bifrost_error_requests_total{provider="p",model="x\"y",error_type="policy_rate_limited",status_code="429"} 1
bifrost_error_requests_total{provider="p",model="x\"y",status_code="503"} 4
bifrost_upstream_latency_seconds_sum{provider="p",model="x\"y",is_success="true"} 1.5e-1
bifrost_upstream_latency_seconds_count{provider="p",model="x\"y",is_success="true"} 3
bifrost_provider_key_up{provider="p",key_name="k"} 1
bifrost_provider_key_up{provider="p",key_name="other"} 0''')
        self.assertEqual(metrics, {'p': {'x"y': dict(success=3, input_tokens=21, output_tokens=12,
            provider_rate_limited_429=2, policy_rate_limited_429=1, other_errors=4,
            avg_upstream_latency_ms=50, keys_up=1)}})

    def test_admin_cookie_and_setup_fallback(self):
        calls = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                calls.append((self.path, payload == dict(username='fixture-user', password='fixture-pass')))
                self.send_response(200)
                self.send_header('Set-Cookie', 'token=fixture-session; HttpOnly; Path=/')
                self.end_headers()
                self.wfile.write(b'{"message":"ok"}')

            def do_GET(self):
                bearer = self.headers.get('Authorization') == 'Bearer fixture-session'
                setup = self.headers.get('X-Bifrost-Setup-Token') == 'fixture-setup'
                calls.append((self.path, bearer, setup))
                self.send_response(401 if self.path.endswith('/denied') else 200)
                self.end_headers()
                self.wfile.write(b'fixture-pass' if self.path.endswith('/denied') else b'{}')

        log = io.StringIO()
        with HTTPServer(('127.0.0.1', 0), Handler) as server, patch.dict(os.environ, clear=True):
            thread = threading.Thread(target=server.serve_forever, args=(.01,))
            thread.start()
            try:
                base = f'http://127.0.0.1:{server.server_port}'
                with redirect_stdout(log), redirect_stderr(log):
                    bf.request(base, 'fixture-setup', '/metrics')
                    os.environ.update(BIFROST_ADMIN_USERNAME='fixture-user', BIFROST_ADMIN_PASSWORD='fixture-pass')
                    session = {}
                    for path in ['/api/providers', '/api/governance/virtual-keys', '/metrics']:
                        bf.request(base, 'fixture-setup', path, session=session)
                    with self.assertRaisesRegex(RuntimeError, 'HTTP 401') as failure:
                        bf.request(base, '', '/api/denied', session=session)
            finally:
                server.shutdown()
                thread.join()
        self.assertNotIn('fixture-', log.getvalue() + str(failure.exception))
        self.assertEqual(calls[:2], [('/metrics', False, True), ('/api/session/login', True)])
        self.assertEqual(calls[2:], [(path, True, False) for path in
                         ['/api/providers', '/api/governance/virtual-keys', '/metrics', '/api/denied']])

    def test_account_template(self):
        bf.validate_spec(self.spec)
        self.assertEqual(len(self.spec['virtual_keys']['free-cloud']['allowed_models']), 47)
        raw = self.providers['cloudflare-free']['network_config']['base_url']
        for bad in ('z'*32, 'a'*15, 'b'*65, '../invalid', 'a'*16 + '/..'):
            with self.assertRaises(ValueError) as error:
                bf.resolve_provider_base_url('p', raw, {'CLOUDFLARE_ACCOUNT_ID': bad})
            self.assertNotIn(bad, str(error.exception))
        for url in (raw+'/v1', raw+'/..', raw+'?q', raw.replace('/{', '/x{'), 'https://{account_id}/ai'):
            with self.assertRaises(ValueError):
                bf.normalize_bare_origin(url, allow_account=True)
        with self.assertRaises(ValueError):
            bf.normalize_bare_origin(raw)
        self.assertEqual(bf.resolve_provider_base_url('p', raw, {'CLOUDFLARE_ACCOUNT_ID': 'b'*16}),
                         raw.replace('{account_id}', 'b'*16))

    def test_provision(self):
        providers, keys, virtual = {}, {}, {}
        calls = []
        vk = '/api/governance/virtual-keys'
        routing = '/api/governance/routing-rules'
        rules = {}
        changes = []

        class Management(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                calls.append((self.command, self.headers.get('X-Bifrost-Setup-Token')))
                path = self.path
                payload = json.loads(self.rfile.read(int(self.headers.get('Content-Length', '0'))) or '{}')
                if path.startswith(routing):
                    if self.command == 'GET':
                        reply = dict(rules=list(rules.values())) if rules else []
                    else:
                        ident = 'id-' + payload['name'] if self.command == 'POST' else path.split('/')[-1]
                        changes.append((self.command, ident))
                        if self.command == 'DELETE':
                            reply = rules.pop(ident)
                        else:
                            rules[ident] = dict(payload, id=ident)
                            reply = dict(rule=rules[ident])
                elif path.startswith(vk):
                    if payload:
                        name = payload['name']
                        for config in payload['provider_configs']:
                            config['allow_all_keys'] = config['key_ids'] == ['*']
                        virtual[name] = dict(payload, id=name, value='generated-secret')
                        path = vk + '/' + name
                    reply = (dict(virtual_keys=list(virtual.values()) or None) if path == vk else
                             dict(virtual_key=virtual[path.split('/')[-1]]))
                elif '/keys' in path:
                    name = path.split('/')[3]
                    if payload:
                        keys[name] = dict(payload, id=name)
                    reply = dict(keys=[keys[name]] if name in keys else [])
                elif payload:
                    name = payload['provider']
                    providers[name] = dict(payload, name=name)
                    reply = providers[name]
                elif path == '/api/providers':
                    reply = dict(providers=list(providers.values()))
                else:
                    reply = providers[path.split('/')[-1]]
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(reply).encode())

            do_DELETE = do_POST = do_PUT = do_GET

        keyless = {'ovh-free', 'kilo-free'}
        keyed = set(self.providers) - keyless
        env = {'BIFROST_DPAPI_' + n: 'provider-secret' for n in keyed}
        env['MAIN_SWAP_KEY'] = 'local-secret'
        env['BIFROST_ACCOUNT_ID_cloudflare-free'] = 'a'*32
        log = io.StringIO()
        with HTTPServer(('127.0.0.1', 0), Management) as server:
            thread = threading.Thread(target=server.serve_forever, args=(.01,))
            thread.start()
            try:
                for verb in ('POST', 'PUT'):
                    calls.clear()
                    changes.clear()
                    if verb == 'PUT':
                        for name, scope in [('free-stale', 'free-cloud'), ('custom-rule', 'free-cloud'),
                                            ('free-other', 'local-only')]:
                            rules[name] = dict(id=name, name=name, scope='virtual_key', scope_id=scope)
                    with redirect_stdout(log), redirect_stderr(log):
                        result = bf.provision(f'http://127.0.0.1:{server.server_port}', 'setup-secret', self.spec, env)
                    aliases = self.spec['routing_aliases']
                    expected = [(verb, 'id-' + name) for name in aliases]
                    if verb == 'PUT':
                        expected.append(('DELETE', 'free-stale'))
                        self.assertIn('custom-rule', rules)
                        self.assertIn('free-other', rules)
                        self.assertNotIn('free-stale', rules)
                    self.assertEqual(changes, expected)
                    self.assertEqual([v for v, _ in calls if v != 'GET'],
                                     [verb] * (len(self.providers) + len(keyed) + len(virtual)) + [v for v, _ in expected])
                    for name, rule in aliases.items():
                        saved = rules['id-' + name]
                        self.assertEqual(saved['scope_id'], 'free-cloud')
                        self.assertEqual(saved['cel_expression'], f'model == "{name}"')
                        self.assertEqual(saved['fallbacks'], rule['fallbacks'])
                        p, m = rule['primary'].split('/', 1)
                        self.assertEqual(saved['targets'], [dict(provider=p, model=m, weight=1.0)])
                    self.assertTrue(all(t == 'setup-secret' for _, t in calls))
                    self.assertNotIn('secret', str(result) + log.getvalue())
                    self.assertIn('/' + 'a'*32 + '/ai', providers['cloudflare-free']['network_config']['base_url'])
                    self.assertNotIn('a'*32, str(result) + log.getvalue())
                    self.assertEqual(set(keys), keyed)
                keys['ovh-free'] = dict(name='ovh-free', id='stray')
                with self.assertRaisesRegex(ValueError, 'Unexpected key'):
                    bf.provision(f'http://127.0.0.1:{server.server_port}', 'setup-secret', self.spec, env)
            finally:
                server.shutdown()
                thread.join()
        for name in keyless:
            self.assertIs(providers[name]['custom_provider_config']['is_key_less'], True)
        for name in ('google-free', 'zai-free', 'kilo-free'):
            self.assertEqual(providers[name]['custom_provider_config']['request_path_overrides'],
                             self.providers[name]['request_path_overrides'])
        for name, cfg in self.spec['virtual_keys'].items():
            rows = virtual[name]['provider_configs']
            self.assertEqual([c['provider'] for c in rows], cfg['allowed_providers'])
            for row in rows:
                self.assertEqual(row['key_ids'], [] if row['provider'] in keyless else ['*'])
                self.assertEqual(row['allowed_models'], self.providers[row['provider']]['allowed_models'])
        self.assertEqual(virtual['free-cloud']['rate_limit'], dict(request_max_limit=250, request_reset_duration='1h'))

    def test_ascii(self):
        SCRIPT.read_bytes().decode('ascii')

    @unittest.skipUnless(os.name == 'nt', 'Windows DPAPI')
    def test_powershell(self):
        shells = [p for p in (shutil.which('powershell'), shutil.which('pwsh')) if p]
        self.assertTrue(shells)
        for shell in shells:
            cmd = [shell, '-NoProfile', '-ExecutionPolicy', 'Bypass']
            subprocess.run(cmd + ['-Command', '$e=$null;$t=$null;[void][System.Management.Automation.Language.Parser]::ParseFile('
                            f"'{SCRIPT}',[ref]$t,[ref]$e);exit $e.Count"], check=True)
            with tempfile.TemporaryDirectory() as tmp:
                def invoke(action, *extra):
                    return json.loads(subprocess.check_output(cmd + ['-File', str(SCRIPT), action, '-Json',
                        '-DataDir', tmp, '-Spec', str(EXAMPLE), '-Python', sys.executable, *extra]))
                self.assertFalse(invoke('status')['running'])
                self.assertTrue(invoke('validate')['ok'])
                self.assertEqual(invoke('init-tokens'), {'action': 'init-tokens', 'ok': True})
                path = Path(tmp) / 'bifrost/setup-token.dpapi'
                sealed = path.read_bytes()
                self.assertTrue(sealed)
                invoke('init-tokens')
                self.assertEqual(sealed, path.read_bytes())
                self.assertEqual(invoke('save-admin', '-AdminPass', 'fixture-pass'),
                                 {'ok': True, 'action': 'save-admin'})
                self.assertEqual((path.parent / 'admin-user.txt').read_text(), 'admin')
                self.assertNotIn(b'fixture-pass', (path.parent / 'admin-pass.dpapi').read_bytes())
                stack_out = subprocess.check_output(cmd + [
                    '-File', str(ROOT / 'Stack.ps1'), '-Action', 'status', '-DataDir', tmp, '-Json'
                ], timeout=25)
                stack_status = json.loads(stack_out.decode())
                self.assertFalse(stack_status['llama_swap']['online'])
                self.assertFalse(stack_status['bifrost']['running'])


if __name__ == '__main__':
    unittest.main()
