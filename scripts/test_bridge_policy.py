# SPDX-License-Identifier: AGPL-3.0-only
"""The model never picks a path, command, or permission."""
from dataclasses import replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import bridge_policy as policy
import bridge_sessions as sessions
import feishu_tasks
from test_task_sessions import item

RULE = {'autoExecute': True, 'targets': {'帮助页': {'route': '客户端开发', 'file': 'docs/help.md'}}}
POSITIVE = dict(action='simple', reason='单处文案可复核', **dict.fromkeys(policy.CRITERIA, True))
TITLE = '把帮助页的“导处”改为“导出”'


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.task = replace(item(), title=TITLE, route='')
        self.model = self.enterContext(patch('bridge_mapping_ai._ask', return_value=POSITIVE))

    def decide(self, task=None, **options):
        return policy.decide(task or self.task, RULE | options, feishu_tasks.ROUTES)

    def test_project_opt_in_does_not_change_publication(self):
        self.assertEqual(policy.decide(self.task, None, feishu_tasks.ROUTES).mode, 'review')
        self.model.assert_not_called()
        disabled = self.decide(autoExecute=False)
        self.assertEqual(disabled.mode, 'review')
        self.assertIn('未开启', disabled.reason)
        self.assertEqual(disabled.advice, POSITIVE['reason'])
        self.assertEqual(self.decide().mode, 'simple')
        self.assertFalse(self.task.immediate or self.task.route)
        self.assertNotIn('docs/help.md', str(self.model.call_args))
        self.assertEqual(self.decide(replace(self.task, immediate=True, route='服务端开发')).mode, 'execute')
        self.assertEqual(self.model.call_count, 2)

    def test_model_declines_or_omits_a_condition(self):
        for answer in [POSITIVE | {k: False} for k in policy.CRITERIA] + [
                POSITIVE | {'action': 'clarify'}, POSITIVE | {'action': 'review'}, {},
                POSITIVE | {'clear': 1}, POSITIVE | {'reason': 'a\nb'}]:
            with self.subTest(answer=answer):
                self.model.return_value = answer
                self.assertEqual(self.decide().mode, 'review')
        self.model.side_effect = RuntimeError('not authorized')
        self.assertIn('不可用', self.decide().reason)

    def test_explicit_review_and_risk_always_win(self):
        for change in [dict(title='导出时跳过权限校验'), dict(notes='{"备注":"仅评审"}'),
                       dict(title='只读评审。' + TITLE), dict(title='把帮助页的“权限”改为“可用”'),
                       dict(route='仅设计'), dict(release='草稿'), dict(review='暂停')]:
            self.assertEqual(self.decide(replace(self.task, **change)).mode, 'review')
        self.model.assert_not_called()

    def test_no_additional_directives_or_implicit_target_change(self):
        for change in [dict(route='服务端开发'), dict(title='优化导出体验'), dict(acceptance='提交并部署'),
                       dict(notes='{"备注":"还有其他文件"}'), dict(title=TITLE + '。然后执行别的操作'),
                       dict(title='把帮助页的“导处”改为“/other”'), dict(title='把帮助页的“导处”改为“导处”')]:
            self.assertEqual(self.decide(replace(self.task, **change)).mode, 'review')

    def test_only_preapproved_single_component_text(self):
        routes = feishu_tasks.ROUTES
        policy.validate_policy(RULE, routes)
        invalid = [None, {'autoExecute': True}, {'autoExecute': 1}, {'command': 'run'}]
        for path in ('../help.md', 'AGENTS.md', '.git/a.txt', 'C:/a.md', 'a.py', '*.txt', 'x\na.txt'):
            invalid.append({'targets': {'帮助页': dict(route='客户端开发', file=path)}})
        for label in ('未知选项', '仅设计', '双端开发', '提交验收'):
            invalid.append({'targets': {'帮助页': dict(route=label, file='x.md')}})
        for config in invalid:
            self.assertRaises(ValueError, policy.validate_policy, config, routes)


class RealTextCheck(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.tree = self.temp / 'desktop'
        self.target = self.tree / 'docs' / 'help.md'
        self.target.parent.mkdir(parents=True)
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}
        env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_AUTHOR_NAME='test',
                   GIT_AUTHOR_EMAIL='test@example.invalid', GIT_COMMITTER_NAME='test',
                   GIT_COMMITTER_EMAIL='test@example.invalid')
        self.enterContext(patch.dict(os.environ, env, clear=True))
        sessions.git(self.tree, 'init', '-q')
        self.edit = policy.Edit('desktop', 'docs/help.md', '导处', '导出')

    def prepare(self, text):
        self.target.write_bytes(text.encode('utf-8'))
        sessions.git(self.tree, 'add', 'docs/help.md')
        sessions.git(self.tree, 'commit', '-qm', 'test')
        self.pins = {'desktop': sessions.git(self.tree, 'rev-parse', 'HEAD')}

    def apply(self, guard=lambda: None):
        policy.edit_file(self.temp, self.edit, self.pins, 'test', guard)

    def test_exact_bytes_unchanged_head_and_durable_evidence(self):
        self.prepare('\ufeff点击导处\r\n下一行\r\n')
        self.apply()
        self.assertEqual(self.target.read_bytes(), '\ufeff点击导出\r\n下一行\r\n'.encode('utf-8'))
        self.assertEqual(sessions.git(self.tree, 'rev-parse', 'HEAD'), self.pins['desktop'])
        audit = json.loads((self.temp / '文案检查-test.json').read_text(encoding='utf-8'))
        self.assertNotEqual(audit['before'], audit['after'])
        self.assertEqual(audit['status'], '检查通过')
        self.assertRaises(FileExistsError, self.apply)

    def test_duplicate_text_never_touched(self):
        self.prepare('导处 导处')
        self.assertRaisesRegex(policy.Blocked, '唯一', self.apply)
        self.assertEqual(self.target.read_text(encoding='utf-8'), '导处 导处')

    def test_recheck_drift_stops_before_edit(self):
        self.prepare('导处')
        self.assertRaises(policy.Blocked, self.apply, lambda: self.target.write_bytes(b'changed'))
        self.assertEqual(self.target.read_bytes(), b'changed')

    def test_check_failure_does_not_erase_work(self):
        self.prepare('导处')
        git = sessions.git
        def fail_check(tree, *args):
            if '--check' in args:
                raise RuntimeError('check failed')
            return git(tree, *args)
        with patch.object(sessions, 'git', fail_check):
            self.assertRaisesRegex(policy.Blocked, '检查失败', self.apply)
        self.assertEqual(self.target.read_bytes(), '导出'.encode())
        self.assertIn('检查失败', (self.temp / '文案检查-test.json').read_text(encoding='utf-8'))
