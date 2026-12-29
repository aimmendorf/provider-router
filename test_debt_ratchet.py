"""Freeze existing size exceptions and reject new duplicate function bodies."""
import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FILE_CAPS = {'bifrost_bootstrap.py': 501}
FUNCTION_CAPS = {
    'bifrost_bootstrap.py:provision': 112,
    'local_eval.py:main': 130,
    'provider_router/calibration.py:compute_token_calibrations': 196,
    'provider_router/db.py:seed_from_codex_rollouts': 121,
    'provider_router/db.py:seed_from_history_db': 117,
    'provider_router/freepool.py:read_freepool_endpoints': 486,
    'provider_router/freepool_catalog.py:refresh_openrouter_free_catalog': 104,
    'provider_router/ledger.py:build_model_performance': 276,
    'provider_router/local_stack.py:read_local_endpoints': 104,
    'provider_router/observations.py:record_live_observations': 254,
    'provider_router/snapshot.py:collect_snapshot': 295,
}
KNOWN_DUPLICATES = set()


def _sources(directory):
    for folder in (directory, directory / 'provider_router', directory / 'evals'):
        for path in sorted(folder.glob('*.py')):
            if not path.name.startswith('test_'):
                yield path.relative_to(ROOT).as_posix(), path.read_text(encoding='utf-8')


def _functions(module):
    kinds = (ast.FunctionDef, ast.AsyncFunctionDef)
    for node in module.body:
        if isinstance(node, kinds):
            yield node.name, node
        elif isinstance(node, ast.ClassDef):
            for method in node.body:
                if isinstance(method, kinds):
                    yield f'{node.name}.{method.name}', method


def _inventory(sources):
    files, functions, bodies = {}, {}, {}
    for path, text in sources:
        files[path] = len(text.splitlines())
        for name, node in _functions(ast.parse(text, filename=path)):
            identity = f'{path}:{name}'
            functions[identity] = node.end_lineno - node.lineno + 1
            body = node.body[1:] if ast.get_docstring(node) is not None else node.body
            if sum(1 for stmt in body for _ in ast.walk(stmt)) >= 25:
                key = tuple(ast.dump(stmt, include_attributes=False) for stmt in body)
                bodies.setdefault(key, []).append(identity)
    return files, functions, bodies


FILES, FUNCTIONS, BODIES = _inventory(_sources(ROOT))


def _assert_loc(counts, caps, default):
    errors = []
    for identity in sorted(counts.keys() | caps.keys()):
        limit = caps.get(identity, default)
        count = counts.get(identity)
        if count is None:
            errors.append(f'{identity}: missing, remove cap {limit}')
        elif count > limit:
            errors.append(f'{identity}: {count} LOC exceeds limit {limit}')
        elif identity in caps and limit - count >= 26:
            errors.append(f'{identity}: {count} LOC, reduce or remove cap {limit}')
    assert not errors, '\n'.join(errors)


class DebtRatchetTests(unittest.TestCase):
    def test_file_loc(self):
        _assert_loc(FILES, FILE_CAPS, 500)

    def test_function_loc(self):
        _assert_loc(FUNCTIONS, FUNCTION_CAPS, 100)

    def test_duplicate_bodies(self):
        pairs = set()
        for group in BODIES.values():
            names = sorted(group)
            for i, first in enumerate(names):
                pairs.update((first, second) for second in names[i + 1:])
        self.assertEqual(pairs, KNOWN_DUPLICATES)
