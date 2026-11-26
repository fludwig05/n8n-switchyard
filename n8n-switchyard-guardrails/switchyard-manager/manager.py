"""Small, local-only API for a single supervised Switchyard server."""
import json
import os
import re
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CONFIGS = Path('/configs').resolve()
ROUTING_LOG = Path('/data/routing.jsonl')
ALLOWED_ORIGINS = set(os.environ.get('ALLOWED_ORIGINS', '').split(','))
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]*\.toml\Z')
LOCK = threading.Lock()
process = None
current_config = None


def config_path(name):
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError('Choose a listed .toml configuration')
    path = CONFIGS / name
    if not path.is_file() or path.is_symlink() or path.resolve().parent != CONFIGS:
        raise ValueError('Configuration does not exist')
    return path


def healthy():
    try:
        with urllib.request.urlopen('http://127.0.0.1:4000/health', timeout=1) as response:
            return response.status == 200
    except (OSError, urllib.error.URLError):
        return False


def status():
    return {
        'running': process is not None and process.poll() is None and healthy(),
        'config': current_config,
    }


def read_stats():
    with urllib.request.urlopen('http://127.0.0.1:4000/v1/stats', timeout=3) as response:
        return json.load(response)


def stop():
    global process, current_config
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    process = None
    current_config = None


class Handler(BaseHTTPRequestHandler):
    def origin_allowed(self):
        return (self.headers.get('Origin') in ALLOWED_ORIGINS
                and self.headers.get('Content-Type', '').split(';')[0] == 'application/json')

    def send_json(self, code, value):
        data = json.dumps(value).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == '/configs':
            names = sorted(p.name for p in CONFIGS.glob('*.toml') if p.is_file() and not p.is_symlink())
            self.send_json(200, {'configs': names})
        elif self.path == '/status':
            with LOCK:
                self.send_json(200, status())
        elif self.path == '/decisions':
            if not ROUTING_LOG.exists():
                self.send_json(200, {'decisions': []})
                return
            with ROUTING_LOG.open(encoding='utf-8') as log:
                lines = deque(log, maxlen=20)
            records = []
            for line in lines:
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
            self.send_json(200, {'decisions': records[::-1]})
        elif self.path == '/stats':
            with LOCK:
                if not status()['running']:
                    self.send_json(503, {'error': 'Switchyard is stopped'})
                    return
                try:
                    self.send_json(200, read_stats())
                except (OSError, ValueError) as exc:
                    self.send_json(502, {'error': str(exc)})
        else:
            self.send_json(404, {'error': 'Not found'})

    def do_POST(self):
        global process, current_config
        if self.path not in ('/start', '/stop'):
            self.send_json(404, {'error': 'Not found'})
            return
        if not self.origin_allowed():
            self.send_json(403, {'error': 'Request origin or content type rejected'})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 1 <= length <= 1024:
                raise ValueError('Invalid request size')
            payload = json.loads(self.rfile.read(length))
            if self.path == '/stop':
                with LOCK:
                    stop()
                    self.send_json(200, status())
                return
            requested = payload['config']
            path = config_path(requested)
            with LOCK:
                validation = subprocess.run(
                    ['switchyard-server', '--config', str(path), '--dry-run'],
                    capture_output=True, text=True, timeout=30, check=False,
                )
                if validation.returncode:
                    self.send_json(400, {'error': 'Configuration validation failed', 'details': (validation.stderr or validation.stdout)[-1000:]})
                    return
                if current_config == requested and status()['running']:
                    self.send_json(200, status())
                    return
                stop()
                process = subprocess.Popen(
                    ['switchyard-server', '--config', str(path), '--host', '0.0.0.0', '--port', '4000',
                     '--shutdown-timeout', '5s', '--routing-log-file', str(ROUTING_LOG)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
                )
                current_config = requested
                for _ in range(30):
                    if process.poll() is not None:
                        break
                    if healthy():
                        self.send_json(200, status())
                        return
                    time.sleep(0.5)
                stop()
                self.send_json(502, {'error': 'Switchyard did not become healthy'})
        except (ValueError, KeyError, TypeError, json.JSONDecodeError, subprocess.TimeoutExpired) as exc:
            self.send_json(400, {'error': str(exc)})


def shutdown(_signum, _frame):
    with LOCK:
        stop()
    raise SystemExit(0)


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, shutdown)
    ThreadingHTTPServer(('0.0.0.0', 8080), Handler).serve_forever()
