# SPDX-License-Identifier: AGPL-3.0-only
"""Exercise the recommendation protocol without starting Codex or sending a task."""
import copy
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import bridge_mapping_ai as ai


class Suggestions(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('subprocess.Popen', side_effect=AssertionError('Offline only')))
        self.mapping = {'components': {
            'web': dict(name='前端', path='apps/web', kind='directory', keywords=['网页'], stack=['Vue']),
            'api': dict(name='后端', path='api', kind='repository', keywords=['接口'], stack=['Go']),
        }, 'routes': {'前端开发': ['web'], '后端开发': ['api'], '联调': ['web', 'api']}}
        self.web = dict(id='web', name='用户界面', keywords=['浏览器'], route='界面开发')
        self.api = dict(id='api', name='业务接口', keywords=['接口'], route='接口开发')
        self.enterContext(patch.object(ai._Advisor, '__enter__', lambda client: client))
        self.enterContext(patch.object(ai._Advisor, '__exit__', lambda *args: None))

    def test_refine_only_edits_labels_and_keywords(self):
        before = copy.deepcopy(self.mapping)
        with patch.object(ai._Advisor, 'suggest', return_value={'components': [self.api, self.web]}):
            result = ai.refine(self.mapping)
        self.assertEqual(self.mapping, before)
        self.assertEqual(result['routes'], {'界面开发': ['web'], '接口开发': ['api'], '联调': ['web', 'api']})
        self.assertEqual(list(result['components']), ['web', 'api'])
        self.assertEqual(result['components']['web'],
                         dict(before['components']['web'], name='用户界面', keywords=['浏览器']))

    def test_reject_renamed_ids_paths_and_conflicting_routes(self):
        changes = [dict(id='api'), dict(id='unknown'), dict(path='outside'), dict(name=' '),
                   dict(keywords=['X', 'x']), dict(keywords=[]), dict(keywords=['a\nb'])]
        changes.extend(dict(route=r) for r in ['提交验收', '仅设计', '立即执行', '接口开发', '联调', '后端开发', '甲、乙'])
        for change in changes:
            with self.subTest(change=change), patch.object(ai._Advisor, 'suggest',
                    return_value={'components': [self.web | change, self.api]}):
                self.assertRaises(ValueError, ai.refine, self.mapping)

    def test_recommend_minimal_data_and_allow_abstention(self):
        self.mapping['secret'] = 'hidden'
        result = dict(components=[], reason='功能描述不明确')
        with patch.object(ai._Advisor, 'suggest', return_value=result) as ask:
            self.assertEqual(ai.recommend(self.mapping, '优化体验', '导出', '请核对'), result)
        data = ask.call_args.args[1]
        self.assertEqual(set(data), {'components', 'routes', 'task'})
        self.assertEqual(data['components']['web'], {'name': '前端', 'keywords': ['网页']})
        self.assertEqual(data['task'], {'title': '优化体验', 'area': '导出', 'detail': '请核对'})

    def test_bad_recommendation_never_becomes_a_route(self):
        for change in [dict(components=['other']), dict(components=['web', 'web']), dict(components='api'),
                       dict(immediate=True), dict(reason=''), dict(reason='a\x1b')]:
            result = dict(components=['web'], reason='页面') | change
            with self.subTest(change=change), patch.object(ai._Advisor, 'suggest', return_value=result):
                self.assertRaises(ValueError, ai.recommend, self.mapping, '立即执行')

    def test_readonly_ephemeral_protocol_handles_early_results(self):
        roots = []
        def send(api, message):
            args = message['params']
            self.assertEqual(args['approvalPolicy'], 'never')
            self.assertEqual(args['environments'], [])
            root = Path(args['cwd'])
            if message['method'] == 'thread/start':
                self.assertEqual(list(root.iterdir()), [])
                roots.append(root)
                self.assertTrue(args['ephemeral'])
                self.assertEqual(args['sandbox'], 'read-only')
                self.assertEqual(args['config']['web_search'], 'disabled')
                result = dict(cwd=str(root), approvalPolicy='never', sandbox={'type': 'readOnly', 'networkAccess': False},
                              thread=dict(id='thread', cwd=str(root), ephemeral=True))
            else:
                self.assertEqual(message['method'], 'turn/start')
                self.assertEqual(args['sandboxPolicy'], {'type': 'readOnly', 'networkAccess': False})
                self.assertFalse(args['outputSchema']['additionalProperties'])
                turn = dict(id='turn', status='completed')
                result = {'turn': turn}
                for tid, phase, answer in [('other', None, 'unused'), ('thread', 'commentary', 'wait'),
                                           ('thread', 'final_answer', '{"components":["web"],"reason":"界面"}')]:
                    item = dict(type='agentMessage', phase=phase, text=answer)
                    event = dict(threadId=tid, turnId='turn', item=item)
                    api.events.put(json.dumps(dict(method='item/completed', params=event)))
                api.events.put(json.dumps(dict(method='turn/completed', params=dict(threadId='thread', turn=turn))))
            api.events.put(json.dumps(dict(id=message['id'], result=result)))
        with patch.object(ai._Advisor, 'send', send):
            self.assertEqual(ai.recommend(self.mapping, '网页样式')['components'], ['web'])
        self.assertFalse(roots[0].exists())

    def test_wrong_policy_and_timeout_stop_before_turn(self):
        reply = dict(cwd=str(Path.cwd()), approvalPolicy='never', sandbox={'type': 'readOnly', 'networkAccess': True},
                     thread=dict(id='thread', cwd=str(Path.cwd()), ephemeral=True))
        client = ai._Advisor(Path.cwd())
        with patch.object(client, 'call', return_value=reply) as call:
            self.assertRaises(RuntimeError, client.suggest, '', {}, {})
            call.assert_called_once()
        client.deadline = 0
        self.assertRaises(TimeoutError, client.receive, None)
