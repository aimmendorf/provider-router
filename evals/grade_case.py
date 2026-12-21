"""Deterministic promptfoo assertions; only prompts and case IDs go to providers."""
import ast
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


def incident_log():
    facts = {0: 'R17 rollback=release12; R42 recovery=standby8',
             50: 'release12 target=orchid; standby8 endpoint=violet',
             99: 'orchid owner=indigo; violet port=7319'}
    rows = []
    for i in range(100):
        if i % 10 == 0:
            rows.append(f'## Region {i // 10}: deployment events and service discovery')
        rows.append(f'04:{i%60:02}:00Z service=worker-{i:03} cluster=c{i%9} replicas=3 health=ready '
                    f'latency={12+i}ms deploy=stable owner=ops-{i%7} port={8100+i} '
                    'action=probe result=success')
        if i in facts:
            rows.append(facts[i])
    return '\n'.join(rows)


def load_suite(classes=None, quick=False):
    cases = json.loads(Path(__file__).with_name('suite.json').read_bytes())
    if classes and set(classes) - {c['class'] for c in cases}:
        raise ValueError('Unknown class')
    for c in cases:
        if c['class'] == 'long_context':
            c['prompt'] = incident_log() + '\n' + c['prompt']
    return [c for c in cases if (not classes or c['class'] in classes) and (not quick or c['quick'])]


TESTS = {
    'merge_windows': [([], []), ([[5, 9], [1, 5], [2, 3], [12, 12]], [[1, 9], [12, 12]]),
                      ([[-1, 1], [-5, -2], [1, 1]], [[-5, -2], [-1, 1]])],
    'bill_blocks': list(zip([0, 6, 7, 8, 22, 23, 67, 68, 900], [0, 0, 0, 4, 4, 8, 16, 20, 20])),
    'stable_latest': [([], []), ([['b', 3], ['a', -1], ['b', 1]], [['b', 3], ['a', -1]]),
                      ([['x', 0], ['x', 4], ['z', 2]], [['x', 4], ['z', 2]])],
}
SAFE = 'abs all any bool dict enumerate float int len list max min range reversed round set sorted str sum tuple zip'.split()
METHODS = 'append extend sort copy get items keys values setdefault add index count insert pop'.split()
CHILD = '''
import builtins, copy, json, sys
if sys.platform == 'linux':
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (134217728, 134217728))
code, name, tests, safe = json.load(sys.stdin)
scope = {'__builtins__': {k: getattr(builtins, k) for k in safe}}
exec(code, scope)
for arg, expected in tests:
    value = copy.deepcopy(arg)
    result = scope[name](value)
    if type(result) is not type(expected) or result != expected or (name == 'merge_windows' and arg != value):
        sys.exit(1)
'''


def check_code(name, text):
    block = re.search(r'```(?:python|py)?\s*\n(.*?)```', text, re.S)
    code = (block[1] if block else text).strip()
    tree = ast.parse(code)
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef) or tree.body[0].name != name:
        return False
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.ClassDef, ast.Global, ast.Nonlocal,
                             ast.AsyncFunctionDef, ast.With, ast.Try)):
            return False
        if isinstance(node, ast.FunctionDef) and (node is not tree.body[0] or node.decorator_list):
            return False
        if isinstance(node, ast.Attribute) and node.attr not in METHODS:
            return False
        if isinstance(node, ast.Name) and node.id.startswith('_' * 2):
            return False
        if isinstance(node, ast.Call) and not (isinstance(node.func, ast.Attribute) or
                                             isinstance(node.func, ast.Name) and node.func.id in SAFE):
            return False
    env = {k: os.environ[k] for k in ('SystemRoot', 'WINDIR') if k in os.environ}
    with tempfile.TemporaryDirectory() as tmp:
        child = subprocess.run([sys.executable, '-B', '-I', '-S', '-c', CHILD], cwd=tmp, env=env,
                               input=json.dumps([code, name, TESTS[name], SAFE]).encode(),
                               timeout=3, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return child.returncode == 0


def unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError('Duplicate key')
    return dict(pairs)


def verify(case, text):
    kind, expected = case['class'], case['expected']
    if kind == 'code_fix':
        return check_code(case['id'], text)
    if kind in ('long_context', 'concise_ops'):
        return text.strip() == expected
    obj = json.loads(text, object_pairs_hook=unique)
    if not isinstance(obj, dict):
        return False
    if kind == 'json_edit':
        if set(obj) != {'summary', 'edits'} or not isinstance(obj['summary'], str) or not isinstance(obj['edits'], list):
            return False
        source = current = goal = case['source']
        for old, new in expected.items():
            goal = goal.replace(old, new)
        for edit in obj['edits']:
            if not isinstance(edit, dict) or set(edit) != {'target', 'replacement'}:
                return False
            old, new = edit['target'], edit['replacement']
            if not old or source.count(old) != 1 or current.count(old) != 1:
                return False
            current = current.replace(old, new)
        return current == goal
    if kind == 'code_review':
        if set(obj) != {'has_bug', 'bug_line', 'category', 'explanation'} or obj['has_bug'] is not bool(expected):
            return False
        if not isinstance(obj['explanation'], str) or not obj['explanation'].strip():
            return False
        if not expected:
            return obj['bug_line'] is None and obj['category'] == 'none'
        line, category = expected
        return (type(obj['bug_line']) is int and (2 <= obj['bug_line'] <= line)
                and obj['category'] == category)
    tool, args = expected
    return (set(obj) == {'tool', 'arguments', 'reason'} and obj['tool'] == tool
            and isinstance(obj['reason'], str) and bool(obj['reason'].strip())
            and obj['arguments'] == args and all(type(obj['arguments'][k]) is type(v) for k, v in args.items()))


def grade_response(case, output_text, meta=None):
    meta = meta or {}
    checks = {'visible': isinstance(output_text, str) and bool(output_text.strip()),
              'complete': meta.get('finish_reason') != 'length', 'transport': not meta.get('error_kind')}
    try:
        checks['verified'] = all(checks.values()) and len(output_text) <= 16384 and verify(case, output_text)
    except (ValueError, TypeError, SyntaxError, RecursionError, subprocess.TimeoutExpired):
        checks['verified'] = False
    ok = all(checks.values())
    return {'pass': ok, 'score': float(ok), 'reason': next((k for k in checks if not checks[k]), 'ok'), 'checks': checks}


def get_assert(output, context):
    case = next(c for c in load_suite() if c['id'] == context['vars']['case_id'])
    return grade_response(case, output, (context.get('providerResponse') or {}).get('metadata'))
