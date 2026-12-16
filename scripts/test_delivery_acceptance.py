# SPDX-License-Identifier: AGPL-3.0-only
"""Sign-off belongs to one delivered revision, never to an agent or a display string."""
from dataclasses import replace
from unittest.mock import patch
from uuid import uuid4

import feishu_dispatch as scanner
import feishu_tasks as tasks
from git_progress import Evidence, Progress
from test_bridge_simulation import SimulatedSource

STATUS = 'Codex 执行状态'
KEY = 'recDelivered'
MERGED = Evidence('desktop', 'a' * 40, '已合并', 'main')
DISPLAY = '已合并 · 客户端 main aaaaaaaa'
ACCEPTED = '已验收 · 客户端 main aaaaaaaa'


class DeliveryAcceptance(SimulatedSource):
    def setUp(self):
        super().setUp()
        self.profile['gitProgress'] = {'branches': {'desktop': ['main'], 'server': ['main']}}
        self.evidence = self.enterContext(patch.object(Progress, 'evidence', return_value=[MERGED]))
        self.execute = self.enterContext(patch.object(scanner, 'execute', side_effect=AssertionError('No dispatch')))
        self.restart()

    def tearDown(self):
        self.execute.assert_not_called()
        self.assertTrue(all(set(data) <= {STATUS, 'Codex 会话'} for _, _, data in self.writes))

    def claim(self, route='客户端开发', source='研发'):
        self.publish(KEY, '导出列表', source, **{tasks.ASSIGN: [route]})
        task, = tasks.fetch(self.api, targets=self.cfg['targets'])
        self.key = source + '/' + KEY
        self.row = self.rows[KEY][1]
        self.thread = str(uuid4())
        result = '验收本轮结束 · 查看报告' if task.for_check else '本轮结束 · 请复核交付'
        self.receipt = dict(sent=10, digest=task.digest, thread=self.thread, result=result,
                            done_stamp=task.stamp, outcome='execute', mode='execute')
        self.monitor.ledger[self.key] = self.receipt.copy()
        self.scan()

    def command(self, value='确认验收', **other):
        self.edit(KEY, {STATUS: value, **other})
        self.scan()

    def test_confirm_restart_revoke_and_confirm_again_without_new_work(self):
        self.claim()
        self.assertEqual(self.row[STATUS], DISPLAY)
        self.command()
        self.assertEqual(self.row[STATUS], ACCEPTED)
        self.assertEqual(self.writes[-1][2], {STATUS: ACCEPTED})
        self.assertEqual(self.row['Codex 会话'], 'codex://threads/' + self.thread)
        count = len(self.writes)
        self.restart()
        self.scan()
        self.assertEqual(self.row[STATUS], ACCEPTED)
        self.assertEqual(len(self.writes), count)
        self.assertEqual({k: self.monitor.ledger[self.key][k] for k in self.receipt}, self.receipt)
        self.command('撤销验收')
        self.assertEqual(self.row[STATUS], DISPLAY)
        self.restart()
        self.scan()
        self.assertEqual(self.row[STATUS], DISPLAY)
        self.command()
        self.assertEqual(self.row[STATUS], ACCEPTED)

    def test_only_all_merged_components_can_be_confirmed(self):
        self.evidence.return_value = []
        self.claim('双端开发', '测试')
        for phase in ('本地已提交', '已提交，远端待核对', '已推送', '已推送，合并待核对',
                      '本地已合并，远端待核对', '已合并'):
            with self.subTest(phase=phase):
                self.evidence.return_value = [replace(MERGED, status=phase)]
                self.scan()
                self.command()
                self.assertNotIn('已验收', self.row[STATUS])
        self.assertTrue(self.row[STATUS].startswith('部分已合并'))
        server = Evidence('server', 'b' * 40, '已推送')
        self.evidence.return_value = [MERGED, server]
        self.scan()
        self.command()
        self.assertTrue(self.row[STATUS].startswith('部分已合并'))
        self.evidence.return_value = [MERGED, replace(server, status='已合并', target='main')]
        self.command()  # Not yet shown to the owner.
        self.assertTrue(self.row[STATUS].startswith('已合并'))
        self.command()
        self.assertEqual(self.row[STATUS], ACCEPTED + ' / 服务端 main bbbbbbbb')
        self.assertNotIn('验收状态', self.row)

    def test_owner_only_exact_single_event_and_server_before_value(self):
        self.claim()
        self.editor = 'ou_other'
        self.command()
        self.assertEqual(self.row[STATUS], DISPLAY)
        self.editor = 'ou_test'
        self.command(ACCEPTED)
        self.assertEqual(self.row[STATUS], DISPLAY)
        self.command('确认验收', **{'Codex 会话': self.row['Codex 会话']})
        self.assertEqual(self.row[STATUS], DISPLAY)
        self.edit(KEY, {STATUS: '伪造的进度'})
        self.command()
        self.assertEqual(self.row[STATUS], DISPLAY)
        self.command('确认验收 ')
        self.assertNotIn('已验收', self.row[STATUS])
        self.scan()
        self.command()
        self.assertEqual(self.row[STATUS], ACCEPTED)
        self.editor = 'ou_other'
        self.command('撤销验收')
        self.assertEqual(self.row[STATUS], ACCEPTED)

    def test_same_short_sha_or_target_suffix_cannot_reuse_confirmation(self):
        self.claim()
        self.command()
        self.assertEqual(self.row[STATUS], ACCEPTED)
        self.evidence.return_value = [replace(MERGED, sha='a' * 8 + 'b' * 32)]
        self.scan()
        self.assertEqual(self.row[STATUS], DISPLAY)
        self.evidence.return_value = [replace(MERGED, target='stable/1.0.0')]
        self.command()
        self.assertTrue(self.row[STATUS].startswith('已合并'))
        self.command()
        self.assertTrue(self.row[STATUS].startswith('已验收'))
        self.evidence.return_value = [replace(MERGED, target='release/1.0.0')]
        self.scan()
        self.assertTrue(self.row[STATUS].startswith('已合并'))

    def test_republication_even_with_identical_visible_time_invalidates(self):
        self.claim()
        self.command()
        self.assertEqual(self.row[STATUS], ACCEPTED)
        self.edit(KEY, {'发布时间': self.row['发布时间']})
        self.scan()
        self.assertNotIn('已验收', self.row[STATUS])
        self.restart()
        self.scan()
        self.assertNotIn('已合并', self.row[STATUS])
        self.assertNotIn(DISPLAY, self.preview())
        self.command()
        self.assertNotIn('已验收', self.row[STATUS])
        self.edit(KEY, {'发布状态': ['已撤回']})
        self.scan()
        self.assertIn('已撤回', self.row[STATUS])

    def test_restored_business_input_cannot_reactivate_an_old_confirmation(self):
        self.claim()
        self.command()
        self.assertEqual(self.row[STATUS], ACCEPTED)
        self.edit(KEY, {'阶段/任务': '导出图表'})
        self.edit(KEY, {'阶段/任务': '导出列表'})
        self.scan()
        self.assertNotIn('已验收', self.row[STATUS])
        self.scan()
        self.assertNotIn('已合并', self.row[STATUS])
        self.command()
        self.assertNotIn('已验收', self.row[STATUS])

    def test_report_alone_is_not_a_signoff(self):
        self.claim(tasks.ACCEPT)
        self.command()
        self.assertEqual(self.row[STATUS], self.receipt['result'])
        self.evidence.assert_not_called()

    def test_lagging_history_waits_for_the_exact_edit(self):
        self.claim()
        self.edit(KEY, {STATUS: '确认验收'})
        event = self.history[KEY].pop(0)
        self.scan()
        self.assertEqual(self.row[STATUS], '确认验收')
        self.history[KEY].insert(0, event)
        self.scan()
        self.assertEqual(self.row[STATUS], ACCEPTED)

    def test_followup_edit_cannot_lend_the_owners_identity_to_a_command(self):
        self.claim()
        self.edit(KEY, {STATUS: '确认验收'})
        self.edit(KEY, {'Codex 会话': self.row['Codex 会话']})
        self.scan()
        self.assertEqual(self.row[STATUS], DISPLAY)

    def test_profile_drift_cannot_confirm_against_a_retired_configuration(self):
        self.claim()
        scanner.save(self.profile_path, dict(self.profile, gitProgress={}))
        self.command()
        self.assertNotIn('已验收', self.row[STATUS])

    def test_failed_ledger_write_does_not_leave_an_in_memory_decision(self):
        self.claim()
        self.edit(KEY, {STATUS: '确认验收'})
        with (patch.object(scanner, 'save', side_effect=OSError('disk full')),
              self.assertLogs(scanner.LOG, 'ERROR'), self.assertRaises(OSError)):
            self.monitor.cycle()
        self.assertEqual(self.row[STATUS], '确认验收')
        self.editor = 'ou_other'
        self.scan()
        self.assertEqual(self.row[STATUS], DISPLAY)

    def test_preview_shows_the_saved_decision_without_consuming_a_command(self):
        self.claim()
        self.edit(KEY, {STATUS: '确认验收'})
        self.assertIn(DISPLAY, self.preview())
        self.scan()
        self.assertIn(ACCEPTED, self.preview())
        self.edit(KEY, {STATUS: '撤销验收'})
        self.assertIn(ACCEPTED, self.preview())
        self.scan()
        self.assertIn(DISPLAY, self.preview())
        self.command()
        self.edit(KEY, {'发布时间': self.row['发布时间']})
        self.assertNotIn('已验收', self.preview())

    def test_change_during_final_check_never_overwrites_a_new_decision(self):
        self.claim()
        self.edit(KEY, {STATUS: '确认验收'})
        original = scanner.fetch.side_effect

        def race(**kw):
            if len(kw['targets']) == 1:
                self.edit(KEY, {STATUS: '暂缓验收'})
            return original(**kw)
        scanner.fetch.side_effect = race
        self.scan()
        self.assertEqual(self.row[STATUS], '暂缓验收')
        self.scan()
        self.assertEqual(self.row[STATUS], DISPLAY)

    def test_confirmation_survives_write_timeout_and_git_outage(self):
        self.claim()
        self.edit(KEY, {STATUS: '确认验收'})
        with patch.object(scanner, 'update', side_effect=TimeoutError()), self.assertLogs(scanner.LOG, 'ERROR'):
            self.scan(errors=1)
        self.restart()
        self.editor = 'ou_other'  # Returning the saved receipt must not depend on a second sign-off.
        self.scan()
        self.assertEqual(self.row[STATUS], ACCEPTED)
        self.evidence.side_effect = RuntimeError('offline')
        with self.assertLogs(scanner.LOG, 'WARNING'):
            self.assertEqual(self.scan()['git_errors'], 1)
        self.evidence.side_effect = None
        self.scan()
        self.assertEqual(self.row[STATUS], ACCEPTED)
        self.evidence.return_value = []
        self.scan()
        self.assertEqual(self.row[STATUS], self.receipt['result'])
        self.evidence.return_value = [MERGED]
        self.scan()
        self.assertEqual(self.row[STATUS], DISPLAY)
