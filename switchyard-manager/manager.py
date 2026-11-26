"""Local OpenAI chat proxy that loads a Switchyard TOML file and asks libsy which model to call.

The editor button keeps talking to port 8080. Model traffic stays on port 4000.
Simple routes (noop, passthrough) run on the libsy Python bindings: a passthrough
route is a one-candidate random draw, which always selects that candidate, and this
server then performs the upstream chat call. Everything else (classifiers, other route
types) runs on the native server of nemo-switchyard 0.4.0, which this module starts,
forwards to, and observes.
"""
import asyncio
import copy
import ipaddress
import itertools
import json
import os
import queue
import re
import signal
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse, urlunparse
from uuid import uuid4

import tomllib
from switchyard.libsy import Step, algorithms

CONFIGS = Path(os.environ.get('SWITCHYARD_CONFIG_DIR', '/configs')).resolve()
ROUTING_LOG = Path(os.environ.get('SWITCHYARD_ROUTING_LOG', '/data/routing.jsonl'))
ALLOWED_ORIGINS = set(os.environ.get('ALLOWED_ORIGINS', '').split(','))
SEGMENT = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]*\Z')
MAX_CONFIG_DEPTH = int(os.environ.get('SWITCHYARD_CONFIG_DEPTH', '4'))
MAX_LISTED_CONFIGS = 500
MAX_CONTROL_BYTES = 262_144
SELECTED_MODEL_HEADER = 'x-model-router-selected-model'
UPLOAD_PREFIX = 'uploaded:'
SKIPPED_DIRS = {'node_modules', '__pycache__', 'site-packages'}
ENV_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*\Z')
MAX_CHAT_BYTES = 8_000_000
PREVIEW_CHARS = 600
MAX_SUMMARY_BYTES = 1_000_000
MAX_DECISIONS = 2000
MAX_DELETE_IDS = 2500
PRICING_FILE = Path(os.environ.get('SWITCHYARD_PRICING_FILE', '/pricing/prices.json'))
OPENROUTER_URL = 'https://openrouter.ai/api/v1/models'
CATALOG_FILE = Path(os.environ.get('SWITCHYARD_PRICE_CACHE', '/data/openrouter-models.json'))
PRICE_LOOKUP = os.environ.get('SWITCHYARD_PRICE_LOOKUP', 'on').strip().lower() not in ('off', '0', 'false', 'no')
CATALOG_TTL = 24 * 3600
MAX_PRICE_IDS = 100
TAP_BODY_LIMIT = 200_000
TAP_TIMEOUT = 120
VIEWER_PAGE = Path(__file__).with_name('viewer.html')
UPSTREAM_TIMEOUT = 300
LOCK = threading.Lock()
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
LOOP = None
deployment = None
stats = {'requests': 0, 'errors': 0, 'routes': {}}


class Target:
    def __init__(self, model_id, base_url, api_key):
        self.model_id = model_id
        self.base_url = base_url
        self.api_key = api_key

    @property
    def chat_url(self):
        return self.base_url.rstrip('/') + '/chat/completions'


class Route:
    def __init__(self, route_id, kind, target):
        self.route_id = route_id
        self.kind = kind
        self.target = target


class Deployment:
    def __init__(self, name, routes):
        self.name = name
        self.routes = routes

    def close(self):
        pass


class NativeHost:
    """Owns every native Switchyard server on a single thread.

    A native server object may only be used and dropped on the thread that created
    it, but the manager handles each request on a different thread. So servers are
    created, closed, and dropped here, and callers only keep a plain handle.
    """

    def __init__(self):
        self.tasks = queue.Queue()
        self.servers = {}
        self.last_handle = 0
        threading.Thread(target=self.run, name='native-host', daemon=True).start()

    def run(self):
        while True:
            work, box = self.tasks.get()
            try:
                box['result'] = work()
            except BaseException as exc:
                box['error'] = exc
            finally:
                box['done'].set()

    def call(self, work):
        box = {'done': threading.Event()}
        self.tasks.put((work, box))
        box['done'].wait()
        if 'error' in box:
            raise box['error']
        return box.get('result')

    def start(self, config_path):
        def make():
            from switchyard_rust.server import Server
            server = Server(config_path, 0)
            self.last_handle += 1
            self.servers[self.last_handle] = server
            return self.last_handle, server.base_url.rstrip('/')
        return self.call(make)

    def close(self, handle):
        def close_one():
            server = self.servers.pop(handle, None)
            if server is not None:
                server.close()
        self.call(close_one)


NATIVE_HOST = None


def native_host():
    global NATIVE_HOST
    if NATIVE_HOST is None:
        NATIVE_HOST = NativeHost()
    return NATIVE_HOST


TAP_LOCK = threading.Lock()
TAP_TARGETS = {}        # tap key -> (decision client name, original endpoint)
INFLIGHT = {}           # outcome id -> {'needle', 'events', 'order'} of requests being served by the native server
FLIGHT_ORDER = itertools.count()
TAP = None


def public_url(url):
    """The URL without credentials or query string, which may hold secrets."""
    parts = urlparse(url)
    host = parts.hostname or ''
    if parts.port:
        host += f':{parts.port}'
    return urlunparse((parts.scheme, host, parts.path, '', '', ''))


def tap_body(raw):
    """A request or response body for the log: parsed JSON, else text; cut at TAP_BODY_LIMIT."""
    if len(raw) > TAP_BODY_LIMIT:
        return {'truncated': True, 'text': raw[:TAP_BODY_LIMIT].decode('utf-8', 'replace')}
    try:
        return json.loads(raw)
    except ValueError:
        return raw.decode('utf-8', 'replace')


def flatten_text(value):
    """Every string inside a decoded JSON value, joined, so a prompt can be searched for in it."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return '\n'.join(flatten_text(item) for item in value)
    return ''


def attribute_call(event, request):
    """Attach a decision model call to the in-flight request that caused it."""
    state = request.get('state') if isinstance(request, dict) else None
    flat = flatten_text(state)
    with TAP_LOCK:
        flights = list(INFLIGHT.values())
        matching = [flight for flight in flights if flight['needle'] and flight['needle'] in flat]
        pool = matching or (flights if len(flights) == 1 else [])
        if pool:
            min(pool, key=lambda flight: (len(flight['events']), flight['order']))['events'].append(event)


class TapHandler(BaseHTTPRequestHandler):
    """Relays a decision model call from the native server and keeps a full copy of both sides."""

    def do_POST(self):
        key = self.path.split('?', 1)[0].removeprefix('/tap/')
        with TAP_LOCK:
            target = TAP_TARGETS.get(key)
        if target is None:
            self.send_error(404)
            return
        client, endpoint = target
        length = int(self.headers.get('Content-Length', '0') or 0)
        body = self.rfile.read(length)
        headers = {name: self.headers[name] for name in ('Content-Type', 'Authorization', 'Accept') if self.headers.get(name)}
        started, clock = datetime.now(timezone.utc).isoformat(), time.monotonic()
        status, answer, content_type, error = 0, b'', 'application/json', None
        try:
            with OPENER.open(urllib.request.Request(endpoint, data=body, headers=headers, method='POST'),
                             timeout=TAP_TIMEOUT) as response:
                status, answer = response.status, response.read()
                content_type = response.headers.get('Content-Type') or content_type
        except urllib.error.HTTPError as exc:
            status, answer = exc.code, exc.read()
            content_type = exc.headers.get('Content-Type') or content_type
        except (OSError, urllib.error.URLError) as exc:
            error = f'decision model request failed: {getattr(exc, "reason", exc)}'
        request = tap_body(body)
        event = {'client': client, 'endpoint': public_url(endpoint), 'time': started,
                 'duration_ms': round((time.monotonic() - clock) * 1000), 'status': status,
                 'request': request, 'response': tap_body(answer) if answer else None}
        if error:
            event['error'] = error
        if local_reason(urlparse(endpoint).hostname):
            event['local'] = local_reason(urlparse(endpoint).hostname)
        attribute_call(event, request)
        if error:
            answer, status, content_type = json.dumps({'error': error}).encode(), 502, 'application/json'
        try:
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)
        except OSError:
            pass  # the native server gave up waiting; the call is still in the log

    def log_message(self, _format, *_args):
        return


def tap_port():
    global TAP
    if TAP is None:
        TAP = ThreadingHTTPServer(('127.0.0.1', 0), TapHandler)
        threading.Thread(target=TAP.serve_forever, name='decision-tap', daemon=True).start()
    return TAP.server_address[1]


DECISION_CLIENT_TABLE = re.compile(r'^\s*\[\s*decision_clients\s*\.\s*(?:"([^"]+)"|([A-Za-z0-9_-]+))\s*\]\s*(?:#.*)?$')
ENDPOINT_LINE = re.compile(r'^(\s*endpoint\s*=\s*)(?:"(?:[^"\\]|\\.)*"|\'[^\']*\')(\s*(?:#.*)?)$')


def tap_decision_clients(text, document, port):
    """Point each decision client's endpoint at the local relay, so its calls can be logged.

    Only the endpoint value changes and the line count stays the same, so error line
    numbers still match the user's file. The result is checked against the parsed
    original; if anything else would differ, the config is used unchanged (untapped).
    Returns (text, {tap key: (client, original endpoint)}).
    """
    clients = document.get('decision_clients')
    if not isinstance(clients, dict):
        return text, {}
    lines, current, targets = text.split('\n'), None, {}
    for number, line in enumerate(lines):
        table = DECISION_CLIENT_TABLE.match(line)
        if table:
            current = table.group(1) or table.group(2)
        elif line.lstrip().startswith('['):
            current = None
        elif current is not None:
            found = ENDPOINT_LINE.match(line)
            client = clients.get(current)
            original = client.get('endpoint') if isinstance(client, dict) else None
            if found and isinstance(original, str) and original.startswith(('http://', 'https://')):
                key = uuid4().hex[:12]
                targets[key] = (current, original)
                lines[number] = f'{found.group(1)}"http://127.0.0.1:{port}/tap/{key}"{found.group(2)}'
    if not targets:
        return text, {}
    rewritten = '\n'.join(lines)
    expected = copy.deepcopy(document)
    for key, (client, _original) in targets.items():
        expected['decision_clients'][client]['endpoint'] = f'http://127.0.0.1:{port}/tap/{key}'
    try:
        if tomllib.loads(rewritten) == expected:
            return rewritten, targets
    except tomllib.TOMLDecodeError:
        pass
    print('warning: could not relay decision model calls for logging; they will not appear in the viewer', flush=True)
    return text, {}


class NativeDeployment(Deployment):
    """A configuration served by the native Switchyard server (nemo-switchyard >= 0.4.0).

    The manager forwards model requests to that loopback server and keeps its own
    routing log and totals.
    """

    def __init__(self, name, routes, handle, base_url, config_file, tap_keys=(), hosts=None):
        super().__init__(name, routes)
        self.hosts = hosts or {}   # answering model id -> host that serves it
        self.handle = handle
        self.base_url = base_url
        self.config_file = config_file
        self.tap_keys = tuple(tap_keys)

    def close(self):
        try:
            native_host().close(self.handle)
        except Exception:
            pass
        with TAP_LOCK:
            for key in self.tap_keys:
                TAP_TARGETS.pop(key, None)
        self.config_file.unlink(missing_ok=True)


def config_path(name):
    """Resolve a listed configuration name such as 'team/routes.toml' below CONFIGS.

    Every path segment must be a plain name (no '..', no hidden folders, no
    separators other than '/'), nothing along the way may be a symlink, and the
    final file must stay inside CONFIGS.
    """
    if not isinstance(name, str) or not name.endswith('.toml') or len(name) > 400:
        raise ValueError('Choose a listed .toml configuration')
    parts = name.split('/')
    if len(parts) > MAX_CONFIG_DEPTH + 1 or not all(SEGMENT.fullmatch(part) for part in parts):
        raise ValueError('Choose a listed .toml configuration')
    path = CONFIGS
    for part in parts:
        path = path / part
        if path.is_symlink():
            raise ValueError('Configuration does not exist')
    if not path.is_file() or not path.resolve().is_relative_to(CONFIGS):
        raise ValueError('Configuration does not exist')
    return path


def listed_configs():
    """List regular .toml files below CONFIGS as relative '/' paths, sorted."""
    found = []
    for directory, dirs, files in os.walk(CONFIGS, followlinks=False):
        here = Path(directory)
        depth = len(here.relative_to(CONFIGS).parts)
        if depth < MAX_CONFIG_DEPTH:
            dirs[:] = sorted(d for d in dirs
                             if SEGMENT.fullmatch(d) and d not in SKIPPED_DIRS and not (here / d).is_symlink())
        else:
            dirs[:] = []
        for file_name in files:
            path = here / file_name
            if file_name.endswith('.toml') and SEGMENT.fullmatch(file_name) and path.is_file() and not path.is_symlink():
                found.append(path.relative_to(CONFIGS).as_posix())
                if len(found) >= MAX_LISTED_CONFIGS:
                    return sorted(found)
    return sorted(found)


def check_base_url(client_name, value):
    if not isinstance(value, str):
        raise ValueError(f'{client_name} base_url must be a string')
    parsed = urlparse(value)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError(f'{client_name} base_url must be an http(s) URL without embedded credentials')
    return value


def load_deployment(path, label=None):
    try:
        text = path.read_text(encoding='utf-8')
    except (OSError, UnicodeError) as exc:
        raise ValueError(f'Could not read configuration: {exc}') from exc
    return build_deployment(text, label or path.name)


def needs_native_server(document):
    """True when a config uses features only the native server implements.

    The built-in engine serves noop and passthrough routes over openai_chat
    clients. Decision models, other route types, and other client formats
    go to the native server.
    """
    if document.get('decision_clients') or document.get('decision_targets'):
        return True
    routes = document.get('routes')
    if isinstance(routes, dict) and any(
            isinstance(route, dict) and route.get('type') not in ('noop', 'passthrough')
            for route in routes.values()):
        return True
    clients = document.get('llm_clients')
    return isinstance(clients, dict) and any(
        isinstance(client, dict) and client.get('format') != 'openai_chat' for client in clients.values())


def native_error(exc, path, label):
    """Shorten a native server error: drop the temp path and the repeated message."""
    text = str(exc).replace(str(path), label)
    prefix = f'invalid server config {label}: '
    if text.startswith(prefix):
        text = text[len(prefix):]
    text = text.split('\n\n: ', 1)[0]  # TOML parse errors are repeated after a blank line
    half = (len(text) - 2) // 2
    if half > 0 and text[half:half + 2] == ': ' and text[:half] == text[half + 2:]:
        text = text[:half]  # a message doubled as "X: X"
    return text.strip()[:800]


def upstream_hosts(document):
    """{answering model id: host of its llm client}, to tell which requests ran on a local server."""
    hosts = {}
    clients = document.get('llm_clients') if isinstance(document.get('llm_clients'), dict) else {}
    targets = document.get('targets') if isinstance(document.get('targets'), dict) else {}
    for target in targets.values():
        client = clients.get(target.get('llm_client')) if isinstance(target, dict) else None
        url = client.get('base_url') if isinstance(client, dict) else None
        if isinstance(target.get('id'), str) and isinstance(url, str):
            hosts[target['id']] = urlparse(url).hostname
    return hosts


def start_native(text, document, label):
    try:
        import switchyard_rust.server  # noqa: F401
    except ImportError as exc:
        raise ValueError('This configuration needs nemo-switchyard 0.4.0 or newer') from exc
    descriptor, name = tempfile.mkstemp(prefix='switchyard-', suffix='.toml')
    path = Path(name)
    served_text, targets = tap_decision_clients(text, document, tap_port())
    with TAP_LOCK:
        TAP_TARGETS.update(targets)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as config_file:
            config_file.write(served_text)
        try:
            handle, base_url = native_host().start(path)
        except RuntimeError as exc:
            raise ValueError(native_error(exc, path, label)) from exc
    except BaseException:
        path.unlink(missing_ok=True)
        with TAP_LOCK:
            for key in targets:
                TAP_TARGETS.pop(key, None)
        raise
    routes = {}
    configured = document.get('routes')
    for route in (configured.values() if isinstance(configured, dict) else ()):
        if isinstance(route, dict) and isinstance(route.get('id'), str):
            routes[route['id']] = Route(route['id'], str(route.get('type')), None)
    return NativeDeployment(label, routes, handle, base_url, path, targets, upstream_hosts(document))


def build_deployment(text, label):
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f'Could not read configuration: {exc}') from exc
    if isinstance(document, dict) and needs_native_server(document):
        return start_native(text, document, label)
    return parse_deployment(text, label)


def parse_deployment(text, label):
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f'Could not read configuration: {exc}') from exc
    if not isinstance(document, dict) or document.get('schema_version') != 1:
        raise ValueError('schema_version must be 1')
    clients = document.get('llm_clients') or {}
    targets = document.get('targets') or {}
    routes = document.get('routes') or {}
    if not isinstance(clients, dict) or not isinstance(targets, dict) or not isinstance(routes, dict):
        raise ValueError('llm_clients, targets, and routes must be tables')
    if not routes:
        raise ValueError('Configure at least one route')

    parsed_targets = {}
    for name, target in targets.items():
        if not isinstance(target, dict):
            raise ValueError(f'Target {name} must be a table')
        model_id = target.get('id')
        client_name = target.get('llm_client')
        if not isinstance(model_id, str) or not model_id or not isinstance(client_name, str):
            raise ValueError(f'Target {name} needs an id and an llm_client')
        client = clients.get(client_name)
        if not isinstance(client, dict):
            raise ValueError(f'Target {name} references unknown llm_client {client_name}')
        if client.get('format') != 'openai_chat':
            raise ValueError(f'{client_name} format must be openai_chat')
        base_url = check_base_url(client_name, client.get('base_url'))
        env_name = client.get('api_key_env')
        api_key = None
        if env_name is not None:
            if not isinstance(env_name, str) or not ENV_NAME.fullmatch(env_name):
                raise ValueError(f'{client_name} api_key_env must name an environment variable')
            api_key = os.environ.get(env_name)
            if not api_key:
                raise ValueError(f'{client_name} requires {env_name} to be set')
        parsed_targets[name] = Target(model_id, base_url, api_key)

    parsed_routes = {}
    for name, route in routes.items():
        if not isinstance(route, dict):
            raise ValueError(f'Route {name} must be a table')
        route_id = route.get('id')
        kind = route.get('type')
        if not isinstance(route_id, str) or not route_id or '\n' in route_id or '\r' in route_id:
            raise ValueError(f'Route {name} needs an id')
        if route_id in parsed_routes:
            raise ValueError(f'Route id {route_id} is declared more than once')
        if kind == 'noop':
            parsed_routes[route_id] = Route(route_id, 'noop', None)
            continue
        if kind != 'passthrough':
            raise ValueError(f'Route type {kind!r} is not supported yet; use passthrough or noop')
        target_name = route.get('target')
        if not isinstance(target_name, str) or target_name not in parsed_targets:
            raise ValueError(f'Route {route_id} references unknown target {target_name!r}')
        parsed_routes[route_id] = Route(route_id, 'passthrough', parsed_targets[target_name])
    return Deployment(label, parsed_routes)


def status():
    current = deployment
    return {'running': current is not None, 'config': None if current is None else current.name}


def ensure_loop():
    global LOOP
    if LOOP is not None:
        return LOOP
    LOOP = asyncio.new_event_loop()

    def run():
        asyncio.set_event_loop(LOOP)
        LOOP.run_forever()

    threading.Thread(target=run, name='libsy', daemon=True).start()
    return LOOP


def content_blocks(content):
    if isinstance(content, str):
        return [{'type': 'text', 'text': content}]
    blocks = []
    if isinstance(content, list):
        for part in content:
            if isinstance(part, str):
                blocks.append({'type': 'text', 'text': part})
            elif isinstance(part, dict) and part.get('type') in ('text', 'input_text') and isinstance(part.get('text'), str):
                blocks.append({'type': 'text', 'text': part['text']})
    if not blocks:
        blocks.append({'type': 'text', 'text': ''})
    return blocks


def libsy_request(route_id, messages):
    if not isinstance(messages, list) or not messages:
        raise ValueError('messages must be a non-empty list')
    normalized = []
    for message in messages:
        if not isinstance(message, dict) or not isinstance(message.get('role'), str):
            raise ValueError('each message needs a role')
        normalized.append({'role': message['role'], 'content': content_blocks(message.get('content'))})
    return {'model': route_id, 'messages': normalized}


async def decide(route, request):
    if route.kind == 'noop':
        algorithm = algorithms.noop()
        models = {'any': [route.route_id]}
        expected = route.route_id
    else:
        # One candidate makes the draw deterministic. libsy 0.4.0 has no passthrough constructor.
        algorithm = algorithms.random(weights=[1])
        models = {'any': [route.target.model_id]}
        expected = route.target.model_id
    async for step in algorithm.run_stream(request, models):
        if isinstance(step, Step.CallModel):
            step.call.fail(RuntimeError('routing-time model calls are not served yet'))
            raise RuntimeError('routing-time model calls are not served yet')
        if isinstance(step, Step.Done):
            selected = step.outcome.selected_model_ids
            if not selected or selected[0] != expected:
                raise RuntimeError('libsy selected a model this route does not serve')
            metadata = step.outcome.metadata
            outcome_id = None if metadata is None else metadata.outcome_id
            text = ''
            if route.kind == 'noop' and step.outcome.response is not None:
                text = noop_text(step.outcome.response)
            return expected, outcome_id, text
    raise RuntimeError('libsy returned no decision')


def noop_text(response):
    aggregate = getattr(response, 'response', None)
    if not isinstance(aggregate, dict):
        return 'OK'
    parts = []
    for output in aggregate.get('outputs') or []:
        if not isinstance(output, dict):
            continue
        for block in output.get('content') or []:
            if isinstance(block, dict) and isinstance(block.get('text'), str):
                parts.append(block['text'])
    return ''.join(parts) or 'OK'


def select(route, messages):
    request = libsy_request(route.route_id, messages)
    future = asyncio.run_coroutine_threadsafe(decide(route, request), ensure_loop())
    try:
        return future.result(timeout=30)
    except TimeoutError as exc:
        raise RuntimeError('routing timed out') from exc
    except Exception as exc:
        cause = exc
        while isinstance(cause, RuntimeError) and cause.__cause__ is not None:
            cause = cause.__cause__
        if isinstance(cause, ValueError):
            raise ValueError(str(cause)) from exc
        raise RuntimeError(str(cause) or 'routing failed') from exc


def clip(text, limit):
    text = text.strip()
    return text if len(text) <= limit else text[:limit - 1] + '…'


def message_text(content):
    """Plain text of a chat message's content, which is a string or a list of parts."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return ' '.join(part.get('text', '') for part in content
                        if isinstance(part, dict) and isinstance(part.get('text'), str))
    return ''


def last_user_text(messages):
    for message in reversed(messages if isinstance(messages, list) else []):
        if isinstance(message, dict) and message.get('role') == 'user':
            return message_text(message.get('content')).strip()
    return ''


def prompt_preview(messages):
    """The text the viewer shows for a request: the last user message."""
    return clip(last_user_text(messages), PREVIEW_CHARS)


def reply_summary(body, stream):
    """(reply preview, token usage) read from a finished upstream answer; both may be empty."""
    text, usage = [], None
    try:
        if stream:
            for line in body.decode('utf-8', 'replace').splitlines():
                if not line.startswith('data:') or line.strip() == 'data: [DONE]':
                    continue
                chunk = json.loads(line[5:])
                usage = chunk.get('usage') or usage
                for choice in chunk.get('choices') or ():
                    text.append(message_text((choice.get('delta') or {}).get('content')))
        else:
            answer = json.loads(body)
            usage = answer.get('usage')
            for choice in answer.get('choices') or ():
                text.append(message_text((choice.get('message') or {}).get('content')))
    except (ValueError, AttributeError, TypeError):
        pass
    if isinstance(usage, dict):
        usage = {key: usage[key] for key in ('prompt_tokens', 'completion_tokens', 'total_tokens')
                 if isinstance(usage.get(key), int)} or None
    else:
        usage = None
    return clip(''.join(text), PREVIEW_CHARS), usage


# Experiments keep their decisions apart. Each one has its own log file; the index file lists them and
# names the one that records new requests. The built-in `default` experiment is the original log
# (ROUTING_LOG), so entries from before experiments existed stay where they were.
# Lock order: EXPERIMENT_LOCK may take LOCK, never the other way round.
DEFAULT_EXPERIMENT = 'default'
DEFAULT_ITEM = {'id': DEFAULT_EXPERIMENT, 'name': 'Default', 'created': None,
                'description': 'Requests recorded before experiments existed, and while this one is active.'}
EXPERIMENT_ID = re.compile(r'[a-z0-9][a-z0-9-]{0,47}\Z')
MAX_EXPERIMENTS = 200
MAX_EXPERIMENT_NAME = 80
MAX_EXPERIMENT_NOTE = 400
EXPERIMENT_LOCK = threading.Lock()
EXPERIMENT_COUNTS = {}  # log path -> ((size, mtime_ns), number of entries)


def experiments_file():
    return ROUTING_LOG.with_name('experiments.json')


def experiments_dir():
    return ROUTING_LOG.with_name('experiments')


def experiment_path(experiment_id):
    return ROUTING_LOG if experiment_id == DEFAULT_EXPERIMENT else experiments_dir() / f'{experiment_id}.jsonl'


def load_experiments():
    """{'active': id, 'items': [...]}: the saved experiments (the default one is implicit) and the active id.

    A missing or damaged index file means no saved experiments, with the default one active.
    """
    try:
        saved = json.loads(experiments_file().read_text(encoding='utf-8'))
        raw, active = saved['experiments'], saved.get('active')
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raw, active = [], None
    items = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get('name'), str):
            continue
        identifier = item.get('id')
        if not isinstance(identifier, str) or not EXPERIMENT_ID.match(identifier) or identifier == DEFAULT_EXPERIMENT:
            continue
        items.append({'id': identifier, 'name': item['name'],
                      'description': item['description'] if isinstance(item.get('description'), str) else '',
                      'created': item['created'] if isinstance(item.get('created'), str) else None})
    if active != DEFAULT_EXPERIMENT and active not in {item['id'] for item in items}:
        active = DEFAULT_EXPERIMENT
    return {'active': active, 'items': items}


def save_experiments(state):
    path = experiments_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps({'active': state['active'], 'experiments': state['items']}, indent=1),
                         encoding='utf-8')
    os.replace(temporary, path)


def all_experiments(state):
    return [DEFAULT_ITEM, *state['items']]


def resolve_experiment(requested=None, state=None):
    """(id, log path) of an experiment; None means the active one. Raises ValueError for an unknown id."""
    state = state or load_experiments()
    experiment = state['active'] if requested in (None, '') else requested
    if not isinstance(experiment, str) or experiment not in {item['id'] for item in all_experiments(state)}:
        raise ValueError('Unknown experiment')
    return experiment, experiment_path(experiment)


def log_target(requested=None):
    """Where a request is recorded: its experiment, or the active one if that was deleted meanwhile."""
    state = load_experiments()
    try:
        return resolve_experiment(requested, state)
    except ValueError:
        return resolve_experiment(None, state)


def count_entries(path):
    try:
        info = path.stat()
        key = (info.st_size, info.st_mtime_ns)
        cached = EXPERIMENT_COUNTS.get(path)
        if cached and cached[0] == key:
            return cached[1]
        with path.open(encoding='utf-8') as log:
            count = sum(1 for line in log if line.strip())
    except OSError:
        return 0
    EXPERIMENT_COUNTS[path] = (key, count)
    return count


def experiments_view():
    state = load_experiments()
    return {'active': state['active'],
            'experiments': [dict(item, active=item['id'] == state['active'], count=count_entries(experiment_path(item['id'])))
                            for item in all_experiments(state)]}


def clean_text(value, label, limit, required=False):
    if value is None and not required:
        return ''
    if not isinstance(value, str):
        raise ValueError(f'{label} must be text')
    text = ' '.join(value.split())
    if required and not text:
        raise ValueError(f'{label} is required')
    if len(text) > limit:
        raise ValueError(f'{label} is longer than {limit} characters')
    if not text.isprintable():
        raise ValueError(f'{label} contains control characters')
    return text


def name_is_taken(state, name, ignoring=None):
    return name.casefold() in {item['name'].casefold() for item in all_experiments(state) if item['id'] != ignoring}


def create_experiment(name, description=None):
    """Add an experiment and make it the active one. Returns its id."""
    name = clean_text(name, 'The name', MAX_EXPERIMENT_NAME, required=True)
    note = clean_text(description, 'The description', MAX_EXPERIMENT_NOTE)
    with EXPERIMENT_LOCK:
        state = load_experiments()
        if len(state['items']) >= MAX_EXPERIMENTS:
            raise ValueError(f'There can be at most {MAX_EXPERIMENTS} experiments')
        if name_is_taken(state, name):
            raise ValueError(f'An experiment named "{name}" already exists')
        base = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')[:40].strip('-') or 'experiment'
        taken = {item['id'] for item in state['items']} | {DEFAULT_EXPERIMENT}
        identifier, number = base, 2
        while identifier in taken:
            identifier, number = f'{base}-{number}', number + 1
        with LOCK:  # a leftover file of a deleted experiment must not show up in the new one
            experiment_path(identifier).unlink(missing_ok=True)
        EXPERIMENT_COUNTS.pop(experiment_path(identifier), None)
        state['items'].append({'id': identifier, 'name': name, 'description': note,
                               'created': datetime.now(timezone.utc).isoformat()})
        state['active'] = identifier
        save_experiments(state)
    return identifier


def activate_experiment(experiment_id):
    with EXPERIMENT_LOCK:
        state = load_experiments()
        state['active'] = resolve_experiment(experiment_id, state)[0]
        save_experiments(state)


def rename_experiment(experiment_id, name, description=None):
    """Change an experiment's name, and its description when one is given."""
    if experiment_id == DEFAULT_EXPERIMENT:
        raise ValueError('The default experiment cannot be renamed')
    name = clean_text(name, 'The name', MAX_EXPERIMENT_NAME, required=True)
    note = None if description is None else clean_text(description, 'The description', MAX_EXPERIMENT_NOTE)
    with EXPERIMENT_LOCK:
        state = load_experiments()
        resolve_experiment(experiment_id, state)
        if name_is_taken(state, name, ignoring=experiment_id):
            raise ValueError(f'An experiment named "{name}" already exists')
        for item in state['items']:
            if item['id'] == experiment_id:
                item['name'] = name
                if note is not None:
                    item['description'] = note
        save_experiments(state)


def delete_experiment(experiment_id):
    """Remove an experiment and all of its decisions. The active one falls back to the default."""
    if experiment_id == DEFAULT_EXPERIMENT:
        raise ValueError('The default experiment cannot be deleted')
    with EXPERIMENT_LOCK:
        state = load_experiments()
        resolve_experiment(experiment_id, state)
        state['items'] = [item for item in state['items'] if item['id'] != experiment_id]
        if state['active'] == experiment_id:
            state['active'] = DEFAULT_EXPERIMENT
        save_experiments(state)
    path = experiment_path(experiment_id)
    with LOCK:
        path.unlink(missing_ok=True)
        path.with_name(path.name + '.tmp').unlink(missing_ok=True)
    EXPERIMENT_COUNTS.pop(path, None)


def record(config_name, route, selected, outcome_id, http_status, trace=None, reply=None, error=None):
    experiment, log_path = log_target(trace.get('experiment') if trace else None)
    entry = {
        'time': datetime.now(timezone.utc).isoformat(),
        'config': config_name,
        'experiment': experiment,
        'route_id': route.route_id,
        'route_type': route.kind,
        'selected_model': selected,
        'outcome_id': outcome_id,
        'status': http_status,
    }
    if trace is not None:
        entry['duration_ms'] = round((time.monotonic() - trace['started']) * 1000)
        entry['stream'] = trace['stream']
        entry['prompt'] = trace['prompt']
    if reply is not None:
        entry['reply'], usage = reply
        if usage:
            entry['usage'] = usage
    if error:
        entry['error'] = clip(error, PREVIEW_CHARS)
    if trace is not None and trace.get('calls'):
        entry['decision_calls'] = list(trace['calls'])
    if trace is not None and trace.get('host'):
        entry['upstream_host'] = trace['host']
        if local_reason(trace['host']):
            entry['local'] = local_reason(trace['host'])
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with LOCK:
        with log_path.open('a', encoding='utf-8') as log:
            log.write(json.dumps(entry, ensure_ascii=False) + '\n')
        stats['requests'] += 1
        bucket = stats['routes'].setdefault(route.route_id, {'requests': 0, 'errors': 0})
        bucket['requests'] += 1
        if http_status >= 400 or http_status == 0:
            stats['errors'] += 1
            bucket['errors'] += 1
    return entry


def summarize_call(call):
    """What the table needs from a decision model call: the verdict and its probabilities."""
    summary = {'client': call.get('client'), 'status': call.get('status'), 'duration_ms': call.get('duration_ms')}
    reason = call.get('local') or local_reason(urlparse(call.get('endpoint') or '').hostname)  # older entries lack the flag
    if reason:
        summary['local'] = reason
    if call.get('error'):
        summary['error'] = call['error']
    request, response = call.get('request'), call.get('response')
    if isinstance(request, dict) and isinstance(request.get('model'), str):
        summary['model'] = request['model']
    usage = response.get('usage') if isinstance(response, dict) else None
    if isinstance(usage, dict):
        summary['tokens'] = {key: usage[key] for key in ('input_tokens', 'output_tokens') if isinstance(usage.get(key), int)}
    answers = response.get('answers') if isinstance(response, dict) else None
    for question, answer in (answers.items() if isinstance(answers, dict) else ()):
        if isinstance(answer, dict) and 'choice' in answer:
            summary.update(question=question, choice=answer['choice'], probabilities=answer.get('probabilities'))
            break
    return summary


def light_entry(entry):
    """A log entry without the bulky decision model bodies, which are fetched on demand."""
    calls = entry.get('decision_calls') if isinstance(entry, dict) else None
    if not calls:
        return entry
    entry = {key: value for key, value in entry.items() if key != 'decision_calls'}
    entry['decision'] = [summarize_call(call) for call in calls]
    entry['has_calls'] = True
    return entry


def find_calls(outcome_id, path=None):
    path = path or ROUTING_LOG
    if not outcome_id or not path.exists():
        return []
    with path.open(encoding='utf-8') as log:
        for line in log:
            if outcome_id in line:
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if entry.get('outcome_id') == outcome_id:
                    return entry.get('decision_calls') or []
    return []


def delete_decisions(ids, path=None):
    """Remove the log entries whose outcome id (or, for entries without one, time) is in `ids`.

    The log (an experiment's, by default the original one) is rewritten through a temporary file
    in the same folder and swapped in atomically, under the same lock that appends use, so no new
    entry is lost. Returns how many entries were removed.
    """
    path = path or ROUTING_LOG
    removed = 0
    with LOCK:
        if not path.exists():
            return 0
        temporary = path.with_name(path.name + '.tmp')
        try:
            with path.open(encoding='utf-8') as source, temporary.open('w', encoding='utf-8') as target:
                for line in source:
                    try:
                        entry = json.loads(line)
                        key = entry.get('outcome_id') or entry.get('time')
                    except (json.JSONDecodeError, AttributeError):
                        key = None
                    if key is not None and key in ids:
                        removed += 1
                    else:
                        target.write(line)
            if removed:
                os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    return removed


def chat_completion(route_id, text):
    return {
        'id': 'switchyard-noop',
        'object': 'chat.completion',
        'model': route_id,
        'choices': [{
            'index': 0,
            'message': {'role': 'assistant', 'content': text},
            'finish_reason': 'stop',
        }],
    }


def noop_stream(route_id, text):
    chunks = [
        {'id': 'switchyard-noop', 'object': 'chat.completion.chunk', 'model': route_id,
         'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': text}, 'finish_reason': None}]},
        {'id': 'switchyard-noop', 'object': 'chat.completion.chunk', 'model': route_id,
         'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]},
    ]
    lines = ''.join(f'data: {json.dumps(chunk)}\n\n' for chunk in chunks)
    return (lines + 'data: [DONE]\n\n').encode()


def upstream_headers(target):
    headers = {'Content-Type': 'application/json', 'Accept': 'application/json'}
    if target.api_key:
        headers['Authorization'] = f'Bearer {target.api_key}'
    return headers


def call_upstream(target, payload, stream):
    headers = upstream_headers(target)
    if stream:
        headers['Accept'] = 'text/event-stream'
    body = json.dumps(payload).encode()
    request = urllib.request.Request(target.chat_url, data=body, headers=headers, method='POST')
    try:
        response = OPENER.open(request, timeout=UPSTREAM_TIMEOUT)
        return response.status, response.headers.get('Content-Type'), response
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get('Content-Type'), exc
    except (OSError, urllib.error.URLError) as exc:
        raise RuntimeError('upstream request failed') from exc


def set_deployment(new):
    """Make `new` the served configuration and close a native server it replaces."""
    global deployment, stats
    old = deployment
    deployment = new
    stats = {'requests': 0, 'errors': 0, 'routes': {}}
    if old is not None:
        old.close()


def stop():
    set_deployment(None)


def activate(name):
    # Always reload: starting again picks up edits to the file and restarts the totals.
    set_deployment(load_deployment(config_path(name), name))


def activate_upload(filename, content):
    """Load a configuration whose text was chosen in the browser's file dialog.

    The file name is only a display label, so it is reduced to safe characters.
    An upload always replaces the loaded configuration, so edits take effect.
    """
    if not isinstance(filename, str) or not filename.lower().endswith('.toml'):
        raise ValueError('Choose a .toml file')
    if not isinstance(content, str) or not content.strip():
        raise ValueError('The file is empty')
    label = UPLOAD_PREFIX + re.sub(r'[^A-Za-z0-9_.-]', '_', filename.replace('\\', '/').rsplit('/', 1)[-1])[:80]
    set_deployment(build_deployment(content, label))


LOCAL_SUFFIXES = ('.local', '.internal', '.lan', '.localdomain', '.home.arpa')


def local_reason(host):
    """Why requests to this host cost nothing per token, or None when they probably do.

    Local means this machine, a private network, or a bare service name such as a
    Docker container. Hardware and electricity are not counted.
    """
    if not host:
        return None
    host = host.lower().rstrip('.')
    if host == 'localhost' or host.endswith('.localhost'):
        return 'localhost'
    if host == 'host.docker.internal':
        return 'this machine (Docker host)'
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None:
        if address.is_loopback:
            return 'loopback address'
        return 'private network address' if address.is_private or address.is_link_local else None
    if host.endswith(LOCAL_SUFFIXES):
        return 'local network name'
    return 'local service name' if '.' not in host else None


# Prices of hosted models. OpenRouter publishes a public catalog with live per-token prices.
# `models` maps catalog id -> {'input', 'output'} in currency per million tokens; `by_provider`
# maps provider -> {normalized model name -> catalog id}, for matching vendor-style names.
CATALOG = {'fetched': None, 'fetched_ts': 0.0, 'models': {}, 'by_provider': {}, 'error': None}
PROVIDER_HINTS = (
    (r'(?:gpt-|chatgpt-|o\d|text-embedding-|codex-)', 'openai'), (r'claude', 'anthropic'), (r'(?:gemini|gemma)', 'google'),
    (r'llama', 'meta-llama'), (r'(?:mistral|mixtral|codestral|ministral|pixtral|magistral)', 'mistralai'),
    (r'deepseek', 'deepseek'), (r'qwen', 'qwen'), (r'grok', 'x-ai'), (r'nemotron', 'nvidia'), (r'command', 'cohere'),
)


def normalize_name(name):
    """Compare model names across vendors: case, dots versus dashes, and trailing dates are ignored."""
    return re.sub(r'-(?:\d{8}|\d{4}-\d{2}-\d{2})\Z', '', name.lower().replace('.', '-'))


def parse_catalog(data):
    """{id: {'input', 'output'}} per million tokens from an OpenRouter model list.

    Entries without a fixed price (negative values mark routers whose price varies) are skipped.
    """
    models = {}
    for item in data.get('data', []) if isinstance(data, dict) else []:
        try:
            prices = item['pricing']
            entry = {'input': round(float(prices['prompt']) * 1e6, 6), 'output': round(float(prices['completion']) * 1e6, 6)}
            model_id = item['id']
        except (KeyError, TypeError, ValueError):
            continue
        if isinstance(model_id, str) and entry['input'] >= 0 and entry['output'] >= 0:
            models[model_id] = entry
    return models


def set_catalog(models, fetched_ts):
    by_provider = {}
    for model_id in models:
        provider, slash, name = model_id.partition('/')
        if slash and ':' not in name:  # ":free", ":batch" and similar variants are not the plain model
            names = by_provider.setdefault(provider, {})
            key = normalize_name(name)
            if key not in names or len(model_id) < len(names[key]):  # the undated id beats its dated snapshot
                names[key] = model_id
    CATALOG.update(models=models, by_provider=by_provider, fetched_ts=fetched_ts, error=None,
                   fetched=datetime.fromtimestamp(fetched_ts, timezone.utc).isoformat())


def fetch_openrouter():
    request = urllib.request.Request(OPENROUTER_URL, headers={'Accept': 'application/json', 'User-Agent': 'switchyard-manager'})
    with OPENER.open(request, timeout=20) as response:
        return json.loads(response.read(16_000_000))


def refresh_catalog(fetch=None):
    """Download the price list and keep a copy on disk. Returns False, and keeps the old list, on failure."""
    try:
        models = parse_catalog((fetch or fetch_openrouter)())
        if not models:
            raise ValueError('the list holds no priced models')
    except Exception as exc:  # network, JSON, or format problems all mean "keep what we have"
        CATALOG['error'] = f'{type(exc).__name__}: {exc}'[:200]
        return False
    set_catalog(models, time.time())
    try:
        CATALOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        temporary = CATALOG_FILE.with_name(CATALOG_FILE.name + '.tmp')
        temporary.write_text(json.dumps({'fetched_ts': CATALOG['fetched_ts'], 'models': models}), encoding='utf-8')
        os.replace(temporary, CATALOG_FILE)
    except OSError:
        pass  # the cache only helps offline restarts
    return True


def load_cached_catalog():
    try:
        saved = json.loads(CATALOG_FILE.read_text(encoding='utf-8'))
        set_catalog(saved['models'], float(saved['fetched_ts']))
    except (OSError, ValueError, KeyError, TypeError):
        pass


def price_refresher():
    load_cached_catalog()
    while True:
        if time.time() - CATALOG['fetched_ts'] >= CATALOG_TTL:
            refresh_catalog()
        time.sleep(600)  # also the retry interval after a failed download


def lookup_price(model_id):
    """The catalog price of a model id, how it was matched, or None.

    Exact catalog ids win. Otherwise vendor-style names are matched after normalizing
    (claude-3-5-sonnet-20241022 ~ anthropic/claude-3.5-sonnet), and as a last resort by a
    catalog name that the id starts with (nemotron-3.5-lightning-30b-a3b ~ nemotron-3.5-lightning),
    which is reported as "approximate" so that the viewer can say so.
    """
    models = CATALOG['models']
    if model_id in models:
        return dict(models[model_id], matched=model_id, match='exact')
    provider, slash, name = model_id.partition('/')
    if not slash:
        provider, name = None, model_id
    by_provider = CATALOG['by_provider']
    if provider is not None:
        providers = [provider]
    else:
        hinted = next((p for pattern, p in PROVIDER_HINTS if re.match(pattern, name.lower())), None)
        providers = [hinted] if hinted else sorted(by_provider)
    wanted = normalize_name(name)
    hits = {by_provider[p][wanted] for p in providers if p in by_provider and wanted in by_provider[p]}
    if len({tuple(models[h].items()) for h in hits}) == 1:
        found = sorted(hits)[0]
        return dict(models[found], matched=found, match='normalized')
    if hits:
        return None  # the same name at different prices under several providers: do not guess
    best = None
    for p in providers:
        for known, found in by_provider.get(p, {}).items():
            if len(known) >= 6 and wanted.startswith(known + '-') and (best is None or len(known) > len(best[0])):
                best = (known, found)
    return dict(models[best[1]], matched=best[1], match='approximate') if best else None


def pricing_table(requested):
    """The price table for the viewer: the user's file first, then the catalog for the requested model ids."""
    table, notes = {}, {}
    try:
        loaded = json.loads(PRICING_FILE.read_text(encoding='utf-8'))
        if not isinstance(loaded, dict) or not isinstance(loaded.get('models', {}), dict):
            raise ValueError('expected an object with a "models" object')
        table = loaded
    except FileNotFoundError:
        notes['missing'] = True
    except (OSError, ValueError) as exc:
        notes['error'] = f'{PRICING_FILE.name}: {exc}'
    own = table.get('models', {})
    for key in ('reference_model', 'cheap_model'):  # the comparisons need their prices too
        if isinstance(table.get(key), str) and table[key] not in requested:
            requested = [*requested, table[key]]
    models = {}
    for model_id in list(own) + [m for m in requested if m not in own]:
        if model_id in own and isinstance(own[model_id], dict):
            models[model_id] = dict(own[model_id], source='file')
        elif PRICE_LOOKUP and (found := lookup_price(model_id)):
            models[model_id] = dict(found, source='openrouter')
    result = {key: value for key, value in table.items() if key != 'models'}
    result.update(notes, models=models, lookup={
        'enabled': PRICE_LOOKUP, 'source': 'OpenRouter', 'fetched': CATALOG['fetched'],
        'count': len(CATALOG['models']), 'error': CATALOG['error']})
    return result


class Handler(BaseHTTPRequestHandler):
    server_version = 'switchyard-manager/0.3'

    def send_json(self, code, value, extra_headers=None):
        data = json.dumps(value).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        for key, header in extra_headers or ():
            self.send_header(key, header)
        self.end_headers()
        self.wfile.write(data)

    def reject(self, code, message):
        self.send_json(code, {'error': {'message': message, 'type': 'invalid_request_error'}})


class ControlHandler(Handler):
    def origin_allowed(self):
        return (self.headers.get('Origin') in ALLOWED_ORIGINS
                and self.headers.get('Content-Type', '').split(';')[0] == 'application/json')

    def requested_limit(self):
        """`?limit=N` of /decisions: how many of the newest entries to return (default 20)."""
        query = parse_qs(urlparse(self.path).query)
        try:
            return max(1, min(int(query.get('limit', ['20'])[0]), MAX_DECISIONS))
        except ValueError:
            return 20

    def requested_experiment(self):
        """(id, log path) for `?experiment=ID`, the active experiment without it. Answers 404 and returns None if unknown."""
        try:
            return resolve_experiment(parse_qs(urlparse(self.path).query).get('experiment', [None])[0])
        except ValueError as exc:
            self.send_json(404, {'error': str(exc)})
            return None

    def change_experiments(self, path, payload):
        """Create, switch, rename or delete an experiment. Returns the new list."""
        if path == '/experiments':
            created = create_experiment(payload.get('name'), payload.get('description'))
            return dict(experiments_view(), created=created)
        experiment = payload.get('id')
        if not isinstance(experiment, str):
            raise ValueError('id must be a string')
        if path == '/experiments/activate':
            activate_experiment(experiment)
        elif path == '/experiments/rename':
            rename_experiment(experiment, payload.get('name'), payload.get('description'))
        else:
            delete_experiment(experiment)
        return experiments_view()

    def send_pricing(self):
        """Prices for the viewer: the user's file, then catalog prices for `?models=a,b,c`. Read per request."""
        asked = parse_qs(urlparse(self.path).query).get('models', [''])[0].split(',')
        requested = [name for name in dict.fromkeys(asked) if name and len(name) <= 200][:MAX_PRICE_IDS]
        self.send_json(200, pricing_table(requested))

    def send_viewer(self):
        try:
            data = VIEWER_PAGE.read_bytes()
        except OSError:
            self.send_json(404, {'error': 'Viewer page is not installed'})
            return
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy',
                         "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                         "connect-src 'self'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split('?', 1)[0]
        if path == '/configs':
            self.send_json(200, {'configs': listed_configs()})
        elif path == '/status':
            with LOCK:
                self.send_json(200, status())
        elif path == '/viewer':
            self.send_viewer()
        elif path == '/pricing':
            self.send_pricing()
        elif path == '/experiments':
            self.send_json(200, experiments_view())
        elif path == '/decisions':
            target = self.requested_experiment()
            if target is None:
                return
            experiment, log_path = target
            if not log_path.exists():
                self.send_json(200, {'decisions': [], 'experiment': experiment})
                return
            with log_path.open(encoding='utf-8') as log:
                lines = deque(log, maxlen=self.requested_limit())
            records = []
            full = parse_qs(urlparse(self.path).query).get('full') == ['1']
            for line in lines:
                try:
                    record_ = json.loads(line)
                except json.JSONDecodeError:
                    continue
                records.append(record_ if full else light_entry(record_))
            self.send_json(200, {'decisions': records[::-1], 'experiment': experiment})
        elif path == '/decision-calls':
            target = self.requested_experiment()
            if target is None:
                return
            self.send_json(200, {'calls': find_calls(parse_qs(urlparse(self.path).query).get('id', [''])[0], target[1])})
        elif path == '/stats':
            with LOCK:
                if deployment is None:
                    self.send_json(503, {'error': 'Switchyard is stopped'})
                    return
                snapshot = {
                    'requests': stats['requests'],
                    'errors': stats['errors'],
                    'routes': {key: dict(value) for key, value in stats['routes'].items()},
                }
            self.send_json(200, snapshot)
        else:
            self.send_json(404, {'error': 'Not found'})

    def do_POST(self):
        path = self.path.split('?', 1)[0]
        experiment_paths = ('/experiments', '/experiments/activate', '/experiments/rename', '/experiments/delete')
        if path not in ('/start', '/stop', '/decisions/delete', *experiment_paths):
            self.send_json(404, {'error': 'Not found'})
            return
        if not self.origin_allowed():
            self.send_json(403, {'error': 'Request origin or content type rejected'})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 1 <= length <= MAX_CONTROL_BYTES:
                raise ValueError('Invalid request size')
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError('Request body must be a JSON object')
            if path == '/stop':
                with LOCK:
                    stop()
                    self.send_json(200, status())
                return
            if path == '/decisions/delete':
                ids = payload.get('ids')
                if not isinstance(ids, list) or not 1 <= len(ids) <= MAX_DELETE_IDS \
                        or not all(isinstance(item, str) for item in ids):
                    raise ValueError(f'ids must be a list of 1 to {MAX_DELETE_IDS} strings')
                _experiment, log_path = resolve_experiment(payload.get('experiment'))
                self.send_json(200, {'deleted': delete_decisions(set(ids), log_path)})
                return
            if path in experiment_paths:
                self.send_json(200, self.change_experiments(path, payload))
                return
            with LOCK:
                if 'content' in payload:
                    activate_upload(payload.get('filename'), payload['content'])
                else:
                    activate(payload['config'])
                self.send_json(200, status())
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': 'Configuration validation failed' if path == '/start' else 'Request rejected',
                                 'details': str(exc)})


class ModelHandler(Handler):
    def current(self):
        with LOCK:
            if deployment is None:
                self.reject(503, 'Switchyard is stopped')
                return None
            return deployment

    def do_GET(self):
        path = self.path.split('?', 1)[0]
        current = self.current()
        if current is None:
            return
        if path == '/health':
            self.send_json(200, {'status': 'ok'})
        elif path == '/v1/models':
            data = [{'id': route_id, 'object': 'model', 'owned_by': 'switchyard'} for route_id in sorted(current.routes)]
            self.send_json(200, {'object': 'list', 'data': data})
        else:
            self.reject(404, 'Not found')

    def do_POST(self):
        path = self.path.split('?', 1)[0]
        if path != '/v1/chat/completions':
            self.reject(404, 'Not found')
            return
        current = self.current()
        if current is None:
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 1 <= length <= MAX_CHAT_BYTES:
                raise ValueError('Invalid request size')
            raw = self.rfile.read(length)
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError('Request body must be a JSON object')
            route_id = payload.get('model')
            if not isinstance(route_id, str) or route_id not in current.routes:
                self.reject(404, 'Unknown model')
                return
            stream = payload.get('stream', False)
            if not isinstance(stream, bool):
                raise ValueError('stream must be a boolean')
            route = current.routes[route_id]
            self.trace = {'started': time.monotonic(), 'stream': stream, 'experiment': load_experiments()['active'],
                          'prompt': prompt_preview(payload.get('messages')),
                          'needle': last_user_text(payload.get('messages'))[:200]}
            if isinstance(current, NativeDeployment):
                self.finish_native(current, route, raw, stream)
                return
            selected, outcome_id, noop_reply = select(route, payload.get('messages'))
            if route.kind == 'noop':
                self.finish_noop(current.name, route, selected, outcome_id, noop_reply, stream)
                return
            forwarded = dict(payload)
            forwarded['model'] = selected
            self.finish_upstream(current.name, route, selected, outcome_id, forwarded, stream)
        except ValueError as exc:
            self.reject(400, str(exc))
        except RuntimeError as exc:
            self.reject(502, str(exc))
        except (TypeError, json.JSONDecodeError):
            self.reject(400, 'Request body must be JSON')

    def finish_noop(self, config_name, route, selected, outcome_id, text, stream):
        record(config_name, route, selected, outcome_id, 200, self.trace, (clip(text, PREVIEW_CHARS), None))
        if stream:
            data = noop_stream(route.route_id, text)
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_json(200, chat_completion(route.route_id, text))

    def finish_native(self, current, route, raw, stream):
        """Forward the request to the native server and relay its answer unchanged."""
        outcome_id = str(uuid4())
        flight = {'needle': self.trace['needle'], 'events': [], 'order': next(FLIGHT_ORDER)}
        self.trace['calls'] = flight['events']
        with TAP_LOCK:
            INFLIGHT[outcome_id] = flight
        try:
            request = urllib.request.Request(
                f'{current.base_url}/v1/chat/completions', data=raw, method='POST',
                headers={'Content-Type': 'application/json',
                         'Accept': 'text/event-stream' if stream else 'application/json'})
            try:
                response = OPENER.open(request, timeout=UPSTREAM_TIMEOUT)
                status_code = response.status
            except urllib.error.HTTPError as exc:
                response, status_code = exc, exc.code
            except (OSError, urllib.error.URLError) as exc:
                record(current.name, route, None, outcome_id, 0, self.trace, error='routing server request failed')
                raise RuntimeError('routing server request failed') from exc
            selected = response.headers.get(SELECTED_MODEL_HEADER)
            self.trace['host'] = current.hosts.get(selected)
            self.relay(current.name, route, selected, outcome_id, status_code,
                       response.headers.get('Content-Type'), response, stream)
        finally:
            with TAP_LOCK:
                INFLIGHT.pop(outcome_id, None)

    def finish_upstream(self, config_name, route, selected, outcome_id, payload, stream):
        self.trace['host'] = urlparse(route.target.base_url).hostname
        try:
            status_code, content_type, response = call_upstream(route.target, payload, stream)
        except RuntimeError as exc:
            record(config_name, route, selected, outcome_id, 0, self.trace, error=str(exc))
            raise
        self.relay(config_name, route, selected, outcome_id, status_code, content_type, response, stream)

    def relay(self, config_name, route, selected, outcome_id, status_code, content_type, response, stream):
        try:
            if stream and status_code < 400:
                self.send_response(status_code)
                self.send_header('Content-Type', content_type or 'text/event-stream')
                self.send_header('Cache-Control', 'no-cache')
                self.end_headers()
                seen = bytearray()
                try:
                    while True:
                        chunk = response.read(8192)
                        if not chunk:
                            break
                        if len(seen) < MAX_SUMMARY_BYTES:
                            seen += chunk
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except OSError:
                    record(config_name, route, selected, outcome_id, 0, self.trace,
                           reply_summary(bytes(seen), True), 'client disconnected')
                    return
                record(config_name, route, selected, outcome_id, status_code, self.trace,
                       reply_summary(bytes(seen), True))
                return
            body = response.read()
        finally:
            response.close()
        if status_code >= 400:
            record(config_name, route, selected, outcome_id, status_code, self.trace,
                   error=body.decode('utf-8', 'replace'))
        else:
            record(config_name, route, selected, outcome_id, status_code, self.trace,
                   reply_summary(body, False))
        self.send_response(status_code)
        self.send_header('Content-Type', content_type or 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)


def start_servers(host, control_port, model_port):
    ensure_loop()
    control = ThreadingHTTPServer((host, control_port), ControlHandler)
    model = ThreadingHTTPServer((host, model_port), ModelHandler)
    for server in (control, model):
        threading.Thread(target=server.serve_forever, name='http', daemon=True).start()
    return control, model


def shutdown(_signum, _frame):
    with LOCK:
        stop()
    raise SystemExit(0)


def main():
    control_port = int(os.environ.get('SWITCHYARD_CONTROL_PORT', '8080'))
    model_port = int(os.environ.get('SWITCHYARD_MODEL_PORT', '4000'))
    signal.signal(signal.SIGTERM, shutdown)
    if PRICE_LOOKUP:
        threading.Thread(target=price_refresher, name='price-refresher', daemon=True).start()
    start_servers('0.0.0.0', control_port, model_port)
    print(f'switchyard manager listening on {control_port} and {model_port}', file=sys.stderr)
    signal.pause()


if __name__ == '__main__':
    main()
