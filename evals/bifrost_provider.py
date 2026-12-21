"""Direct HTTPConnection: no proxy lookup, DNS for localhost, or redirect following."""
import http.client
import json
import os
import re
import time
from urllib.parse import urlsplit


def endpoint(url):
    if not re.fullmatch(r'https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]+)?/?', url):
        raise ValueError('Loopback origin required')
    parts = urlsplit(url)
    if parts.port == 0:
        raise ValueError('Invalid port')
    return parts


def call_api(prompt, options, context):
    cfg = options.get('config', options)
    provider, sep, model = cfg['model'].partition('/')
    if not sep:
        provider, model = 'alias', cfg['model']
    meta = dict(provider=provider, requested_model=model, served_model=None, substituted=False,
                http_status=None, finish_reason=None, reasoning_tokens=0, error_kind=None)
    usage = dict(total=0, prompt=0, completion=0)
    result = dict(output='', tokenUsage=usage, metadata=meta)
    start = time.monotonic()
    conn = None
    key = os.environ.get('EVAL_BIFROST_VK')
    error = None
    try:
        url = endpoint(cfg.get('base_url', 'http://127.0.0.1:8080'))
        if not key or not model:
            raise ValueError('Missing configuration')
        transport = http.client.HTTPSConnection if url.scheme == 'https' else http.client.HTTPConnection
        conn = transport('127.0.0.1' if url.hostname == 'localhost' else url.hostname, url.port,
                         timeout=cfg.get('timeout', 120))
        body = dict(model=cfg['model'], messages=[dict(role='user', content=prompt)], temperature=0,
                    max_tokens=int(context.get('vars', {}).get('max_tokens', 512)))
        conn.request('POST', '/v1/chat/completions', json.dumps(body),
                     {'Content-Type': 'application/json', 'x-bf-vk': key})
        response = conn.getresponse()
        meta['http_status'] = status = response.status
        if not 200 <= status < 300:
            error = 'HTTP_5xx' if 500 <= status < 600 else f'HTTP_{status}'
        else:
            data = json.loads(response.read(4_000_000))
            choice = data['choices'][0]
            routing = (data.get('extra_fields') or {}).get('routing_info') or {}
            if isinstance(routing.get('provider'), str):
                meta['served_provider'] = routing['provider']
            served = routing.get('model') or data.get('model')
            content = choice['message'].get('content') or ''
            finish = choice.get('finish_reason')
            if any(not isinstance(v, str) for v in (content, served or '', finish or '')):
                raise ValueError('Invalid response')
            tokens = data.get('usage') or {}
            usage['prompt'] = int(tokens.get('prompt_tokens') or 0)
            usage['completion'] = int(tokens.get('completion_tokens') or 0)
            usage['total'] = int(tokens.get('total_tokens') or sum(usage.values()))
            details = tokens.get('completion_tokens_details') or {}
            meta.update(served_model=served, substituted=bool(provider != 'alias' and served and served not in (model, cfg['model'])),
                        finish_reason=finish, reasoning_tokens=int(details.get('reasoning_tokens') or 0))
            result['output'] = content
    except TimeoutError:
        error = 'timeout'
    except (OSError, http.client.HTTPException):
        error = 'connection'
    except (KeyError, IndexError, TypeError, AttributeError, ValueError, OverflowError, RecursionError):
        error = 'invalid_config_or_response'
    finally:
        if conn:
            conn.close()
        meta['latency_ms'] = round((time.monotonic() - start) * 1000, 2)
    if key and any(key in str(value) for value in [result['output'], *meta.values()]):
        error = 'redacted'
        for field in ('provider', 'requested_model', 'served_model', 'served_provider', 'finish_reason'):
            if key in str(meta.get(field)):
                meta[field] = None
    if error:
        result.update(output='', error=error)
        meta['error_kind'] = error
    return result
