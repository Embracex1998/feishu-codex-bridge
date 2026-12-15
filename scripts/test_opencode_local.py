# SPDX-License-Identifier: AGPL-3.0-only
"""Optional OpenCode v2 probe. Use only a synthetic model on 127.0.0.1 and disposable user data."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import unittest

from bridge_acp import ACP


class LocalModel(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.path != '/v1/chat/completions' or body['model'] != 'bridge-test' or not body['stream']:
            self.send_error(400)
            return
        self.server.count += 1
        finish, msg = 'stop', dict(role='assistant', content='OFFLINE_OK')
        if body.get('tools') and self.server.request_read:
            self.server.request_read = False
            finish = 'tool_calls'
            tool = dict(name='read', arguments=json.dumps({'path': 'synthetic.txt'}))
            msg = dict(role='assistant', tool_calls=[dict(index=0, id='call_1', type='function', function=tool)])
        elif body.get('tools') and self.server.delay:
            self.server.inflight.set()
            self.server.release.wait(8)
            return
        base = dict(id='chatcmpl-offline', created=1700000000, model='bridge-test', object='chat.completion.chunk')
        packets = [dict(base, choices=[dict(index=0, delta=delta, finish_reason=end)])
                   for delta, end in [(msg, None), ({}, finish)]]
        stream = ''.join('data: ' + json.dumps(o) + '\n\n' for o in packets) + 'data: [DONE]\n\n'
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Content-Length', str(len(stream)))
        self.end_headers()
        self.wfile.write(stream.encode())


def isolated_env(root):
    keys = ('PATH', 'COMSPEC', 'SYSTEMROOT', 'PATHEXT', 'WINDIR', 'SYSTEMDRIVE', 'LANG')
    env = {k: v for k, v in os.environ.items() if k.upper() in keys}
    env.update({k: str(root) for k in ('USERPROFILE', 'HOME', 'APPDATA', 'LOCALAPPDATA', 'TEMP', 'TMP',
                                      'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME', 'XDG_STATE_HOME')})
    env.update(HTTP_PROXY='http://127.0.0.1:1', HTTPS_PROXY='http://127.0.0.1:1', NO_PROXY='127.0.0.1,localhost')
    return env


def configure(root, port):
    env = isolated_env(root)
    folder = root / 'conf'
    folder.mkdir()
    env.update(OPENCODE_DISABLE_AUTOUPDATE='true', OPENCODE_DISABLE_DEFAULT_PLUGINS='true',
               OPENCODE_DISABLE_MODELS_FETCH='true', OPENCODE_DISABLE_CLAUDE_CODE='true',
               OPENCODE_DISABLE_EXTERNAL_SKILLS='true', OPENCODE_DISABLE_LSP_DOWNLOAD='true',
               OPENCODE_CONFIG_DIR=str(folder), OPENCODE_CONFIG=str(folder / 'opencode.json'),
               OPENCODE_MODELS_URL='http://127.0.0.1:1/models', ACME_API_KEY='synthetic')
    provider = {'name': 'Test', 'env': ['ACME_API_KEY'], 'package': '@opencode/ai/providers/openai-compatible',
                'settings': {'baseURL': f'http://127.0.0.1:{port}/v1'}, 'models': {'bridge-test': {'name': 'Test'}}}
    config = dict(model='acme/bridge-test', providers={'acme': provider}, update='disable',
                  permissions=[dict(action='shell', resource='*', effect='deny'),
                               dict(action='read', resource='*', effect='ask')])
    (folder / 'opencode.json').write_text(json.dumps(config), encoding='utf-8')
    return env


def cleanup(root):
    # On Windows the private ACP server may release its temporary DLLs just after stdio exits.
    deadline = time.monotonic() + 8
    while True:
        try:
            return root.cleanup()
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.2)


@unittest.skipUnless(os.environ.get('BRIDGE_TEST_OPENCODE'), 'set BRIDGE_TEST_OPENCODE to an OpenCode v2 executable')
class OpenCodeLocal(unittest.TestCase):
    def test_saved_session_permission_and_cancellation(self):
        storage = TemporaryDirectory(prefix='bridge-acp-local-')
        self.addCleanup(cleanup, storage)
        root = Path(storage.name)
        work = root / 'work'
        work.mkdir()
        (work / 'synthetic.txt').write_text('only for test', encoding='utf-8')
        server = self.enterContext(ThreadingHTTPServer(('127.0.0.1', 0), LocalModel))
        server.count = 0
        server.inflight, server.release = Event(), Event()
        server.request_read, server.delay = True, False
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.release.set)
        env = configure(root, server.server_port)
        argv = [os.environ['BRIDGE_TEST_OPENCODE'], 'acp']
        phases = []
        sid = None
        for action in ('denied', 'completed', 'cancelled'):
            with self.subTest(action=action), ACP(argv, work, env=env, progress=phases.append, timeout=15) as client:
                active = client.open(sid, 'plan', 'acme/bridge-test')
                self.assertEqual(client.required_model, 'acme/bridge-test')
                self.assertTrue(client.metadata['loadSession'])
                if sid:
                    self.assertEqual(sid, active)
                sid = active
                server.delay = action == 'cancelled'
                result = client.prompt('Synthetic offline check', timeout=20, cancel=server.inflight.is_set)
                self.assertEqual(result.outcome, action)
                if action == 'completed':
                    self.assertEqual(result.text, 'OFFLINE_OK')
                if action == 'denied':
                    self.assertTrue(result.denied)
        self.assertTrue(server.inflight.is_set())
        self.assertGreaterEqual(server.count, 3)
        self.assertLessEqual({'resuming', 'denied', 'cancelling', 'responding'}, set(phases))
