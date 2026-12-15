# SPDX-License-Identifier: AGPL-3.0-only
"""Opt-in full bridge exercise with real local clients, two mock model APIs and simulated Feishu."""
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
import time
import unittest
from unittest.mock import patch

from bridge_acp import ACP
from bridge_agents import Registry
from bridge_codex import Codex
import bridge_sessions as sessions
from bridge_transport import serving
from bridge_worker import Worker
from test_bridge_autofill import COLUMNS, GENERATED, TITLE
from test_bridge_delivery import setup_repos
from test_bridge_fleet import B, CODEX, REVIEWER, client_options, fleet
from test_bridge_simulation import ImmediatePool, SimulatedSource
from test_opencode_local import LocalModel, configure, isolated_env


class Responses(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.path != '/v1/responses' or data['model'] != 'bridge-local' or not data['stream']:
            self.send_error(400)
            return
        number = len(self.server.calls) + 1
        self.server.calls.append(data)
        schema = data.get('text', {}).get('format', {}).get('schema', {})
        answer = json.dumps(GENERATED) if schema else 'SYNTHETIC_REVIEW_OK'
        item = dict(id=f'msg_test_{number}', type='message', role='assistant', status='completed',
                    content=[dict(type='output_text', text=answer, annotations=[])])
        base = dict(id=f'resp_test_{number}', object='response', created_at=int(time.time()), model='bridge-local')
        part = dict(item_id=item['id'], output_index=0, content_index=0)
        events = [('response.created', dict(response=dict(base, status='in_progress', output=[]))),
                  ('response.output_item.added', dict(output_index=0, item=dict(item, status='in_progress', content=[]))),
                  ('response.content_part.added', dict(part, part=dict(type='output_text', text='', annotations=[]))),
                  ('response.output_text.delta', dict(part, delta=answer)),
                  ('response.output_text.done', dict(part, text=answer)),
                  ('response.output_item.done', dict(output_index=0, item=item)),
                  ('response.completed', dict(response=dict(base, status='completed', output=[item],
                   usage=dict(input_tokens=8, output_tokens=3, total_tokens=11))))]
        result = ''.join('event: ' + key + '\ndata: ' + json.dumps(dict(value, type=key, sequence_number=i))
                         + '\n\n' for i, (key, value) in enumerate(events))
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Content-Length', str(len(result)))
        self.end_headers()
        self.wfile.write(result.encode())


def native_env(root, port):
    home = root / 'codex'
    home.mkdir()
    env = isolated_env(root)
    env.update(CODEX_HOME=str(home), DO_NOT_TRACK='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1',
               GIT_AUTHOR_NAME='Test', GIT_AUTHOR_EMAIL='test@example.invalid',
               GIT_COMMITTER_NAME='Test', GIT_COMMITTER_EMAIL='test@example.invalid')
    (home / 'config.toml').write_text(f'''model = "bridge-local"
model_provider = "synthetic"
check_for_update_on_startup = false
web_search = "disabled"
[model_providers.synthetic]
name = "Local"
base_url = "http://127.0.0.1:{port}/v1"
wire_api = "responses"
requires_openai_auth = false
supports_websockets = false
request_max_retries = 0
stream_max_retries = 0
stream_idle_timeout_ms = 5000
[analytics]
enabled = false
''', encoding='utf-8')
    return env


@unittest.skipUnless(os.getenv('BRIDGE_TEST_CODEX_LOCAL') == '1' and os.getenv('BRIDGE_TEST_OPENCODE'),
                     'requires the local Codex and OpenCode opt-ins')
class LocalIntegration(SimulatedSource):
    def endpoint(self, handler):
        server = self.enterContext(ThreadingHTTPServer(('127.0.0.1', 0), handler))
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return server

    def test_one_table_real_clients_and_simulated_model_responses(self):
        self.enterContext(redirect_stdout(StringIO()))
        codex = self.endpoint(Responses)
        codex.calls = []
        external = self.endpoint(LocalModel)
        external.count, external.delay, external.request_read = 0, False, False
        argv = [os.environ['BRIDGE_TEST_OPENCODE'], 'acp']
        sample = self.home / 'acp-home'
        sample.mkdir()
        acp_env = configure(sample, external.server_port)
        self.enterContext(patch.dict(os.environ, native_env(self.home, codex.server_port), clear=True))
        root = self.home / 'project'
        root.mkdir()
        self.enterContext(patch.multiple(sessions, ROOT=self.home / 'trees', PROJECT=root))
        self.enterContext(patch('bridge_agent_session.ACP', side_effect=lambda *a, **kw: ACP(*a, **kw, env=acp_env)))
        repos, pins = setup_repos(root)
        with Codex(root) as client:
            client.call('project/create', {'name': 'Offline', 'idempotencyKey': 'test-bridge-offline',
                                           'roots': [{'path': str(root)}]})
            owner = client.create('Offline', project_id=client.project_for(root), read_only=True)
        registry = Registry(self.home)
        registry.register(REVIEWER, argv, review=True, isolated=True, mode='plan', model='acme/bridge-test')
        registry.check(REVIEWER, env=acp_env)
        registry.enable(REVIEWER, True)
        self.cfg.update(owner=owner, pins=pins, project=str(root))
        self.profile.update(project=str(root), coordinator=fleet(self.home)['coordinator'], autoFill={'研发': COLUMNS})
        self.restart()
        port = self.enterContext(serving(self.monitor.broker, {'port': 0}))
        self.profile['worker'] = client_options(self.home, B, port)
        self.profile_path.write_text(json.dumps(self.profile), encoding='utf-8')
        worker = Worker(self.profile, self.cfg, repos, self.home, ImmediatePool(), profile_path=self.profile_path)
        self.publish('recNative', TITLE, **{'指定 Agent': CODEX, '指定电脑': B})
        self.publish('recOther', '检查合成需求', **{'指定 Agent': REVIEWER, '指定电脑': B}, **GENERATED)
        for _ in range(4):
            self.scan()
        worker.tick()
        for _, future in worker.jobs.values():
            future.result(timeout=10)
        self.assertEqual(worker.tick(draining=True)['errors'], 0)
        self.scan()
        native, other = self.rows['recNative'][1], self.rows['recOther'][1]
        self.assertIn('评审结束', native['Codex 执行状态'])
        self.assertIn('评审结束', other['Codex 执行状态'])
        self.assertEqual(native['验收标准'], GENERATED['验收标准'])
        self.assertTrue(native['Codex 会话'].startswith('codex://threads/'))
        self.assertFalse(other.get('Codex 会话'))
        self.assertEqual(len([action for _, action, _ in self.writes if action == '+record-batch-update']), 1)
        self.assertEqual(len(list((self.home / 'receipts').glob('*.json'))), 2)
        self.assertGreaterEqual(external.count, 1)
        requests = [d for d in codex.calls if d.get('text', {}).get('format', {}).get('schema')]
        self.assertEqual(len(requests), 1)
        self.assertEqual(set(requests[0]['text']['format']['schema']['required']), set(COLUMNS))
        self.assertTrue(any(GENERATED['验收标准'] in json.dumps(d['input'], ensure_ascii=False) for d in codex.calls))
        before = len(codex.calls), external.count
        worker.tick()
        self.scan()
        self.assertEqual((len(codex.calls), external.count), before)
