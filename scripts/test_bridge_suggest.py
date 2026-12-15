# SPDX-License-Identifier: AGPL-3.0-only
"""Offline scope previews and review evidence. No Feishu, AI or Git calls."""
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
from io import StringIO
import json
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import bridge_review
from bridge_discovery import discover
from bridge_suggest import suggest, task_suggestion
import feishu_tasks
from test_task_sessions import ASSIGN, PUBLISHED, sample


MAPPING = {
    'components': {
        'web': dict(path='apps/web', kind='directory', name='Web 前端', keywords=['页面', '前端', '导出']),
        'api': dict(path='service', kind='repository', name='后端', keywords=['接口', '导出']),
        'admin': dict(path='admin', kind='directory', name='管理后台', keywords=['后台页面', '控制台']),
    },
    'routes': {'界面开发': ['web'], '后端开发': ['api'], '管理端': ['admin'], '全栈联调': ['web', 'api']},
}


class ScopeAdvice(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('subprocess.Popen', side_effect=AssertionError('Offline only')))
        self.enterContext(patch.object(feishu_tasks, 'MAPPING', MAPPING))
        routes = {key: tuple(ids) for key, ids in MAPPING['routes'].items()}
        self.enterContext(patch.object(feishu_tasks, 'ROUTES', routes))
        self.ai = self.enterContext(patch('bridge_mapping_ai.recommend', side_effect=AssertionError('No AI')))
        self.dev, self.issue = sample(
            [PUBLISHED | {'阶段/任务': '修复页面', '进度说明': '立即执行', '验收标准': '接口'}],
            [PUBLISHED | {'问题描述': '修复卡顿', '类型': '性能', '备注': '接口',
                          '研发回复': '管理端', '图片': [{'name': '页面', 'token': 'private'}]}])

    def preview(self, *args, items=None):
        out = StringIO()
        with redirect_stdout(out), redirect_stderr(StringIO()), patch('sys.argv', ['preview', *args]), \
                patch.object(feishu_tasks, 'fetch', return_value=items or [self.dev, self.issue]):
            feishu_tasks.main()
        return out.getvalue()

    def test_component_ids_keywords_and_longest_phrases(self):
        for text, names in [('修复后台页面', ['admin']), ('调整管理后台', ['admin']),
                            ('Web 和 ＡＰＩ联调', ['web', 'api']), ('全栈联调', ['web', 'api']),
                            ('接口导出', ['api']), ('rapid、websocket', []),
                            ('优化流程', []), ('导出', []), ('页面或接口', []), ('不要改页面', [])]:
            with self.subTest(text=text):
                self.assertEqual(suggest(MAPPING, text)['components'], names)
        self.assertEqual(suggest(MAPPING, '修复问题', '控制台', '接口')['components'], ['api', 'admin'])

    def test_discovered_components_and_generic_ui_terms(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        for name in ('web', 'admin', 'api', 'mobile'):
            (directory / name).mkdir()
        mapping = discover(directory)
        for title, expected in [('修改登录页面按钮颜色', ['web']), ('修复用户登录接口异常', ['api']),
                                ('管理后台增加用户导出功能', ['admin']), ('管理后台页面按钮', ['admin']),
                                ('移动端页面', ['mobile']), ('修复 Android 端闪退问题', ['mobile']),
                                ('接口和页面', ['api', 'web']), ('优化整个登录流程', [])]:
            with self.subTest(title=title):
                self.assertEqual(suggest(mapping, title)['components'], expected)

    def test_explicit_routes_override_text_including_unknown_or_special(self):
        for route, expected in [('全栈联调', ['web', 'api']), ('后端开发', ['api']),
                                ('未配置', []), ('仅设计', []), ('提交验收', [])]:
            self.assertEqual(task_suggestion(replace(self.dev, route=route), MAPPING, ai=True)['components'],
                             expected)
        self.ai.assert_not_called()

    def test_no_changes_to_authority_or_digest(self):
        original = asdict(self.dev)
        self.assertFalse(self.dev.immediate)
        self.assertEqual(self.dev.route, '')
        rows = json.loads(self.preview('--json'))
        self.assertEqual(rows[0].pop('suggestion')['components'], ['web'])
        self.assertEqual(rows[0], original)
        self.assertEqual(rows[1]['suggestion']['components'], ['api'])
        self.assertEqual(asdict(self.dev), original)
        self.assertIn('可选派单 界面开发', self.preview())
        self.assertIn('默认只读评审', self.preview())
        self.ai.assert_not_called()

    def test_review_and_explicit_development_preview_are_distinct(self):
        task, authorized = sample([PUBLISHED | {'阶段/任务': '修复', ASSIGN: '后端开发', '进度说明': note}
                                   for note in ('', '立即执行')])
        self.assertTrue(task.ready and authorized.ready)
        self.assertIn('本轮只读评审', self.preview(items=[task]))
        self.assertIn('已请求立即执行', self.preview(items=[authorized]))
        self.assertIn('指定组件 api', self.preview(items=[authorized]))

    def test_ai_requires_one_record_and_uses_only_author_fields(self):
        self.assertRaises(SystemExit, self.preview, '--ai')
        self.assertRaises(ValueError, self.preview, '--ai', '--record', self.issue.id,
                          items=[self.issue, self.issue])
        self.assertRaises(ValueError, self.preview, '--ai', '--record', 'recMissing')
        self.ai.assert_not_called()
        self.ai.side_effect = None
        self.ai.return_value = {'components': ['api'], 'reason': '需要查看接口'}
        rows = json.loads(self.preview('--record', self.issue.id, '--ai', '--json'))
        self.ai.assert_called_once_with(MAPPING, '修复卡顿', '性能', '接口')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['suggestion'], self.ai.return_value)
        self.ai.side_effect = RuntimeError('sensitive error')
        fallback = self.preview('--record', self.dev.id, '--ai')
        self.assertIn('AI 推荐失败', fallback)
        self.assertIn('建议组件 web', fallback)
        self.assertNotIn('sensitive error', fallback)

    def test_standalone_suggestion_honors_opt_in_and_empty_ai_result(self):
        self.ai.side_effect = None
        self.ai.return_value = {'components': [], 'reason': '需要进一步说明'}
        self.assertEqual(suggest(MAPPING, '页面', ai=True), self.ai.return_value)
        self.ai.assert_called_once_with(MAPPING, '页面', '', '')
        self.ai.side_effect = TimeoutError()
        self.assertEqual(suggest(MAPPING, '页面', ai=True)['components'], ['web'])

    def test_legacy_json_unchanged(self):
        with patch.object(feishu_tasks, 'MAPPING', {}):
            self.assertEqual(json.loads(self.preview('--json')), [asdict(self.dev), asdict(self.issue)])
            self.assertRaises(SystemExit, self.preview, '--ai', '--record', self.issue.id)

    def test_review_scopes_only_local_paths_and_keeps_index(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        repos = dict(index=root, web=root, admin=root, api=root / 'service')
        for repo in {root, root / 'service'}:
            (repo / '.git').mkdir(parents=True)
        pins = {name: 'a' * 40 for name in repos}
        review = {'topics': [{'match': ['修复'], 'terms': ['example']}],
                  'paths': {'index': ['README.md'], 'web': ['src/*.js', ':(exclude)src/bin/**'],
                            'api': ['app.py'], 'admin': ['pages/']}}
        self.enterContext(patch.object(bridge_review, 'MAPPING', MAPPING))
        self.enterContext(patch.object(bridge_review, 'REVIEW', review))
        excerpt = '\n'.join([pins['web'] + ':apps/web/src/form.js:12:example',
                             pins['web'] + ':admin/pages/page.js:4:example'])
        empty = CompletedProcess([], 0, '')
        run = self.enterContext(patch('subprocess.run', side_effect=[empty, CompletedProcess([], 0, excerpt),
                                                                    empty, empty]))
        prompt = bridge_review.review_context(self.dev, pins, repos)
        self.assertIn('建议的派单范围', prompt)
        self.assertIn('组件范围参考', prompt)
        self.assertIn('web/apps/web/src/form.js:12', prompt)
        self.assertNotIn('admin/pages/page.js:4', prompt)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[0].args[0][-1], 'README.md')
        self.assertEqual(run.call_args.args[0][-2:], ['apps/web/src/*.js', ':(exclude)apps/web/src/bin/**'])
        run.reset_mock()
        bridge_review.review_context(replace(self.dev, route='后端开发'), pins, repos)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.args[0][-1], 'app.py')
        self.ai.assert_not_called()


if __name__ == '__main__':
    unittest.main()
