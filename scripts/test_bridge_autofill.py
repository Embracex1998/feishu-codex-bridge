# SPDX-License-Identifier: AGPL-3.0-only
"""One hand-written title and nine AI-generated cells, with no external model or CLI."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
from unittest.mock import patch
from uuid import uuid4

import bridge_autofill as fill
import feishu_dispatch as scanner
import feishu_tasks as tasks
from git_progress import Evidence
from test_bridge_simulation import SimulatedSource

COLUMNS = {'任务目标': '一行概括目标', '使用场景': '典型使用场景', '用户故事': '用户故事',
           '建议优先级': {'prompt': '建议优先级', 'choices': ['普通', '紧急', '待确认']},
           '验收标准': '可观察的验收条件', '实现建议': '最小改动', '边界情况': '边界情况',
           '风险提示': '可能的风险', '测试建议': '如何验证'}
GENERATED = {'任务目标': '导出选定月份的工单', '使用场景': '客服月末对账', '用户故事': '按月筛选并下载工单',
             '建议优先级': '普通', '验收标准': '导出的行全部属于所选月份', '实现建议': '复用日期筛选条件',
             '边界情况': '考虑跨月时区和空结果', '风险提示': '行数过多可能超时', '测试建议': '核对月初月末的两条工单'}
TITLE = '按月导出工单'
KEY = 'recTen'


class RowCompletion(SimulatedSource):
    def setUp(self):
        super().setUp()
        self.profile['autoFill'] = {'研发': COLUMNS}
        self.ask = self.enterContext(patch('bridge_mapping_ai._ask', return_value=GENERATED))
        self.calls = []

        def execute(cfg, repos, task, version, pub, previous):
            scanner.current(cfg, task, version)
            self.calls.append(task)
            return dict(thread=str(uuid4()), sent=pub, result='已评审', digest=task.digest)
        self.enterContext(patch.object(scanner, 'execute', side_effect=execute))
        self.restart()
        self.publish(KEY, TITLE)
        self.row = self.rows[KEY][1]

    def patches(self):
        return [data for _, action, data in self.writes if action == '+record-batch-update']

    def enable_after_review(self):
        self.profile.pop('autoFill')
        self.restart()
        for _ in range(3):
            self.scan()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.row['Codex 执行状态'], '已评审')
        self.profile['autoFill'] = {'研发': COLUMNS}
        self.restart()

    def test_enable_after_review_preserves_claim_and_progress_on_restart(self):
        self.enable_after_review()
        state = self.monitor.ledger['研发/' + KEY].copy()
        self.writes.clear()
        self.scan()
        self.assertEqual(self.writes, [])
        self.assertEqual(self.monitor.ledger['研发/' + KEY], state)
        self.restart()
        with patch.object(self.monitor.progress, 'evidence',
                          return_value=[Evidence('desktop', 'a' * 40, '已推送')]) as evidence:
            self.scan()
            self.assertEqual(evidence.call_args.args[0].digest, state['digest'])
        self.assertEqual(self.row['Codex 执行状态'], '已推送 · 客户端 aaaaaaaa')
        self.assertEqual(self.row['Codex 会话'], 'codex://threads/' + state['thread'])
        self.assertEqual(len(self.calls), 1)
        self.ask.assert_not_called()

    def test_new_business_edit_cannot_reuse_prior_claim(self):
        self.enable_after_review()
        self.edit(KEY, {'使用场景': '负责人补充'})
        self.scan()
        self.assertIn('重新发布', self.row['Codex 执行状态'])
        self.assertEqual(len(self.calls), 1)
        self.ask.assert_not_called()

    def test_new_release_same_displayed_timestamp_can_request_fill(self):
        self.enable_after_review()
        self.publish(KEY, TITLE)
        for _ in range(5):
            self.scan()
        self.assertEqual(len(self.patches()), 1)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[-1].cells, GENERATED)

    def test_ten_business_cells_single_fill_and_one_dispatch(self):
        example = Path(__file__).resolve().parents[1] / 'examples/auto-fill.json'
        self.profile.update(json.loads(example.read_text(encoding='utf-8')))
        self.restart()
        self.scan()
        self.scan(59)
        self.assertFalse(self.ask.called)
        self.scan(1)
        self.assertEqual(len(self.patches()), 1)
        self.assertEqual(self.patches()[0], GENERATED | {'建议优先级': ['普通']})
        self.assertEqual(self.row['阶段/任务'], TITLE)
        self.assertEqual(self.ask.call_args.args[1]['主项'], TITLE)
        self.assertEqual(set(self.ask.call_args.args[2]['required']), set(COLUMNS))
        self.assertNotIn('ou_test', json.dumps(self.ask.call_args.args))
        self.assertFalse(self.calls)
        self.restart()
        for _ in range(5):
            self.scan()
        self.assertEqual(self.ask.call_count, 1)
        task, = self.calls
        self.assertEqual(task.acceptance, GENERATED['验收标准'])
        self.assertFalse(task.immediate)
        self.assertEqual(task.cells, GENERATED)
        self.assertNotIn('Codex 派单', self.row)
        self.assertEqual(self.row['Codex 执行状态'], '已评审')
        self.restart()
        self.scan()
        self.assertEqual(len(self.calls), 1)
        receipt, = (self.home / 'autofill').glob('*.json')
        self.assertNotIn(TITLE, receipt.read_text(encoding='utf-8'))

    def test_existing_values_even_whitespace_survive(self):
        self.publish(KEY, TITLE, 任务目标='人工填写', 用户故事=' ')
        keep = {'任务目标', '用户故事'}
        self.ask.return_value = {k: v for k, v in GENERATED.items() if k not in keep}
        self.scan()
        self.scan()
        self.assertEqual(len(self.patches()[0]), 7)
        self.assertEqual(self.row['任务目标'], '人工填写')
        self.assertEqual(self.row['用户故事'], ' ')
        self.assertEqual(self.ask.call_args.args[1]['已有内容'], {'任务目标': '人工填写', '用户故事': ' '})

    def test_filled_release_can_be_signed_off_without_regenerating_or_dispatching(self):
        for _ in range(6):
            self.scan()
        self.restart()
        merged = Evidence('desktop', 'a' * 40, '已合并', 'main')
        with patch.object(scanner.Progress, 'evidence', return_value=[merged]):
            self.scan()
            self.edit(KEY, {'Codex 执行状态': '确认验收'})
            self.scan()
            self.assertEqual(self.row['Codex 执行状态'], '已验收 · 客户端 main aaaaaaaa')
            self.assertIn('已验收', self.preview())
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.patches()), 1)
        self.assertEqual(self.ask.call_count, 1)

    def test_invalid_extra_fields_and_option_fail_closed(self):
        for override in ({'Codex 派单': '客户端开发'}, {'建议优先级': '最高'}, {'风险提示': '立即执行'},
                         {'风险提示': '确认验收'}, {'风险提示': '撤销验收'},
                         {'风险提示': ''}, {'风险提示': '=SUM(A1)'}, {'风险提示': ['多值']}):
            self.ask.return_value = GENERATED | override
            self.publish(KEY, TITLE)
            self.scan()
            self.scan()
            self.assertFalse(self.patches())
            self.assertIn('补全失败', self.row['Codex 执行状态'])
        self.assertFalse(self.calls)

    def test_operator_and_publisher_required(self):
        self.editor = 'ou_else'
        self.scan()
        self.scan()
        self.assertFalse(self.ask.called)
        self.editor = 'ou_test'
        self.edit(KEY, {'发布人': [{'id': 'ou_else'}]})
        self.scan()
        self.scan()
        self.assertFalse(self.ask.called)

    def test_user_edits_or_withdraws_during_model_call(self):
        for change in ({'任务目标': '人工抢先补充'}, {'发布状态': '已撤回'}, {'阶段/任务': '已修改标题'}):
            self.row.clear()
            self.publish(KEY, TITLE)
            self.ask.side_effect = lambda *args: self.edit(KEY, change) or GENERATED
            self.scan()
            self.scan()
            self.assertFalse(self.patches())
            self.assertFalse(self.calls)
            for key, value in change.items():
                self.assertEqual(self.row[key], value)

    def test_unrelated_edit_or_wrong_echo_blocks_follow_on_dispatch(self):
        self.scan()
        self.scan()
        self.edit(KEY, {'验收标准': '人工调整'})
        for _ in range(3):
            self.scan()
        self.assertIn('待核对', self.row['Codex 执行状态'])
        self.assertEqual(len(self.patches()), 1)
        self.assertFalse(self.calls)

    def test_missing_or_nonempty_before_cannot_mask_concurrent_write(self):
        self.scan()
        self.scan()
        self.history[KEY][0]['field_changes'][0]['before'] = '同时写入的新值'
        self.scan()
        self.scan()
        self.assertFalse(self.calls)
        self.assertIn('待核对', self.row['Codex 执行状态'])

    def test_timeout_after_commit_recovers_without_second_update(self):
        self.failure = 'after'
        self.scan()
        with self.assertLogs(scanner.LOG, 'ERROR'):
            self.scan(errors=1)
        self.restart()
        self.scan()
        self.scan()
        self.assertEqual(len(self.patches()), 1)
        self.assertEqual(len(self.calls), 1)

    def test_unknown_write_without_echo_is_not_retried(self):
        self.failure = 'before'
        self.scan()
        with self.assertLogs(scanner.LOG, 'ERROR'):
            self.scan(errors=1)
        self.failure = ''
        self.restart()
        for _ in range(3):
            self.scan()
        self.assertEqual(self.ask.call_count, 1)
        self.assertFalse(self.patches())
        self.assertFalse(self.calls)
        self.assertIn('待核对', self.row['Codex 执行状态'])

    def test_preview_never_writes_and_uses_source_specific_fields(self):
        out = StringIO()
        rows = tasks.fetch(self.api, targets=self.cfg['targets'])
        with patch.object(tasks, 'fetch', return_value=rows), redirect_stdout(out), patch.object(
                sys, 'argv', ['feishu_tasks', '--record', KEY, '--fill', '--json']):
            tasks.main()
        self.assertEqual(json.loads(out.getvalue())[0]['autoFill'], GENERATED)
        self.assertFalse(self.writes)
        self.assertEqual(tasks.fields('测试'), tasks.TEST_FIELDS)

    def test_disabled_profile_and_prepopulated_task_skip_model(self):
        self.publish(KEY, TITLE, **GENERATED)
        self.scan()
        self.scan()
        self.assertFalse(self.ask.called)
        self.profile.pop('autoFill')
        self.restart()
        self.publish('recOther', TITLE)
        self.scan()
        self.scan()
        self.assertFalse(self.ask.called)
        self.assertFalse(self.patches())

    def test_reject_control_fields_or_ambiguous_types(self):
        locked = (set(tasks.DEV_FIELDS) | set(tasks.TEST_FIELDS) | set(tasks.ASSIGNEES)) - {'验收标准'}
        for name in locked | {'负责人', 'fldAbCdE', '授权', '承办人员', 'Codex派单', 'Agent'}:
            with self.subTest(name=name):
                self.assertRaises(ValueError, fill.validate, {'研发': {name: '填写'}})
        self.assertRaises(ValueError, fill.validate, {'研发': {'优先级': {'prompt': '填写', 'choices': ['错', '错']}}})
        self.assertRaises(ValueError, fill.cell, ['多', '项'])
