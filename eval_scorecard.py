"""Shared promptfoo/native benchmark configuration, aggregation and telemetry."""
import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
import math
from pathlib import Path
from statistics import mean, median
import uuid

from bifrost_bootstrap import validate_spec
from evals.bifrost_provider import call_api, endpoint
from evals.grade_case import get_assert, load_suite

ROOT = Path(__file__).resolve().parent
CLASSES = ('code_fix', 'json_edit', 'code_review', 'tool_calling', 'long_context', 'concise_ops')
ROLES = {'coding': CLASSES[:3], 'agent': ('tool_calling', 'json_edit', 'concise_ops'), 'research': CLASSES[-2:]}
FREE_CAPACITY_META: dict[str, dict] = {
    'groq': dict(rpd=1000, tpd=200000), 'openrouter': dict(rpd=50, funded_rpd=1000),
    'google': dict(rpd=250), 'cohere': dict(rpd=33), 'aihubmix': dict(rpd=100, tpd=1000000),
    'cloudflare': dict(rpd=100, capacity_mode='estimated'),
    'alias': dict(capacity_mode='alias_pool'),
    'local-llama-swap': dict(capacity_mode='local_unlimited'),
    **{p: dict(rpd=100, capacity_mode='queue_bound') for p in ('nvidia', 'zai', 'ovh', 'kilo')},
}


def tier(cap, rel):
    for label, quality, availability in [('S', 80, 90), ('A', 65, 80), ('B', 50, 70), ('C', 35, 50)]:
        if cap >= quality and rel >= availability:
            return label
    return 'Drop'


def split(values):
    return [s.strip() for part in values for s in part.split(',') if s.strip()]


def configuration(args):
    path = args.data_dir / 'bifrost/spec.json'
    if args.command == 'list' and not path.exists():
        path = ROOT / 'configs/bifrost.example.json'
    spec = validate_spec(json.loads(path.read_text(encoding='utf-8-sig')))
    url = args.base_url or 'http://127.0.0.1:%s' % spec['gateway']['port']
    endpoint(url)
    allowed = {p: spec['providers'][p]['allowed_models'] for p in spec['virtual_keys'][args.tier]['allowed_providers']}
    aliases = {name: [rule['primary'], *rule['fallbacks']]
               for name, rule in spec.get('routing_aliases', {}).items() if rule['virtual_key'] == args.tier}
    cases = load_suite(split(args.classes), args.quick)
    if args.command == 'list':
        return dict(models=allowed, aliases=aliases, cases=[c['id'] for c in cases])
    models = split(args.models) or [p + '/' + ms[0] for p, ms in allowed.items()]
    providers = []
    for route in dict.fromkeys(models):
        p, _, model = route.partition('/')
        if route not in aliases and (p not in allowed or not model or '*' in model or
                                     (model not in allowed[p] and '*' not in allowed[p])):
            raise ValueError('Specify an explicit model allowed by the selected tier')
        providers.append(dict(id='file://' + (ROOT / 'evals/bifrost_provider.py').as_posix(), label=route,
                              config=dict(model=route, base_url=url)))
    tests = [dict(description=c['id'], vars=dict(case_id=c['id'], task=c['prompt'], max_tokens=c['max_tokens']))
             for c in cases]
    assertion = dict(type='python', value='file://' + (ROOT / 'evals/grade_case.py').as_posix())
    return dict(prompts=['{{task}}'], providers=providers, tests=tests, defaultTest={'assert': [assertion]})


def native(config):
    rows = []
    for provider in config['providers']:
        for test in config['tests']:
            variables = test['vars']
            response = call_api(variables['task'], provider, test)
            grade = get_assert(response['output'], dict(vars=variables, providerResponse=response))
            rows.append(dict(provider=provider, vars=variables, response=response, success=grade['pass'],
                             score=grade['score'], gradingResult=grade))
    return {'results': {'results': rows}}


def normalize(row, classes):
    response = row.get('response') or {}
    meta = response.get('metadata') or {}
    route = (row.get('provider') or {}).get('label', '')
    provider, _, model = route.partition('/')
    if route and '/' not in route:
        provider, model = 'alias', route
    provider = meta.get('provider') or provider
    model = meta.get('requested_model') or model
    if not provider or not model:
        raise ValueError('Missing route in results')
    served = meta.get('served_model')
    served_provider = meta.get('served_provider')
    if served and served_provider:
        served = served.removeprefix(served_provider + '/')
    usage = response.get('tokenUsage') or {}
    kind = classes[row['vars']['case_id']]
    failure = meta.get('error_kind') or response.get('error')
    if not failure and not response and not meta.get('http_status'):
        failure = row.get('error')
    status = meta.get('http_status') or 200
    if status >= 400:
        failure = 'HTTP_5xx' if status >= 500 else f'HTTP_{status}'
    truncated = meta.get('finish_reason') == 'length'
    visible = bool((response.get('output') or '').strip())
    outcome = 'answered'
    if failure:
        text = str(failure)
        outcome = next((k for k in ('HTTP_429', 'HTTP_5xx', 'timeout') if k in text), 'other')
    elif truncated:
        outcome = 'token_limit'
    elif not visible:
        outcome = 'other'
    return dict(provider=provider, requested=model, actual=served, served_provider=served_provider, eval_class=kind, outcome=outcome,
                correct=bool(row.get('success') and outcome == 'answered'),
                ms=meta.get('latency_ms', row.get('latencyMs', 0)), input_tokens=usage.get('prompt', 0),
                output_tokens=usage.get('completion', 0),
                substituted=bool(provider != 'alias' and served and served not in (model, provider+'/'+model)))


def summarize(provider, model, rows, funded=False):
    classes = {}
    for kind in CLASSES:
        group = [r for r in rows if r['eval_class'] == kind]
        passed = sum(r['correct'] for r in group)
        classes[kind] = dict(passed=passed, total=len(group), score_pct=round(100*passed/len(group), 1) if group else None)

    def average(kinds):
        values = [value for k in kinds if (value := classes[k]['score_pct']) is not None]
        return round(mean(values), 1) if values else None

    cap = average(CLASSES) or 0.0
    ok = [r for r in rows if r['outcome'] == 'answered']
    rel = round(100 * len(ok) / len(rows), 1)
    errors = dict(http_429=0, http_5xx=0, timeout=0, length_truncated=0, other=0)
    for r in rows:
        if r['outcome'] != 'answered':
            errors['length_truncated' if r['outcome'] == 'token_limit' else r['outcome'].lower()] += 1
    latencies = sorted(r['ms'] for r in rows)
    speeds = [1000*r['output_tokens']/r['ms'] for r in ok if r['ms'] > 0]
    passes = sum(r['correct'] for r in rows)
    cost = sum(r['input_tokens'] + r['output_tokens'] for r in rows) / max(1, passes)
    speed = dict(p50_ms=median(latencies), p95_ms=latencies[math.ceil(.95*len(rows))-1],
                 avg_tok_per_s=round(mean(speeds), 1) if speeds else 0, avg_tokens_per_pass=round(cost, 1))
    router = provider == 'alias' or model in ('openrouter/free', 'kilo-auto/free')
    substitution = dict(checked=sum(bool(r['actual']) for r in rows), substituted_count=sum(r['substituted'] for r in rows),
                        is_meta_router=router, served_models=sorted({
                            (r['served_provider'] + '/' if r.get('served_provider') else '') + r['actual']
                            for r in rows if r['actual']}))
    capacity = FREE_CAPACITY_META.get(provider.removesuffix('-free'), {})
    mode = capacity.get('capacity_mode')
    daily = None
    label = {'alias_pool': 'alias-pool', 'local_unlimited': 'local', 'queue_bound': 'queue-bound'}.get(mode, 'unknown')
    if 'rpd' in capacity and mode != 'queue_bound':
        rpd = capacity.get('funded_rpd', capacity['rpd']) if funded else capacity['rpd']
        daily = round(cap/100 * rel/100 * min(rpd, capacity.get('tpd', math.inf)/max(1, cost)), 1)
        label = 'estimated'
    return dict(provider=provider, model=model, classes=classes, capability_pct=cap, reliability_pct=rel,
                role_scores={k: average(v) for k, v in ROLES.items()}, error_counts=errors, substitution=substitution,
                speed=speed, daily_yield=daily, yield_label=label, tier=tier(cap, rel))


def save(path, data):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, indent=2), encoding='utf-8')
    tmp.replace(path)


def score(path, root, funded=False):
    classes = {c['id']: c['class'] for c in load_suite()}
    groups = defaultdict(list)
    for row in json.loads(path.read_bytes())['results']['results']:
        record = normalize(row, classes)
        groups[record['provider'], record['requested']].append(record)
    if not groups:
        raise ValueError('Empty evaluation')
    card = root / 'evals/scorecard.json'
    card.parent.mkdir(parents=True, exist_ok=True)
    models = json.loads(card.read_bytes()) if card.exists() else {}
    run_id = path.parent.name
    now = datetime.now(timezone.utc).isoformat()
    with (root / 'eval-results.jsonl').open('a', encoding='utf-8') as stream:
        for (provider, model), rows in groups.items():
            item = summarize(provider, model, rows, funded)
            route = model if provider == 'alias' else provider+'/'+model
            models[route] = dict(item, eval_run_id=run_id, utc=now)
            for row in rows:
                source = (row['served_provider'] or 'bifrost-alias') if provider == 'alias' else provider
                row.update(utc=now, eval_run_id=run_id, tier_grade=item['tier'], capability_pct=item['capability_pct'],
                           provider='local-main' if source == 'local-llama-swap' else source.removesuffix('-free'))
                print(json.dumps(row), file=stream)
    save(card, models)
    return models


def render(models):
    width = max([39, *(len(r) for r in models)])
    print(f"{'Tier':4} {'Provider / Model':{width}}  Cap%  Rel%  Code  JSON   Rev  Tool  LCtx   Ops     p50   Tok/s      Yield/d")
    for route, m in sorted(models.items(), key=lambda x: ('S A B C Drop'.split().index(x[1]['tier']), -x[1]['capability_pct'])):
        values = [m['capability_pct'], m['reliability_pct']] + [m['classes'][k]['score_pct'] for k in CLASSES]
        cells = ''.join('     -' if v is None else f'{v:6.1f}' for v in values)
        speed = m['speed']
        daily = m['yield_label'] if m['daily_yield'] is None else m['daily_yield']
        name = route.encode('ascii', 'replace').decode()
        print(f"{m['tier']:4} {name:{width}}{cells}{speed['p50_ms']:8.0f}{speed['avg_tok_per_s']:8.1f}  {daily!s:>11}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=['list', 'generate-promptfoo', 'run-native', 'score', 'render'])
    parser.add_argument('--data-dir', type=Path, required=True)
    parser.add_argument('--tier', choices=['free-cloud', 'local-only'], default='free-cloud')
    parser.add_argument('--models', nargs='+', default=[])
    parser.add_argument('--classes', nargs='+', default=[])
    parser.add_argument('--quick', action='store_true')
    parser.add_argument('--approve-gpu', action='store_true')
    parser.add_argument('--funded', action='store_true', help='Use funded OpenRouter request estimate')
    parser.add_argument('--base-url')
    parser.add_argument('--results', type=Path)
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()
    if args.command == 'score':
        if not args.results:
            parser.error('--results required')
        score(args.results, args.data_dir, args.funded)
    elif args.command == 'render':
        path = args.data_dir / 'evals/scorecard.json'
        models = json.loads(path.read_bytes()) if path.exists() else {}
        print(json.dumps(models)) if args.json else render(models)
    elif args.command == 'list':
        print(json.dumps(configuration(args), indent=None if args.json else 2))
    else:
        if args.tier == 'local-only' and not args.approve_gpu:
            parser.error('Local runs require --approve-gpu')
        config = configuration(args)
        directory = args.data_dir / 'evals/runs' / uuid.uuid4().hex
        directory.mkdir(parents=True)
        save(directory / 'promptfooconfig.yaml', config)
        if args.command == 'run-native':
            save(directory / 'results.json', native(config))
        print(directory.resolve())


if __name__ == '__main__':
    main()
