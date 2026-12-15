# SPDX-License-Identifier: AGPL-3.0-only
"""Offline tests for the publication gate, monitor and local receipts."""
from concurrent.futures import Future
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import feishu_dispatch as worker
from test_task_sessions import item


def event(version, *changes, at=1704067800):
    return {'rev': version, 'create_time': at,
            'field_changes': [{'field_name': name} for name in changes]}


class GateTests(unittest.TestCase):
    def setUp(self):
        self.task = replace(item(), digest='aaa')
        self.cfg = {'publisher': self.task.publisher, 'since': 1704067200,
                    'targets': {'测试': ('Base', 'tblA')}}

    def test_only_system_editor_is_trusted(self):
        read = Mock()
        for actor, proper in (('ou_other', False), ('ou_test', True)):
            read.return_value = {'record': {'record_id': self.task.id, 'last_modified_by': {'id': actor}}}
            self.assertEqual(worker.verified_editor(self.cfg, self.task, read), proper)

    def test_revision_excludes_progress_embedded_fields_and_legacy(self):
        events = [event(8, 'Codex 执行状态', 'Codex 会话'), event(7, '图片'), event(6, '备注'),
                  event(5, '发布时间', '发布人', at=1704067800000), event(4, '发布状态')]
        read = Mock(side_effect=[{'items': events[:3], 'has_more': True, 'next_max_version': 6},
                                 {'items': events[3:]}])
        self.assertEqual(worker.revision(self.cfg, self.task, read), (5, 7))
        self.assertIn('--max-version', read.call_args.args)
        for history in ([event(1, '发布时间', at=100)],
                        [event(2, '发布人'), event(1, '发布时间')],
                        [event(3, '发布状态'), event(2, '发布时间')], []):
            self.assertIsNone(worker.revision(self.cfg, self.task, Mock(return_value={'items': history})))

    def test_stability_and_edits_restart_the_countdown(self):
        t = self.task
        state = {}
        def ready(task, rev, now):
            return bool(worker.observe(state, task, rev, now)[1])
        self.assertFalse(ready(t, (3, 0), 0))
        self.assertFalse(ready(t, (3, 0), 59.99))
        edited = replace(t, title='update', digest='bbb')
        self.assertFalse(ready(edited, (3, 4), 60))
        self.assertFalse(ready(edited, (3, 4), 119))
        self.assertTrue(ready(replace(edited, progress='changed'), (3, 4), 120))
        self.assertFalse(ready(edited, (3, 8), 121))
        self.assertFalse(ready(edited, None, 182))
        self.assertFalse(ready(edited, (3, 8), 183))

    def test_gated_republish_after_start(self):
        state = dict(sent=4, digest='aaa', result='done')
        self.assertEqual(worker.observe(state, self.task, (5, 0), 100), ('done', None))
        updated = replace(self.task, digest='bbb')
        for rev in ((4, 5), (6, 7)):
            self.assertIn('重新发布', worker.observe(state, updated, rev, 500)[0])
        self.assertIsNone(worker.observe(state, updated, (9, 0), 600)[1])
        self.assertIsNotNone(worker.observe(state, updated, (9, 0), 660)[1])

    def test_restricted_write_and_duplicate_suppression(self):
        with patch.object(worker, 'lark') as call:
            worker.update(self.cfg, self.task, '工作中', str(uuid4()))
            import json
            self.assertEqual(set(json.loads(call.call_args.args[-1])), {'Codex 执行状态', 'Codex 会话'})
            self.assertIn(self.task.id, call.call_args.args)
            worker.update(self.cfg, replace(self.task, progress='工作中'), '工作中')
            self.assertEqual(call.call_count, 1)

    def test_blank_scope_needs_only_published_title_for_review(self):
        missing = replace(self.task, route='', status='', review='', immediate=False)
        self.assertFalse(worker.block_reason(missing))
        state = {}
        self.assertIsNone(worker.observe(state, missing, (4, 0), 1000)[1])
        self.assertIsNotNone(worker.observe(state, missing, (4, 0), 1060)[1])
        self.assertIn('重新发布', worker.observe(state, missing, (4, 5), 1061)[0])
        for change in (dict(immediate=True), dict(route='未知'), dict(review='已有责任人'),
                       dict(release='草稿'), dict(title='')):
            self.assertTrue(worker.block_reason(replace(missing, **change)))

    def test_onsite_dependent_or_old_replies_do_not_start(self):
        for task in (replace(self.task, title='更新现场'), replace(self.task, notes='{"依赖":"另一个任务"}'),
                     replace(self.task, notes='{"研发回复":"处理过"}'), replace(self.task, review='暂停'),
                     replace(self.task, route='提交验收')):
            self.assertTrue(worker.block_reason(replace(task, immediate=True)))

    def test_added_immediate_instruction_cannot_use_old_publication(self):
        state = {}
        task = replace(self.task, immediate=True, digest='new')
        for now in (10, 80):
            message, candidate = worker.observe(state, task, (6, 7), now)
            self.assertIn('重新发布', message)
            self.assertIsNone(candidate)
        self.assertIsNone(worker.observe(state, task, (9, 0), 81)[1])
        self.assertIsNotNone(worker.observe(state, task, (9, 0), 141)[1])
        self.assertFalse(worker.block_reason(replace(task, route='提交验收', immediate=False)))


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(worker, 'HOME', self.tmp))
        self.enterContext(patch.object(worker, 'STOP', self.tmp / 'stop'))
        self.enterContext(patch('subprocess.Popen', side_effect=AssertionError('Offline only')))
        self.edits = self.enterContext(patch.object(worker, 'update'))
        self.history = self.enterContext(patch.object(worker, 'revision', return_value=(7, 0)))
        self.editor = self.enterContext(patch.object(worker, 'verified_editor', return_value=True))
        self.pool = Mock()
        self.pool.submit.side_effect = lambda *a: Future()
        self.cfg = {'publisher': 'ou_test'}
        self.service = worker.Monitor(self.cfg, {}, self.pool)
        self.task = replace(item(), digest='123')
        self.key = '测试/' + self.task.id
        self.route = self.service.route

    def test_invalid_draft_and_other_people_never_submit(self):
        for change in (dict(release='草稿'), dict(stamp=''), dict(publisher='ou_someone'),
                       dict(release='已撤回'), dict(release='暂停')):
            for now in (0, 60):
                self.route(replace(self.task, **change), now)
        self.pool.submit.assert_not_called()
        self.edits.assert_not_called()
        self.history.assert_not_called()

    def test_forged_editor_cannot_be_confirmed_by_our_own_write(self):
        self.editor.return_value = False
        self.route(self.task, 1)
        self.editor.return_value = True
        self.route(self.task, 62)
        self.route(self.task, 124)
        self.pool.submit.assert_not_called()
        verified = replace(self.task, progress='确认发布')
        self.route(verified, 185)
        self.route(verified, 245)
        self.pool.submit.assert_called_once()

    def test_withdrawal_resets_ready_and_active_deduplicates(self):
        self.route(self.task, 0)
        self.route(replace(self.task, release='暂停'), 59)
        self.route(self.task, 60)
        self.pool.submit.assert_not_called()
        self.route(self.task, 120)
        self.route(self.task, 180)
        self.pool.submit.assert_called_once()
        self.service.jobs[self.key][0].set_result(
            dict(sent=7, digest='123', result='done', thread=str(uuid4())))
        self.service.finish()
        self.route(self.task, 240)
        self.route(self.task, 300)
        self.pool.submit.assert_called_once()

    def test_concurrency_and_separate_acceptance(self):
        tasks = [replace(item(i), digest=str(i)) for i in range(11)]
        checks = [replace(item(i, '提交验收'), notes='{"研发回复":"版本 1.24"}', digest=str(i)) for i in (12, 13)]
        for now in (0, 60):
            for t in tasks + checks:
                self.route(t, now)
        self.assertEqual(len(self.service.jobs), 11)
        self.assertEqual(sum(v[1] for v in self.service.jobs.values()), 1)

    def test_crash_after_claim_stays_claimed(self):
        version = worker.token(self.task, (7, 0))
        receipts = self.tmp / 'receipts'
        receipts.mkdir()
        worker.save(receipts / (version + '.json'), dict(sent=7, digest='123', result='unknown', thread=str(uuid4())))
        worker.save(self.service.book, {self.key: dict(pending=version, observed=version, first=0)})
        restarted = worker.Monitor(self.cfg, {}, self.pool)
        restarted.route(self.task, 600)
        restarted.route(self.task, 800)
        self.pool.submit.assert_not_called()

    def test_hold_requires_resolution(self):
        self.route(self.task, 0)
        self.route(self.task, 61)
        self.service.jobs[self.key][0].set_exception(worker.Hold('请核对原会话'))
        self.service.finish()
        for now in (125, 189):
            self.route(self.task, now)
        self.pool.submit.assert_called_once()


if __name__ == '__main__':
    unittest.main()
