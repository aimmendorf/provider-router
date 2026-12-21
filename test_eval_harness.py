import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import eval_scorecard as sc
import usage_telemetry as ut
from evals.bifrost_provider import call_api
from evals.grade_case import grade_response, load_suite

ROOT = Path(__file__).resolve().parent
MODEL = 'groq-free/openai/gpt-oss-20b'
FIXES = {
    'merge_windows': '''def merge_windows(windows):
    out = []
    for a,b in sorted(windows):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a,b])
    return out''',
    'stable_latest': '''def stable_latest(rows):
    d = {}
    for k,v in rows:
        d[k] = max(v,d.get(k,v))
    return [[k,v] for k,v in d.items()]''',
    'bill_blocks': '```python\ndef bill_blocks(minutes):\n    return min(20,4*((max(0,minutes-7)+14)//15))\n```',
}


def answer(case):
    expected = case['expected']
    if case['class'] == 'json_edit':
        return json.dumps(dict(summary='updated', edits=[dict(target=k, replacement=v) for k,v in expected.items()]))
    if case['class'] == 'code_review':
        line, category = expected or (None, 'none')
        return json.dumps(dict(has_bug=bool(expected), bug_line=line, category=category, explanation='reviewed'))
    if case['class'] == 'tool_calling':
        return json.dumps(dict(tool=expected[0], arguments=expected[1], reason='matches constraints'))
    return FIXES.get(case['id'], expected)


class Harness(unittest.TestCase):
    def test_graders(self):
        self.assertEqual(len(load_suite()), 18)
        self.assertEqual(sorted(c['class'] for c in load_suite(quick=True)), sorted(sc.CLASSES))
        for case in load_suite():
            with self.subTest(case=case['id']):
                good = answer(case)
                self.assertTrue(grade_response(case, good)['pass'])
                for bad in ['', 'wrong', '{}']:
                    self.assertFalse(grade_response(case, bad)['pass'])
                self.assertFalse(grade_response(case, good, dict(finish_reason='length'))['pass'])
                if case['class'] == 'long_context':
                    self.assertTrue(12000 <= len(case['prompt']) <= 16000)

    def test_controls(self):
        cases = {c['id']: c for c in load_suite()}
        for name, bad in [('page', answer(cases['page']).replace('37', '"37"')),
                          ('abstain', answer(cases['page'])), ('total', answer(cases['limit'])),
                          ('missing', '100'), ('relay', '```json\n'+answer(cases['relay'])+'\n```'),
                          ('relay', answer(cases['relay']).replace('retry=2', '='))]:
            self.assertFalse(grade_response(cases[name], bad)['pass'])
        with patch('evals.grade_case.subprocess.run') as run:
            for bad in ['import socket', 'from os import system', 'open("x")', 'eval("1")',
                        '().__class__', '__import__("os")', 'getattr(1,"x")']:
                self.assertFalse(grade_response(cases['bill_blocks'], 'def bill_blocks(m):\n    '+bad)['pass'])
            run.assert_not_called()
        self.assertFalse(grade_response(cases['bill_blocks'], 'def bill_blocks(m): return 7')['pass'])
        self.assertTrue(grade_response(cases['owner'], 'indigo\n')['pass'])
        self.assertTrue(grade_response(cases['csv'], 'elm,pine,zinc\r\n')['pass'])
        self.assertFalse(grade_response(cases['csv'], 'elm,pine,zinc\nextra')['pass'])
        wrapped = sc.normalize(dict(provider=dict(label=MODEL), vars=dict(case_id='csv'),
                                    error='Provider error: HTTP_429', response={}), {'csv': 'concise_ops'})
        self.assertEqual(wrapped['outcome'], 'HTTP_429')
        wrong = sc.normalize(dict(provider=dict(label=MODEL), vars=dict(case_id='csv'), success=False,
                                  error='verified', response=dict(output='bad', metadata=dict(http_status=200, finish_reason='stop'))),
                             {'csv': 'concise_ops'})
        self.assertEqual((wrong['outcome'], wrong['correct']), ('answered', False))
        trunc = sc.normalize(dict(provider=dict(label=MODEL), vars=dict(case_id='csv'), success=False,
                                  error='visible', response=dict(output='', metadata=dict(http_status=200, finish_reason='length'))),
                             {'csv': 'concise_ops'})
        self.assertEqual((trunc['outcome'], trunc['correct']), ('token_limit', False))

    def test_math(self):
        for cap, rel, expected in [(80,90,'S'), (65,80,'A'), (50,70,'B'), (35,50,'C'), (99,49,'Drop')]:
            self.assertEqual(sc.tier(cap, rel), expected)
        row = dict(eval_class='code_fix', correct=True, ms=500, input_tokens=900, output_tokens=100,
                   actual='alternate', substituted=True, outcome='answered')
        item = sc.summarize('groq-free', 'test', [row])
        self.assertEqual(item['daily_yield'], 200)
        self.assertEqual(item['speed']['avg_tok_per_s'], 200)
        self.assertEqual(item['role_scores']['coding'], 100)
        for provider, label in [('kilo-free','queue-bound'), ('local-llama-swap','local')]:
            item = sc.summarize(provider, 'kilo-auto/free', [row])
            self.assertIsNone(item['daily_yield'])
            self.assertEqual(item['yield_label'], label)
            self.assertTrue(item['substitution']['is_meta_router'])
        failed = dict(row, correct=False, outcome='HTTP_429', eval_class='concise_ops')
        item = sc.summarize('groq-free', 'test', [row, row, failed])
        self.assertEqual(item['capability_pct'], 50)
        self.assertEqual(item['reliability_pct'], 66.7)
        self.assertEqual(item['error_counts']['http_429'], 1)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / 'bifrost').mkdir()
        shutil.copyfile(ROOT / 'configs/bifrost.example.json', self.root / 'bifrost/spec.json')

    def mock_gateway(self):
        replies = {c['prompt']: answer(c) for c in load_suite()}
        self.requests = []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(handler):
                body = json.loads(handler.rfile.read(int(handler.headers['Content-Length'])))
                self.requests.append((handler.path, handler.headers.get('x-bf-vk'), body))
                prompt = body['messages'][0]['content']
                secret = 'synthetic-test-key'
                if prompt.isdigit():
                    handler.send_response(int(prompt))
                    handler.send_header('Location', '/invalid')
                    handler.end_headers()
                    handler.wfile.write(secret.encode())
                    return
                handler.send_response(200)
                handler.end_headers()
                data: dict = dict(model='alternate', choices=[dict(finish_reason='stop', message=dict(content=replies.get(prompt, secret)))],
                            usage=dict(prompt_tokens=100, completion_tokens=20, completion_tokens_details=dict(reasoning_tokens=7)))
                if body['model'] == 'free-fast':
                    data['extra_fields'] = dict(routing_info=dict(provider='groq-free', model='alternate'))
                handler.wfile.write(json.dumps(data).encode())
        server = HTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, args=(.01,))
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.url = f'http://127.0.0.1:{server.server_port}'

    @patch.dict(os.environ, EVAL_BIFROST_VK='synthetic-test-key')
    def test_transport(self):
        self.mock_gateway()
        cfg = dict(base_url=self.url, model=MODEL)
        for prompt, error in [('429','HTTP_429'), ('503','HTTP_5xx'), ('302','HTTP_302'), ('echo','redacted')]:
            result = call_api(prompt, cfg, {})
            self.assertEqual(result['error'], error)
            self.assertNotIn('synthetic-test-key', str(result))
        for url in ['http://example.invalid', 'http://localhost@evil', self.url+'/v1', 'http://127.0.0.1.evil']:
            self.assertIn('error', call_api('x', dict(cfg, base_url=url), {}))
        self.assertEqual(len(self.requests), 4)
        with patch('http.client.HTTPConnection.request', side_effect=TimeoutError):
            self.assertEqual(call_api('x', cfg, {})['error'], 'timeout')

    def cli(self, command, *args):
        return subprocess.check_output([sys.executable, '-B', ROOT/'eval_scorecard.py', command,
                                        '--data-dir', self.root, *args], text=True, timeout=30,
                                       env=dict(os.environ, EVAL_BIFROST_VK='synthetic-test-key')).strip()

    def test_alias_end_to_end(self):
        self.mock_gateway()
        self.assertIn('free-fast', json.loads(self.cli('list'))['aliases'])
        self.assertEqual(json.loads(self.cli('list', '--tier', 'local-only'))['aliases'], {})
        run = Path(self.cli('run-native', '--base-url', self.url, '--models', 'free-fast', '--quick'))
        provider, = json.loads((run/'promptfooconfig.yaml').read_bytes())['providers']
        self.assertEqual(provider['label'], 'free-fast')
        self.assertEqual(provider['config']['model'], 'free-fast')
        self.assertEqual(self.requests[0][2]['model'], 'free-fast')
        self.cli('score', '--results', run/'results.json')
        item = json.loads(self.cli('render', '--json'))['free-fast']
        self.assertEqual(item['yield_label'], 'alias-pool')
        self.assertIsNone(item['daily_yield'])
        self.assertTrue(item['substitution']['is_meta_router'])
        self.assertEqual(item['substitution']['served_models'], ['groq-free/alternate'])
        self.assertEqual(item['substitution']['substituted_count'], 0)
        self.assertNotIn('alias/free-fast', self.cli('render'))
        self.assertEqual(json.loads((self.root/'eval-results.jsonl').read_text().splitlines()[0])['provider'], 'groq')

    def test_offline_end_to_end(self):
        self.mock_gateway()
        args = ['--base-url', self.url, '--models', MODEL]
        generated = Path(self.cli('generate-promptfoo', *args, '--quick'))
        config = json.loads((generated/'promptfooconfig.yaml').read_bytes())
        self.assertEqual(len(config['tests']), 6)
        self.assertNotIn('synthetic-test-key', str(config))
        directory = Path(self.cli('run-native', *args))
        results = directory/'results.json'
        self.assertEqual(len(self.requests), 18)
        for (path, key, body), case in zip(self.requests, load_suite()):
            self.assertEqual((path, key), ('/v1/chat/completions', 'synthetic-test-key'))
            self.assertEqual((body['max_tokens'],body['temperature'],body['model']), (case['max_tokens'],0,MODEL))
        data = json.loads(results.read_bytes())['results']['results']
        self.assertEqual(data[0]['response']['metadata']['reasoning_tokens'], 7)
        self.cli('score', '--results', results)
        self.assertIn(MODEL, self.cli('render'))
        item = json.loads((self.root/'evals/scorecard.json').read_bytes())[MODEL]
        self.assertEqual(item['substitution']['substituted_count'], 18)
        self.assertEqual(item['tier'], 'S')
        self.assertEqual(item['capability_pct'], 100)
        ledger = self.root/'eval-results.jsonl'
        fp = self.root/'FreePool'
        fp.mkdir()
        (fp/'groq.dpapi').write_text('dummy')
        entries = ut.read_freepool_endpoints(fp, eval_jsonl_file=ledger)
        groq = next(e for e in entries if e['id']=='groq')
        self.assertEqual(groq['quiz_runs'], 18)
        self.assertEqual(groq['tokens_in'], 1800)
        second = Path(self.cli('run-native', '--base-url', self.url, '--models', 'openrouter-free/openrouter/free', '--quick'))
        self.cli('score', '--results', second/'results.json')
        self.assertEqual(len(json.loads(self.cli('render','--json'))), 2)
        self.assertEqual(len(ledger.read_text().splitlines()), 24)

    @unittest.skipUnless(shutil.which('powershell.exe') or shutil.which('pwsh'), 'PowerShell unavailable')
    def test_powershell(self):
        exe = shutil.which('powershell.exe') or shutil.which('pwsh')
        assert exe is not None
        base = [exe,'-NoProfile','-NonInteractive','-ExecutionPolicy','Bypass']
        script = ROOT/'Eval.ps1'
        self.assertTrue(script.read_bytes().isascii())
        subprocess.run([*base,'-Command', "$e=$null;[void][Management.Automation.Language.Parser]::ParseFile((Resolve-Path Eval.ps1),[ref]$null,[ref]$e);exit $e.Count"], cwd=ROOT, check=True, timeout=15)
        cmd = [*base,'-File',script]
        opts = ['-DataDir', self.root, '-Python',sys.executable,'-Json']
        listing = json.loads(subprocess.check_output([*cmd,'list',*opts], timeout=15))
        self.assertEqual(len(listing['models']), 10)
        for value in ('-1', '9'):
            failed = subprocess.run([*cmd, 'run', '-Concurrency', value, *opts], capture_output=True, timeout=15)
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn(b'Concurrency', failed.stderr)
        self.assertEqual(json.loads(subprocess.check_output([*cmd,'scorecard',*opts], timeout=15)), {})
        blocked = subprocess.run([*cmd,'run','-Tier','local-only',*opts], capture_output=True, timeout=15)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn(b'ApproveGpu', blocked.stderr)
        if os.name == 'nt':
            self.mock_gateway()
            spec_path = self.root / 'bifrost/spec.json'
            spec = json.loads(spec_path.read_bytes())
            spec['gateway']['port'] = int(self.url.rsplit(':', 1)[1])
            spec_path.write_text(json.dumps(spec), encoding='utf-8')
            seal = ("$s=ConvertTo-SecureString 'synthetic-test-key' -AsPlainText -Force;"
                    "try {ConvertFrom-SecureString $s | Set-Content -Encoding ASCII free-cloud.dpapi}"
                    "finally {$s.Dispose()}")
            subprocess.run([*base, '-Command', seal], cwd=spec_path.parent, timeout=15, check=True)
            output = subprocess.check_output([*cmd, 'run', '-Quick', '-Runner', 'native', '-Models', MODEL,
                                              *opts], timeout=30)
            self.assertNotIn(b'synthetic-test-key', output)
            self.assertEqual(json.loads(output)[MODEL]['capability_pct'], 100)
            self.assertEqual(len(self.requests), 6)
            self.assertTrue(all(key == 'synthetic-test-key' for _, key, _ in self.requests))
            shutil.copyfile(spec_path.parent/'free-cloud.dpapi', spec_path.parent/'local-only.dpapi')
            # Shadow npx in this process only; exercise real generation, scoring and JSON rendering.
            stub = r"""
function npx.cmd {
    $cfg = Get-Content -Raw $args[4] | ConvertFrom-Json
    $route = $cfg.providers[0].label
    $previous = @(Get-Content -ErrorAction SilentlyContinue batches.txt).Count
    $scores = Get-Content -Raw evals/scorecard.json | ConvertFrom-Json
    if (@($scores.PSObject.Properties).Count -ne ($previous + 1)) { throw 'batch not scored' }
    "$route $($cfg.providers.Count) $($args[-2]) $($args[-1])" | Add-Content batches.txt
    $row = @{ provider=$cfg.providers[0]; vars=$cfg.tests[0].vars; response=@{output='ok'}; success=$true }
    @{results=@{results=@($row)}} | ConvertTo-Json -Depth 10 | Set-Content -Encoding ASCII $args[6]
    'mock table'
}
& $env:TEST_SCRIPT run -DataDir . -Python $env:TEST_PYTHON -Quick -Json """
            for selection in ('-Tier local-only -ApproveGpu -Concurrency 8 -Models local-llama-swap/a,local-llama-swap/b',
                              '-Models free-fast', '-Models free-balanced -Concurrency 7'):
                raw = subprocess.check_output([*base, '-Command', stub + selection], cwd=self.root, timeout=30,
                                              env=dict(os.environ, TEST_SCRIPT=str(script), TEST_PYTHON=sys.executable))
                card = json.loads(raw)
            self.assertEqual(len(card), 5)
            self.assertEqual((self.root/'batches.txt').read_text().splitlines(), [
                'local-llama-swap/a 1 --max-concurrency 1', 'local-llama-swap/b 1 --max-concurrency 1',
                'free-fast 1 --max-concurrency 4', 'free-balanced 1 --max-concurrency 7'])
