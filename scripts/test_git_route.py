# SPDX-License-Identifier: AGPL-3.0-only
"""Offline checks for reporting Git progress without changing dispatch receipts."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import feishu_dispatch as worker
from git_progress import Delivery
from test_task_sessions import item


class GitProgressRouteTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(worker, 'HOME', root))
        self.enterContext(patch.object(worker, 'STOP', root / 'stop'))
        self.enterContext(patch.object(worker.sessions, 'ROOT', root / 'worktrees'))
        self.enterContext(patch('subprocess.Popen', side_effect=AssertionError('Offline only')))
        self.enterContext(patch.object(worker, 'lark', side_effect=AssertionError('No Feishu calls')))
        self.update = self.enterContext(patch.object(worker, 'update'))
        self.history = self.enterContext(patch.object(worker, 'revision', return_value=(7, 0)))
        self.enterContext(patch.object(worker, 'verified_editor', return_value=True))
        self.task = replace(item(), digest='a' * 64, route='')
        self.key = self.task.source + '/' + self.task.id
        self.cfg = dict(publisher=self.task.publisher, targets={})
        self.pool = Mock()
        self.receipt = dict(sent=7, digest=self.task.digest, thread=str(uuid4()),
                            mode='review', result='评审结束 · 等待负责人决定')
        self.version = worker.token(self.task, (7, 0))
        (root / 'receipts').mkdir()
        worker.save(root / 'receipts' / (self.version + '.json'), self.receipt)
        self.original = dict(self.receipt, done_stamp=self.task.stamp)
        worker.save(root / 'ledger.json', {self.key: self.original})
        self.monitor = worker.Monitor(self.cfg, {}, self.pool)
        self.progress = self.enterContext(patch.object(self.monitor, 'progress', spec=['delivery', 'reset']))
        self.message = '客户端 · 已提交 abc1234'
        self.progress.delivery.return_value = Delivery(self.message)

    def tearDown(self):
        self.pool.submit.assert_not_called()
        self.assertEqual(worker.get_receipt(self.version), self.receipt)

    def test_completed_review_may_have_followup_commits(self):
        self.monitor.route(self.task, 60)
        self.progress.delivery.assert_called_once_with(self.task, self.original)
        self.update.assert_called_once_with(self.cfg, self.task, self.message, self.original['thread'])
        self.history.assert_not_called()
        self.assertEqual(self.monitor.ledger[self.key], self.original)

    def test_handoff_keeps_current_development_thread_and_old_review_receipt(self):
        active = dict(self.original, mode='desktop-handoff', review_thread=self.original['thread'],
                      thread=str(uuid4()), result='已转开发')
        self.monitor.ledger[self.key] = active.copy()
        self.monitor.route(self.task, 60)
        self.progress.delivery.assert_called_once_with(self.task, active)
        self.update.assert_called_once_with(self.cfg, self.task, self.message, active['thread'])
        self.assertEqual(self.monitor.ledger[self.key], active)

    def test_no_git_evidence_keeps_dispatch_result(self):
        self.progress.delivery.return_value = Delivery('')
        self.monitor.route(self.task, 60)
        self.progress.delivery.assert_called_once_with(self.task, self.original)
        self.update.assert_called_once_with(self.cfg, self.task, self.original['result'], self.original['thread'])
        self.assertEqual(self.monitor.ledger[self.key], self.original)

    def test_tracking_error_preserves_previous_remote_status_and_local_receipt(self):
        task = replace(self.task, progress=self.message)
        self.progress.delivery.side_effect = RuntimeError('Tracking unavailable')
        with patch.object(worker, 'identity', return_value=task.publisher), \
                patch.object(worker, 'fetch', return_value=[task]), self.assertLogs(worker.LOG, 'WARNING'):
            self.assertEqual(self.monitor.cycle()['git_errors'], 1)
        self.progress.delivery.assert_called_once_with(task, self.original)
        self.update.assert_not_called()
        self.assertEqual(worker.load(self.monitor.book)[self.key], self.original)

    def test_unpublished_or_foreign_release_never_reports_commits(self):
        for change in (dict(release='草稿'), dict(release='已撤回'), dict(release='暂停'),
                       dict(stamp=''), dict(publisher='ou_other')):
            with self.subTest(change=change):
                self.monitor.route(replace(self.task, **change), 60)
                self.progress.delivery.assert_not_called()
                self.update.assert_not_called()

    def test_withdrawal_with_existing_status_uses_pause_notice_only(self):
        task = replace(self.task, release='已撤回', progress=self.message)
        self.monitor.route(task, 60)
        self.progress.delivery.assert_not_called()
        self.update.assert_called_once()
        self.assertIn('已撤回', self.update.call_args.args[2])
        self.assertNotIn(self.message, self.update.call_args.args[2])

    def test_changed_content_new_publication_or_missing_claim_does_not_use_old_commits(self):
        for task, state in ((replace(self.task, digest='b' * 64), self.original),
                            (replace(self.task, stamp='later'), self.original),
                            (self.task, dict(self.original, sent=0))):
            with self.subTest(stamp=task.stamp, digest=task.digest, sent=state['sent']):
                self.monitor.ledger[self.key] = state.copy()
                self.update.reset_mock()
                self.monitor.route(task, 60)
                self.progress.delivery.assert_not_called()
                self.assertTrue(all(call.args[2] != self.message for call in self.update.call_args_list))

    def test_running_job_keeps_its_in_progress_status(self):
        self.monitor.jobs[self.key] = (Mock(), False)
        self.monitor.ledger[self.key]['pending'] = self.version
        self.monitor.route(self.task, 60)
        self.progress.delivery.assert_not_called()
        self.update.assert_called_once()
        self.assertIn('评审中', self.update.call_args.args[2])

    def test_acceptance_uses_existing_result_instead_of_code_progress(self):
        task = replace(self.task, route='提交验收')
        self.assertTrue(task.for_check)
        self.monitor.route(task, 60)
        self.progress.delivery.assert_not_called()
        self.update.assert_called_once_with(self.cfg, task, self.original['result'], self.original['thread'])
