"""Bootstrap a dedicated Bifrost transports/v2.9.2 app directory.

OpenAI appends /v1/chat/completions verbatim: preserve /api for OpenRouter,
/openai for Groq, no prefix for NVIDIA. Use explicit overrides
for nonstandard paths. Recheck free eligibility before enabling providers.
Never send a cross-tier fallback. Both non-chat routes need upstream Responses.
"""
import argparse
from contextlib import contextmanager
import http.client
from http.cookies import SimpleCookie
import http.server
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

FLAGS = ('enable_logging', 'disable_content_logging', 'enforce_governance_header')
METADATA = {'pricing.json': 'https://getbifrost.ai/datasheet',
            'params.json': 'https://getbifrost.ai/datasheet/model-parameters'}
LOOPBACK = ('127.0.0.1', '::1')
TIERS = {'local-only': 'local', 'free-cloud': 'free-cloud'}


def protocol(provider, path):
    if path == '/v1/chat/completions':
        return {}
    if provider.get('supports_responses') is True:
        if path == '/v1/responses':
            return {}
        if path == '/anthropic/v1/messages':
            return {'anthropic-version': '2023-06-01'}
    raise ValueError('Unsupported path or upstream capability')


def verify_served_model(requested, response_json):
    """Pass the upstream ID including model namespace, without routing prefix."""
    served = response_json.get('model')
    return {'requested': requested, 'served': served,
            'substituted': served != requested if served else None}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def normalize_bare_origin(url: str, *, allow_account=False) -> str:
    if '{account_id}' in url:
        require(allow_account and url.startswith('https://') and url.count('{account_id}') == 1
                and '{account_id}' in urlsplit(url).path.split('/'), 'Invalid account placeholder')
        normalize_bare_origin(url.replace('{account_id}', 'account'))
        return url.rstrip('/')
    u = urlsplit(url)
    require(u.hostname and u.username is None and u.port != 0 and
            (u.scheme == 'https' or u.hostname in LOOPBACK) and
            re.fullmatch(r'https?://[a-zA-Z0-9.\[\]:-]+(?:/[\w.-]+)*/?', url) and
            not any(p.lower() in ('.', '..', 'v1') for p in u.path.split('/')) and
            not u.path.rstrip('/').lower().endswith('/v1beta/openai'),
            'Use HTTPS or loopback, without a /v1 suffix')
    return url.rstrip('/')


def resolve_provider_base_url(name, raw_url, env_keys):
    if '{account_id}' not in raw_url:
        return normalize_bare_origin(raw_url)
    normalize_bare_origin(raw_url, allow_account=True)
    acct = env_keys.get('BIFROST_ACCOUNT_ID_' + name) or env_keys.get('CLOUDFLARE_ACCOUNT_ID')
    require(isinstance(acct, str) and re.fullmatch('[a-fA-F0-9]{16,64}', acct), 'Invalid account ID')
    return normalize_bare_origin(raw_url.replace('{account_id}', acct))


def source(p):
    return p.get('api_key_source', {'env': p.get('api_key_env')})


def validate_spec(spec: dict):
    require(set(spec) <= {'gateway', 'providers', 'virtual_keys', 'routing_aliases', 'loopback_fixtures'},
            'Unexpected spec field')
    g, providers, keys = spec['gateway'], spec['providers'], spec['virtual_keys']
    require(g['host'] == '127.0.0.1' and type(g['port']) is int and 0 < g['port'] <= 65535
            and g['pricing_cache_dir'] == 'cache' and all(g[k] is True for k in FLAGS),
            'Unsafe gateway settings')
    require(set(keys) == set(TIERS), 'Both isolated keys required')
    endpoints = set()
    for name, p in providers.items():
        net = p['network_config']
        u = urlsplit(normalize_bare_origin(net['base_url'], allow_account=p['tier'] == 'free-cloud'))
        require(re.fullmatch('[a-z][a-z0-9-]*', name) and p['base_provider_type'] == 'openai'
                and net['max_retries'] == 0 and set(net) == {'base_url', 'max_retries'}
                and set(p) <= {'tier', 'base_provider_type', 'network_config', 'supports_responses',
                               'allowed_models', 'api_key_env', 'api_key_source', 'is_key_less',
                               'request_path_overrides', 'freepool_id'}, 'Invalid provider')
        local = p['tier'] == 'local'
        require(p['tier'] in TIERS.values() and (u.hostname in LOOPBACK) ==
                (local or spec.get('loopback_fixtures') is True), 'Invalid tier endpoint')
        endpoint = (u.hostname, u.port or (443 if u.scheme == 'https' else 80))
        require(endpoint not in endpoints, 'Shared provider endpoint')
        endpoints.add(endpoint)
        models = p['allowed_models']
        require(isinstance(models, list) and models and all(isinstance(m, str) and m.strip()
                and (local or not re.search(r'[?*]', m)) for m in models), 'Explicit models required')
        if 'request_path_overrides' in p:
            paths = p['request_path_overrides']
            require(isinstance(paths, dict) and paths and set(paths) <= {
                'chat_completion', 'chat_completion_stream', 'responses', 'responses_stream', 'list_models'
            } and all(isinstance(path, str) and re.fullmatch(r'/[A-Za-z0-9._/-]+', path)
                      and '..' not in path and '//' not in path for path in paths.values()),
                    'Invalid request path overrides')
        if 'freepool_id' in p:
            require(not local and isinstance(p['freepool_id'], str) and
                    re.fullmatch('[a-z0-9-]+', p['freepool_id']), 'Invalid FreePool ID')
        require(type(p.get('is_key_less', False)) is bool, 'Invalid keyless flag')
        if p.get('is_key_less'):
            require(not local and 'api_key_env' not in p and 'api_key_source' not in p,
                    'Keyless requires free-cloud without credentials')
            continue
        src = source(p)
        if isinstance(src, dict) and 'env' in src:
            require(not str(src['env']).upper().startswith('BIFROST_'), 'Reserved credential source')
        require(not ('api_key_source' in p and 'api_key_env' in p) and isinstance(src, dict)
                and (set(src) == {'env'} and re.fullmatch('[A-Za-z_][A-Za-z0-9_]*', src['env'] or '')
                     or set(src) == {'freepool_dpapi'} and not local and
                     re.fullmatch('[a-z0-9-]+', src['freepool_dpapi'])), 'Invalid credential source')
    for name, tier in TIERS.items():
        vk = keys[name]
        names = vk['allowed_providers']
        require(vk['tier'] == tier and isinstance(names, list) and names and len(set(names)) == len(names)
                and set(names) == {n for n, p in providers.items() if p['tier'] == tier}
                and set(vk) <= {'tier', 'allowed_providers', 'allowed_models', 'request_max_limit',
                                'request_reset_duration'}, 'Invalid provider isolation')
        if tier == 'free-cloud':
            require(isinstance(vk['allowed_models'], list) and set(vk['allowed_models']) ==
                    {m for n in names for m in providers[n]['allowed_models']}, 'Cloud allowlist mismatch')
            require(type(vk['request_max_limit']) is int and vk['request_max_limit'] > 0 and
                    re.fullmatch('[1-9][0-9]*[smh]', vk['request_reset_duration']), 'Invalid cap')
    aliases = spec.get('routing_aliases', {})
    require(isinstance(aliases, dict), 'Invalid routing aliases')
    cloud = keys['free-cloud']
    for name, rule in aliases.items():
        require(isinstance(name, str) and re.fullmatch('free-[a-z0-9-]{0,59}', name), 'Invalid alias name')
        require(isinstance(rule, dict) and set(rule) <= {'description', 'priority', 'virtual_key', 'primary', 'fallbacks'}
                and rule.get('virtual_key') == 'free-cloud' and isinstance(rule.get('description', ''), str)
                and len(rule.get('description', '')) <= 200 and type(rule.get('priority')) is int
                and 0 <= rule['priority'] <= 1000 and isinstance(rule.get('fallbacks'), list), 'Invalid alias rule')
        seen = set()
        for route in [rule.get('primary'), *rule['fallbacks']]:
            require(isinstance(route, str) and route not in seen, 'Invalid or duplicate alias route')
            seen.add(route)
            provider, _, model = route.partition('/')
            require(provider != 'local-llama-swap' and provider in cloud['allowed_providers']
                    and providers[provider]['tier'] == 'free-cloud' and model in providers[provider]['allowed_models']
                    and model in cloud['allowed_models'], 'Alias route outside cloud allowlist')
    return spec


def render_bifrost_config(spec: dict, metadata_url=None):
    validate_spec(spec)
    port = spec['gateway']['port']
    origins = [f'http://127.0.0.1:{port}', f'http://localhost:{port}']
    pricing: dict = dict(mcp_library_sync_interval=0, live_models_sync_interval=0)
    if metadata_url:
        base = normalize_bare_origin(metadata_url)
        require(urlsplit(base).hostname in LOOPBACK, 'Local metadata required')
        pricing.update(pricing_url=base + '/pricing.json', model_parameters_url=base + '/params.json')
    return dict(client=dict({k: True for k in FLAGS}, allowed_origins=origins), framework=dict(pricing=pricing))


def _admin():
    return os.getenv('BIFROST_ADMIN_USERNAME'), os.getenv('BIFROST_ADMIN_PASSWORD')


def request(base_url, token, path, method='GET', data=None, *, session=None):
    user, password = _admin()
    if user and password and (path.startswith('/api/') or path == '/metrics'):
        if session is None:
            session = {}
        if base_url not in session:
            session[base_url] = _send(base_url, {}, '/api/session/login', 'POST',
                                      dict(username=user, password=password))
        headers = {'Authorization': 'Bearer ' + session[base_url]}
    else:
        headers = {'X-Bifrost-Setup-Token': token or ''}
    return _send(base_url, headers, path, method, data)


def _send(base_url, headers, path, method, data):
    # No environment proxies, redirects or server error bodies.
    u = urlsplit(normalize_bare_origin(base_url))
    require(u.hostname in LOOPBACK and u.scheme == 'http' and not u.path, 'Loopback API required')
    conn = http.client.HTTPConnection(str(u.hostname), u.port, timeout=15)
    try:
        conn.request(method, path, json.dumps(data) if data is not None else None,
                     {**headers, 'Content-Type': 'application/json'})
        resp = conn.getresponse()
        if not 200 <= resp.status < 300:
            raise RuntimeError(f'{method} {path} returned HTTP {resp.status}')
        if path == '/api/session/login':
            # v2.9.2 returns only a message in JSON; the session is an HTTP cookie.
            cookies = SimpleCookie()
            for header in resp.headers.get_all('Set-Cookie', []):
                cookies.load(header)
            require('token' in cookies and cookies['token'].value, 'Missing admin session')
            return cookies['token'].value
        body = resp.read().decode()
        return body if path == '/metrics' else json.loads(body or '{}')
    finally:
        conn.close()


def provision(base_url, setup_token, spec, env_keys, *, emit_keys=False):
    validate_spec(spec)
    require(setup_token or all(_admin()), 'Setup token required')
    session = {}

    def api(path, *args):
        return request(base_url, setup_token, path, *args, session=session)

    def upsert(path, payload, ident):
        return api(path + '/' + str(ident), 'PUT', payload) if ident else api(path, 'POST', payload)

    providers = spec['providers']
    urls = {n: resolve_provider_base_url(n, p['network_config']['base_url'], env_keys)
            for n, p in providers.items()}
    credentials = {}
    for name, p in providers.items():
        if p.get('is_key_less'):
            continue
        credentials[name] = env_keys.get(source(p).get('env', 'BIFROST_DPAPI_' + name))
        require(credentials[name] and credentials[name] != setup_token, 'Invalid provider credential: ' + name)
    existing = {p['name']: p for p in api('/api/providers')['providers']}
    vk_path = '/api/governance/virtual-keys'
    page = api(vk_path)
    rows = page['virtual_keys'] or []
    current = {v['name']: v['id'] for v in rows}
    require(len(current) == page.get('total_count', len(rows)), 'Ambiguous or truncated keys')
    require(not any(v.get('is_active') is False and v['name'] in TIERS for v in rows),
            'Refusing to reactivate a disabled virtual key')
    for name, p in providers.items():
        path = '/api/providers/' + name
        net = dict(p['network_config'], base_url=urls[name])
        if name in existing:
            require(existing[name]['network_config']['base_url'].rstrip('/') == net['base_url'],
                    'Refusing endpoint reassignment; use a new provider name')
        keyless = p.get('is_key_less', False)
        if keyless and name in existing:
            require(api(path + '/keys')['keys'] in (None, []), 'Unexpected key on keyless provider')
        custom: dict = dict(base_provider_type='openai')
        if keyless:
            custom['is_key_less'] = True
        if 'request_path_overrides' in p:
            custom['request_path_overrides'] = dict(p['request_path_overrides'])
        payload = dict(provider=name, network_config=net, custom_provider_config=custom,
                       concurrency_and_buffer_size=dict(concurrency=8, buffer_size=64))
        upsert('/api/providers', payload, name if name in existing else None)
        saved_provider = api(path)
        actual_custom = saved_provider.get('custom_provider_config') or {}
        require(saved_provider['network_config']['base_url'] == net['base_url']
                and actual_custom.get('base_provider_type') == 'openai'
                and actual_custom.get('is_key_less', False) is keyless
                and (actual_custom.get('request_path_overrides') or {}) == p.get('request_path_overrides', {}),
                'Provider readback failed')
        # v2.9.2 ignores inline keys on create and rejects them on update.
        path += '/keys'
        rows = api(path)['keys']
        if keyless:
            require(rows in (None, []), 'Unexpected key on keyless provider')
            continue
        rows = rows or []
        require(not rows or len(rows) == 1 and rows[0]['name'] == name, 'Unmanaged provider keys')
        upsert(path, dict(name=name, value=credentials[name], models=p['allowed_models'], weight=1,
                          enabled=True), rows[0]['id'] if rows else None)
        require([k['name'] for k in api(path)['keys']] == [name], 'Key readback failed')

    def rules(items):
        return sorted((x['provider'], sorted(x['allowed_models'])) for x in items)

    result = {}
    for name, vk in spec['virtual_keys'].items():
        configs = [dict(provider=n, weight=1, allowed_models=providers[n]['allowed_models'],
                        key_ids=[] if providers[n].get('is_key_less') else ['*'])
                   for n in vk['allowed_providers']]
        payload: dict = dict(name=name, provider_configs=configs, allow_all_providers=False, is_active=True)
        if name == 'free-cloud':
            payload['rate_limit'] = {k: vk[k] for k in ('request_max_limit', 'request_reset_duration')}
        saved = upsert(vk_path, payload, current.get(name))['virtual_key']
        ident = saved.get('id') or current.get(name)
        require(ident, 'Missing virtual key ID')
        current[name] = ident
        actual = api(vk_path + '/' + str(ident))['virtual_key']
        require(not actual.get('allow_all_providers') and rules(actual['provider_configs']) == rules(configs),
                'Virtual key scope mismatch')
        for config in actual['provider_configs']:
            if providers[config['provider']].get('is_key_less'):
                require(config.get('allow_all_keys') is False and not config.get('key_ids'),
                        'Keyless virtual key scope mismatch')
        for k, v in payload.get('rate_limit', {}).items():
            require(actual['rate_limit'][k] == v, 'Rate cap mismatch')
        result[name] = (saved.get('value') or actual.get('value')) if emit_keys else '***'
    # Even a spec without aliases must retire previously managed rules.
    path = '/api/governance/routing-rules'
    page = api(path)
    rows = page if isinstance(page, list) else page['rules'] or []
    scope = current['free-cloud']
    managed = {}
    for row in rows:
        if row.get('scope') != 'virtual_key' or row.get('scope_id') != scope:
            continue
        name = row.get('name') or ''
        if name.startswith('free-'):
            require(name not in managed and row.get('id'), 'Ambiguous routing rule')
            managed[name] = row['id']
    for name, rule in spec.get('routing_aliases', {}).items():
        provider, _, model = rule['primary'].partition('/')
        payload = dict(name=name, description=rule.get('description', ''), enabled=True,
                       cel_expression=f'model == "{name}"', targets=[dict(provider=provider, model=model, weight=1.0)],
                       fallbacks=list(rule['fallbacks']), scope='virtual_key', scope_id=scope,
                       chain_rule=False, priority=rule['priority'])
        upsert(path, payload, managed.pop(name, None))
    for ident in managed.values():
        api(path + '/' + str(ident), 'DELETE')
    return result


COUNTERS = {'success_requests_total': 'success', 'input_tokens_total': 'input_tokens',
            'output_tokens_total': 'output_tokens', 'upstream_latency_seconds_sum': 'seconds',
            'upstream_latency_seconds_count': 'samples'}
LABEL = re.compile(r'(\w+)=("(?:[^"\\]|\\.)*")')


def parse_prometheus_metrics(text: str) -> dict:
    """Aggregate attempts by provider then model, dropping all key/user labels."""
    summary, up = {}, {}
    for line in text.splitlines():
        if not line.startswith('bifrost_'):
            continue
        name, _, rest = line[8:].partition('{')
        if name not in COUNTERS and name not in ('error_requests_total', 'provider_key_up'):
            continue
        labels, _, number = rest.rpartition('}')
        tags = {k: json.loads(v) for k, v in LABEL.findall(labels)}
        provider = tags.get('provider', '')
        value = float(number.split()[0])
        models = summary.setdefault(provider, {})
        if name == 'provider_key_up':
            up[provider] = up.get(provider, 0) + int(value == 1)
            continue
        row = models.setdefault(tags.get('model', ''), dict(success=0, input_tokens=0, output_tokens=0,
            provider_rate_limited_429=0, policy_rate_limited_429=0, other_errors=0, seconds=0, samples=0))
        field = COUNTERS.get(name, 'other_errors')
        if (name == 'error_requests_total' and tags.get('status_code') == '429' and
                tags.get('error_type') in ('provider_rate_limited', 'policy_rate_limited')):
            field = tags['error_type'] + '_429'
        row[field] += value
    for provider, models in summary.items():
        if not models:
            models[''] = dict(success=0, input_tokens=0, output_tokens=0, provider_rate_limited_429=0,
                              policy_rate_limited_429=0, other_errors=0, seconds=0, samples=0)
        for row in models.values():
            count, seconds = row.pop('samples'), row.pop('seconds')
            row['avg_upstream_latency_ms'] = 1000 * seconds / count if count else None
            row['keys_up'] = up.get(provider)
    return summary


def cache_metadata(directory):
    directory.mkdir(parents=True, exist_ok=True)
    for name, url in METADATA.items():
        req = Request(url, headers={'User-Agent': 'provider-router/1.0', 'Accept': 'application/json'})
        with urlopen(req, timeout=60) as response:
            data = response.read()
        require(isinstance(json.loads(data), (dict, list)), 'Invalid metadata')
        tmp = directory / (name + '.part')
        tmp.write_bytes(data)
        tmp.replace(directory / name)


@contextmanager
def metadata_server(directory):
    if not directory:
        yield None
        return
    files = {'/' + name: (directory / name).read_bytes() for name in METADATA}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            if self.path not in files:
                return self.send_error(404)
            data = files[self.path]
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}'
        finally:
            server.shutdown()
            thread.join()


def start(args, spec, token):
    app = args.app_dir.resolve()
    app.mkdir(parents=True, exist_ok=True)
    u = urlsplit(args.base_url)
    require(u.hostname in LOOPBACK and u.port, 'Invalid management listener')
    with metadata_server(args.cache_dir) as url:
        config = render_bifrost_config(spec, url)
        (app / 'config.json').write_text(json.dumps(config), encoding='utf8')
        env = {k: v for k, v in os.environ.items() if k.upper() in {
            'SYSTEMROOT', 'COMSPEC', 'SYSTEMDRIVE', 'WINDIR', 'PATH', 'TEMP', 'TMP',
            'BIFROST_SETUP_TOKEN', 'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY'}}
        env.update(APPDATA=str(app), LOCALAPPDATA=str(app), USERPROFILE=str(app),
                   HOME=str(app), BIFROST_DISABLE_TELEMETRY='true')
        child = subprocess.Popen([str(args.exe.resolve()), '-app-dir', str(app), '-host',
                                  args.host, '-port', str(u.port)], cwd=app, env=env,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline and child.poll() is None:
                try:
                    request(args.base_url, token, '/health')
                except (OSError, http.client.HTTPException, RuntimeError):
                    time.sleep(.15)
                    continue
                settings = request(args.base_url, token, '/api/config')['client_config']
                require(all(settings[k] is True for k in FLAGS), 'Unsafe effective gateway settings')
                require(child.poll() is None, 'Gateway exited')
                return {'pid': child.pid}
            raise RuntimeError('Gateway failed to become ready')
        except BaseException:
            child.kill()
            child.wait()
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    for action in ('validate-spec', 'render-config', 'provision', 'check-health', 'scrape-metrics',
                   'cache-metadata', 'start'):
        sub = actions.add_parser(action)
        if action in ('validate-spec', 'render-config', 'provision', 'start'):
            sub.add_argument('--spec', required=True, type=Path)
        if action in ('provision', 'check-health', 'scrape-metrics', 'start'):
            sub.add_argument('--base-url', default='http://127.0.0.1:8080')
        if action in ('cache-metadata', 'start'):
            sub.add_argument('--cache-dir', type=Path, required=action == 'cache-metadata')
        if action == 'start':
            sub.add_argument('--exe', required=True, type=Path)
            sub.add_argument('--app-dir', required=True, type=Path)
            sub.add_argument('--host', default='127.0.0.1', choices=['127.0.0.1', '0.0.0.0'])
        if action == 'render-config':
            sub.add_argument('--metadata-url')
            sub.add_argument('--output', type=Path)
        if action == 'provision':
            sub.add_argument('--emit-keys-json', action='store_true', help='Sensitive: DPAPI pipe only')
    args = parser.parse_args()
    spec = validate_spec(json.loads(args.spec.read_text(encoding='utf-8-sig'))) if hasattr(args, 'spec') else {}
    token = os.environ.get('BIFROST_SETUP_TOKEN', '')
    if args.action == 'start' or (args.action in ('provision', 'scrape-metrics') and not all(_admin())):
        require(token, 'Set BIFROST_SETUP_TOKEN')
    if args.action == 'render-config':
        config = render_bifrost_config(spec, args.metadata_url)
        if not args.output:
            return config
        args.output.write_text(json.dumps(config, indent=2), encoding='utf8')
    elif args.action == 'provision':
        return provision(args.base_url, token, spec, os.environ, emit_keys=args.emit_keys_json)
    elif args.action == 'check-health':
        request(args.base_url, token, '/health')
    elif args.action == 'scrape-metrics':
        return parse_prometheus_metrics(request(args.base_url, token, '/metrics'))
    elif args.action == 'cache-metadata':
        cache_metadata(args.cache_dir)
    elif args.action == 'start':
        return start(args, spec, token)
    return {'ok': True}


if __name__ == '__main__':
    try:
        print(json.dumps(main()))
    except Exception as exc:
        # Never echo arbitrary API bodies, environment values or configuration.
        sys.exit(str(exc) if type(exc) in (ValueError, RuntimeError) else type(exc).__name__)

