# SPDX-License-Identifier: AGPL-3.0-only
"""Offline tests for Feishu routing and the Codex handoff. No real model or Feishu writes."""
from contextlib import nullcontext, redirect_stdout
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

import bridge_sessions as batch
from bridge_codex import Codex, app_server_environment
from fixtures.local_clients import cleanup, native_env
from feishu_tasks import (ACCEPT, ASSIGN, DEV_FIELDS, RELEASE_FIELDS, TEST_FIELDS,
                          ROUTES, Task, cli_path, fetch, immediate_requested, lark, rows)

TARGETS = {'研发': ['Dev', 'tblDevelopment'], '测试': ['Test', 'tblTest']}
PUBLISHED = {'发布状态': ['已发布'], '发布时间': 1704067200000, '发布人': [{'id': 'ou_test'}]}


def item(i=1, route='客户端开发'):
    return Task('测试', 'recA' + str(i), '模拟问题 ' + str(i), '待解决', '设置', '', '',
                'https://example.invalid/', route, '{}', release='已发布',
                stamp=str(PUBLISHED['发布时间']), publisher='ou_test')


def sample_reader(dev=(), issues=()):
    def read(domain, command, *args):
        if domain != 'base' or command != '+record-list':
            raise AssertionError('Only metadata and record reads are permitted')
        is_dev = args[args.index('--base-token') + 1] == 'Dev'
        fields = list(reversed(DEV_FIELDS if is_dev else TEST_FIELDS))
        records, prefix = (dev, 'recD') if is_dev else (issues, 'recT')
        return {'fields': fields, 'data': [[r.get(k) for k in fields] for r in records],
                'record_id_list': [prefix + str(i) for i in range(len(records))], 'has_more': False}
    return read


def sample(dev=(), issues=()):
    return fetch(sample_reader(dev, issues), targets=TARGETS)


class ImplementationPermission(unittest.TestCase):
    def test_explicit_directives_in_original_text(self):
        for directive in ('立即执行', ' 请立即执行！ ', '修复无法导出的问题\n立即执行',
                          '问题说明\r\n 请立即执行 \r\n复测原步骤', '【立即执行】修复排序',
                          '修复排序 【立即执行】', '立即执行：修复导出', '请立即执行: 修复分页',
                          '修复设置，立即执行。', '修复设置，请立即执行', '完成范围已明确。请立即执行！',
                          ['调整配色', '立即执行']):
            with self.subTest(directive=directive):
                self.assertTrue(immediate_requested(directive))
                self.assertTrue(immediate_requested('修复排序', directive))

    def test_negation_conditions_and_examples_are_not_instructions(self):
        for phrase in (None, '', '立即', '现在马上执行', '立即 执行', '执行', '请立即执行吗',
                       '不要立即执行', '禁止立即执行', '暂不立即执行', '无需立即执行',
                       '是否立即执行', '可否立即执行', '能否立即执行？', '可以立即执行吗',
                       '如果已修复，请立即执行', '审批通过后，请立即执行', '条件满足，立即执行',
                       '等待我确认后\n立即执行', '评审后立即执行', '若可行\n【立即执行】修复',
                       '示例：\n立即执行', '引用原文\n立即执行', '“立即执行”', '「\n【立即执行】\n」',
                       '他说“这个任务，请立即执行。”', '> 立即执行', '```\n立即执行\n```',
                       '点击【立即执行】按钮', '【立即执行】按钮没反应', '按钮文案改成\n立即执行',
                       '立即执行作为选项', '请把立即执行作为按钮文案', '文案为：\n请立即执行',
                       '不要\n立即执行', '写成\n立即执行', '任务记录内含立即执行', ['不要', '立即执行']):
            with self.subTest(phrase=phrase):
                self.assertFalse(immediate_requested(phrase))

    def test_conflicting_instructions_default_to_review(self):
        for restriction in ('仅评审', '只做评审', '仅作调研', '仅需评审', '只需给建议', '只生成报告',
                            '仅做只读调研', '先评估', '先审批', '验证通过后再做',
                            '只读审查', '禁止实施', '暂缓', '暂不处理', '先不要改代码', '不允许落地',
                            '无需执行', '先确认，稍后再做', '等我同意', '是否可以做', '示例命令',
                            '仅设计', '不能开工', '复核，暂不执行', '他说“立即执行”'):
            with self.subTest(restriction=restriction):
                self.assertFalse(immediate_requested('立即执行', restriction))
                self.assertFalse(immediate_requested(restriction, '【立即执行】调整设置'))
                self.assertFalse(immediate_requested('立即执行：修复导出\n' + restriction))

    def test_only_the_title_and_author_notes_can_authorize_implementation(self):
        dev = PUBLISHED | {'阶段/任务': '修复导出', '状态': ['未开始'], ASSIGN: ['客户端开发'],
                           '验收标准': '立即执行', '版本号': '立即执行', '关联问题': '立即执行'}
        issue = PUBLISHED | {'问题描述': '调整行距', '验收状态': ['待解决'], ASSIGN: [ACCEPT],
                             '研发回复': '立即执行', '图片': [{'name': '立即执行', 'token': 'abc'}],
                             'Codex 会话': '立即执行', 'Codex 执行状态': '立即执行'}
        tasks = sample([dev, dev | {'阶段/任务': '修复导出\n立即执行'},
                        dev | {'进度说明': '立即执行：修复导出'},
                        dev | {'阶段/任务': '修复导出\n立即执行', '进度说明': '仅评审'}],
                       [issue, issue | {'问题描述': '【立即执行】调整行距'},
                        issue | {'备注': '复测，请立即执行'},
                        issue | {'问题描述': '暂不处理', '备注': '立即执行'}])
        self.assertEqual([task.immediate for task in tasks], [False, True, True, False] * 2)
        self.assertTrue(all(task.ready for task in tasks[:4]))
        self.assertTrue(all(task.for_check for task in tasks[4:]))
        self.assertFalse(item().immediate)


class FeishuRouting(unittest.TestCase):
    def test_publish_with_title_only_gets_review_for_either_source(self):
        tasks = sample([PUBLISHED | {'阶段/任务': '新增筛选条件', '所属模块': '客户端'},
                        PUBLISHED | {'阶段/任务': '仅有标题'},
                        PUBLISHED | {'阶段/任务': '【立即执行】范围未选'}],
                       [PUBLISHED | {'问题描述': '只写一个问题'}])
        for task in tasks:
            self.assertTrue(task.ready)
            self.assertFalse(task.immediate or task.for_check or task.route or task.review)
            self.assertEqual(batch.select([task], [task.id]), [(task, ())])

    def test_old_status_does_not_trigger_any_work(self):
        tasks = sample([{'阶段/任务': '开发项', '状态': ['未开始']}],
                       [{'问题描述': '旧问题', '验收状态': ['待解决']}, {}, {'问题描述': '  '}])
        self.assertEqual(len(tasks), 2)
        self.assertFalse(any(t.ready or t.for_check for t in tasks))
        with self.assertRaises(ValueError):
            batch.select(tasks, ['recT0'])
        self.assertRaises(ValueError, batch.acceptance_list, tasks)

    def test_all_routes_and_nonactionable_statuses(self):
        dev = [{'阶段/任务': label, '状态': ['未开始'], ASSIGN: [label]} for label in ROUTES]
        dev += [{'阶段/任务': '已领', '责任人': ['someone'], ASSIGN: ['客户端开发']},
                {'阶段/任务': '更新现场', '状态': ['未开始'], ASSIGN: ['服务端开发']},
                {'阶段/任务': '进行中', '状态': ['进行中'], ASSIGN: ['双端开发']},
                {'阶段/任务': '交接', '状态': ['已完成'], ASSIGN: [ACCEPT], '版本号': '1.2.3-demo'}]
        issues = [{'问题描述': 'A', '验收状态': ['暂不'], ASSIGN: ['客户端开发']},
                  {'问题描述': 'B', '验收状态': ['暂不'], ASSIGN: [ACCEPT]},
                  {'问题描述': 'C', '验收状态': ['待解决'], ASSIGN: [ACCEPT], '研发回复': '修复版本'},
                  {'问题描述': 'D', '验收状态': ['待解决'], ASSIGN: ['未知选项']}]
        tasks = sample([PUBLISHED | r | {'进度说明': '立即执行'} for r in dev],
                       [PUBLISHED | r | {'备注': '立即执行'} for r in issues])
        selected = batch.select(tasks, [t.id for t in tasks if t.ready])
        self.assertEqual([code for _, code in selected], list(ROUTES.values()))
        checks = batch.acceptance_list(tasks)
        self.assertEqual([v['记录ID'] for v in checks], ['recD7', 'recT2'])
        self.assertEqual(checks[0]['补充信息']['版本号'], '1.2.3-demo')
        self.assertEqual(checks[1]['补充信息']['研发回复'], '修复版本')

    def test_partial_or_changed_pages_fail_closed(self):
        first = {'fields': ['A'], 'rev': 3, 'data': [['a']], 'record_id_list': ['recABC'], 'has_more': True}
        last = dict(first, record_id_list=['recDEF'], has_more=False)
        read = Mock(side_effect=[first, last])
        self.assertEqual(len(list(rows(read, 'Dev', 'tbl123', ['A']))), 2)
        self.assertIn('1', read.call_args.args)
        for page in (dict(last, rev=4), dict(last, record_id_list=['recABC']), dict(last, fields=['B']),
                     dict(last, data=[]), dict(last, has_more=True, data=[], record_id_list=[])):
            with self.assertRaises(ValueError):
                list(rows(Mock(side_effect=[first, page]), 'Dev', 'tbl123', ['A']))

    def test_missing_titles_do_not_block_other_rows(self):
        tasks = sample([{}, {ASSIGN: ['仅设计']}, PUBLISHED | {ASSIGN: ['仅设计']},
                        PUBLISHED | {'阶段/任务': '已填写', ASSIGN: ['仅设计']}],
                       [{ASSIGN: [ACCEPT]}, PUBLISHED | {ASSIGN: [ACCEPT]}])
        self.assertEqual([t.id for t in tasks], ['recD2', 'recD3', 'recT1'])
        self.assertEqual([t.ready for t in tasks], [False, True, False])
        self.assertFalse(any(t.for_check for t in tasks))
        self.assertIn('缺少任务标题', tasks[0].review)
        self.assertIn('缺少问题描述', tasks[2].review)

    def test_assignment_requires_exact_ids(self):
        tasks = [item(i) for i in range(11)]
        for ids in ([], ['recA1', 'recA1'], ['../recA1'], ['recUnknown'], [t.id for t in tasks]):
            self.assertRaises(ValueError, batch.select, tasks, ids)
        for name in ('../dir', 'C:/example', '', 'x' * 37):
            self.assertRaises(ValueError, batch.destination, None, name)
        self.assertRaises(ValueError, batch.select, [item(), item()], [item().id])

    def test_revoke_before_launch(self):
        before = replace(item(), immediate=True)
        selected, = batch.select([before], [before.id])
        self.assertEqual(selected[1], ('desktop',))
        for route in ('', ACCEPT, '暂缓'):
            self.assertRaises(ValueError, batch.select, [replace(before, route=route)], [before.id])
        for change in ({'release': '草稿'}, {'stamp': ''}, {'publisher': ''}):
            self.assertRaises(ValueError, batch.select, [replace(before, **change)], [before.id])

    def test_release_requires_time_and_exactly_one_publisher(self):
        fields = {'问题描述': '候选', '验收状态': ['待解决']}
        incomplete = [{}, PUBLISHED | {'发布状态': ['草稿']}, PUBLISHED | {'发布时间': ' '},
                      PUBLISHED | {'发布时间': None}, PUBLISHED | {'发布时间': False},
                      PUBLISHED | {'发布人': []}, PUBLISHED | {'发布人': {'id': 'ou_test'}},
                      PUBLISHED | {'发布人': [{'id': 'ou_a'}, {'id': 'ou_b'}]},
                      PUBLISHED | {'发布人': [{'name': '测试'}]}, PUBLISHED | {'发布人': [{'id': ' '}]}]
        tasks = sample(issues=[fields | metadata | {ASSIGN: [route]} for metadata in incomplete
                                for route in ('双端开发', ACCEPT)])
        self.assertEqual(tasks[0].release, '草稿')
        self.assertEqual(tasks[0].stamp, '')
        self.assertEqual(tasks[0].publisher, '')
        self.assertFalse(any(t.published or t.ready or t.for_check for t in tasks))
        self.assertRaises(ValueError, batch.acceptance_list, tasks)
        record = fields | PUBLISHED | {ASSIGN: ['仅设计'], 'Codex 执行状态': '待处理', 'Codex 会话': 't1'}
        first, second = sample(issues=[record, record | {ASSIGN: [ACCEPT], '发布时间': '2024-01-01'}])
        self.assertTrue(first.published and first.ready and not first.for_check)
        self.assertTrue(second.published and not second.ready and second.for_check)
        self.assertEqual((first.stamp, first.publisher, first.progress, first.session),
                         (str(PUBLISHED['发布时间']), 'ou_test', '待处理', 't1'))
        self.assertEqual(second.stamp, '2024-01-01')

    def test_cached_target_reads_only_the_specified_table(self):
        dev = {'阶段/任务': '任务'}
        issue = {'问题描述': '问题'}
        reader = Mock(side_effect=sample_reader([dev], [issue]))
        for source, address in TARGETS.items():
            reader.reset_mock()
            task, = fetch(reader, targets={source: address})
            self.assertEqual(task.source, source)
            self.assertEqual(reader.call_count, 1)
            self.assertEqual(reader.call_args.args[:6],
                             ('base', '+record-list', '--base-token', address[0], '--table-id', address[1]))
        reader.reset_mock()
        self.assertRaises(ValueError, fetch, reader, targets={'其它': ('Dev', 'tblTest')})
        self.assertEqual(fetch(reader, targets={}), [])
        reader.assert_not_called()

    def test_digest_tracks_business_data_only(self):
        for fields, title in ((DEV_FIELDS, '阶段/任务'), (TEST_FIELDS, '问题描述')):
            record = {title: '任务', ASSIGN: ['仅设计']}
            def read(row):
                return sample([row])[0] if title == '阶段/任务' else sample(issues=[row])[0]
            initial = read(record)
            self.assertRegex(initial.digest, '^[a-f0-9]{64}$')
            update = PUBLISHED | {'Codex 执行状态': '处理中', 'Codex 会话': '会话编号'}
            self.assertEqual(set(update), set(RELEASE_FIELDS))
            self.assertEqual(initial.digest, read(record | update).digest)
            for field in set(fields) - set(RELEASE_FIELDS):
                with self.subTest(field=field):
                    value = [{'file_token': 'abc'}] if field == '图片' else '变更'
                    self.assertNotEqual(initial.digest, read(record | {field: value}).digest)

    def test_image_metadata_excludes_temporary_urls(self):
        image = {'file_token': 'img123', 'name': 'shot.png', 'size': 602,
                 'tmp_url': 'https://example.invalid/temporary', 'url': 'https://example.invalid/signed'}
        record = {'问题描述': '问题', '图片': [image]}
        refreshed = image | {'tmp_url': 'changed', 'url': 'changed'}
        old, new, changed = sample(issues=[record, record | {'图片': [refreshed]},
                                           record | {'图片': [image | {'file_token': 'img456'}]}])
        self.assertEqual(old.digest, new.digest)
        self.assertEqual(old.notes, new.notes)
        self.assertNotEqual(old.digest, changed.digest)
        self.assertEqual(json.loads(old.notes)['图片'], [{'name': 'shot.png', 'size': 602}])
        self.assertEqual(old.notes, changed.notes)

    def test_timeout_does_not_log_cli_values(self):
        import subprocess
        import traceback
        timeout = subprocess.TimeoutExpired(['lark-cli', '--json', 'private-sample'], 60)
        with patch('feishu_tasks.cli_path', return_value='local.exe'), \
                patch('feishu_tasks.subprocess.run', side_effect=timeout):
            try:
                lark('base', '+record-list')
            except RuntimeError:
                self.assertNotIn('private-sample', traceback.format_exc())
            else:
                self.fail('Timeout should stop this request')

    def test_native_cli_preferred_and_hidden(self):
        self.enterContext(patch('bridge_platform.sys.platform', 'win32'))
        with patch('bridge_platform.shutil.which', return_value='native.exe') as which:
            self.assertEqual(cli_path(), 'native.exe')
            which.assert_called_once_with('lark-cli.exe')
        root = Path(self.enterContext(TemporaryDirectory(prefix='bridge-cli-path-')))
        binary = root / 'node_modules' / '@larksuite' / 'cli' / 'bin' / 'lark-cli.exe'
        binary.parent.mkdir(parents=True)
        binary.touch()
        with patch('bridge_platform.shutil.which', side_effect=[None, str(root / 'lark-cli.cmd')]):
            self.assertEqual(cli_path(), str(binary))
        with patch('bridge_platform.shutil.which', side_effect=[None, str(root / 'other/lark-cli.cmd')]):
            with self.assertRaises(RuntimeError):
                cli_path()
        with patch('feishu_tasks.cli_path', return_value='local.exe'), \
                patch('feishu_tasks.subprocess.CREATE_NO_WINDOW', 1234, create=True), \
                patch('feishu_tasks.subprocess.run') as run:
            run.return_value = Mock(returncode=0, stdout='{"ok":true,"data":{"hello":1}}')
            self.assertEqual(lark('base', '+record-list'), {'hello': 1})
            self.assertEqual(run.call_args.kwargs['creationflags'], 1234)
            self.assertEqual(run.call_args.args[0][0], 'local.exe')


class FakeCodex:
    threads = {}
    calls = []
    linked = set()

    def __init__(self, folder):
        self.folder = folder

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def read(self, tid):
        return self.threads[tid]

    def link(self, tid, path):
        self.linked.add((tid, path))

    def project_for(self, root):
        assert root == batch.PROJECT
        return 'example-project'

    def create(self, title, *, project_id, read_only=False):
        tid = self.folder.name
        if tid in self.threads:
            raise AssertionError('duplicate thread')
        self.threads[tid] = dict(name=title, cwd=str(self.folder), preview='', projectId=project_id,
                                 status={'type': 'notLoaded'}, read_only=read_only)
        return tid

    def call(self, method, params):
        if method == 'thread/name/set':
            self.threads[params['threadId']]['name'] = params['name']
            return
        assert method == 'thread/resume' and params['sandbox'] == 'workspace-write'
        self.threads[params['threadId']].update(read_only=False, execution=params)
        return {'thread': {'id': params['threadId'], 'cwd': str(self.folder), 'status': {'type': 'idle'}},
                'cwd': str(self.folder), 'sandbox': {'type': 'workspaceWrite'}}

    def resume_review(self, tid):
        self.threads[tid].update(read_only=True, review_resumed=True)

    def resume_execution(self, tid):
        self.cwd = self.folder
        Codex._resume(self, tid, review=False)

    def review(self, tid, prompt):
        assert self.threads[tid]['read_only'] and self.threads[tid]['review_resumed']
        self.threads[tid].update(prompt=prompt, preview=prompt)
        self.calls.append(tid)
        return 'completed'

    def run(self, tid, prompt):
        self.threads[tid]['prompt'] = prompt
        self.calls.append(tid)
        return 'completed'


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(TemporaryDirectory(prefix='bridge-test-batch-')))
        self.enterContext(patch.object(batch, 'ROOT', self.tmp / 'root'))
        self.enterContext(patch.object(batch, 'Codex', FakeCodex))
        self.enterContext(patch.object(batch, 'manual_guard', side_effect=lambda _: nullcontext()))
        self.enterContext(patch.object(batch, 'git', side_effect=self.git))
        self.read = self.enterContext(patch.object(batch, 'fetch', return_value=[]))
        self.context = self.enterContext(patch.object(batch, 'review_context', return_value='只读评审'))
        self.enterContext(redirect_stdout(StringIO()))
        self.pins = dict(index='1' * 40, desktop='2' * 40, server='3' * 40)
        self.repos = {key: self.tmp / 'sources' / key for key in self.pins}
        self.trees = {}
        FakeCodex.threads = {'dispatch': {}}
        FakeCodex.calls = []
        FakeCodex.linked = set()

    def git(self, directory, *args):
        if args[:2] == ('worktree', 'add'):
            branch, path, pin = args[-3:]
            target = Path(path)
            self.assertTrue(target.is_relative_to(batch.ROOT))
            self.assertTrue(branch.startswith('codex/'))
            self.assertEqual(self.pins[target.name], pin)
            target.mkdir()
            self.trees[target] = (branch, pin)
            return ''
        if args[0] == 'branch':
            return self.trees[directory][0]
        if args[:2] == ('rev-parse', '--show-toplevel'):
            return str(directory)
        if args[0] == 'rev-parse':
            return self.trees[directory][1]
        if args[0] in ('checkout', 'sparse-checkout', 'status'):
            return ''
        raise AssertionError(args)

    def prepare(self, task):
        plan = batch.plan(task, ROUTES[task.route] if task else batch.CODE, 'pilot', self.pins)
        batch.prepare('dispatch', self.repos, *plan)
        if task:
            self.read.return_value.append(task)
        return plan[0], batch.restore(plan[0])

    def test_manual_default_review_uses_pinned_context_and_no_code_trees(self):
        task, = sample([PUBLISHED | {'阶段/任务': '修复排序', ASSIGN: ['双端开发'],
                                      '验收标准': '立即执行', '状态': '未开始'}])
        folder, state = self.prepare(task)
        thread = FakeCodex.threads[state['thread']]
        self.assertTrue(thread['read_only'])
        self.assertEqual(set(self.trees), {folder / 'index'})
        self.assertIn('只读调研', (folder / '任务交接.md').read_text(encoding='utf-8'))
        self.assertIn('无需派单口令', (folder / 'AGENTS.md').read_text(encoding='utf-8'))
        self.assertRaises(ValueError, batch.advance, 'dispatch', self.repos, folder, state, '')
        with patch.object(FakeCodex, 'run', side_effect=AssertionError('unexpected write turn')):
            batch.start(folder, state, self.repos)
        self.context.assert_called_once_with(task, self.pins, self.repos)
        self.assertTrue(thread['review_resumed'])
        self.assertEqual(thread['prompt'], self.context.return_value)
        self.assertNotIn('execution', thread)

    def test_manual_write_requires_the_same_live_release(self):
        task, = sample(issues=[PUBLISHED | {'问题描述': '调整行距', ASSIGN: ['客户端开发'],
                                             '验收状态': '待解决', '备注': '立即执行'}])
        folder, state = self.prepare(task)
        thread = FakeCodex.threads[state['thread']]
        self.assertFalse(thread['read_only'])
        for change in ({'release': '暂停'}, {'immediate': False}, {'publisher': 'ou_other'},
                       {'stamp': 'replaced'}, {'digest': 'modified'}, {'route': '服务端开发'}):
            with self.subTest(change=change):
                self.read.return_value = [replace(task, **change)]
                self.assertRaises((RuntimeError, ValueError), batch.start, folder, state, self.repos)
                self.assertFalse((folder / 'started').exists())
                self.assertEqual(FakeCodex.calls, [])
        self.read.return_value = [task]
        batch.start(folder, state, self.repos)
        self.assertNotIn('developerInstructions', thread['execution'])
        self.assertEqual(thread['execution']['sandbox'], 'workspace-write')
        self.context.assert_not_called()

    def test_manual_start_fails_if_release_changes_after_cli_selection(self):
        task = replace(item(), immediate=True)
        folder, _ = self.prepare(task)
        self.read.side_effect = [[task], [replace(task, release='已撤回')]]
        command = ['bridge_sessions.py', '--index', self.pins['index'], '--task', task.id, '--start']
        with patch('sys.argv', command), patch.object(batch, 'baseline', return_value=(self.repos, self.pins)), \
                patch.object(batch, 'inspect_space', return_value=(0, 1000)):
            self.assertRaises(ValueError, batch.main)
        self.assertFalse((folder / 'started').exists())
        self.assertNotIn('execution', FakeCodex.threads[folder.name])

    def test_manual_withdrawal_during_resume_does_not_send(self):
        task = replace(item(), immediate=True)
        folder, state = self.prepare(task)
        self.read.side_effect = [[task], [replace(task, immediate=False)]]
        with self.assertRaisesRegex(RuntimeError, '授权发生变化'):
            batch.start(folder, state, self.repos)
        self.assertFalse(FakeCodex.calls)

    def test_design_only_does_not_consume_the_development_handoff(self):
        task = item(9, '仅设计')
        folder, state = self.prepare(task)
        batch.start(folder, state, self.repos)
        plan = batch.plan(replace(task, immediate=True), (), None, self.pins)
        self.assertRaises(ValueError, batch.advance, 'dispatch', self.repos, *plan)
        self.assertFalse((folder / '开发交接.md').exists())
        self.assertEqual(set(self.trees), {folder / 'index'})
        self.assertEqual(FakeCodex.calls, [state['thread']])

    def test_coordinator_cli_prepare_revoke_and_batch_acceptance(self):
        owner = str(UUID(int=123))
        FakeCodex.threads[owner] = {}
        self.enterContext(patch.object(batch, 'baseline', return_value=(self.repos, self.pins)))
        space = self.enterContext(patch.object(batch, 'inspect_space', return_value=(10, 1000)))
        read = self.read

        def command(*args):
            argv = ['bridge_sessions.py', '--owner', owner, '--index', self.pins['index'], *args]
            with patch('sys.argv', argv):
                batch.main()

        dev, issue = item(7, '仅设计'), item(8, '服务端开发')
        read.return_value = [dev, issue]
        command('--assigned')
        self.assertEqual(len(FakeCodex.threads), 2)
        space.return_value = (100, 110)
        self.assertRaises(RuntimeError, command, '--assigned', '--prepare')
        self.assertFalse(batch.ROOT.exists())
        space.return_value = (10, 1000)
        command('--assigned', '--prepare')
        command('--assigned', '--prepare')
        self.assertEqual(len(FakeCodex.threads), 4)
        self.assertFalse(FakeCodex.calls)
        revoked = replace(issue, release='已撤回')
        read.return_value = [dev, revoked]
        command('--assigned', '--start')
        self.assertEqual(FakeCodex.calls, [batch.PREFIX + '-task-reca7'])
        read.return_value = [replace(dev, route='双端开发', immediate=True), revoked]
        command('--assigned', '--prepare')
        self.assertNotIn(batch.destination(dev, None) / 'desktop', self.trees)
        command('--task', dev.id, '--advance')
        self.assertIn(batch.destination(dev, None) / 'desktop', self.trees)
        self.assertEqual(len(FakeCodex.threads), 4)
        command('--accept', 'qa', '--prepare')
        self.assertRaises(ValueError, command, '--accept', 'qa', '--expand')
        check = batch.destination(None, 'qa')
        self.assertNotIn(check / 'server', self.trees)
        read.return_value = [replace(dev, route=ACCEPT), revoked]
        self.assertRaises(ValueError, command, '--accept', 'qa', '--expand')
        authorized = replace(dev, route=ACCEPT, immediate=True)
        read.side_effect = [[authorized], [replace(authorized, immediate=False)]]
        self.assertRaises(RuntimeError, command, '--accept', 'qa', '--expand')
        self.assertNotIn(check / 'server', self.trees)
        read.side_effect = None
        read.return_value = [authorized, replace(issue, route=ACCEPT)]
        command('--accept', 'qa', '--expand')
        self.assertEqual(len(FakeCodex.threads), 5)
        self.assertEqual(FakeCodex.calls, [batch.PREFIX + '-task-reca7'])
        check_items = json.loads((check / '验收清单.json').read_text(encoding='utf-8'))
        self.assertEqual([row['记录ID'] for row in check_items], [dev.id])
        self.assertIn('立即执行', (check / '验收操作.md').read_text(encoding='utf-8'))
        self.assertIn('本地启动核对', (check / '验收操作.md').read_text(encoding='utf-8'))

    def test_ten_independent_developers_and_separate_acceptance(self):
        tasks = [replace(item(i, tuple(ROUTES)[i % len(ROUTES)]), immediate=True) for i in range(10)]
        self.assertEqual(len(batch.select(tasks, [t.id for t in tasks])), 10)
        jobs = [self.prepare(t) for t in tasks]
        check_folder, state = self.prepare(None)
        self.assertEqual(len(set(f for f, _ in jobs)), 10)
        self.assertFalse((check_folder / 'desktop').exists())
        self.assertEqual(FakeCodex.calls, [])
        for (folder, info), task in zip(jobs, tasks):
            self.assertEqual({p.name for p in folder.iterdir() if p.is_dir()}, {'index', *ROUTES[task.route]})
            for name in ('index', *info['code']):
                self.assertIn(('dispatch', folder / name), FakeCodex.linked)
                self.assertIn((info['thread'], folder / name), FakeCodex.linked)
        with ThreadPoolExecutor(max_workers=10) as pool:
            futures = [pool.submit(batch.start, *pair, self.repos) for pair in jobs]
            for future in futures:
                future.result()
        self.assertEqual(len(set(FakeCodex.calls)), 10)
        self.assertNotIn(state['thread'], FakeCodex.calls)
        self.assertRaises(RuntimeError, batch.start, check_folder, state, self.repos)
        self.assertRaises(ValueError, batch.expand_acceptance, 'dispatch', self.repos, check_folder, state, [])
        checks = batch.acceptance_list([replace(tasks[0], route=ACCEPT), *tasks[1:]])
        batch.expand_acceptance('dispatch', self.repos, check_folder, state, checks)
        self.assertEqual(len(FakeCodex.calls), 10)
        self.assertTrue((check_folder / 'server').is_dir() and (check_folder / 'desktop').is_dir())
        self.assertEqual(len(json.loads((check_folder / '验收清单.json').read_text(encoding='utf-8'))), 1)

    def test_uncommitted_edit_and_changed_flight_plan_cannot_start(self):
        folder, state = self.prepare(item())
        changed = batch.plan(replace(item(), title='updated'), ('desktop',), None, self.pins)[1]
        self.assertRaises(RuntimeError, batch.existing, folder, changed)
        (folder / '任务交接.md').write_text('local edits', encoding='utf-8')
        self.assertRaises(RuntimeError, batch.start, folder, state, self.repos)
        self.assertEqual(FakeCodex.calls, [])

    def test_idempotence_and_second_process_lock(self):
        folder, state = self.prepare(item())
        self.assertEqual(batch.existing(folder, state)['thread'], state['thread'])
        with self.assertRaises(FileExistsError):
            self.prepare(item())
        stale = state.copy()
        batch.start(folder, state, self.repos)
        self.assertRaises((FileExistsError, RuntimeError), batch.start, folder, stale, self.repos)
        self.assertEqual(FakeCodex.calls, [state['thread']])

    def test_turn_result_does_not_mean_business_done(self):
        folder, state = self.prepare(replace(item(), immediate=True))
        with patch.object(FakeCodex, 'run', return_value='interrupted'):
            self.assertRaises(RuntimeError, batch.start, folder, state, self.repos)
        self.assertEqual(batch.restore(folder)['stage'], 'turn-interrupted')

    def test_design_moves_to_same_thread_without_a_new_turn(self):
        task = item(5, '仅设计')
        folder, state = self.prepare(task)
        batch.start(folder, state, self.repos)
        original = (folder / '任务交接.md').read_bytes()
        desired = replace(task, route='双端开发', notes='{"备注": "确认后的评审方案"}', immediate=True)
        plan = batch.plan(desired, batch.CODE, None, self.pins)
        batch.advance('dispatch', self.repos, *plan)
        fresh = batch.restore(folder)
        self.assertEqual(state['thread'], fresh['thread'])
        self.assertEqual(fresh['stage'], 'handed-off')
        self.assertEqual(fresh['design']['digest'], state['digest'])
        self.assertEqual(FakeCodex.calls, [state['thread']])
        self.assertEqual((folder / '任务交接.md').read_bytes(), original)
        self.assertIn('确认后的评审方案', (folder / '开发交接.md').read_text(encoding='utf-8'))
        self.assertEqual(FakeCodex.threads[state['thread']]['name'], fresh['title'])
        for name in batch.CODE:
            self.assertIn((state['thread'], folder / name), FakeCodex.linked)
            self.assertIn(('dispatch', folder / name), FakeCodex.linked)
        self.assertRaises(ValueError, batch.advance, 'dispatch', self.repos, *plan)
        self.assertRaises(RuntimeError, batch.start, folder, fresh, self.repos)

    def test_handoff_does_not_replace_changed_occupied_or_foreign_scope(self):
        task = item(7, '仅设计')
        folder, state = self.prepare(task)
        next_task = replace(task, route='服务端开发', immediate=True)
        plan = batch.plan(next_task, ('server',), None, self.pins)
        for change in ({'source': '研发'}, {'pins': dict(self.pins, server='0' * 40)},
                       {'record': 'recOther'}, {'read_only': True}, {'code': []}):
            self.assertRaises(ValueError, batch.design_handoff, folder, dict(plan[1], **change))
        info = FakeCodex.threads[state['thread']]
        info['status'] = {'type': 'active'}
        self.assertRaises(RuntimeError, batch.advance, 'dispatch', self.repos, *plan)
        self.assertFalse((folder / 'server').exists())
        info.update(name='自定义会话', status={'type': 'idle'})
        batch.advance('dispatch', self.repos, *plan)
        self.assertEqual(batch.restore(folder)['title'], '自定义会话')
        self.assertRaises((FileExistsError, RuntimeError), batch.start, folder, state, self.repos)
        self.assertEqual(FakeCodex.calls, [])

    def test_resume_failure_locks_for_manual_followup(self):
        folder, state = self.prepare(replace(item(), immediate=True))
        with patch.object(FakeCodex, 'call', side_effect=RuntimeError('simulated failure')):
            self.assertRaises(RuntimeError, batch.start, folder, state, self.repos)
        self.assertEqual(batch.restore(folder)['stage'], 'check-thread')
        self.assertEqual(FakeCodex.calls, [])

    def test_named_worktree_paths_and_ownership(self):
        folder, state = self.prepare(replace(item(), immediate=True))
        self.assertEqual(folder.name, batch.PREFIX + '-task-reca1')
        self.assertEqual(self.trees[folder / 'desktop'][1], self.pins['desktop'])
        self.assertFalse((folder / 'server').exists())
        self.assertEqual(batch.restore(folder)['digest'], state['digest'])


class AppServerMessages(unittest.TestCase):
    def test_disposable_client_uses_only_local_git_and_model(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, CODEX_HOME='private',
                                                       OPENAI_API_KEY='private', GIT_ASKPASS='private'):
            root = Path(tmp)
            env = native_env(root, 1)
            self.assertFalse({'OPENAI_API_KEY', 'GIT_ASKPASS'}.intersection(env))
            self.assertEqual(env['GIT_ALLOW_PROTOCOL'], 'file')
            self.assertEqual(env['GIT_CONFIG_NOSYSTEM'], '1')
            self.assertEqual(env['GIT_CONFIG_GLOBAL'], os.devnull)
            self.assertEqual(Path(env['CODEX_HOME']), root / 'codex')
            self.assertEqual(Path(env['USERPROFILE']), root)
            settings = (root / 'codex' / 'config.toml').read_text(encoding='utf-8')
            self.assertIn('base_url = "http://127.0.0.1:1/v1"', settings)

    def test_spawn_does_not_inherit_desktop_runtime_or_lose_user_settings(self):
        env = dict(CODEX_HOME='custom-home', PATH='original-path', CODEX_PERMISSION_PROFILE='custom',
                   CODEX_THREAD_ID='parent', CODEX_SESSION_ID='session', CODEX_WINDOWS_REGISTERED_CORE='1',
                   CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY='desktop', CODEX_APP_TOOLS_PIPE_PATH='ipc',
                   CODEX_APP_RUNTIME_CLI_PATH='app-runtime')
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(app_server_environment(), {k:env[k] for k in ('CODEX_HOME','PATH','CODEX_PERMISSION_PROFILE')})
            self.assertEqual(dict(os.environ), env)

    def test_review_can_be_followed_up_without_persistent_instructions(self):
        api = Codex(Path.cwd())
        thread = dict(id='tid', cwd=str(api.cwd), projectId='project', ephemeral=False, status={'type':'idle'})
        response = dict(thread=thread, cwd=thread['cwd'], sandbox={'type':'readOnly', 'networkAccess':False})
        api.call = Mock(return_value=response)
        api.create('review', project_id='project', read_only=True)
        api.resume_review('tid')
        api.resume_execution('tid')
        calls = [call.args for call in api.call.call_args_list if call.args[0] != 'thread/name/set']
        self.assertEqual([req['sandbox'] for _,req in calls], ['read-only','read-only','workspace-write'])
        for _, req in calls:
            self.assertNotIn('developerInstructions', req)
            self.assertNotIn('baseInstructions', req)
        for change in (dict(id='another'), dict(cwd=str(api.cwd.parent)), dict(status={'type':'active'})):
            api.call.return_value = dict(response, thread=thread | change)
            self.assertRaises(RuntimeError, api.resume_execution, 'tid')
        api.call.return_value = dict(response, sandbox={'type':'workspaceWrite'})
        self.assertRaises(RuntimeError, api.resume_review, 'tid')

    def test_project_resolution_uses_exact_path_and_all_pages(self):
        api = Codex(Path.cwd())
        def project(name, path):
            return {'id': name, 'roots': [{'path': str(path)}]}
        root = Path.cwd()
        child = project('child', root / 'desktop')
        want = project('root', root)
        sibling = project('same-name', root.parent / 'elsewhere' / root.name)
        api.call = Mock(side_effect=[{'data': [child, sibling], 'nextCursor': 'next'},
                                     {'data': [want], 'nextCursor': None}])
        self.assertEqual(api.project_for(root), 'root')
        for projects in ([child, sibling], [want, project('ambiguous', root)]):
            api.call = Mock(return_value={'data': projects, 'nextCursor': None})
            self.assertRaises(RuntimeError, api.project_for, root)

    def test_finish_can_arrive_early_with_other_unrelated_packets(self):
        api = Codex(Path.cwd())
        api.send = Mock()
        def event(thread, turn, status):
            return json.dumps({'method': 'turn/completed', 'params': {
                'threadId': thread, 'turn': {'id': turn, 'status': status}}})
        api.events.put(event('other', 't', 'failed'))
        api.events.put(json.dumps({'method': 'requestApproval', 'id': 'ignored', 'params': {}}))
        api.events.put(event('wanted', 't', 'completed'))
        api.events.put(json.dumps({'id': 'test-id', 'result': {'turn': {'id': 't'}}}))
        with patch('bridge_codex.uuid.uuid4', return_value=Mock(hex='test-id')):
            self.assertEqual(api.run('wanted', 'offline'), 'completed')
        self.assertEqual(api.send.call_args_list[0].args[0]['method'], 'turn/start')
        self.assertIn('error', api.send.call_args_list[1].args[0])

    def test_closed_connection_stops(self):
        api = Codex(Path.cwd())
        api.events.put(None)
        self.assertRaises(RuntimeError, api.receive, 1)

    def test_read_write_read_turn_policy_does_not_depend_on_resume_defaults(self):
        api = Codex(Path.cwd())
        api.call = Mock(return_value={'turn': {'id': 'turn-id'}})
        for action, wanted in ((api.review, 'readOnly'), (api.run, 'workspaceWrite'), (api.review, 'readOnly')):
            api.finished[('test-thread', 'turn-id')] = 'completed'
            action('test-thread', '只测试协议')
            method, request = api.call.call_args.args
            self.assertEqual(method, 'turn/start')
            self.assertEqual(request['approvalPolicy'], 'never')
            policy = request['sandboxPolicy']
            self.assertEqual(policy['type'], wanted)
            self.assertFalse(policy['networkAccess'])
            self.assertEqual(request['input'][0]['text'], '只测试协议')
            self.assertEqual(request['cwd'], str(api.cwd.resolve()))
            self.assertNotIn('developerInstructions', request)
            self.assertEqual(policy.get('writableRoots', []), [str(api.cwd.resolve())] if wanted == 'workspaceWrite' else [])


@unittest.skipUnless(os.getenv('BRIDGE_TEST_CODEX_LOCAL') == '1', 'Use a temporary real local Codex home on request')
class CodexHandshake(unittest.TestCase):
    def test_persistent_local_thread_no_turn(self):
        home = TemporaryDirectory(prefix='bridge-codex-local-')
        self.addCleanup(cleanup, home)
        root = Path(home.name)
        self.enterContext(patch.dict(os.environ, native_env(root, 1), clear=True))
        sample_dir = root / 'sample'
        sample_dir.mkdir()
        project_root = root / 'project'
        project_root.mkdir()
        with Codex(sample_dir) as client:
            client.call('project/create', {'name': '隔离项目', 'idempotencyKey': 'bridge-test-project',
                                           'roots': [{'path': str(project_root)}]})
            project_id = client.project_for(project_root)
            tid = client.create('隔离检查', project_id=project_id)
            client.link(tid, sample_dir)
            client.link(tid, sample_dir)
        with Codex(sample_dir) as client:
            info = client.read(tid)
            self.assertEqual(info['name'], '隔离检查')
            self.assertEqual(info['projectId'], project_id)
            self.assertEqual(Path(info['cwd']).resolve(), sample_dir.resolve())
            self.assertFalse(info['preview'])
            links = client.call('thread/attachment/list', {'threadId': tid})['data']
            self.assertEqual(len(links), 1)
            self.assertEqual(links[0]['payload']['path'], str(sample_dir.resolve()))
            response = client.call('thread/resume', {'threadId': tid, 'cwd': str(sample_dir),
                                                      'sandbox': 'workspace-write', 'approvalPolicy': 'never'})
            self.assertEqual(response['thread']['id'], tid)


if __name__ == '__main__':
    unittest.main()
