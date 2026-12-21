"""Offline checks: only an ephemeral loopback listener, never a model."""
import hashlib
import http.server
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / 'configs' / 'llama-swap.example.yaml'
SCRIPT = ROOT / 'LlamaSwap.ps1'
PS = shutil.which('powershell.exe') or shutil.which('pwsh') or ''


class Assets(unittest.TestCase):
    def test_template(self):
        text = CONFIG.read_text(encoding='utf8')
        active = '\n'.join(line for line in text.splitlines() if not line.lstrip().startswith('#'))
        for item in ('performance:\n  disabled: true', 'globalTTL: 120', 'unloadTimeout: 10',
                     'exclusive: true', 'swap: true', 'members: [qwen9, coder]', 'use: group',
                     'apiKeys: ["${env.MAIN_SWAP_KEY}"]', 'path: "${env.LLAMA_SWAP_STORE_PATH}"',
                     '${env.LLAMA_SERVER_EXE}', '${env.GGUF_DIR}', '  qwen9:', '  coder:'):
            self.assertIn(item, active)
        self.assertNotRegex(text, r'(?i)[a-z]:[/\\]users[/\\]')
        self.assertNotIn('peers:', active)
        self.assertIn('--mmproj', text)
        self.assertIn('timeouts: {connect: 3, responseHeader: 90}', text)

    def test_optional_validation(self):
        exe = os.getenv('LLAMA_SWAP_EXE')
        if not exe:
            return
        with tempfile.TemporaryDirectory() as tmp:
            env = {k: os.environ[k] for k in ('SystemRoot', 'PATH') if k in os.environ}
            env.update(TMP=tmp, TEMP=tmp, MAIN_SWAP_KEY='dummy', GGUF_DIR=Path(tmp).as_posix(),
                       LLAMA_SERVER_EXE='C:/dummy/server.exe',
                       LLAMA_SWAP_STORE_PATH=(Path(tmp) / 'store.sqlite').as_posix())
            subprocess.run([exe, '-config', CONFIG, '-validate'], check=True, timeout=10,
                           cwd=tmp, env=env, capture_output=True)

    def test_ascii_and_parser(self):
        self.assertTrue(SCRIPT.read_bytes().isascii())
        if PS:
            subprocess.run([PS, '-NoProfile', '-Command',
                            '$e=$null; $null=[System.Management.Automation.Language.Parser]::ParseFile('
                            '$env:TEST_PS,[ref]$null,[ref]$e); if ($e.Count) { $e; exit 1 }'],
                           env=dict(os.environ, TEST_PS=str(SCRIPT)), check=True, timeout=10)


class MockServer(http.server.ThreadingHTTPServer):
    calls: list[tuple[str, str, str]]


class MockSwap(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        auth = self.headers.get('Authorization', '')
        assert isinstance(self.server, MockServer)
        self.server.calls.append((self.command, self.path, hashlib.sha256(auth.encode()).hexdigest()))
        if self.path == '/api/events':
            event = {'type': 'pauseChanged', 'data': json.dumps({'paused': True, 'models': {'coder': True}})}
            body = 'event:message\ndata:' + json.dumps(event) + '\n\n'
        elif self.path == '/running':
            body = '{"running":[{"model":"coder"}]}'
        elif self.path.startswith('/api/models/unload/'):
            body = 'OK'
        else:
            body = '{"msg":"ok"}'
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream' if self.path == '/api/events' else 'application/json')
        self.end_headers()
        self.wfile.write(body.encode())

    do_POST = do_GET


@unittest.skipUnless(os.name == 'nt' and PS, 'Requires Windows PowerShell and DPAPI')
class Lifecycle(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = dict(os.environ, TEST_DATA=tmp.name)
        self.env.pop('MAIN_SWAP_KEY', None)
        self.server = MockServer(('127.0.0.1', 0), MockSwap)
        self.server.calls = []
        self.addCleanup(self.server.server_close)
        self.listen = '127.0.0.1:%d' % self.server.server_port

    def serve(self):
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def cli(self, action, *args, reject=False):
        result = subprocess.run([PS, '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', SCRIPT,
                                 action, '-DataDir', self.root, '-Listen', self.listen, '-Json', *args],
                                capture_output=True, text=True, env=self.env, timeout=15)
        if reject:
            self.assertNotEqual(result.returncode, 0)
            return result.stderr
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotRegex(result.stdout + result.stderr, r'(?i)[a-f0-9]{64}')
        return json.loads(result.stdout)

    def test_dpapi_and_routes(self):
        self.serve()
        saved = self.cli('init-key')
        blob = self.root / 'llama-swap' / 'api-key.dpapi'
        self.assertEqual(Path(saved['saved']), blob)
        self.assertGreater(blob.stat().st_size, 64)
        # Compare digests, never put the decrypted fixture in test output.
        digest = subprocess.check_output([PS, '-NoProfile', '-Command', r"""
            $ErrorActionPreference='Stop'
            $file=Join-Path $env:TEST_DATA 'llama-swap/api-key.dpapi'
            $s=ConvertTo-SecureString ([IO.File]::ReadAllText($file))
            try {
                $value=[pscredential]::new('test',$s).GetNetworkCredential().Password
                if ($value -notmatch '^[a-f0-9]{64}$') {exit 1}
                $sha=[Security.Cryptography.SHA256]::Create()
                [BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::ASCII.GetBytes("Bearer $value"))).Replace('-','')
            } finally { $s.Dispose() }
        """], env=self.env, text=True, timeout=10).strip().lower()
        self.assertEqual(self.cli('running')['running'], [{'model': 'coder'}])
        expected = [('GET', '/running')]
        for action in ('pause', 'resume', 'unload'):
            for suffix in ('', '/coder'):
                args = ('-Model', 'coder') if suffix else ()
                self.assertEqual(self.cli(action, *args)['msg'].lower(), 'ok')
                expected.append(('POST', '/api/models/' + action + suffix))
        state = self.cli('status')
        self.assertTrue(state['online'] and state['paused'] and state['models']['coder'])
        expected.extend([('GET', '/running'), ('GET', '/api/events')])
        self.assertEqual(self.server.calls, [(m, p, digest) for m, p in expected])

    def test_offline_and_listen_guard(self):
        self.server.server_close()
        self.env['MAIN_SWAP_KEY'] = 'offline-test'
        self.assertFalse(self.cli('status')['online'])
        self.listen = '0.0.0.0:8090'
        self.assertIn('AllowNonLoopback', self.cli('status', reject=True))
        self.env.pop('MAIN_SWAP_KEY')
        self.assertFalse(self.cli('status', '-AllowNonLoopback')['online'])

    def test_environment_override(self):
        self.serve()
        self.cli('init-key')
        self.env['MAIN_SWAP_KEY'] = 'override'
        self.cli('running')
        self.assertEqual(self.server.calls, [('GET', '/running', hashlib.sha256(b'Bearer override').hexdigest())])


if __name__ == '__main__':
    unittest.main()
