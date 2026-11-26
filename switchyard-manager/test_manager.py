import json
import threading
import os
import shutil
import tempfile
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import manager

REPO_CONFIGS = Path(__file__).resolve().parent.parent / 'configs'
ORIGIN = 'http://test'


class UpstreamHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get('Content-Length', '0'))
        body = json.loads(self.rfile.read(length))
        self.server.requests.append((body, self.headers.get('Authorization')))
        if body.get('stream'):
            data = (b'data: {"choices":[{"delta":{"content":"Hi"}}]}\n\n'
                    b'data: {"choices":[{"delta":{"content":" there"}}]}\n\n'
                    b'data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}\n\n'
                    b'data: [DONE]\n\n')
            content_type = 'text/event-stream'
        else:
            data = json.dumps({
                'id': 'upstream', 'model': body['model'], 'temperature': body.get('temperature'),
                'choices': [{'message': {'role': 'assistant', 'content': 'Hello from upstream'}}],
                'usage': {'prompt_tokens': 7, 'completion_tokens': 4, 'total_tokens': 11, 'extra': 1},
            }).encode()
            content_type = 'application/json'
        self.send_response(200)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, _format, *_args):
        return


class DecisionHandler(BaseHTTPRequestHandler):
    """A stand-in System One decision model: answers 'capable' for hard-sounding requests."""

    def do_POST(self):
        length = int(self.headers.get('Content-Length', '0'))
        body = json.loads(self.rfile.read(length))
        self.server.requests.append((body, self.headers.get('Authorization')))
        hard = any(word in json.dumps(body.get('state')).lower() for word in ('prove', 'architecture'))
        answers = {}
        for question_id, question in body['questions'].items():
            options = list(question['criteria'])
            pick = 'capable' if hard else 'efficient'
            answers[question_id] = {
                'type': 'choice', 'choice': pick,
                'probabilities': {option: 0.95 if option == pick else 0.05 for option in options},
            }
        data = json.dumps({'id': 'stub', 'model': 'stub-decision', 'answers': answers}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, _format, *_args):
        return


class ManagerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.config_dir = root / 'configs'
        cls.config_dir.mkdir()
        cls.log_path = root / 'routing.jsonl'
        upstream = ThreadingHTTPServer(('127.0.0.1', 0), UpstreamHandler)
        upstream.requests = []
        cls.upstream = upstream
        cls.upstream_thread = __import__('threading').Thread(target=upstream.serve_forever, daemon=True)
        cls.upstream_thread.start()
        decision = ThreadingHTTPServer(('127.0.0.1', 0), DecisionHandler)
        decision.requests = []
        cls.decision = decision
        cls.decision_port = decision.server_address[1]
        threading_module = __import__('threading')
        threading_module.Thread(target=decision.serve_forever, daemon=True).start()
        port = upstream.server_address[1]
        (cls.config_dir / 'routes.toml').write_text(
            f'''
schema_version = 1

[llm_clients.local]
format = "openai_chat"
base_url = "http://127.0.0.1:{port}/v1"
api_key_env = "TEST_PROVIDER_KEY"

[targets.mini]
id = "gpt-4o-mini"
llm_client = "local"

[routes.mini]
id = "switchyard/openai-mini"
type = "passthrough"
target = "mini"
''',
            encoding='utf-8',
        )
        (cls.config_dir / 'demo.toml').write_text(REPO_CONFIGS.joinpath('demo.toml').read_text(encoding='utf-8'), encoding='utf-8')
        (cls.config_dir / 'stage.toml').write_text(
            '''
schema_version = 1
[routes.stage]
id = "switchyard/stage"
type = "bogus_router"
''',
            encoding='utf-8',
        )
        link = cls.config_dir / 'linked.toml'
        link.symlink_to(cls.config_dir / 'demo.toml')
        manager.CONFIGS = cls.config_dir.resolve()
        manager.ROUTING_LOG = cls.log_path
        manager.ALLOWED_ORIGINS.add(ORIGIN)
        os.environ['TEST_PROVIDER_KEY'] = 'secret-key'
        os.environ['TEST_DECISION_KEY'] = 'decision-key'
        cls.control, cls.model = manager.start_servers('127.0.0.1', 0, 0)
        cls.control_port = cls.control.server_address[1]
        cls.model_port = cls.model.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.control.shutdown()
        cls.model.shutdown()
        cls.upstream.shutdown()
        cls.decision.shutdown()
        cls.tmp.cleanup()

    def setUp(self):
        self.upstream.requests.clear()
        self.decision.requests.clear()
        if self.log_path.exists():
            self.log_path.unlink()
        manager.experiments_file().unlink(missing_ok=True)
        shutil.rmtree(manager.experiments_dir(), ignore_errors=True)
        manager.EXPERIMENT_COUNTS.clear()
        with manager.LOCK:
            manager.stop()

    def request(self, port, path, payload=None, origin=None):
        data = None if payload is None else json.dumps(payload).encode()
        headers = {}
        if payload is not None:
            headers['Content-Type'] = 'application/json'
        if origin:
            headers['Origin'] = origin
        request = urllib.request.Request(f'http://127.0.0.1:{port}{path}', data=data, headers=headers, method='GET' if data is None else 'POST')
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode() or 'null')
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode()
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = raw
            return exc.code, parsed

    def stream(self, payload):
        request = urllib.request.Request(
            f'http://127.0.0.1:{self.model_port}/v1/chat/completions',
            data=json.dumps(payload).encode(),
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.read().decode()

    def start(self, name):
        return self.request(self.control_port, '/start', {'config': name}, origin=ORIGIN)

    def test_lists_regular_toml_files_only(self):
        status, body = self.request(self.control_port, '/configs')
        self.assertEqual(status, 200)
        self.assertEqual(body['configs'], ['demo.toml', 'routes.toml', 'stage.toml'])

    def upload(self, payload):
        return self.request(self.control_port, '/start', payload, origin=ORIGIN)

    def test_uploaded_config_can_be_started(self):
        content = REPO_CONFIGS.joinpath('demo.toml').read_text(encoding='utf-8')
        status, body = self.upload({'filename': 'C:\\Users\\me\\my routes.toml', 'content': content})
        self.assertEqual(status, 200, body)
        self.assertTrue(body['running'])
        self.assertEqual(body['config'], 'uploaded:my_routes.toml')
        status, body = self.request(self.model_port, '/v1/chat/completions', {
            'model': 'switchyard/demo',
            'messages': [{'role': 'user', 'content': 'Hi'}],
        })
        self.assertEqual(status, 200, body)
        self.assertEqual(body['choices'][0]['message']['content'], 'OK')
        status, decisions = self.request(self.control_port, '/decisions')
        self.assertEqual(decisions['decisions'][0]['config'], 'uploaded:my_routes.toml')

    def test_uploaded_config_replaces_the_loaded_one_each_time(self):
        first = 'schema_version = 1\n[routes.a]\nid = "switchyard/first"\ntype = "noop"\n'
        second = 'schema_version = 1\n[routes.a]\nid = "switchyard/second"\ntype = "noop"\n'
        self.assertEqual(self.upload({'filename': 'same.toml', 'content': first})[0], 200)
        self.assertEqual(self.upload({'filename': 'same.toml', 'content': second})[0], 200)
        status, body = self.request(self.model_port, '/v1/models')
        self.assertEqual([m['id'] for m in body['data']], ['switchyard/second'])

    def test_invalid_uploads_are_rejected(self):
        bad_route = 'schema_version = 1\n[routes.a]\nid = "a"\ntype = "stage_router"\n'
        for payload in (
            {'filename': 'x.txt', 'content': 'schema_version = 1'},
            {'filename': 'x.toml', 'content': ''},
            {'filename': 'x.toml', 'content': 'not toml ['},
            {'filename': 'x.toml', 'content': bad_route},
            {'filename': 5, 'content': 'schema_version = 1'},
            {'content': 'schema_version = 1'},
        ):
            status, _body = self.upload(payload)
            self.assertEqual(status, 400, payload)
        status, state = self.request(self.control_port, '/status')
        self.assertFalse(state['running'])

    def test_upload_needs_an_allowed_origin(self):
        status, _body = self.request(self.control_port, '/start', {'filename': 'x.toml', 'content': 'schema_version = 1'}, origin='http://evil.example')
        self.assertEqual(status, 403)

    def classifier_config(self, decision_key_env='TEST_DECISION_KEY'):
        return f'''
schema_version = 1

[llm_clients.up]
format = "openai_chat"
base_url = "http://127.0.0.1:{self.upstream.server_address[1]}/v1"
api_key_env = "TEST_PROVIDER_KEY"

[decision_clients.local]
format = "system_one"
endpoint = "http://127.0.0.1:{self.decision_port}/v1/systemone"
api_key_env = "{decision_key_env}"
timeout_ms = 5000

[decision_targets.judge]
id = "local-classifier"
decision_client = "local"

[targets.strong]
id = "strong-model"
llm_client = "up"

[targets.weak]
id = "weak-model"
llm_client = "up"

[routes.classifier]
id = "classifier"
type = "llm_classifier"
mode = "capability"
classifier_target = "judge"
strong_target = "strong"
weak_target = "weak"
classify_trigger = "every_request"
fail_open = true

[routes.classifier.decision]
cutoff = 0.6
instructions = "Choose the tier best suited to the request."

[routes.direct]
id = "direct"
type = "passthrough"
target = "strong"
'''

    def chat(self, model, text, **extra):
        return self.request(self.model_port, '/v1/chat/completions', {
            'model': model, 'messages': [{'role': 'user', 'content': text}], **extra})

    def test_llm_classifier_routes_through_the_decision_model(self):
        status, body = self.upload({'filename': 'classifier.toml', 'content': self.classifier_config()})
        self.assertEqual(status, 200, body)
        self.assertEqual(body['config'], 'uploaded:classifier.toml')
        status, models = self.request(self.model_port, '/v1/models')
        self.assertEqual([m['id'] for m in models['data']], ['classifier', 'direct'])

        status, answer = self.chat('classifier', 'say hi')
        self.assertEqual(status, 200, answer)
        self.assertEqual(answer['model'], 'weak-model')
        status, answer = self.chat('classifier', 'please prove the architecture is sound')
        self.assertEqual(status, 200, answer)
        self.assertEqual(answer['model'], 'strong-model')

        decision_body, authorization = self.decision.requests[0]
        self.assertEqual(authorization, 'Bearer decision-key')
        self.assertEqual(decision_body['model'], 'local-classifier')
        self.assertEqual(list(decision_body['questions']['route']['criteria']), ['capable', 'efficient'])
        self.assertEqual(self.upstream.requests[0][1], 'Bearer secret-key')

        status, decisions = self.request(self.control_port, '/decisions')
        newest, previous = decisions['decisions'][:2]
        self.assertEqual((newest['route_id'], newest['route_type'], newest['selected_model'], newest['status']),
                         ('classifier', 'llm_classifier', 'strong-model', 200))
        self.assertEqual(previous['selected_model'], 'weak-model')
        self.assertEqual(newest['config'], 'uploaded:classifier.toml')
        self.assertTrue(newest['outcome_id'])
        status, stats = self.request(self.control_port, '/stats')
        self.assertEqual((stats['requests'], stats['errors']), (2, 0))
        self.assertEqual(stats['routes']['classifier']['requests'], 2)

    def test_decision_model_calls_are_logged_in_full(self):
        self.upload({'filename': 'classifier.toml', 'content': self.classifier_config()})
        status, _answer = self.chat('classifier', 'please prove the architecture is sound')
        self.assertEqual(status, 200)
        sent, _authorization = self.decision.requests[0]

        entries = self.request(self.control_port, '/decisions')[1]['decisions']
        entry = entries[0]
        self.assertNotIn('decision_calls', entry)  # the list only carries the summary
        self.assertTrue(entry['has_calls'])
        summary, = entry['decision']
        self.assertEqual((summary['client'], summary['status'], summary['question'], summary['choice']),
                         ('local', 200, 'route', 'capable'))
        self.assertEqual(summary['probabilities'], {'capable': 0.95, 'efficient': 0.05})
        self.assertIsInstance(summary['duration_ms'], int)
        self.assertEqual(summary['model'], 'local-classifier')

        calls = self.request(self.control_port, f"/decision-calls?id={entry['outcome_id']}")[1]['calls']
        call, = calls
        self.assertEqual(call['request'], sent)  # exactly what the decision model received
        self.assertIn('prove the architecture', json.dumps(call['request']['state']))
        self.assertEqual(call['response']['answers']['route']['choice'], 'capable')
        self.assertEqual(call['endpoint'], f'http://127.0.0.1:{self.decision_port}/v1/systemone')
        self.assertNotIn('decision-key', json.dumps(call))  # credentials are never logged
        self.assertNotIn('/tap/', json.dumps(call))

        full = self.request(self.control_port, '/decisions?full=1')[1]['decisions'][0]
        self.assertEqual(full['decision_calls'], calls)
        self.assertEqual(self.request(self.control_port, '/decision-calls?id=nope')[1], {'calls': []})

    def test_concurrent_requests_keep_their_own_decision_calls(self):
        self.upload({'filename': 'classifier.toml', 'content': self.classifier_config()})
        prompts = [f'question number {number} about topic {number * 7}' for number in range(8)]
        threads = [threading.Thread(target=self.chat, args=('classifier', prompt)) for prompt in prompts]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        full = self.request(self.control_port, '/decisions?full=1')[1]['decisions']
        self.assertEqual(len(full), 8)
        for entry in full:
            call, = entry['decision_calls']
            self.assertIn(entry['prompt'], json.dumps(call['request']['state']))

    def test_passthrough_routes_have_no_decision_calls(self):
        self.upload({'filename': 'classifier.toml', 'content': self.classifier_config()})
        self.chat('direct', 'say hi')
        entry = self.request(self.control_port, '/decisions')[1]['decisions'][0]
        self.assertNotIn('has_calls', entry)
        self.assertEqual(self.request(self.control_port, f"/decision-calls?id={entry['outcome_id']}")[1], {'calls': []})

    def test_a_failing_decision_model_is_logged_and_the_request_still_answers(self):
        config = self.classifier_config().replace(f':{self.decision_port}/', ':9/')  # nothing listens on port 9
        self.upload({'filename': 'down.toml', 'content': config})
        status, answer = self.chat('classifier', 'say hi')
        self.assertEqual(status, 200, answer)  # fail_open falls back to the strong target
        self.assertEqual(answer['model'], 'strong-model')
        entry = self.request(self.control_port, '/decisions?full=1')[1]['decisions'][0]
        call, = entry['decision_calls']
        self.assertEqual(call['status'], 0)
        self.assertIn('decision model request failed', call['error'])

    def test_decision_endpoints_are_pointed_at_the_relay_without_moving_lines(self):
        text = ('# endpoint = "x"\n[decision_clients.local]  # one\nformat = "system_one"\n'
                'endpoint = "http://decision-model:8000/v1/systemone"  # model\n\n'
                '[llm_clients.a]\nendpoint = "http://untouched"\n')
        rewritten, targets = manager.tap_decision_clients(text, manager.tomllib.loads(text), 4321)
        self.assertEqual(len(text.split('\n')), len(rewritten.split('\n')))
        (key, (client, original)), = targets.items()
        self.assertEqual((client, original), ('local', 'http://decision-model:8000/v1/systemone'))
        self.assertIn(f'endpoint = "http://127.0.0.1:4321/tap/{key}"  # model', rewritten)
        self.assertIn('endpoint = "http://untouched"', rewritten)
        self.assertEqual(manager.tap_decision_clients(text, {}, 4321), (text, {}))
        self.assertEqual(manager.public_url('https://user:pw@example.com:8443/v1/x?key=SECRET'),
                         'https://example.com:8443/v1/x')

    def test_native_routes_serve_passthrough_and_streaming(self):
        self.upload({'filename': 'classifier.toml', 'content': self.classifier_config()})
        decision_calls = len(self.decision.requests)
        status, answer = self.chat('direct', 'say hi')
        self.assertEqual((status, answer['model']), (200, 'strong-model'))
        self.assertEqual(len(self.decision.requests), decision_calls)
        status, body = self.stream({'model': 'classifier', 'stream': True,
                                    'messages': [{'role': 'user', 'content': 'say hi'}]})
        self.assertEqual(status, 200)
        self.assertIn('data: [DONE]', body)
        self.assertTrue(any(request[0].get('stream') for request in self.upstream.requests))
        status, decisions = self.request(self.control_port, '/decisions')
        self.assertEqual(decisions['decisions'][0]['route_id'], 'classifier')
        self.assertEqual(decisions['decisions'][0]['selected_model'], 'weak-model')

    def test_native_unknown_model_and_stop(self):
        self.upload({'filename': 'classifier.toml', 'content': self.classifier_config()})
        status, _answer = self.chat('missing', 'hi')
        self.assertEqual(status, 404)
        native_url = manager.deployment.base_url
        self.assertEqual(urllib.request.urlopen(native_url + '/health', timeout=5).status, 200)
        status, _body = self.request(self.control_port, '/stop', {}, origin=ORIGIN)
        self.assertEqual(status, 200)
        status, _answer = self.chat('classifier', 'hi')
        self.assertEqual(status, 503)
        self.assertIsNone(manager.deployment)
        with self.assertRaises(Exception):
            urllib.request.urlopen(native_url + '/health', timeout=3)

    def test_restarting_a_config_reloads_the_file(self):
        path = self.config_dir / 'reload.toml'
        for route_id in ('switchyard/first', 'switchyard/second'):
            path.write_text(f'schema_version = 1\n[targets]\n[routes.a]\nid = "{route_id}"\ntype = "noop"\n', encoding='utf-8')
            self.assertEqual(self.start('reload.toml')[0], 200)
            status, models = self.request(self.model_port, '/v1/models')
            self.assertEqual([m['id'] for m in models['data']], [route_id])
        path.unlink()

    def test_invalid_native_configs_explain_the_problem(self):
        status, body = self.upload({'filename': 'bad.toml', 'content': self.classifier_config('MISSING_DECISION_KEY')})
        self.assertEqual(status, 400)
        self.assertIn('MISSING_DECISION_KEY', body['details'])
        self.assertLess(len(body['details']), 400)
        status, body = self.upload({'filename': 'bad.toml', 'content': 'schema_version = 1\n[routes.a]\nid = "a"\ntype = "llm_classifier"\n'})
        self.assertEqual(status, 400)
        self.assertNotIn('/tmp/', body['details'])
        status, state = self.request(self.control_port, '/status')
        self.assertFalse(state['running'])

    def test_nested_configs_are_listed_and_can_start(self):
        nested = self.config_dir / 'team' / 'a'
        nested.mkdir(parents=True)
        (nested / 'inner.toml').write_text(REPO_CONFIGS.joinpath('demo.toml').read_text(encoding='utf-8'), encoding='utf-8')
        try:
            status, body = self.request(self.control_port, '/configs')
            self.assertEqual(status, 200)
            self.assertIn('team/a/inner.toml', body['configs'])
            status, body = self.start('team/a/inner.toml')
            self.assertEqual(status, 200, body)
            self.assertEqual(body['config'], 'team/a/inner.toml')
        finally:
            shutil.rmtree(self.config_dir / 'team')

    def test_paths_outside_the_config_folder_are_rejected(self):
        demo = REPO_CONFIGS.joinpath('demo.toml').read_text(encoding='utf-8')
        root = Path(self.tmp.name)
        (root / 'outside.toml').write_text(demo, encoding='utf-8')
        (self.config_dir / 'escape').symlink_to(root, target_is_directory=True)
        hidden = self.config_dir / '.hidden'
        hidden.mkdir()
        (hidden / 'x.toml').write_text(demo, encoding='utf-8')
        try:
            status, body = self.request(self.control_port, '/configs')
            self.assertNotIn('escape/outside.toml', body['configs'])
            self.assertFalse(any(name.startswith('.hidden') for name in body['configs']))
            for name in ('../outside.toml', 'escape/outside.toml', '/etc/passwd.toml',
                         'team/../demo.toml', '.hidden/x.toml', 'sub\\x.toml', 'missing/none.toml'):
                status, _body = self.start(name)
                self.assertEqual(status, 400, name)
            status, state = self.request(self.control_port, '/status')
            self.assertFalse(state['running'])
        finally:
            (self.config_dir / 'escape').unlink()
            shutil.rmtree(hidden)
            (root / 'outside.toml').unlink()

    def test_passthrough_chat_uses_selected_model_and_provider_key(self):
        status, body = self.start('routes.toml')
        self.assertEqual(status, 200, body)
        self.assertTrue(body['running'])
        status, body = self.request(self.model_port, '/v1/chat/completions', {
            'model': 'switchyard/openai-mini',
            'messages': [{'role': 'user', 'content': 'Reply with one short greeting.'}],
            'temperature': 0,
        })
        self.assertEqual(status, 200, body)
        self.assertEqual(body['model'], 'gpt-4o-mini')
        self.assertEqual(body['temperature'], 0)
        forwarded, authorization = self.upstream.requests[0]
        self.assertEqual(forwarded['model'], 'gpt-4o-mini')
        self.assertEqual(forwarded['messages'][0]['content'], 'Reply with one short greeting.')
        self.assertEqual(authorization, 'Bearer secret-key')
        status, decisions = self.request(self.control_port, '/decisions')
        self.assertEqual(decisions['decisions'][0]['route_type'], 'passthrough')
        self.assertEqual(decisions['decisions'][0]['selected_model'], 'gpt-4o-mini')
        self.assertTrue(decisions['decisions'][0]['outcome_id'])
        status, stats = self.request(self.control_port, '/stats')
        self.assertEqual(stats['requests'], 1)
        self.assertEqual(stats['errors'], 0)

    def test_streaming_relays_upstream_events(self):
        self.start('routes.toml')
        status, body = self.stream({
            'model': 'switchyard/openai-mini',
            'stream': True,
            'messages': [{'role': 'user', 'content': 'Hi'}],
        })
        self.assertEqual(status, 200)
        self.assertIn('data: [DONE]', body)
        self.assertTrue(self.upstream.requests[0][0]['stream'])

    def test_decisions_record_what_the_viewer_shows(self):
        self.start('routes.toml')
        content = [{'type': 'text', 'text': 'Part one.'}, {'type': 'text', 'text': 'Part two.'}]
        status, _body = self.request(self.model_port, '/v1/chat/completions', {
            'model': 'switchyard/openai-mini',
            'messages': [{'role': 'system', 'content': 'Be brief.'}, {'role': 'user', 'content': content},
                         {'role': 'assistant', 'content': 'ok'}]})
        self.assertEqual(status, 200)
        entry = self.request(self.control_port, '/decisions')[1]['decisions'][0]
        self.assertEqual(entry['prompt'], 'Part one. Part two.')
        self.assertEqual(entry['reply'], 'Hello from upstream')
        self.assertEqual(entry['usage'], {'prompt_tokens': 7, 'completion_tokens': 4, 'total_tokens': 11})
        self.assertIs(entry['stream'], False)
        self.assertIsInstance(entry['duration_ms'], int)

        self.stream({'model': 'switchyard/openai-mini', 'stream': True,
                     'messages': [{'role': 'user', 'content': 'x' * 2000}]})
        entry = self.request(self.control_port, '/decisions')[1]['decisions'][0]
        self.assertEqual(entry['reply'], 'Hi there')
        self.assertEqual(entry['usage']['total_tokens'], 5)
        self.assertIs(entry['stream'], True)
        self.assertLessEqual(len(entry['prompt']), manager.PREVIEW_CHARS)
        self.assertTrue(entry['prompt'].endswith('…'))

    def test_noop_decisions_record_the_canned_reply(self):
        self.start('demo.toml')
        self.request(self.model_port, '/v1/chat/completions',
                     {'model': 'switchyard/demo', 'messages': [{'role': 'user', 'content': 'Hi there'}]})
        entry = self.request(self.control_port, '/decisions')[1]['decisions'][0]
        self.assertEqual((entry['prompt'], entry['reply']), ('Hi there', 'OK'))

    def test_failed_upstream_calls_keep_the_reason(self):
        self.start('routes.toml')
        original = manager.call_upstream
        manager.call_upstream = lambda *args: (_ for _ in ()).throw(RuntimeError('upstream request failed'))
        try:
            status, _body = self.request(self.model_port, '/v1/chat/completions', {
                'model': 'switchyard/openai-mini', 'messages': [{'role': 'user', 'content': 'Hi'}]})
        finally:
            manager.call_upstream = original
        self.assertEqual(status, 502)
        entry = self.request(self.control_port, '/decisions')[1]['decisions'][0]
        self.assertEqual((entry['status'], entry['error'], entry['prompt']), (0, 'upstream request failed', 'Hi'))

    def test_decisions_limit_is_bounded(self):
        self.start('demo.toml')
        for number in range(25):
            self.request(self.model_port, '/v1/chat/completions',
                         {'model': 'switchyard/demo', 'messages': [{'role': 'user', 'content': f'n{number}'}]})
        decisions = lambda query='': self.request(self.control_port, '/decisions' + query)[1]['decisions']
        self.assertEqual(len(decisions()), 20)
        self.assertEqual(len(decisions('?limit=25')), 25)
        self.assertEqual(decisions('?limit=3')[0]['prompt'], 'n24')
        self.assertEqual(len(decisions('?limit=nonsense')), 20)
        self.assertEqual(len(decisions('?limit=-5')), 1)
        self.assertLessEqual(len(decisions('?limit=99999999')), manager.MAX_DECISIONS)

    def test_decisions_can_be_deleted_by_id(self):
        self.start('demo.toml')
        for number in range(5):
            self.request(self.model_port, '/v1/chat/completions',
                         {'model': 'switchyard/demo', 'messages': [{'role': 'user', 'content': f'n{number}'}]})
        entries = self.request(self.control_port, '/decisions')[1]['decisions']
        doomed = [entries[1]['outcome_id'], entries[3]['outcome_id']]
        with manager.ROUTING_LOG.open('a', encoding='utf-8') as log:
            log.write('not json\n')
        status, body = self.request(self.control_port, '/decisions/delete', {'ids': doomed + ['unknown-id']}, origin=ORIGIN)
        self.assertEqual((status, body), (200, {'deleted': 2}))
        left = self.request(self.control_port, '/decisions')[1]['decisions']
        self.assertEqual([e['prompt'] for e in left], ['n4', 'n2', 'n0'])
        self.assertIn('not json', manager.ROUTING_LOG.read_text(encoding='utf-8'))
        self.assertFalse(manager.ROUTING_LOG.with_name(manager.ROUTING_LOG.name + '.tmp').exists())
        # New entries still append to the rewritten log.
        self.request(self.model_port, '/v1/chat/completions',
                     {'model': 'switchyard/demo', 'messages': [{'role': 'user', 'content': 'after'}]})
        self.assertEqual(self.request(self.control_port, '/decisions')[1]['decisions'][0]['prompt'], 'after')

    def test_delete_is_validated_and_needs_an_allowed_origin(self):
        self.start('demo.toml')
        self.request(self.model_port, '/v1/chat/completions',
                     {'model': 'switchyard/demo', 'messages': [{'role': 'user', 'content': 'keep me'}]})
        entry = self.request(self.control_port, '/decisions')[1]['decisions'][0]
        status, _body = self.request(self.control_port, '/decisions/delete', {'ids': [entry['outcome_id']]})
        self.assertEqual(status, 403)
        status, _body = self.request(self.control_port, '/decisions/delete', {'ids': [entry['outcome_id']]},
                                     origin='http://evil.example')
        self.assertEqual(status, 403)
        for bad in ({}, {'ids': []}, {'ids': 'all'}, {'ids': [1]}, {'ids': ['x'] * (manager.MAX_DELETE_IDS + 1)}):
            status, _body = self.request(self.control_port, '/decisions/delete', bad, origin=ORIGIN)
            self.assertEqual(status, 400, bad)
        self.assertEqual(self.request(self.control_port, '/decisions')[1]['decisions'][0]['prompt'], 'keep me')

    # ---------- experiments ----------
    def say(self, text):
        status, _body = self.request(self.model_port, '/v1/chat/completions',
                                     {'model': 'switchyard/demo', 'messages': [{'role': 'user', 'content': text}]})
        self.assertEqual(status, 200)

    def prompts(self, experiment=None):
        query = '' if experiment is None else f'?experiment={experiment}'
        status, body = self.request(self.control_port, '/decisions' + query)
        self.assertEqual(status, 200, body)
        return [entry['prompt'] for entry in body['decisions']]

    def experiments(self):
        status, body = self.request(self.control_port, '/experiments')
        self.assertEqual(status, 200, body)
        return body

    def make_experiment(self, name, **extra):
        status, body = self.request(self.control_port, '/experiments', {'name': name, **extra}, origin=ORIGIN)
        self.assertEqual(status, 200, body)
        return body['created']

    def test_there_is_a_default_experiment_that_holds_the_existing_log(self):
        listed = self.experiments()
        self.assertEqual(listed['active'], 'default')
        self.assertEqual([(e['id'], e['active'], e['count']) for e in listed['experiments']], [('default', True, 0)])
        self.start('demo.toml')
        self.say('first')
        self.assertEqual(self.experiments()['experiments'][0]['count'], 1)
        entry = self.request(self.control_port, '/decisions')[1]['decisions'][0]
        self.assertEqual(entry['experiment'], 'default')
        self.assertIn('first', manager.ROUTING_LOG.read_text(encoding='utf-8'))

    def test_a_new_experiment_becomes_active_and_keeps_its_own_records(self):
        self.start('demo.toml')
        self.say('before')
        created = self.make_experiment('Run 1', description='  first   try\n')
        self.assertEqual(created, 'run-1')
        listed = self.experiments()
        self.assertEqual((listed['active'], [e['id'] for e in listed['experiments']]), ('run-1', ['default', 'run-1']))
        self.assertEqual(listed['experiments'][1]['description'], 'first try')
        self.say('during one')
        self.say('during two')
        self.make_experiment('Run 2')
        self.say('during three')
        # Without a parameter the viewer gets the active experiment; each one lists only its own records.
        self.assertEqual(self.prompts(), ['during three'])
        self.assertEqual(self.prompts('run-2'), ['during three'])
        self.assertEqual(self.prompts('run-1'), ['during two', 'during one'])
        self.assertEqual(self.prompts('default'), ['before'])
        self.assertEqual([(e['id'], e['count']) for e in self.experiments()['experiments']],
                         [('default', 1), ('run-1', 2), ('run-2', 1)])
        body = self.request(self.control_port, '/decisions?experiment=run-1')[1]
        self.assertEqual(body['experiment'], 'run-1')
        self.assertEqual({e['experiment'] for e in body['decisions']}, {'run-1'})
        self.assertEqual(self.request(self.control_port, '/decisions?experiment=nope')[0], 404)
        self.assertEqual(self.request(self.control_port, '/decision-calls?experiment=nope&id=x')[0], 404)

    def test_switching_the_active_experiment_changes_where_new_records_go(self):
        self.start('demo.toml')
        self.make_experiment('A')
        self.make_experiment('B')
        status, listed = self.request(self.control_port, '/experiments/activate', {'id': 'a'}, origin=ORIGIN)
        self.assertEqual((status, listed['active']), (200, 'a'))
        self.say('into a')
        status, _body = self.request(self.control_port, '/experiments/activate', {'id': 'default'}, origin=ORIGIN)
        self.assertEqual(status, 200)
        self.say('into default')
        self.assertEqual((self.prompts('a'), self.prompts('b'), self.prompts('default')),
                         (['into a'], [], ['into default']))
        # The active experiment survives a restart, because it is read from the index file.
        self.assertEqual(manager.load_experiments()['active'], 'default')

    def test_a_request_is_recorded_where_it_started(self):
        self.start('demo.toml')
        self.make_experiment('Slow')
        route = manager.Route('switchyard/demo', 'noop', None)
        trace = {'started': 0.0, 'stream': False, 'prompt': 'slow one', 'experiment': 'slow'}
        self.make_experiment('Next')
        manager.record('demo.toml', route, 'switchyard/demo', 'id-1', 200, trace)
        self.assertEqual((self.prompts('slow'), self.prompts('next')), (['slow one'], []))
        # If the experiment was deleted while the request ran, the record goes to the active one.
        self.request(self.control_port, '/experiments/delete', {'id': 'slow'}, origin=ORIGIN)
        manager.record('demo.toml', route, 'switchyard/demo', 'id-2', 200, trace)
        self.assertEqual(self.prompts('next'), ['slow one'])
        self.assertFalse((manager.experiments_dir() / 'slow.jsonl').exists())

    def test_experiment_names_are_validated(self):
        self.make_experiment('Baseline')
        for bad in ({}, {'name': ''}, {'name': '   '}, {'name': 5}, {'name': 'x' * 81}, {'name': 'baseline'},
                    {'name': ' BASELINE '}, {'name': 'Default'}, {'name': 'bad\x00name'},
                    {'name': 'ok', 'description': 'd' * 401}, {'name': 'ok', 'description': 7}):
            status, body = self.request(self.control_port, '/experiments', bad, origin=ORIGIN)
            self.assertEqual((status, body['error']), (400, 'Request rejected'), bad)
        self.assertEqual(len(self.experiments()['experiments']), 2)
        # Names that differ only in punctuation still get distinct ids, and none is the reserved one.
        self.assertEqual([self.make_experiment('A B'), self.make_experiment('A-B'), self.make_experiment('default!')],
                         ['a-b', 'a-b-2', 'default-2'])
        self.assertEqual(self.make_experiment('日本語'), 'experiment')

    def test_experiments_can_be_renamed(self):
        self.make_experiment('First', description='keep this')
        self.make_experiment('Second')
        status, listed = self.request(self.control_port, '/experiments/rename', {'id': 'first', 'name': 'Renamed'}, origin=ORIGIN)
        self.assertEqual(status, 200)
        first = listed['experiments'][1]
        self.assertEqual((first['id'], first['name'], first['description']), ('first', 'Renamed', 'keep this'))
        status, listed = self.request(self.control_port, '/experiments/rename',
                                      {'id': 'first', 'name': 'Renamed', 'description': 'new note'}, origin=ORIGIN)
        self.assertEqual((status, listed['experiments'][1]['description']), (200, 'new note'))
        for bad in ({'id': 'first', 'name': 'second'}, {'id': 'default', 'name': 'Mine'}, {'id': 'nope', 'name': 'x'},
                    {'id': 'first', 'name': ''}, {'name': 'x'}, {'id': 3, 'name': 'x'}):
            status, _body = self.request(self.control_port, '/experiments/rename', bad, origin=ORIGIN)
            self.assertEqual(status, 400, bad)

    def test_deleting_an_experiment_removes_its_records_and_activates_the_default(self):
        self.start('demo.toml')
        self.say('keep')
        self.make_experiment('Doomed')
        self.say('lose')
        self.make_experiment('Survivor')
        self.request(self.control_port, '/experiments/activate', {'id': 'doomed'}, origin=ORIGIN)
        status, listed = self.request(self.control_port, '/experiments/delete', {'id': 'doomed'}, origin=ORIGIN)
        self.assertEqual((status, listed['active']), (200, 'default'))
        self.assertEqual([e['id'] for e in listed['experiments']], ['default', 'survivor'])
        self.assertFalse((manager.experiments_dir() / 'doomed.jsonl').exists())
        self.assertEqual(self.request(self.control_port, '/decisions?experiment=doomed')[0], 404)
        self.assertEqual(self.prompts('default'), ['keep'])
        for bad in ({'id': 'default'}, {'id': 'doomed'}, {}, {'id': ['survivor']}):
            self.assertEqual(self.request(self.control_port, '/experiments/delete', bad, origin=ORIGIN)[0], 400, bad)
        # A new experiment that reuses the id starts empty.
        self.assertEqual(self.make_experiment('Doomed'), 'doomed')
        self.assertEqual(self.prompts('doomed'), [])

    def test_decisions_are_deleted_from_the_chosen_experiment_only(self):
        self.start('demo.toml')
        self.make_experiment('One')
        self.say('shared text')
        self.make_experiment('Two')
        self.say('shared text')
        one = self.request(self.control_port, '/decisions?experiment=one')[1]['decisions'][0]
        # An id from another experiment matches nothing, and no experiment means the active one.
        status, body = self.request(self.control_port, '/decisions/delete', {'ids': [one['outcome_id']]}, origin=ORIGIN)
        self.assertEqual((status, body), (200, {'deleted': 0}))
        status, body = self.request(self.control_port, '/decisions/delete',
                                    {'ids': [one['outcome_id']], 'experiment': 'one'}, origin=ORIGIN)
        self.assertEqual((status, body), (200, {'deleted': 1}))
        self.assertEqual((self.prompts('one'), self.prompts('two')), ([], ['shared text']))
        status, _body = self.request(self.control_port, '/decisions/delete',
                                     {'ids': ['x'], 'experiment': 'nope'}, origin=ORIGIN)
        self.assertEqual(status, 400)

    def test_decision_model_calls_are_found_in_the_chosen_experiment(self):
        self.make_experiment('Calls')
        entry = {'time': '2026-01-01T00:00:00+00:00', 'outcome_id': 'abc', 'decision_calls': [{'client': 'local'}]}
        path = manager.experiment_path('calls')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(entry) + '\n', encoding='utf-8')
        self.assertEqual(self.request(self.control_port, '/decision-calls?id=abc&experiment=calls')[1],
                         {'calls': [{'client': 'local'}]})
        self.assertEqual(self.request(self.control_port, '/decision-calls?id=abc&experiment=default')[1], {'calls': []})
        self.assertEqual(self.request(self.control_port, '/decision-calls?id=abc')[1], {'calls': [{'client': 'local'}]})

    def test_experiment_changes_need_an_allowed_origin(self):
        for path, body in (('/experiments', {'name': 'X'}), ('/experiments/activate', {'id': 'default'}),
                           ('/experiments/rename', {'id': 'x', 'name': 'Y'}), ('/experiments/delete', {'id': 'x'})):
            self.assertEqual(self.request(self.control_port, path, body)[0], 403, path)
            self.assertEqual(self.request(self.control_port, path, body, origin='http://evil.example')[0], 403, path)
        self.assertEqual(len(self.experiments()['experiments']), 1)

    def test_a_damaged_experiment_index_falls_back_to_the_default(self):
        self.make_experiment('Fine')
        for broken in ('not json', '[]', '{"active": "ghost", "experiments": [{"id": "../x", "name": "Evil"}, 4, {"id": "ok", "name": "Ok"}]}'):
            manager.experiments_file().write_text(broken, encoding='utf-8')
            listed = self.experiments()
            self.assertEqual(listed['active'], 'default', broken)
            self.assertNotIn('../x', [e['id'] for e in listed['experiments']])
        self.assertEqual([e['id'] for e in listed['experiments']], ['default', 'ok'])

    FAKE_CATALOG = {'data': [
        {'id': 'openai/gpt-4o-mini', 'pricing': {'prompt': '0.00000015', 'completion': '0.0000006'}},
        {'id': 'openai/gpt-4o-mini-2024-07-18', 'pricing': {'prompt': '0.00000015', 'completion': '0.0000006'}},
        {'id': 'openai/gpt-4o-mini:free', 'pricing': {'prompt': '0', 'completion': '0'}},
        {'id': 'anthropic/claude-3.5-sonnet', 'pricing': {'prompt': '0.000003', 'completion': '0.000015'}},
        {'id': 'nvidia/nemotron-3.5-lightning', 'pricing': {'prompt': '0.00000007', 'completion': '0.0000002'}},
        {'id': 'nvidia/nemotron-3-ultra-550b-a55b', 'pricing': {'prompt': '0.0000005', 'completion': '0.0000022'}},
        {'id': 'openrouter/auto', 'pricing': {'prompt': '-1', 'completion': '-1'}},
        {'id': 'broken/no-pricing'},
        {'id': 'a/shared-model-1', 'pricing': {'prompt': '0.000001', 'completion': '0.000001'}},
        {'id': 'b/shared-model-1', 'pricing': {'prompt': '0.000002', 'completion': '0.000002'}},
    ]}

    def with_catalog(self):
        saved = dict(manager.CATALOG)
        self.addCleanup(lambda: (manager.CATALOG.clear(), manager.CATALOG.update(saved)))
        manager.set_catalog(manager.parse_catalog(self.FAKE_CATALOG), 1_700_000_000)

    def test_catalog_parsing_skips_unpriced_and_variable_priced_models(self):
        models = manager.parse_catalog(self.FAKE_CATALOG)
        self.assertEqual(models['openai/gpt-4o-mini'], {'input': 0.15, 'output': 0.6})
        self.assertEqual(models['nvidia/nemotron-3.5-lightning'], {'input': 0.07, 'output': 0.2})
        self.assertNotIn('openrouter/auto', models)
        self.assertNotIn('broken/no-pricing', models)
        self.assertEqual(manager.parse_catalog('nonsense'), {})

    def test_vendor_style_names_are_matched_to_catalog_prices(self):
        self.with_catalog()
        match = lambda name: manager.lookup_price(name) and (manager.lookup_price(name)['matched'], manager.lookup_price(name)['match'])
        self.assertEqual(match('openai/gpt-4o-mini'), ('openai/gpt-4o-mini', 'exact'))
        self.assertEqual(match('gpt-4o-mini'), ('openai/gpt-4o-mini', 'normalized'))
        self.assertEqual(match('gpt-4o-mini-2024-07-18'), ('openai/gpt-4o-mini', 'normalized'))
        self.assertEqual(match('openai/gpt-4o-mini-2024-07-18'), ('openai/gpt-4o-mini-2024-07-18', 'exact'))
        self.assertEqual(match('claude-3-5-sonnet-20241022'), ('anthropic/claude-3.5-sonnet', 'normalized'))
        self.assertEqual(match('nvidia/nemotron-3.5-lightning-30b-a3b'), ('nvidia/nemotron-3.5-lightning', 'approximate'))
        self.assertEqual(match('nemotron-3.5-lightning-30b-a3b'), ('nvidia/nemotron-3.5-lightning', 'approximate'))
        self.assertEqual(manager.lookup_price('gpt-4o-mini')['input'], 0.15)  # never the ":free" variant's 0
        for unknown in ('gpt-4o', 'unknown-model', 'openrouter/auto', 'shared-model-1', 'nvidia/other'):
            self.assertIsNone(manager.lookup_price(unknown), unknown)  # unknown, unpriced, or ambiguous: no guess

    def test_local_hosts_are_recognised(self):
        for host in ('localhost', '127.0.0.1', '::1', '10.1.2.3', '192.168.0.9', '172.20.0.5', 'decision-model',
                     'gpu-box.local', 'llm.internal', 'host.docker.internal'):
            self.assertTrue(manager.local_reason(host), host)
        for host in ('integrate.api.nvidia.com', 'api.openai.com', '8.8.8.8', '', None):
            self.assertIsNone(manager.local_reason(host), host)

    def test_catalog_refresh_keeps_the_old_prices_when_the_download_fails(self):
        self.with_catalog()
        saved_file = manager.CATALOG_FILE
        manager.CATALOG_FILE = self.config_dir / 'catalog-cache.json'
        self.addCleanup(lambda: setattr(manager, 'CATALOG_FILE', saved_file))
        self.assertTrue(manager.refresh_catalog(lambda: self.FAKE_CATALOG))
        self.assertTrue(manager.CATALOG_FILE.exists())
        self.assertIsNone(manager.CATALOG['error'])
        before = dict(manager.CATALOG['models'])
        for failing in (lambda: (_ for _ in ()).throw(OSError('offline')), lambda: {'data': []}):
            self.assertFalse(manager.refresh_catalog(failing))
            self.assertTrue(manager.CATALOG['error'])
            self.assertEqual(manager.CATALOG['models'], before)
        manager.CATALOG.update(models={}, by_provider={}, fetched_ts=0.0, fetched=None)
        manager.load_cached_catalog()  # an offline restart still has the last download
        self.assertEqual(manager.CATALOG['models'], before)

    def test_price_table_merges_the_file_over_the_catalog(self):
        self.with_catalog()
        saved = (manager.PRICING_FILE, manager.PRICE_LOOKUP)
        self.addCleanup(lambda: (setattr(manager, 'PRICING_FILE', saved[0]), setattr(manager, 'PRICE_LOOKUP', saved[1])))
        path = self.config_dir / 'prices-test.json'
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        manager.PRICING_FILE = path
        path.write_text(json.dumps({'reference_model': 'x', 'models': {'gpt-4o-mini': {'input': 9, 'output': 9}}}), encoding='utf-8')
        ask = lambda models='': self.request(self.control_port, '/pricing?models=' + models)[1]
        table = ask('gpt-4o-mini,nvidia/nemotron-3.5-lightning-30b-a3b,nobody-knows-this')
        self.assertEqual(table['models']['gpt-4o-mini'], {'input': 9, 'output': 9, 'source': 'file'})
        lightning = table['models']['nvidia/nemotron-3.5-lightning-30b-a3b']
        self.assertEqual((lightning['source'], lightning['match'], lightning['input']), ('openrouter', 'approximate', 0.07))
        self.assertNotIn('nobody-knows-this', table['models'])
        self.assertEqual(table['reference_model'], 'x')
        self.assertEqual((table['lookup']['enabled'], table['lookup']['count']), (True, 8))
        manager.PRICE_LOOKUP = False
        self.assertNotIn('nvidia/nemotron-3.5-lightning-30b-a3b', ask('nvidia/nemotron-3.5-lightning-30b-a3b')['models'])
        self.assertFalse(ask()['lookup']['enabled'])

    def test_the_cheap_and_reference_models_are_always_priced(self):
        self.with_catalog()
        saved = (manager.PRICING_FILE, manager.PRICE_LOOKUP)
        self.addCleanup(lambda: (setattr(manager, 'PRICING_FILE', saved[0]), setattr(manager, 'PRICE_LOOKUP', saved[1])))
        path = self.config_dir / 'prices-cheap.json'
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        manager.PRICING_FILE = path
        path.write_text(json.dumps({'reference_model': 'nvidia/nemotron-3-ultra-550b-a55b',
                                    'cheap_model': 'nvidia/nemotron-3.5-lightning-30b-a3b', 'models': {}}), encoding='utf-8')
        table = self.request(self.control_port, '/pricing?models=gpt-4o-mini')[1]
        self.assertEqual(table['models']['nvidia/nemotron-3-ultra-550b-a55b']['input'], 0.5)
        self.assertEqual(table['models']['nvidia/nemotron-3.5-lightning-30b-a3b']['input'], 0.07)
        self.assertEqual(table['cheap_model'], 'nvidia/nemotron-3.5-lightning-30b-a3b')

    def test_price_file_problems_are_reported_but_lookup_still_works(self):
        saved = manager.PRICING_FILE
        self.addCleanup(lambda: setattr(manager, 'PRICING_FILE', saved))
        path = self.config_dir / 'prices-test.json'
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        manager.PRICING_FILE = self.config_dir / 'absent.json'
        answer = self.request(self.control_port, '/pricing')[1]
        self.assertTrue(answer['missing'])
        self.assertIn('lookup', answer)
        manager.PRICING_FILE = path
        for broken in ('{not json', '[1, 2]', '{"models": 5}'):
            path.write_text(broken, encoding='utf-8')
            answer = self.request(self.control_port, '/pricing')[1]
            self.assertEqual(answer['models'], {})
            self.assertIn('prices-test.json', answer['error'])

    def test_the_shipped_price_file_is_valid(self):
        table = json.loads((Path(__file__).parent.parent / 'pricing' / 'prices.json').read_text(encoding='utf-8'))
        self.assertIsInstance(table['reference_model'], str)
        for price in table['models'].values():
            self.assertGreaterEqual(price['input'], 0)
            self.assertGreaterEqual(price['output'], 0)

    def test_requests_record_whether_they_ran_on_a_local_server(self):
        self.start('routes.toml')  # the stub upstream listens on 127.0.0.1
        self.request(self.model_port, '/v1/chat/completions',
                     {'model': 'switchyard/openai-mini', 'messages': [{'role': 'user', 'content': 'Hi'}]})
        entry = self.request(self.control_port, '/decisions')[1]['decisions'][0]
        self.assertEqual((entry['upstream_host'], entry['local']), ('127.0.0.1', 'loopback address'))

        self.upload({'filename': 'classifier.toml', 'content': self.classifier_config()})
        self.chat('classifier', 'say hi')
        entry = self.request(self.control_port, '/decisions')[1]['decisions'][0]
        self.assertEqual((entry['upstream_host'], entry['local']), ('127.0.0.1', 'loopback address'))
        self.assertEqual(entry['decision'][0]['local'], 'loopback address')
        # A hosted service is not local.
        config = self.classifier_config().replace(f'http://127.0.0.1:{self.upstream.server_address[1]}/v1', 'http://api.example.com/v1')
        manager.activate_upload('hosted.toml', config)
        self.assertEqual(manager.deployment.hosts['strong-model'], 'api.example.com')
        self.assertIsNone(manager.local_reason(manager.deployment.hosts['strong-model']))

    def test_viewer_page_is_served_with_a_locked_down_policy(self):
        with urllib.request.urlopen(f'http://127.0.0.1:{self.control_port}/viewer', timeout=10) as response:
            page = response.read().decode()
            self.assertEqual(response.status, 200)
            self.assertTrue(response.headers['Content-Type'].startswith('text/html'))
            policy = response.headers['Content-Security-Policy']
        self.assertIn('Switchyard decisions', page)
        self.assertIn("default-src 'none'", policy)
        self.assertIn("connect-src 'self'", policy)
        self.assertNotIn('http://', page.replace('http://www.w3.org', ''))

    def test_noop_answers_without_an_upstream(self):
        status, body = self.start('demo.toml')
        self.assertEqual(status, 200, body)
        status, body = self.request(self.model_port, '/v1/chat/completions', {
            'model': 'switchyard/demo',
            'messages': [{'role': 'user', 'content': 'Hi'}],
        })
        self.assertEqual(status, 200, body)
        self.assertEqual(body['choices'][0]['message']['content'], 'OK')
        self.assertEqual(self.upstream.requests, [])

    def test_unsupported_route_type_is_rejected(self):
        status, body = self.start('stage.toml')
        self.assertEqual(status, 400)
        self.assertIn('bogus_router', body['details'])
        status, state = self.request(self.control_port, '/status')
        self.assertFalse(state['running'])

    def test_real_nemotron_config_requires_provider_keys(self):
        saved = {name: os.environ.pop(name, None) for name in ('NVIDIA_API_KEY', 'OPENAI_API_KEY')}
        try:
            with self.assertRaises(ValueError) as caught:
                manager.load_deployment(REPO_CONFIGS / 'nemotron-routes.toml')
            self.assertIn('NVIDIA_API_KEY', str(caught.exception))
            os.environ['NVIDIA_API_KEY'] = 'nvidia'
            os.environ['OPENAI_API_KEY'] = 'openai'
            loaded = manager.load_deployment(REPO_CONFIGS / 'nemotron-routes.toml')
            self.assertEqual(set(loaded.routes), {'switchyard/nemotron', 'switchyard/openai-mini'})
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    def test_stopped_server_rejects_chat_and_stats(self):
        self.start('routes.toml')
        status, _body = self.request(self.control_port, '/stop', {}, origin=ORIGIN)
        self.assertEqual(status, 200)
        status, body = self.request(self.model_port, '/v1/chat/completions', {
            'model': 'switchyard/openai-mini',
            'messages': [{'role': 'user', 'content': 'Hi'}],
        })
        self.assertEqual(status, 503)
        self.assertIn('stopped', body['error']['message'].lower())
        status, body = self.request(self.control_port, '/stats')
        self.assertEqual(status, 503)

    def test_model_list_names_route_ids(self):
        self.start('routes.toml')
        status, body = self.request(self.model_port, '/v1/models')
        self.assertEqual(status, 200)
        self.assertEqual(body['data'][0]['id'], 'switchyard/openai-mini')


if __name__ == '__main__':
    unittest.main()
