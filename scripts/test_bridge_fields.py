# SPDX-License-Identifier: AGPL-3.0-only
"""Read-only field compatibility and revalidation before simulated business writes."""
from contextlib import redirect_stdout
from io import StringIO
import json
import sys
from unittest.mock import patch
from uuid import uuid4

import feishu_dispatch as scanner
import feishu_tasks as tasks
from test_bridge_simulation import SimulatedSource


class FieldCheck(SimulatedSource):
    def setUp(self):
        super().setUp()
        self.profile['autoFill'] = {'研发': {'验收标准': '可核验结果',
                                           '所属模块': {'prompt': '选择模块', 'choices': ['订单', '客户']}}}
        self.schemas['研发'] = self.schema('研发')
        self.ask = self.enterContext(patch('bridge_mapping_ai._ask',
                                           return_value={'验收标准': '月份一致', '所属模块': '订单'}))
        self.execute = self.enterContext(patch.object(
            scanner, 'execute', side_effect=lambda cfg, repos, task, version, pub, prev:
            dict(sent=pub, thread=str(uuid4()), digest=task.digest, result='只读评审')))
        self.restart()

    def inspect(self, fail=False):
        output = StringIO()
        with patch.object(tasks, 'resolve_targets', return_value=self.cfg['targets']), \
                patch.object(tasks, 'lark', side_effect=self.api) as api, \
                patch.object(tasks, 'fetch', side_effect=AssertionError('record read')), \
                patch.object(sys, 'argv', ['feishu_tasks', '--check-fields', '--json']), redirect_stdout(output):
            if fail:
                with self.assertRaises(SystemExit) as raised:
                    tasks.main()
                self.assertEqual(raised.exception.code, 1)
            else:
                tasks.main()
        self.assertEqual([c.args[:2] for c in api.call_args_list], [('base', '+field-list')] * 2)
        self.ask.assert_not_called()
        self.assertFalse(self.writes)
        self.assertNotIn('tblDevelopment', output.getvalue())
        self.assertNotIn('private', output.getvalue())
        return json.loads(output.getvalue())

    def test_read_only_field_check_without_content(self):
        self.publish('recPrivate', 'private')
        self.schemas['研发'].append(dict(name='private', type='user'))
        col = next(c for c in self.schemas['研发'] if c['name'] == '所属模块')
        col['options'].append(dict(name='第三选项'))
        result = self.inspect()
        self.assertTrue(all(r['ok'] for r in result.values()))
        self.assertEqual(result['研发']['autoFill'], {'验收标准': 'text', '所属模块': 'select'})
        self.assertEqual(result['测试']['autoFill'], {})

    def test_missing_fields_and_wrong_types_reject_before_request(self):
        self.publish('recSample', '在表格导出数据')
        fields = self.schema('研发')
        for alteration in [None, dict(type='text'), dict(type='select', multiple=True),
                           dict(type='select', multiple=False, options=[dict(name='客户')]),
                           dict(type='select', multiple=False, options=None), dict(type='link')]:
            with self.subTest(alteration=alteration):
                self.schemas['研发'] = [c if c['name'] != '所属模块' else c | alteration
                                     for c in fields if c['name'] != '所属模块' or alteration is not None]
                report = self.inspect(fail=True)
                self.assertFalse(report['研发']['ok'])
                self.assertTrue(report['测试']['ok'])
                self.assertIn('所属模块', str(report['研发']['problems']))
                with self.assertRaisesRegex(ValueError, '所属模块'):
                    self.scan()
        self.assertFalse(self.writes)
        self.ask.assert_not_called()

    def test_change_to_formula_during_generation_stops_before_write(self):
        self.publish('recSample', '在表格导出数据')
        self.scan()

        def change(*_):
            next(f for f in self.schemas['研发'] if f['name'] == '验收标准')['type'] = 'formula'
            return self.ask.return_value
        self.ask.side_effect = change
        with self.assertLogs(scanner.LOG, 'ERROR'):
            self.scan(errors=1)
        self.assertFalse(any(cmd == '+record-batch-update' for _, cmd, _ in self.writes))
        self.assertFalse((self.home / 'autofill').exists())
        self.execute.assert_not_called()

    def test_incomplete_schema_and_duplicate_names_are_never_trusted(self):
        fields = self.schema('研发')
        for data in (dict(fields=fields, total=len(fields)+1),
                     dict(fields=fields+[fields[0]]), dict(fields=[None]), {}):
            with self.subTest(shape=list(data)):
                with self.assertRaises(ValueError):
                    tasks.field_report(lambda *args: data, '研发', *self.cfg['targets']['研发'])

    def test_type_can_also_be_single_select_when_declared_that_way(self):
        self.profile['autoFill']['测试'] = {'类型': {'prompt': '分类', 'choices': ['显示', '交互']}}
        self.schemas['测试'] = self.schema('测试')
        self.restart()
        self.assertEqual(self.inspect()['测试']['autoFill'], {'类型': 'select'})
        self.publish('recPick', '列表文字重叠', source='测试')
        self.ask.return_value = {'类型': '显示'}
        for _ in range(4):
            self.scan()
        self.assertEqual(self.rows['recPick'][1]['类型'], ['显示'])
        self.execute.assert_called_once()

    def test_text_issue_type_and_existing_content(self):
        self.profile['autoFill']['测试'] = {'类型': '简要分类'}
        self.schemas['测试'] = self.schema('测试')
        self.restart()
        self.assertEqual(self.inspect()['测试']['autoFill'], {'类型': 'text'})
        self.publish('recText', '导出未按条件过滤', source='测试')
        self.publish('recExisting', '结果包含上月数据', source='测试', 类型='客户反馈')
        self.ask.return_value = {'类型': '筛选'}
        for _ in range(5):
            self.scan()
        self.ask.assert_called_once()
        self.assertEqual([v for _, c, v in self.writes if c == '+record-batch-update'], [{'类型': '筛选'}])
        self.assertEqual(self.rows['recExisting'][1]['类型'], '客户反馈')
        self.assertEqual(self.execute.call_count, 2)

    def test_select_list_write_with_string_history(self):
        self.publish('recList', '按月导出订单')
        self.scan()
        self.scan()
        self.assertEqual(self.rows['recList'][1]['所属模块'], ['订单'])
        for field in self.history['recList'][0]['field_changes']:
            field['before'] = ''
            if field['field_name'] == '所属模块':
                field['after'] = '订单'
        self.restart()
        for _ in range(3):
            self.scan()
        self.execute.assert_called_once()
        self.ask.assert_called_once()

    def test_unconfigured_tables_do_not_require_field_list_scope(self):
        self.profile.pop('autoFill')

        def read(*args):
            self.assertNotIn('+field-list', args)
            return self.api(*args)
        self.assertEqual(tasks.fetch(read=read, targets=self.cfg['targets']), [])
