"""Local control API for one NeMo Guardrails server process."""
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

CONFIGS = Path('/guardrails-configs').resolve()
ALLOWED_ORIGINS = set(os.environ.get('ALLOWED_ORIGINS', '').split(','))
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]*\Z')
LOCK = threading.Lock()
process = None
current_config = None
current_flow = None
staged_path = None
log_file = None
LOG_PATH = Path('/tmp/guardrails-server.log')


def config_path(name):
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError('Choose a listed Guardrails configuration')
    path = CONFIGS / name
    if (not path.is_dir() or path.is_symlink() or path.resolve().parent != CONFIGS
            or not any((path / filename).is_file() and not (path / filename).is_symlink()
                       for filename in ('config.yml', 'config.yaml'))):
        raise ValueError('Configuration folder must contain config.yml or config.yaml')
    return path


def configs():
    return sorted(p.name for p in CONFIGS.iterdir() if NAME.fullmatch(p.name)
                  and is_config(p.name))


def is_config(name):
    try:
        config_path(name)
        return True
    except ValueError:
        return False


def flows(path):
    """List regular Colang files inside a configuration, including subfolders."""
    names = []
    for base, dirs, files in os.walk(path, followlinks=False):
        dirs[:] = [d for d in dirs if not (Path(base) / d).is_symlink()]
        for filename in files:
            file_path = Path(base) / filename
            if file_path.suffix == '.co' and file_path.is_file() and not file_path.is_symlink():
                names.append(file_path.relative_to(path).as_posix())
    return sorted(names)


def selected_path(path, flow):
    """Stage one selected .co file plus non-Colang config assets."""
    if not isinstance(flow, str) or flow not in flows(path):
        raise ValueError('Choose a listed Colang flow file')
    root = Path(tempfile.mkdtemp(prefix='guardrails-selected-'))
    destination = root / path.name  # Keep the public config ID unchanged.
    try:
        for base, dirs, files in os.walk(path, followlinks=False):
            if any((Path(base) / d).is_symlink() for d in dirs):
                raise ValueError('Configuration contains a linked directory')
            for filename in files:
                if (Path(base) / filename).is_symlink():
                    raise ValueError('Configuration contains a linked file')
            relative = Path(base).relative_to(path)
            (destination / relative).mkdir(parents=True, exist_ok=True)
            for filename in files:
                src = Path(base) / filename
                name = src.relative_to(path).as_posix()
                if src.suffix != '.co' or name == flow:
                    shutil.copy2(src, destination / relative / filename)
            dirs[:] = [d for d in dirs if not (Path(base) / d).is_symlink()]
        return root, destination
    except Exception:
        shutil.rmtree(root)
        raise


def healthy():
    try:
        with urllib.request.urlopen('http://127.0.0.1:8000/v1/health', timeout=1) as response:
            return response.status == 200
    except (OSError, urllib.error.URLError):
        return False


def status():
    return {'running': process is not None and process.poll() is None and healthy(),
            'config': current_config, 'flow': current_flow}


def stop():
    global process, current_config, current_flow, log_file, staged_path
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    process = None
    current_config = None
    current_flow = None
    if log_file is not None:
        log_file.close()
        log_file = None
    if staged_path is not None:
        shutil.rmtree(staged_path, ignore_errors=True)
        staged_path = None


def log_tail():
    try:
        return LOG_PATH.read_text(errors='replace')[-1500:]
    except OSError:
        return ''


class Handler(BaseHTTPRequestHandler):
    def send_json(self, code, value):
        data = json.dumps(value).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == '/configs':
            self.send_json(200, {'configs': configs()})
        elif url.path == '/flows':
            try:
                name = parse_qs(url.query).get('config', [None])[0]
                self.send_json(200, {'flows': flows(config_path(name))})
            except ValueError as exc:
                self.send_json(400, {'error': str(exc)})
        elif url.path == '/status':
            with LOCK:
                self.send_json(200, status())
        else:
            self.send_json(404, {'error': 'Not found'})

    def do_POST(self):
        global process, current_config, current_flow, log_file, staged_path
        if self.path not in ('/start', '/stop'):
            self.send_json(404, {'error': 'Not found'})
            return
        if (self.headers.get('Origin') not in ALLOWED_ORIGINS
                or self.headers.get('Content-Type', '').split(';')[0] != 'application/json'):
            self.send_json(403, {'error': 'Request origin or content type rejected'})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 1 <= length <= 1024:
                raise ValueError('Invalid request size')
            payload = json.loads(self.rfile.read(length))
            with LOCK:
                if self.path == '/stop':
                    stop()
                    self.send_json(200, status())
                    return
                requested = payload['config']
                path = config_path(requested)
                flow = payload.get('flow')
                if flow is not None and (not isinstance(flow, str) or flow not in flows(path)):
                    raise ValueError('Choose a listed Colang flow file')
                if current_config == requested and current_flow == flow and status()['running']:
                    self.send_json(200, status())
                    return
                stop()
                if flow is not None:
                    staged_path, path = selected_path(path, flow)
                log_file = LOG_PATH.open('w')
                process = subprocess.Popen(
                    ['nemoguardrails', 'server', '--config', str(path), '--port', '8000',
                     '--default-config-id', requested, '--disable-chat-ui'],
                    stdout=log_file, stderr=subprocess.STDOUT,
                )
                current_config = requested
                current_flow = flow
                for _ in range(90):
                    if process.poll() is not None:
                        break
                    if healthy():
                        # A live process alone does not guarantee the selected config loaded.
                        try:
                            with urllib.request.urlopen('http://127.0.0.1:8000/v1/rails/configs', timeout=2) as response:
                                loaded = json.load(response)
                            if any(item.get('id') == requested for item in loaded):
                                self.send_json(200, status())
                                return
                        except (OSError, ValueError, TypeError):
                            pass
                    time.sleep(0.5)
                details = log_tail()
                stop()
                self.send_json(502, {'error': 'Guardrails did not become ready', 'details': details})
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': str(exc)})


def shutdown(_signum, _frame):
    with LOCK:
        stop()
    raise SystemExit(0)


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, shutdown)
    ThreadingHTTPServer(('0.0.0.0', 8080), Handler).serve_forever()
