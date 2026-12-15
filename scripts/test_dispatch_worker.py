# SPDX-License-Identifier: AGPL-3.0-only
"""Offline tests for dispatch from Feishu release to per-task and acceptance threads."""
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

import bridge_sessions as sessions
import bridge_review
import feishu_dispatch as worker
import feishu_tasks
from feishu_tasks import ACCEPT
from test_task_sessions import FakeCodex, item
from test_bridge_policy import POSITIVE, RULE, TITLE


SAMPLE_REVIEW = {
    'topics': [{'match': ['导出', 'export'], 'terms': ['导出记录', 'export_rows']}],
    'paths': {
        'index': ['README.md'],
        'desktop': ['src/**/*.js', ':(exclude)src/generated/**'],
        'server': ['src/*.py'],
    },
    'boost': ['export_rows'],
}


class LocalCodex(FakeCodex):
    """Match the UUIDs and preview data expected by the dispatch worker."""
    def create(self, title, *, project_id, read_only=False):
        tid = str(uuid4())
        self.threads[tid] = self.threads.pop(super().create(title, project_id=project_id, read_only=read_only))
        self.threads[tid]['read_only'] = read_only
        return tid

    def run(self, tid, prompt):
        self.threads[tid]['preview'] = prompt
        return super().run(tid, prompt)


class DispatchWorker(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(TemporaryDirectory(prefix='bridge-worker-test-')))
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(patch('subprocess.Popen', side_effect=AssertionError('No external process')))
        self.enterContext(patch.object(bridge_review, 'REVIEW', SAMPLE_REVIEW))
        self.enterContext(patch.object(worker, 'HOME', self.tmp))
        self.enterContext(patch.object(worker, 'STOP', self.tmp / 'stop'))
        self.enterContext(patch.object(sessions, 'ROOT', self.tmp / 'worktrees'))
        self.enterContext(patch.object(sessions, 'PROJECT', self.tmp / 'coordinator'))
        self.enterContext(patch.object(sessions, 'git', self.git))
        self.space = self.enterContext(patch.object(sessions, 'inspect_space', return_value=(10, 2**30)))
        for module in (sessions, worker):
            self.enterContext(patch.object(module, 'Codex', LocalCodex))
        self.owner = str(uuid4())
        LocalCodex.threads = {self.owner: {}}
        LocalCodex.calls = []
        LocalCodex.linked = set()
        self.task = replace(item(), digest='a' * 64, immediate=True)
        self.pins = dict(index='1' * 40, desktop='2' * 40, server='3' * 40)
        self.repos = {name: self.tmp / 'repos' / name for name in self.pins}
        self.cfg = dict(pins=self.pins, owner=self.owner, accept='qa', publisher=self.task.publisher,
                        targets={self.task.source: ('Offline', 'tblTest')})
        self.enterContext(patch.object(worker, 'identity', return_value=self.task.publisher))
        self.fetch = self.enterContext(patch.object(worker, 'fetch'))
        self.revision = self.enterContext(patch.object(worker, 'revision'))
        self.trees = {}
        self.dirty = set()

    def git(self, directory, *args):
        if args[:2] == ('worktree', 'add'):
            branch, target, pin = args[-3:]
            path = Path(target)
            self.assertTrue(path.is_relative_to(sessions.ROOT))
            self.assertEqual(branch, f'codex/{path.parent.name}-{path.name}')
            self.assertEqual(directory, self.repos[path.name])
            self.assertEqual(pin, self.pins[path.name])
            path.mkdir()
            self.trees[path] = branch
            return ''
        self.assertIn(directory, self.trees)
        if args == ('rev-parse', '--show-toplevel'):
            return str(directory)
        if args == ('rev-parse', 'HEAD'):
            return self.pins[directory.name]
        if args == ('branch', '--show-current'):
            return self.trees[directory]
        if args == ('status', '--porcelain'):
            return ' M existing.txt' if directory in self.dirty else ''
        if args == ('sparse-checkout', 'list'):
            return '\n'.join(sessions.sparse_patterns(directory.name))
        if args[0] in ('checkout', 'sparse-checkout'):
            return ''
        self.fail(f'Unexpected git call {args}')

    def execute(self, task, pub=10, previous=None):
        self.fetch.return_value = [task]
        self.revision.return_value = (pub, 0)
        version = worker.token(task, (pub, 0))
        return worker.execute(self.cfg, self.repos, task, version, pub, previous)

    def prepare_acceptance(self):
        plan = sessions.plan(None, sessions.CODE, self.cfg['accept'], self.pins)
        sessions.prepare(self.owner, self.repos, *plan)
        return plan[0], sessions.restore(plan[0])['thread']

    def test_prepare_and_launch_first_turn_with_receipt_before_send(self):
        folder, state, _ = worker.workspace(self.cfg, self.task, self.repos)
        self.assertEqual(state['stage'], 'ready')
        self.assertEqual(LocalCodex.calls, [])
        self.assertEqual(set(self.trees), {folder / 'index', folder / 'desktop'})
        for tree in self.trees:
            self.assertIn((self.owner, tree), LocalCodex.linked)
            self.assertIn((state['thread'], tree), LocalCodex.linked)
        version = worker.token(self.task, (10, 0))
        before = []
        original = LocalCodex.run

        def capture(api, tid, prompt):
            before.append((worker.get_receipt(version), sessions.restore(folder)['stage']))
            return original(api, tid, prompt)

        with patch.object(LocalCodex, 'run', capture):
            result = self.execute(self.task)
        receipt, stage = before[0]
        self.assertEqual((receipt['thread'], receipt['sent'], stage), (state['thread'], 10, 'running'))
        self.assertEqual(LocalCodex.calls, [state['thread']])
        self.assertEqual(worker.get_receipt(version), result)
        self.assertTrue((folder / 'started').is_file())
        self.assertEqual(sessions.restore(folder)['stage'], 'turn-completed')
        self.assertIn(version[:16], LocalCodex.threads[state['thread']]['preview'])

    def test_review_then_stop_until_new_explicit_release(self):
        task = replace(self.task, immediate=False, digest='e' * 64)
        with patch.object(LocalCodex, 'review', return_value='completed') as review, \
                patch.object(LocalCodex, 'run', side_effect=AssertionError('No execution')):
            result = self.execute(task)
        self.assertEqual(result['mode'], 'review')
        self.assertIn('等待负责人决定', result['result'])
        self.assertTrue(LocalCodex.threads[result['thread']]['read_only'])
        review.assert_called_once()
        prompt = review.call_args.args[1]
        for term in ('只读评审', task.id, task.title, self.pins['desktop']):
            self.assertIn(term, prompt)
        folder = sessions.destination(task, None)
        self.assertEqual(set(self.trees), {folder / 'index'})
        self.assertFalse(list(folder.glob('发布交接-*')))
        self.assertRaises(worker.Hold, self.execute, task)
        second = self.execute(self.task, pub=12, previous=result['sent'])
        self.assertEqual(second['mode'], 'execute')
        self.assertNotIn('developerInstructions', LocalCodex.threads[second['thread']]['execution'])
        self.assertEqual(second['thread'], result['thread'])
        self.assertEqual(set(self.trees), {folder / 'index', folder / 'desktop'})

    def test_no_scope_published_title_only_reviews_once(self):
        task = replace(self.task, title='新增记录导出功能', area='客户端', route='', status='',
                       immediate=False, review='', notes='{}')
        with patch.object(LocalCodex, 'run', side_effect=AssertionError('No development')):
            result = self.execute(task)
            self.assertRaises(worker.Hold, self.execute, task)
        self.assertEqual(result['mode'], 'review')
        self.assertEqual(LocalCodex.calls, [result['thread']])
        self.assertEqual(set(self.trees), {sessions.destination(task, None) / 'index'})
        self.assertIn('客户端', LocalCodex.threads[result['thread']]['prompt'])
        self.assertTrue(LocalCodex.threads[result['thread']]['read_only'])

    def test_simple_receipt_precedes_edit_and_never_sends_writable_turn(self):
        profile = {'taskPolicy': RULE, 'project': str(self.tmp)}
        task = replace(self.task, title=TITLE, route='', immediate=False)
        def check(folder, edit, pins, version, guard):
            self.assertEqual(worker.get_receipt(version)['mode'], 'simple')
            self.assertEqual(edit.path, 'docs/help.md')
            guard()
        with patch.object(worker, 'PROFILE', profile), patch.object(worker, 'read_profile', return_value=profile), \
                patch('bridge_mapping_ai._ask', return_value=POSITIVE), \
                patch('bridge_policy.edit_file', side_effect=check) as edit:
            result = self.execute(task)
            self.assertIn('文案检查通过', result['result'])
            self.assertRaises(worker.Hold, self.execute, task)
            edit.assert_called_once()
        self.assertTrue(LocalCodex.threads[result['thread']]['read_only'])
        self.assertFalse(LocalCodex.calls)

    def test_same_text_in_advice_mode_only_reviews(self):
        profile = {'taskPolicy': dict(RULE, autoExecute=False)}
        with patch.object(worker, 'PROFILE', profile), patch('bridge_mapping_ai._ask', return_value=POSITIVE), \
                patch('bridge_policy.edit_file', side_effect=AssertionError('no edit')):
            result = self.execute(replace(self.task, title=TITLE, route='', immediate=False))
        self.assertEqual(result['mode'], 'review')
        self.assertIn('自动执行未开启', result['result'])
        self.assertIn(POSITIVE['reason'], LocalCodex.threads[result['thread']]['prompt'])
        self.assertEqual(len(self.trees), 1)

    def test_custom_scope_advances_review_and_keeps_other_components_for_acceptance(self):
        parts = {name: dict(name=name, path='apps/' + name, kind='directory', keywords=[word])
                 for name, word in [('web', '页面'), ('api', '接口'), ('mobile', '手机端')]}
        mapping = dict(components=parts, routes={'全栈开发': ['web', 'api'], '移动端开发': ['mobile']})
        routes = {name: tuple(ids) for name, ids in mapping['routes'].items()}
        for module in (worker, sessions, bridge_review, feishu_tasks):
            self.enterContext(patch.multiple(module, MAPPING=mapping, ROUTES=routes))
        self.enterContext(patch.multiple(sessions, CODE=tuple(parts), COMPONENTS=parts))
        self.pins = self.cfg['pins'] = dict.fromkeys(['index', *parts], 'a' * 40)
        self.repos = dict.fromkeys(self.pins, self.tmp / 'repos')
        review = replace(self.task, title='修改页面和接口', route='', immediate=False)
        first = self.execute(review)
        folder = sessions.destination(review, None)
        self.assertEqual(first['mode'], 'review')
        self.assertEqual(set(self.trees), {folder / 'index'})
        develop = replace(review, route='全栈开发', immediate=True, digest='b' * 64)
        second = self.execute(develop, pub=12, previous=first['sent'])
        self.assertEqual(first['thread'], second['thread'])
        self.assertEqual(second['mode'], 'execute')
        self.assertEqual(set(self.trees), {folder / name for name in ('index', 'web', 'api')})
        self.assertIn('web/apps/web', (folder / '开发交接.md').read_text(encoding='utf-8'))
        check, tid = self.prepare_acceptance()
        accept = replace(self.task, route=ACCEPT, notes='{"备注":"候选版本 1.0，复测登录"}', digest='c' * 64)
        self.assertEqual(self.execute(accept, pub=20)['thread'], tid)
        self.assertTrue(all(check / name in self.trees for name in self.pins))

    def test_check_without_explicit_permission_never_expands_or_launches(self):
        folder, tid = self.prepare_acceptance()
        task = replace(self.task, route=ACCEPT, immediate=False)
        with patch.object(LocalCodex, 'review', return_value='completed') as review, \
                patch.object(worker, 'instruction', side_effect=AssertionError('No implementation handoff')), \
                patch.object(sessions, 'expand_acceptance', side_effect=AssertionError('No startup')):
            result = self.execute(task)
        review.assert_called_once()
        self.assertEqual((result['thread'], result['mode']), (tid, 'review'))
        self.assertEqual(set(self.trees), {folder / 'index'})
        self.assertFalse(list(folder.glob('验收清单*')))

    def test_fixed_version_review_context_keeps_record_data_out_of_git(self):
        task = replace(self.task, title='导出报表 --config-file=untrusted', route='服务端开发', immediate=False)
        for repo in self.repos.values():
            (repo / '.git').mkdir(parents=True)
        output = '\n'.join([
            self.pins['server'] + ':src/rows.py:73: return export_rows(data)',
            self.pins['server'] + ':src/private.py:9: export_rows(data, token)',
            self.pins['server'] + ':src/private.py:10:导出记录 192.0.2.1',  # TEST-NET-1
            'wrong-version:src/other.py:7:导出记录',
        ])
        with patch('subprocess.run', return_value=CompletedProcess([], 0, output)) as run:
            excerpt = bridge_review.source_excerpts(task, self.pins, self.repos)
        self.assertIn('server/src/rows.py:73', excerpt)
        self.assertNotIn('private.py', excerpt)
        self.assertNotIn('other.py', excerpt)
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            argv = call.args[0]
            self.assertNotIn('untrusted', ' '.join(argv))
            self.assertIn(argv[argv.index('--') - 1], self.pins.values())
            self.assertIn('export_rows', argv)
            self.assertIn('导出记录', argv)
        with patch('subprocess.run', side_effect=OSError('git unavailable')):
            self.assertIn(task.title, bridge_review.review_context(task, self.pins, self.repos))

    def test_review_skips_generated_assets_but_keeps_nested_client_source(self):
        task = replace(self.task, title='导出报表', area='客户端', route='', immediate=False)
        for repo in self.repos.values():
            (repo / '.git').mkdir(parents=True)
        path = 'src/components/reports/exports/summary/export-records.js'
        pin = self.pins['desktop']
        output = '\n'.join([
            f'{pin}:{path}:65:export_rows(data)',
            f'{pin}:{path}:92:export_rows(data, token) // 导出记录 excluded',
            f'{pin}:src/shared/other.js:3:export_rows ' + 'X' * 50,
            f'{pin}:src/secret/config.js:4:导出记录',
        ])
        with patch('subprocess.run', return_value=CompletedProcess([], 0, output)) as run:
            excerpt = bridge_review.source_excerpts(task, self.pins, self.repos)
        self.assertIn(f'desktop/{path}:65', excerpt)
        self.assertNotIn('excluded', excerpt)
        self.assertNotIn('other.js', excerpt)
        self.assertNotIn('config.js', excerpt)
        self.assertEqual([call.args[0][2] for call in run.call_args_list],
                         [str(self.repos[name]) for name in ('index', 'desktop')])
        argv = run.call_args.args[0]
        self.assertEqual(list(argv[argv.index('--') + 1:]), SAMPLE_REVIEW['paths']['desktop'])

    def test_review_without_matching_topic_skips_search(self):
        task = replace(self.task, title='调整间距', area='客户端', route='', immediate=False)
        for repo in self.repos.values():
            (repo / '.git').mkdir(parents=True)
        with patch('subprocess.run', side_effect=AssertionError('Unexpected Git query')):
            self.assertEqual(bridge_review.source_excerpts(task, self.pins, self.repos), '')

    def test_withdrawal_between_prepare_and_send_keeps_worktree_idle(self):
        self.fetch.side_effect = [[self.task], [replace(self.task, release='已撤回')]]
        with self.assertRaises(worker.Hold):
            self.execute(self.task)
        folder = sessions.destination(self.task, None)
        ready = sessions.restore(folder)
        self.assertEqual(ready['stage'], 'ready')
        self.assertFalse((folder / 'started').exists())
        self.assertIsNone(worker.get_receipt(worker.token(self.task, (10, 0))))
        self.assertFalse(LocalCodex.calls)
        self.fetch.side_effect = None
        result = self.execute(self.task, pub=12)
        self.assertEqual(result['thread'], ready['thread'])
        self.assertEqual(LocalCodex.calls, [ready['thread']])

    def test_changed_input_or_publisher_prevents_start(self):
        for change in ({'digest': 'b' * 64}, {'publisher': 'ou_other'}, {'release': '暂停'}, {'immediate': False}):
            with self.subTest(change=change):
                self.fetch.side_effect = [[self.task], [replace(self.task, **change)]]
                self.assertRaises(worker.Hold, self.execute, self.task)
        self.assertFalse(LocalCodex.calls)
        self.assertFalse((self.tmp / 'receipts').exists())

    def test_republished_revision_reuses_thread_and_keeps_work(self):
        first = self.execute(self.task)
        folder = sessions.destination(self.task, None)
        prior = (folder / '任务交接.md').read_bytes()
        work = folder / 'desktop' / 'existing.txt'
        work.write_text('original edit', encoding='utf-8')
        self.dirty.add(work.parent)
        revision = replace(self.task, title='新需求', digest='b' * 64)
        second = self.execute(revision, pub=15, previous=first['sent'])
        self.assertEqual(first['thread'], second['thread'])
        self.assertEqual(LocalCodex.calls, [first['thread']] * 2)
        self.assertEqual((folder / '任务交接.md').read_bytes(), prior)
        self.assertEqual(work.read_text(encoding='utf-8'), 'original edit')
        notes = [f.read_text(encoding='utf-8') for f in folder.glob('发布交接-*.md')]
        self.assertEqual(len(notes), 2)
        self.assertTrue(any('新需求' in note for note in notes))
        self.assertEqual(len(self.trees), 2)

    def test_design_changes_to_development_in_same_thread(self):
        design = replace(self.task, route='仅设计', digest='d' * 64)
        first = self.execute(design)
        folder = sessions.destination(design, None)
        self.assertEqual(set(self.trees), {folder / 'index'})
        second = self.execute(self.task, pub=12, previous=first['sent'])
        self.assertEqual(first['thread'], second['thread'])
        self.assertEqual(set(self.trees), {folder / 'index', folder / 'desktop'})
        self.assertTrue((folder / '开发交接.md').is_file())
        self.assertEqual(sessions.restore(folder)['stage'], 'turn-completed')

    def test_acceptance_uses_separate_session_and_both_components(self):
        dev = self.execute(self.task)
        source = sessions.destination(self.task, None)
        original = (source / 'session.json').read_bytes()
        folder, tid = self.prepare_acceptance()
        self.assertFalse((folder / 'desktop').exists())
        check = replace(self.task, route=ACCEPT, notes='{"研发回复":"测试候选提交 1122334"}', digest='c' * 64)
        result = self.execute(check, pub=20, previous=dev['sent'])
        self.assertEqual(result['thread'], tid)
        self.assertNotEqual(dev['thread'], tid)
        self.assertEqual(LocalCodex.calls, [dev['thread'], tid])
        for name in ('index', 'desktop', 'server'):
            self.assertIn((tid, folder / name), LocalCodex.linked)
        self.assertEqual((source / 'session.json').read_bytes(), original)
        manifest = json.loads((folder / '验收清单.json').read_text(encoding='utf-8'))
        self.assertEqual([row['记录ID'] for row in manifest], [self.task.id])
        self.assertIn('验收清单', LocalCodex.threads[tid]['preview'])
        self.assertFalse((folder / 'started').exists())

    def test_busy_acceptance_does_not_expand_or_replace_manifest(self):
        folder, tid = self.prepare_acceptance()
        LocalCodex.threads[tid]['status'] = {'type': 'active'}
        self.assertRaises(worker.Hold, self.execute, replace(self.task, route=ACCEPT))
        self.assertFalse((folder / '验收清单.json').exists())
        self.assertEqual(set(self.trees), {folder / 'index'})
        self.assertFalse(LocalCodex.calls)

    def test_duplicate_turn_blocked_with_and_without_previous_ledger(self):
        first = self.execute(self.task)
        with self.assertRaises(worker.Hold):
            self.execute(self.task)
        with self.assertRaises((worker.Hold, FileExistsError)):
            self.execute(self.task, previous=first['sent'])
        self.assertEqual(LocalCodex.calls, [first['thread']])
        self.assertEqual(worker.get_receipt(worker.token(self.task, (10, 0))), first)

    def test_interrupted_connection_keeps_receipt_and_blocks_retry(self):
        with patch.object(LocalCodex, 'run', side_effect=RuntimeError('lost connection')), \
                self.assertLogs(worker.LOG, level='ERROR'):
            result = self.execute(self.task)
        folder = sessions.destination(self.task, None)
        self.assertEqual(sessions.restore(folder)['stage'], 'check-thread')
        self.assertEqual(worker.get_receipt(worker.token(self.task, (10, 0))), result)
        self.assertRaises(worker.Hold, self.execute, self.task, 11, result['sent'])
        self.assertFalse(LocalCodex.calls)

    def test_low_space_or_changed_branch_stops_before_send(self):
        self.space.return_value = (20, worker.RESERVE + 10)
        self.assertRaises(worker.Hold, self.execute, self.task)
        self.assertFalse(sessions.ROOT.exists())
        self.space.return_value = (10, 2**30)
        folder, _, _ = worker.workspace(self.cfg, self.task, self.repos)
        self.dirty.add(folder / 'desktop')
        self.assertRaises(worker.Hold, self.execute, self.task)
        self.dirty.clear()
        self.trees[folder / 'desktop'] = 'unrelated'
        self.assertRaises(worker.Hold, self.execute, self.task)
        self.assertFalse(LocalCodex.calls)


if __name__ == '__main__':
    unittest.main()
