# SPDX-License-Identifier: AGPL-3.0-only
"""From synthetic Feishu releases through SQLite and HTTP to temporary, real Git worktrees."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from threading import Event
import time
from unittest.mock import patch
from uuid import uuid4

import bridge_agent_session as acp
from bridge_agents import Registry
from bridge_config import validate_profile
import bridge_sessions as sessions
from bridge_transport import serving
from bridge_worker import Worker
import feishu_dispatch as scanner
from feishu_tasks import ASSIGN
import git_progress
from test_bridge_acp import argv
from test_bridge_autofill import COLUMNS, GENERATED, TITLE
from test_bridge_fleet import A, B, CODEX, REVIEWER, client_options, fleet
from test_bridge_simulation import ImmediatePool, SimulatedSource
from test_dispatch_worker import LocalCodex

WRITER = '实施助手'


def setup_repos(root):
    pins = {}
    git = sessions.git
    for name in ('desktop', 'server', 'index'):
        repo = root / name
        repo.mkdir()
        git(repo, 'init', '-q', '-b', 'main')
        (repo / 'sample.txt').write_text('before', encoding='utf-8')
        (repo / 'README.md').write_text('synthetic', encoding='utf-8')
        git(repo, 'add', 'README.md', 'sample.txt')
        if name == 'index':
            for component, pin in pins.items():
                git(repo, 'update-index', '--add', '--cacheinfo', f'160000,{pin},{component}')
        git(repo, 'commit', '-q', '-m', 'fixture')
        pins[name] = git(repo, 'rev-parse', 'HEAD')
    return sessions.baseline(root, pins['index'])


class Delivery(SimulatedSource):
    def setUp(self):
        super().setUp()
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(patch.dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1',
                                     GIT_AUTHOR_NAME='Test', GIT_AUTHOR_EMAIL='test@example.invalid',
                                     GIT_COMMITTER_NAME='Test', GIT_COMMITTER_EMAIL='test@example.invalid'))
        self.enterContext(patch.object(sessions, 'ROOT', self.home / 'trees'))
        self.enterContext(patch.object(sessions, 'PROJECT', self.home))
        self.enterContext(patch('bridge_agents.native_available', return_value=True))
        self.enterContext(patch.object(sessions, 'Codex', LocalCodex))
        self.enterContext(patch.object(scanner, 'Codex', LocalCodex))
        self.cfg['owner'] = str(uuid4())
        LocalCodex.threads = {self.cfg['owner']: {}}
        LocalCodex.calls = []
        LocalCodex.linked = set()
        self.repos, self.cfg['pins'] = setup_repos(self.home)
        config = fleet(self.home)
        self.grants = {CODEX: ['review', 'execute'], REVIEWER: ['review'], WRITER: ['execute']}
        for grant in config['coordinator']['devices'].values():
            grant['agents'] = self.grants
        self.profile.update(coordinator=config['coordinator'], gitProgress=config['gitProgress'])
        self.registry = Registry(self.home)
        self.restart()

    def register(self, name=REVIEWER, behavior='normal'):
        review = name == REVIEWER
        self.registry.register(name, argv(behavior), review=review, isolated=review, mode='plan' if review else 'build')
        self.registry.check(name)
        self.registry.enable(name, True)

    def start_server(self):
        self.port = self.enterContext(serving(self.monitor.broker, {'port': 0}))

    def worker(self, name, pool=None):
        options = dict(client_options(self.home, name, self.port), agents=self.grants)
        profile = validate_profile(dict(project=str(self.home), worker=options, gitProgress=self.profile['gitProgress']))
        path = self.home / (name + '.json')
        path.write_text(json.dumps(profile), encoding='utf-8')
        worker = Worker(profile, self.cfg, self.repos, self.home, pool or ImmediatePool(), profile_path=path)
        worker.next_report = float('inf')
        return worker

    def work(self, device):
        device.tick()
        for job, future in device.jobs.values():
            future.result(timeout=30)
        self.assertEqual(device.tick(draining=True)['errors'], 0)
        self.scan()

    def row(self, key):
        return self.rows[key][1]

    def state(self, key):
        return sessions.restore(self.home / 'trees' / ('bridge-task-' + key.lower()))

    def test_enable_completion_preserves_finished_fleet_release(self):
        self.start_server()
        self.publish('recOld', TITLE, **{'指定电脑': B, '指定 Agent': CODEX})
        self.scan()
        self.scan()
        self.work(self.worker(B))
        row = dict(self.row('recOld'))
        self.assertIn('评审结束', row['Codex 执行状态'])
        self.profile['autoFill'] = {'研发': COLUMNS}
        self.restart()
        self.writes.clear()
        with patch('bridge_mapping_ai._ask', return_value=GENERATED) as ask:
            self.scan()
            self.scan()
            ask.assert_not_called()
        self.assertEqual(self.writes, [])
        self.assertEqual(self.row('recOld'), row)
        self.assertEqual(len(LocalCodex.calls), 1)
        self.assertEqual(self.monitor.broker.active()[0]['stage'], 'done')

    def test_enable_completion_retires_unstarted_fleet_offer(self):
        self.publish('recWaiting', TITLE, **{'指定电脑': B})
        self.scan()
        self.scan()
        self.assertEqual(self.monitor.broker.active()[0]['stage'], 'waiting')
        self.profile['autoFill'] = {'研发': COLUMNS}
        self.restart()
        with patch('bridge_mapping_ai._ask', return_value=GENERATED) as ask:
            self.scan()
            self.scan()
            ask.assert_not_called()
        self.assertIn('重新发布', self.row('recWaiting')['Codex 执行状态'])
        self.assertFalse(self.monitor.broker.active())
        self.assertFalse(LocalCodex.calls)

    def test_two_devices_one_table_both_protocols_autofill_and_restart(self):
        self.profile['autoFill'] = {'研发': COLUMNS}
        self.restart()
        self.start_server()
        a = self.worker(A)
        self.register()
        for key, agent in (('recNative', CODEX), ('recAcp', REVIEWER)):
            self.publish(key, TITLE, **{'指定电脑': B, '指定 Agent': agent, 'Codex 会话': 'old'})
        with patch('bridge_mapping_ai._ask', return_value=GENERATED) as ask:
            for _ in range(4):
                self.scan()
            self.assertEqual(ask.call_count, 2)
        a.tick()
        self.scan()
        self.assertFalse(a.jobs)
        self.assertEqual(self.row('recNative')['Codex 执行状态'], '等待开发机 B 上线')
        b = self.worker(B)
        self.work(b)
        self.assertIn('开发机 B · Codex · 评审结束', self.row('recNative')['Codex 执行状态'])
        self.assertIn('开发机 B · 评审助手 · 评审结束', self.row('recAcp')['Codex 执行状态'])
        self.assertEqual(self.row('recAcp')['Codex 会话'], '')
        self.assertEqual(len(LocalCodex.calls), 1)
        self.assertEqual(self.row('recNative')['Codex 会话'], 'codex://threads/' + LocalCodex.calls[0])
        self.assertIn(GENERATED['边界情况'], LocalCodex.threads[LocalCodex.calls[0]]['prompt'])
        version = self.state('recAcp')['release']
        self.assertEqual(scanner.get_receipt(version)['summary'], '已检查 plan')
        self.assertFalse((self.home / 'trees/bridge-task-recacp/desktop').exists())
        # Restart both sides without re-running either task or asking the model to fill again.
        self.restart()
        self.start_server()
        self.scan()
        self.work(self.worker(B))
        self.assertEqual(len(LocalCodex.calls), 1)
        self.assertEqual(len(list((self.home / 'receipts').glob('*.json'))), 2)
        self.assertEqual(len([w for w in self.writes if w[1] == '+record-batch-update']), 2)
        self.assertEqual([r['stage'] for r in self.monitor.broker.active()], ['done', 'done'])

    def test_single_machine_git_link_and_acceptance_follow_one_published_thread(self):
        del self.profile['coordinator']
        self.profile['gitProgress']['links'] = True
        self.restart()
        self.publish('recSingle', '立即执行。修改合成样本', **{ASSIGN: '客户端开发'})
        for _ in range(3):
            self.scan()
        thread, = LocalCodex.calls
        row = self.row('recSingle')
        self.assertEqual(row['Codex 会话'], 'codex://threads/' + thread)
        worktree = self.home / 'trees/bridge-task-recsingle/desktop'
        bare = self.home / 'single.git'
        git = sessions.git
        git(self.home, 'clone', '--bare', str(self.repos['desktop']), str(bare))
        git(self.repos['desktop'], 'remote', 'add', 'origin', str(bare))
        (worktree / 'README.md').write_text('synthetic change', encoding='utf-8')
        git(worktree, 'commit', '-am', 'single fixture')
        sha = git(worktree, 'rev-parse', 'HEAD')
        git(worktree, 'push', 'origin', 'HEAD:refs/heads/main')
        url = 'https://example.invalid/synthetic'
        with patch.object(git_progress, 'project_url', return_value=url):
            self.scan()
            suffix = f' · 客户端 main {sha[:8]} · {url}/-/commit/{sha}'
            self.assertEqual(row['Codex 执行状态'], '已合并' + suffix)
            self.edit('recSingle', {'Codex 执行状态': '确认验收'})
            self.scan()
            self.restart()
            self.scan()
            self.assertEqual(row['Codex 执行状态'], '已验收' + suffix)
            self.assertIn('已验收' + suffix, self.preview())
        self.assertEqual(row['Codex 会话'], 'codex://threads/' + thread)
        self.assertEqual(LocalCodex.calls, [thread])

    def test_acp_explicit_edit_real_git_evidence_and_late_human_merge(self):
        self.start_server()
        self.register(WRITER, 'modify')
        self.publish('recEdit', '立即执行。修改合成样本', **{ASSIGN: '客户端开发', '指定 Agent': WRITER, '指定电脑': B})
        self.scan()
        self.scan()
        b = self.worker(B)
        self.work(b)
        self.assertIn('本轮结束', self.row('recEdit')['Codex 执行状态'])
        worktree = self.home / 'trees/bridge-task-recedit/desktop'
        self.assertEqual((worktree / 'sample.txt').read_text(encoding='utf-8'), 'after')
        self.assertEqual((self.repos['desktop'] / 'sample.txt').read_text(encoding='utf-8'), 'before')
        git = sessions.git
        self.assertEqual(git(worktree, 'rev-parse', 'HEAD'), self.cfg['pins']['desktop'])
        self.assertNotIn('已提交', self.row('recEdit')['Codex 执行状态'])
        # The test operator, not the bridge, creates and integrates the commit in a local bare repository.
        bare = self.home / 'local-bare.git'
        git(self.home, 'clone', '--bare', str(self.repos['desktop']), str(bare))
        git(self.repos['desktop'], 'remote', 'add', 'origin', str(bare))
        git(worktree, 'commit', '-am', 'fixture only')
        sha = git(worktree, 'rev-parse', 'HEAD')
        with patch.object(git_progress, 'project_url', return_value='https://example.invalid/synthetic'):
            for expected, remote in [('本地已提交', ''), ('已推送', 'codex/bridge-task-recedit-desktop'),
                                     ('已合并', 'main')]:
                if remote:
                    git(worktree, 'push', 'origin', 'HEAD:refs/heads/' + remote)
                self.assertEqual(b.reports(), 0)
                self.scan()
                message = self.row('recEdit')['Codex 执行状态']
                self.assertIn(expected, message)
                self.assertIn(sha[:8], message)
                self.assertNotIn('https://', message)
            # A cached merge cannot authorize a new sign-off while the device is offline.
            self.edit('recEdit', {'Codex 执行状态': '确认验收'})
            self.scan()
            self.restart()
            self.scan()
            self.assertEqual(self.row('recEdit')['Codex 执行状态'], '确认验收')
            self.assertIn(message, self.preview())
            self.assertEqual(b.reports(), 0)
            self.scan()
            accepted = message.replace('已合并', '已验收')
            self.assertIn(B + ' · ' + WRITER, accepted)
            self.assertEqual(self.row('recEdit')['Codex 执行状态'], accepted)
            self.assertFalse(self.row('recEdit').get('Codex 会话'))
            self.assertIn(accepted, self.preview())
            self.restart()
            self.scan()
            self.assertEqual(self.row('recEdit')['Codex 执行状态'], accepted)
            self.edit('recEdit', {'Codex 执行状态': '撤销验收'})
            self.scan()
            self.assertEqual(self.row('recEdit')['Codex 执行状态'], message)
            # A different commit reported while confirmation is pending must be shown first.
            self.edit('recEdit', {'Codex 执行状态': '确认验收'})
            self.scan()
            (worktree / 'sample.txt').write_text('revised', encoding='utf-8')
            git(worktree, 'commit', '-am', 'follow-up')
            git(worktree, 'push', 'origin', 'HEAD:refs/heads/main')
            self.assertEqual(b.reports(), 0)
            self.scan()
            self.assertEqual(self.row('recEdit')['Codex 执行状态'],
                             message.replace(sha[:8], git(worktree, 'rev-parse', 'HEAD')[:8]))
        self.assertFalse(LocalCodex.calls)

    def test_resumption_and_declared_new_session_only(self):
        self.start_server()
        self.register(behavior='no-resume')
        worker = self.worker(B)
        for i in range(3):
            self.publish('recResume', '合成评审' + str(i), **{'指定 Agent': REVIEWER})
            self.scan()
            self.scan()
            self.work(worker)
            state = self.state('recResume')
            if i == 0:
                proof = state['thread']
            elif i == 1:
                self.assertIn('待交接', self.row('recResume')['Codex 执行状态'])
                self.assertEqual(state['thread'], proof)
                self.assertEqual(scanner.get_receipt(state['release'])['summary'], '已检查 plan')
                acp.new_session(self.home, state['release'])
            else:
                self.assertNotEqual(state['thread'], proof)
                self.assertIn('评审结束', self.row('recResume')['Codex 执行状态'])

    def test_lost_ack_only_replays_receipt(self):
        self.start_server()
        self.publish('recRelay', '合成任务', **{'指定 Agent': CODEX})
        self.scan()
        self.scan()
        b = self.worker(B)
        call = b.client.call

        def lose(action, **kwargs):
            result = call(action, **kwargs)
            if action == 'finish':
                raise OSError('simulated connection lost')
            return result
        with patch.object(b.client, 'call', side_effect=lose):
            b.tick()
        self.assertEqual(len(LocalCodex.calls), 1)
        self.assertTrue(list((b.root / 'pending').glob('*.json')))
        b = self.worker(B)
        self.work(b)
        self.assertFalse(list((b.root / 'pending').glob('*.json')))
        self.assertEqual(len(LocalCodex.calls), 1)
        self.assertIn('评审结束', self.row('recRelay')['Codex 执行状态'])

    def test_cancel_running_agent_and_confirm_back_to_table(self):
        self.start_server()
        self.register(behavior='wait')
        self.publish('recWait', '等待中断', **{'指定 Agent': REVIEWER})
        self.scan()
        self.scan()
        in_flight = Event()
        with ThreadPoolExecutor(max_workers=2) as pool:
            b = self.worker(B, pool)
            call = b.client.call

            def watch(action, **kwargs):
                result = call(action, **kwargs)
                if kwargs.get('phase') == 'responding':
                    in_flight.set()
                return result
            with patch.object(b.client, 'call', side_effect=watch):
                b.tick()
                version, = b.jobs
                try:
                    self.assertTrue(in_flight.wait(15))
                    self.scan()
                    self.assertIn('生成回复', self.row('recWait')['Codex 执行状态'])
                finally:
                    (b.root / 'cancel' / version).touch()
                b.jobs[version][1].result(timeout=10)
                b.tick(draining=True)
        self.scan()
        self.assertIn('已中断', self.row('recWait')['Codex 执行状态'])
        self.assertEqual(self.state('recWait')['stage'], 'turn-cancelled')

    def test_assignment_changes_before_start_and_stale_ticket_never_runs(self):
        self.start_server()
        self.publish('recMove', TITLE, **{'指定电脑': B, '指定 Agent': CODEX})
        self.scan()
        self.scan()
        b = self.worker(B)
        b.client.call('heartbeat', offered=b.ready(), free=1)
        offer = b.client.call('claim')
        self.edit('recMove', {'指定电脑': A})
        b.enter(offer)
        self.assertIsNotNone(b.jobs[offer['version']][1].exception())
        self.scan()
        self.assertIn('重新发布', self.row('recMove')['Codex 执行状态'])
        self.assertFalse(LocalCodex.calls)
        self.publish('recMove', TITLE, **{'指定电脑': A, '指定 Agent': CODEX})
        self.scan()
        self.scan()
        self.work(self.worker(A))
        self.assertEqual(len(LocalCodex.calls), 1)
        self.assertIn('开发机 A · Codex', self.row('recMove')['Codex 执行状态'])

    def test_worker_commands_in_isolated_checkout_without_feishu_configuration(self):
        self.start_server()
        self.publish('recCLI', '隔离命令行评审', **{'指定电脑': B, '指定 Agent': REVIEWER})
        self.scan()
        self.scan()
        checkout = self.home / 'cli'
        scripts = checkout / 'scripts'
        scripts.mkdir(parents=True)
        for module in Path(__file__).resolve().parent.glob('*.py'):
            if not module.name.startswith('test_'):
                shutil.copyfile(module, scripts / module.name)
        opts = dict(client_options(self.home, B, self.port), agents={REVIEWER: ['review']})
        profile = dict(project=str(self.home), worker=opts, stateFolder='IsolatedBridge',
                       gitProgress=self.profile['gitProgress'])
        (checkout / 'bridge.local.json').write_text(json.dumps(profile), encoding='utf-8')
        env = dict(os.environ, LOCALAPPDATA=str(checkout), HOME=str(checkout), USERPROFILE=str(checkout))

        def command(script, *args):
            result = subprocess.run([sys.executable, '-B', '-X', 'utf8', scripts / script, *args],
                                    cwd=checkout, env=env, capture_output=True, encoding='utf-8', timeout=25)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout
        binary, *args = argv('normal')
        command('bridge_agents.py', 'register', REVIEWER, binary, *('--arg=' + arg for arg in args),
                '--mode', 'plan', '--isolated-read-only')
        command('bridge_agents.py', 'check', REVIEWER)
        command('bridge_agents.py', 'enable', REVIEWER)
        command('bridge_worker.py', 'configure', '--repos', str(self.home), '--index', self.cfg['pins']['index'])
        self.assertIn(REVIEWER, command('bridge_worker.py', 'check'))
        runner = subprocess.Popen([sys.executable, '-B', '-X', 'utf8', scripts / 'bridge_worker.py', 'run'],
                                  cwd=checkout, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline and runner.poll() is None:
                if self.monitor.broker.active()[0]['stage'] == 'done':
                    break
                time.sleep(0.1)
            self.assertIn('运行中', command('bridge_worker.py', 'status'))
        finally:
            try:
                command('bridge_worker.py', 'stop')
                _, stderr = runner.communicate(timeout=15)
            finally:
                if runner.poll() is None:
                    runner.terminate()
                    runner.communicate(timeout=10)
        self.assertEqual(runner.returncode, 0, stderr.decode(errors='replace'))
        self.scan()
        self.assertIn('评审结束', self.row('recCLI')['Codex 执行状态'])
        version = self.monitor.broker.active()[0]['version']
        self.assertIn('已检查 plan', command('bridge_worker.py', 'summary', version))
        self.assertIn('未运行', command('bridge_worker.py', 'status'))
