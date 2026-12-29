"""Loopback-only telemetry snapshot and bounded SSE fan-out."""
import argparse
from contextlib import closing
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import queue
import select
import signal
import socket
import sqlite3
import threading
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from .dpapi import load_or_init_daemon_token, poll_bifrost_live, poll_swap_live, swap_action
from .herdr import read_herdr_state
from .history import compute_gateway_deltas, compute_pace_metrics, query_quota_history
from .local_stack import load_local_hosts_config, read_llama_swap_status, read_bifrost_gateway
from .snapshot import collect_snapshot
from .teammates import read_teammates_db
from .timeutil import DEFAULT_TEAMMATES_DB, iso_utc, utc_now


HOSTS = ('localhost', '127.0.0.1', '::1')
ACTIONS = ('refresh', 'gaming-lock', 'unload-model', 'clear-cooldown')


def encode(obj):
    return json.dumps(obj, separators=(',', ':'), allow_nan=False).encode()


def _lease(base):
    # Serialize token creation and PID ownership even across different listen ports.
    handle = (base / 'daemon.lock').open('a+b')
    try:
        handle.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle
    except OSError:
        handle.close()
        raise


class DaemonState:
    def __init__(self, root, fast, slow):
        self.root, self.fast, self.slow = root, fast, slow
        self.db = root / 'usage-watch.sqlite3'
        self.lock = threading.RLock()
        self.clients = set()
        self.started = self.updated = self.next_full = monotonic()
        self.last_fast = self.last_full = None
        self.busy = False
        self.done, self.refresh, self.quick = (threading.Event() for _ in range(3))
        self.team = Path(os.getenv('PROVIDER_ROUTER_TEAMMATES_DB') or DEFAULT_TEAMMATES_DB)
        cfg_path = root / 'local-hosts.json'
        self.cfg = load_local_hosts_config(cfg_path)
        self.swap = (self.cfg['llama_swap'] or {}).get('url') or 'http://127.0.0.1:8090'
        self.bf = (self.cfg['bifrost'] or {}).get('url') or 'http://127.0.0.1:8080'
        hq = os.getenv('PROVIDER_ROUTER_HERDR_DIR') or self.cfg['herdr_dir']
        self.hq = Path(os.path.expandvars(hq)).expanduser() if hq else None
        self.signature = self.previous = None
        self.sampled = 0
        self.options = dict(data_dir=root, db_path=self.db, history_db=root / 'history.sqlite3',
            freepool_dir=root / 'FreePool', local_hosts_config=cfg_path, teammates_db=self.team, herdr_dir=self.hq)
        self.data = collect_snapshot(**self.options, no_network=True, write_latest_snapshot=False)
        local = self.data.get('local') or []
        self.data['llama_swap'] = next((x for x in local if x.get('id') == 'local-llama-swap'), {})
        self.data['bifrost'] = self.data.setdefault('gateway', None)
        self.data.update(pace=compute_pace_metrics(self.data.get('paid', []), utc_now()), gateway_deltas={})

    def health(self):
        with self.lock:
            return dict(ok=True, pid=os.getpid(), uptime_s=monotonic()-self.started, clients=len(self.clients),
                        last_fast_utc=self.last_fast, last_full_utc=self.last_full, poll_in_flight=self.busy)

    def snapshot(self):
        with self.lock:
            now = monotonic()
            return dict(self.data, daemon=dict(age_s=now-self.updated, fast_interval_s=self.fast,
                slow_interval_s=self.slow, next_full_s=max(0, self.next_full-now), poll_in_flight=self.busy))

    def publish(self, kind):
        for channel in self.clients:
            if channel.full():
                try:
                    channel.get_nowait()
                except queue.Empty:
                    pass
            channel.put_nowait((kind, self.snapshot()))

    def herdr(self):
        runs = self.hq / '.hq/runs' if self.hq else None
        paths = [runs, *runs.glob('*/*.json')] if runs and runs.is_dir() else []
        stamp = {}
        for path in paths:
            try:
                st = path.stat()
                stamp[path] = st.st_mtime_ns, st.st_size
            except FileNotFoundError:
                continue
        if stamp != self.signature:
            self.cached = read_herdr_state(self.hq)[0]
            self.signature = stamp
        return self.cached

    def poll(self, full):
        swap = poll_swap_live(self.swap, self.root)
        bf = poll_bifrost_live(self.bf, self.root)
        sample = monotonic()
        if full:
            fresh = collect_snapshot(**self.options, no_network=False, write_latest_snapshot=True,
                                     llama_swap_live=swap, bifrost_live=bf)
            fresh['pace'] = compute_pace_metrics(fresh.get('paid', []), utc_now())
        else:
            fresh = dict(teammates=read_teammates_db(self.team), herdr=self.herdr())
        with self.lock:
            if self.done.is_set():
                return
            data = fresh if full else dict(self.data, **fresh)
            local = data.get('local') or []
            old = next((item for item in local if item.get('id') == 'local-llama-swap'), {})
            if sample > self.sampled:
                gateway = read_bifrost_gateway(self.cfg['bifrost'], bf, no_network=True)
                gateway['configured_routes'] = (data.get('gateway') or {}).get('configured_routes')
                item = read_llama_swap_status(self.cfg['llama_swap'], swap, no_network=True,
                                               configured_models=old.get('configured_models'))
                deltas = compute_gateway_deltas(self.previous, bf, sample-self.sampled)
                self.previous, self.sampled = (bf if bf.get('online') else None), sample
            else:
                gateway, item, deltas = (self.data[k] for k in ('gateway', 'llama_swap', 'gateway_deltas'))
                routes = (data.get('gateway') or {}).get('configured_routes')
                if routes is not None:
                    gateway = dict(gateway or {}, configured_routes=routes)
                if old.get('configured_models') is not None and not item.get('configured_models'):
                    item = dict(item, configured_models=old['configured_models'])
                if full:
                    data.update(teammates=self.data['teammates'], herdr=self.data['herdr'])
            data.update(local=[x for x in local if x is not old] + [item], llama_swap=item,
                        gateway=gateway, bifrost=gateway, gateway_deltas=deltas)
            if full:
                self.updated = monotonic()
                self.last_full = iso_utc(utc_now())
                self.busy, self.next_full = False, self.updated + self.slow
            else:
                self.last_fast = iso_utc(utc_now())
            if full or self.data != data:
                self.data = data
                self.publish('full' if full else 'fast')

    def worker(self, full):
        wake, delay = (self.refresh, self.slow) if full else (self.quick, self.fast)
        if not full:
            wake.wait(delay)
        while not self.done.is_set():
            wake.clear()
            if full:
                with self.lock:
                    self.busy = True
            try:
                self.poll(full)
            except Exception as exc:
                print('Telemetry poll failed:', type(exc).__name__, flush=True)
                if full:
                    with self.lock:
                        self.busy, self.next_full = False, monotonic() + delay
            wake.wait(delay)

    def act(self, name, body):
        result = dict(ok=True, action=name)
        if name == 'clear-cooldown':
            slug = body.get('provider')
            if slug not in ('agy', 'codex', 'google', 'anthropic'):
                raise ValueError
            with closing(sqlite3.connect(self.db.resolve().as_uri() + '?mode=rw', uri=True, timeout=2)) as db:
                db.execute('DELETE FROM provider_cooldowns WHERE provider=?', (slug,))
                db.commit()
            self.refresh.set()
        elif name == 'refresh':
            self.refresh.set()
            result['queued'] = True
        elif name == 'gaming-lock':
            enable = body.get('enable')
            if not isinstance(enable, bool):
                raise ValueError
            for action in (('pause', 'unload') if enable else ('resume',)):
                swap_action(self.swap, self.root, action)
            result['enabled'] = enable
            self.quick.set()
        else:
            swap_action(self.swap, self.root, 'unload', body.get('model', ''))
            self.quick.set()
        return result


class Handler(BaseHTTPRequestHandler):
    timeout = 5

    def log_message(self, *args):
        pass  # Never log request lines or headers.

    def reply(self, status, payload=None):
        raw = encode(payload if payload is not None else {'ok': False})
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def events(self, state):
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Connection', 'keep-alive')
        self.end_headers()
        channel = queue.Queue(4)
        with state.lock:
            state.clients.add(channel)
            event, data = 'snapshot', state.snapshot()
        try:
            while not state.done.is_set():
                if event:
                    self.wfile.write(b'event: ' + event.encode() + b'\ndata: ' + encode(data) + b'\n\n')
                else:
                    self.wfile.write(b': keepalive\n\n')
                deadline = monotonic() + 15
                event = None
                while not state.done.is_set() and monotonic() < deadline:
                    try:
                        event, data = channel.get(timeout=min(1, max(0, deadline-monotonic())))
                        break
                    except queue.Empty:
                        if select.select([self.connection], [], [], 0)[0]:
                            return
        except OSError:
            pass
        finally:
            with state.lock:
                state.clients.discard(channel)

    def do_GET(self):
        state = self.server.state
        try:
            host = urlsplit('//' + self.headers.get('Host', ''))
            if host.hostname not in HOSTS or host.username is not None or self.headers.get('Origin'):
                return self.reply(403)
            url = urlsplit(self.path)
            if self.command == 'POST':
                return self.action(state, url.path)
            if url.path == '/health':
                return self.reply(200, state.health())
            if url.path == '/api/snapshot':
                return self.reply(200, state.snapshot())
            if url.path == '/api/history':
                q = parse_qs(url.query, max_num_fields=8)
                hours = float(q.get('hours', [24])[0])
                if not math.isfinite(hours):
                    raise ValueError('Non-finite hours')
                return self.reply(200, query_quota_history(state.db, hours=hours,
                                  max_points=int(q.get('max_points', [120])[0])))
            if url.path == '/api/events':
                return self.events(state)
            return self.reply(404)
        except (ValueError, RecursionError):
            self.reply(400)
        except Exception:
            self.reply(503)

    do_POST = do_GET

    def action(self, state, path):
        name = path.removeprefix('/api/action/')
        if not path.startswith('/api/action/') or name not in ACTIONS:
            return self.reply(404)
        auth = self.headers.get('Authorization', '').encode()
        if not hmac.compare_digest(auth, self.server.auth):
            return self.reply(401)
        length = int(self.headers.get('Content-Length', 0))
        if not 0 <= length <= 4096 or self.headers.get('Transfer-Encoding'):
            return self.reply(400)
        body = json.loads(self.rfile.read(length)) if length else {}
        if not isinstance(body, dict):
            return self.reply(400)
        with self.server.actions:
            self.reply(200, state.act(name, body))


class TelemetryDaemon:
    def __init__(self, data_dir, host='127.0.0.1', port=8085, fast_interval=3, slow_interval=60):
        if host not in HOSTS or not all(math.isfinite(x) and x > 0 for x in (fast_interval, slow_interval)):
            raise ValueError('invalid listen address or intervals')
        self.root = Path(data_dir)
        self.base = self.root / 'daemon'
        self.base.mkdir(parents=True, exist_ok=True)
        self.stop_file = self.base / 'stop'
        self.host = '127.0.0.1' if host == 'localhost' else host
        self.port = port
        self.intervals = fast_interval, slow_interval
        self.server = None

    def start(self):
        class Server(ThreadingHTTPServer):
            address_family = socket.AF_INET6 if self.host == '::1' else socket.AF_INET
            daemon_threads = True
            allow_reuse_address = False

            def handle_error(self, request, client_address):
                pass

        self.lease = _lease(self.base)
        server = None
        try:
            server = Server((self.host, self.port), Handler)
            self.port = server.server_port
            server.actions = threading.Lock()
            server.auth = b'Bearer ' + load_or_init_daemon_token(self.root).encode()
            self.state = server.state = DaemonState(self.root, *self.intervals)
            self.stop_file.unlink(missing_ok=True)
            (self.base / 'daemon.pid').write_text(str(os.getpid()), encoding='ascii')
            (self.base / 'daemon.json').write_bytes(encode(dict(pid=os.getpid(), host=self.host, port=self.port)))
            self.threads = [threading.Thread(target=self.state.worker, args=(full,), daemon=True) for full in (True, False)]
            self.http = threading.Thread(target=server.serve_forever, args=(.1,), daemon=True)
            self.http.start()
            self.server = server
            for thread in self.threads:
                thread.start()
        except Exception:
            if server:
                server.server_close()
            self.cleanup()
            raise
        return self

    def stop(self):
        if not self.server:
            return
        state = self.state
        state.done.set()
        state.refresh.set()
        state.quick.set()
        with state.lock:
            state.publish('stop')
        self.server.shutdown()
        self.server.server_close()
        self.http.join()
        for thread in self.threads:
            thread.join(timeout=3)
        self.server = None
        self.cleanup()

    def cleanup(self):
        try:
            for name in ('daemon.json', 'daemon.pid', 'stop'):
                (self.base / name).unlink(missing_ok=True)
        finally:
            self.lease.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--data-dir', required=True, type=Path)
    parser.add_argument('--listen', default='127.0.0.1:8085')
    parser.add_argument('--fast-interval', type=float, default=3)
    parser.add_argument('--slow-interval', type=float, default=60)
    parser.add_argument('--init-token', action='store_true')
    args = parser.parse_args()
    if args.init_token:
        base = args.data_dir / 'daemon'
        base.mkdir(parents=True, exist_ok=True)
        with _lease(base):
            load_or_init_daemon_token(args.data_dir)
        return
    host, _, port = args.listen.rpartition(':')
    daemon = TelemetryDaemon(args.data_dir, '::1' if host == '[::1]' else host, int(port),
                             args.fast_interval, args.slow_interval)
    quit_event = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: quit_event.set())
    daemon.start()
    try:
        while not quit_event.wait(.2) and not daemon.stop_file.exists():
            pass
    finally:
        daemon.stop()


if __name__ == '__main__':
    main()