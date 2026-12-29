"""CurrentUser DPAPI and authenticated, direct loopback probes."""
import ctypes as c
import os
from pathlib import Path
import re
import secrets
import tempfile
from typing import Any
import urllib.request as http

import bifrost_bootstrap as bf
from . import local_stack


class _Blob(c.Structure):
    _fields_ = [('size', c.c_uint32), ('data', c.c_void_p)]


if os.name == 'nt':
    for _fn in (c.windll.crypt32.CryptProtectData, c.windll.crypt32.CryptUnprotectData):
        _fn.argtypes = [c.POINTER(_Blob), c.c_void_p, c.c_void_p, c.c_void_p,
                        c.c_void_p, c.c_uint32, c.POINTER(_Blob)]
        _fn.restype = c.c_int
    c.windll.kernel32.LocalFree.argtypes = [c.c_void_p]
    c.windll.kernel32.LocalFree.restype = c.c_void_p


def _crypt(data, protect):
    raw = c.create_string_buffer(data)
    source, out = _Blob(len(data), c.addressof(raw)), _Blob()
    lib = c.windll.crypt32
    fn = lib.CryptProtectData if protect else lib.CryptUnprotectData
    try:
        if not fn(c.byref(source), None, None, None, None, 1, c.byref(out)):
            raise c.WinError()
        return c.string_at(out.data, out.size)
    finally:
        c.memset(raw, 0, len(data))
        if out.data:
            c.memset(out.data, 0, out.size)
            c.windll.kernel32.LocalFree(c.c_void_p(out.data))


def _text(path):
    data = path.read_bytes()
    return data.decode('utf-16' if data.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig').strip()


def unprotect_ps_dpapi(path: Path) -> str | None:
    if os.name != 'nt' or not path.is_file():
        return None
    return _crypt(bytes.fromhex(_text(path)), False).decode('utf-16-le')


def seal_ps_dpapi(path: Path, plaintext: str) -> None:
    encrypted = _crypt(plaintext.encode('utf-16-le'), True).hex()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix='.tmp', delete=False) as tmp:
        name = Path(tmp.name)
    try:
        name.write_bytes(encrypted.encode('ascii'))
        os.replace(name, path)
    finally:
        name.unlink(missing_ok=True)


def load_swap_key(data_dir: Path) -> str | None:
    return os.getenv('MAIN_SWAP_KEY') or unprotect_ps_dpapi(data_dir / 'llama-swap/api-key.dpapi')


def load_bifrost_auth(data_dir: Path) -> tuple[str | None, str | None, str | None]:
    base = data_dir / 'bifrost'
    user, password, token = (*bf._admin(), os.getenv('BIFROST_SETUP_TOKEN'))
    if user and password or token:
        return user, password, token
    path = base / 'admin-user.txt'
    if path.is_file():
        user, password = _text(path), unprotect_ps_dpapi(base / 'admin-pass.dpapi')
        if user and password:
            return user, password, None
    return None, None, unprotect_ps_dpapi(base / 'setup-token.dpapi')


def load_or_init_daemon_token(data_dir: Path) -> str:
    path = data_dir / 'daemon/api-token.dpapi'
    token = os.getenv('PROVIDER_ROUTER_DAEMON_TOKEN') or unprotect_ps_dpapi(path)
    if not token:
        token = secrets.token_hex(32)
        if os.name == 'nt':
            seal_ps_dpapi(path, token)
    return token


def _origin(url):
    base = local_stack._local_origin(url)
    if not base:
        raise ValueError('loopback origin required')
    return base


def poll_bifrost_live(url: str, data_dir: Path) -> dict[str, Any]:
    base = _origin(url)
    try:
        user, password, token = load_bifrost_auth(data_dir)
        if user and password and not all(bf._admin()):
            # request() only supports environment admin credentials; never mutate process env.
            session = bf._send(base, {}, '/api/session/login', 'POST', dict(username=user, password=password))
            text = bf._send(base, {'Authorization': 'Bearer ' + session}, '/metrics', 'GET', None)
        else:
            text = bf.request(base, token, '/metrics')
        return dict(url=base, online=True, metrics=bf.parse_prometheus_metrics(text))
    except Exception:
        return dict(url=base, online=False)


def poll_swap_live(url: str, data_dir: Path) -> dict[str, Any]:
    base = _origin(url)
    try:
        key = load_swap_key(data_dir)
        if key:
            return dict(local_stack._swap_snapshot(base, key), url=base)
    except Exception:
        pass
    return dict(url=base, online=False)


def swap_action(url: str, data_dir: Path, action: str, model: str = '') -> dict[str, Any]:
    base = _origin(url)
    if action not in ('pause', 'resume', 'unload') or not isinstance(model, str):
        raise ValueError('invalid action')
    if model and (action != 'unload' or not re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9_.:-]{0,254}', model)):
        raise ValueError('invalid model')
    key = load_swap_key(data_dir)
    if not key:
        raise RuntimeError('swap unavailable')
    path = base + '/api/models/' + action + ('/' + model if model else '')
    req = http.Request(path, headers={'Authorization': 'Bearer ' + key}, method='POST')
    with http.build_opener(http.ProxyHandler({}), local_stack._NoRedirect()).open(req, timeout=3):
        return {'ok': True}