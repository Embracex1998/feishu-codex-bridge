# SPDX-License-Identifier: AGPL-3.0-only
"""Offline mapping CLI, draft validation and local profile migration."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
import unittest
from unittest.mock import patch

import bridge_config as config
import bridge_mapping as cli
from bridge_schema import mapping_binding, validate_mapping


class MappingCommands(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project = self.root / '业务 项目'
        self.profile = self.root / 'bridge.local.json'
        self.draft = self.root / 'mapping.local.json'
        self.state = self.root / 'state'
        self.state.mkdir()
        for file in ('apps/web/package.json', 'api/pom.xml'):
            path = self.project / file
            path.parent.mkdir(parents=True)
            path.write_text('{}', encoding='utf-8')
        self.base = dict(project=str(self.project), targets={'研发': ['Dev', 'tblDev'], '测试': ['QA', 'tblQA']})
        self.enterContext(patch.multiple(config, HOME=self.state, PROFILE_FILE=self.profile, MAPPING={}))
        self.enterContext(patch('subprocess.Popen', side_effect=AssertionError('No external CLI')))
        self.enterContext(patch('socket.socket.connect', side_effect=AssertionError('No network')))
        self.errors = self.enterContext(redirect_stderr(StringIO()))

    def command(self, *args):
        with redirect_stdout(StringIO()) as output, patch('sys.argv', ['bridge_mapping.py', *map(str, args)]):
            cli.main()
        return output.getvalue()

    def save_profile(self, **options):
        original = json.dumps(self.base | options, indent=4, ensure_ascii=False).encode('utf-8-sig')
        self.profile.write_bytes(original)
        return original

    def scan(self):
        raw = self.command('scan', self.project, '--json', '--output', self.draft)
        self.assertEqual(cli.read_draft(self.draft), json.loads(raw))
        return json.loads(raw)['mapping']

    def test_preview_and_suggest_without_live_profile(self):
        mapping = self.scan()
        self.assertEqual(mapping['components']['web']['path'], 'apps/web')
        self.assertIn('全栈开发', self.command('scan', self.project))
        raw = self.command('suggest', '修复登录', '--area', '前端', '--detail', '接口', '--draft', self.draft, '--json')
        result = json.loads(raw)
        self.assertCountEqual(result['components'], ['web', 'api'])
        self.assertEqual(result['routes'], ['全栈开发'])
        self.assertIn('待确认', self.command('suggest', '原因不明', '--draft', self.draft))
        self.assertRaises(ValueError, self.command, 'suggest', '前端')
        with patch.object(config, 'MAPPING', mapping):
            self.assertIn('前端开发', self.command('suggest', '修复前端'))
        self.assertFalse(self.profile.exists())
        self.assertFalse(list(self.state.iterdir()))

    def test_no_overwrite_or_automatic_ai(self):
        with patch('bridge_mapping_ai.refine') as refine:
            with patch.object(cli, '__file__', str(self.root / 'scripts' / 'bridge_mapping.py')):
                self.assertRaisesRegex(ValueError, 'confirm', self.command, 'scan', self.project,
                                       '--output', self.profile)
            self.scan()
            original = self.draft.read_bytes()
            self.assertRaises(ValueError, self.command, 'scan', self.project, '--ai', '--output', self.draft)
            self.assertEqual(self.draft.read_bytes(), original)
            refine.assert_not_called()

    def test_ai_failure_keeps_json_parseable_and_local_choice(self):
        local = self.scan()
        for error in (TimeoutError(), ValueError('sensitive error')):
            with patch('bridge_mapping_ai.refine', side_effect=error) as refine:
                raw = self.command('scan', self.project, '--ai', '--json')
                self.assertEqual(json.loads(raw)['mapping'], local)
                refine.assert_called_once_with(local)
        self.assertIn('本地识别', self.errors.getvalue())
        self.assertNotIn('sensitive', self.errors.getvalue())
        with patch('bridge_mapping_ai.recommend', side_effect=RuntimeError()):
            raw = self.command('suggest', '修复接口', '--draft', self.draft, '--ai', '--json')
        self.assertEqual(json.loads(raw)['routes'], ['后端开发'])
        self.assertIn('AI 推荐失败', raw)

    def test_reject_malformed_draft_and_duplicate_keys(self):
        self.assertRaises(ValueError, self.command, 'scan', self.state)
        data = dict(project=str(self.project), mapping=cli.scan(self.project)['mapping'])
        for bad in (dict(data, project='.'), dict(data, targets={}), {'mapping': data['mapping']}):
            self.draft.write_text(json.dumps(bad), encoding='utf-8')
            self.assertRaises(ValueError, cli.read_draft, self.draft)
        text = json.dumps(data).replace('"routes":', '"routes": {}, "routes":')
        self.draft.write_text(text, encoding='utf-8-sig')
        self.assertRaisesRegex(ValueError, '重复', cli.read_draft, self.draft)

    def test_reject_unsafe_or_overlapping_locations_and_unknown_scopes(self):
        mapping = self.scan()
        for path in ('../web', 'c:/apps', 'a\\b', '/absolute', 'apps/.git', 'con.txt', 'docs.',
                     'apps', 'Apps/WEB', 'apps/web/child', '.'):
            with self.subTest(path=path):
                bad = deepcopy(mapping)
                bad['components']['api']['path'] = path
                self.assertRaises(ValueError, validate_mapping, bad)
        for key in ('index', 'NUL', 'started', 'receipts', 'bad/id', '--flag'):
            bad = deepcopy(mapping)
            bad['components'][key] = bad['components'].pop('api')
            bad['routes'] = {'单组件': [key]}
            self.assertRaises(ValueError, validate_mapping, bad)
        for routes in ({}, {'仅设计': ['api']}, {'提交验收': ['web']}, {'立即执行': ['web']},
                       {'重复': ['api', 'api']}, {'未知': ['other']}, {'开发': []}, {'a、b': ['api']}):
            self.assertRaises(ValueError, validate_mapping, dict(mapping, routes=routes))

    def test_confirm_backs_up_exact_bytes_and_is_idempotent(self):
        mapping = self.scan()
        original = self.save_profile(repositories={'desktop': 'client', 'server': 'api'},
                                     gitProgress={'branches': {'index': ['main'], 'desktop': ['stable']}},
                                     review={'paths': {'index': ['README.md'], 'server': ['src/*.py']}})
        self.assertIn('全栈开发', self.command('confirm', self.draft))
        current = config.read_profile(self.profile)
        self.assertEqual(current['mapping'], mapping)
        self.assertEqual(current['targets'], self.base['targets'])
        self.assertNotIn('repositories', current)
        self.assertEqual(current['gitProgress']['branches'], {'index': ['main']})
        self.assertEqual(current['review']['paths'], {'index': ['README.md']})
        self.assertIn('已经使用', self.command('confirm', self.draft))
        backup, = self.root.glob('*.backup')
        self.assertEqual(backup.read_bytes(), original)
        self.assertFalse(list(self.root.glob('*.tmp')))

    def test_confirm_rechecks_project_and_component_paths_before_writing(self):
        self.scan()
        self.assertRaises(ValueError, self.command, 'confirm', self.draft)
        self.save_profile(project=str(self.root))
        self.assertRaises(ValueError, self.command, 'confirm', self.draft)
        original = self.save_profile()
        with patch.object(cli, 'linked', side_effect=lambda path: path == self.project / 'apps'):
            self.assertRaises(ValueError, self.command, 'confirm', self.draft)
        with patch.object(cli, 'gitlinks', return_value={'api'}):
            self.assertRaises(ValueError, self.command, 'confirm', self.draft)
        with patch.object(cli, 'gitlinks', return_value={'api/lib'}):
            self.assertRaises(ValueError, self.command, 'confirm', self.draft)
        (self.project / 'apps' / '.git').mkdir()
        self.assertRaises(ValueError, self.command, 'confirm', self.draft)
        (self.project / 'apps' / '.git').rmdir()
        (self.project / 'api' / '.git').mkdir()
        self.assertRaises(ValueError, self.command, 'confirm', self.draft)
        self.assertEqual(self.profile.read_bytes(), original)
        self.assertFalse(list(self.root.glob('*.backup')))

    def test_live_state_rejects_legacy_project_table_or_scope_changes(self):
        mapping = self.scan()
        original = self.save_profile(mapping=mapping)
        changed = deepcopy(mapping)
        changed['routes']['前端开发'] = ['api']
        saved = dict(self.base, mappingBinding=mapping_binding(mapping))
        binding = self.state / 'config.json'
        for mismatch in (self.base, dict(saved, project=str(self.root)), dict(saved, targets={}),
                         dict(saved, mappingBinding=mapping_binding(changed))):
            binding.write_text(json.dumps(mismatch), encoding='utf-8')
            self.assertRaisesRegex(ValueError, '绑定', self.command, 'confirm', self.draft)
        self.assertEqual(self.profile.read_bytes(), original)
        self.assertFalse(list(self.root.glob('*.backup')))

    def test_worker_binding_protects_scope_and_identity_without_feishu(self):
        mapping = self.scan()
        self.base.pop('targets')
        worker = dict(projectId='example', device='开发机 B', url='http://127.0.0.1:8765',
                      tokenFile=str(self.root / 'b.token'), slots=1, agents={'Codex': ['review']})
        old = deepcopy(mapping)
        old['components']['web']['keywords'] = ['旧名称']
        original = self.save_profile(mapping=old, worker=worker)
        saved = dict(self.base, mappingBinding=mapping_binding(old), device=worker['device'],
                     projectId=worker['projectId'])
        binding = self.state / 'worker-state' / 'executor.json'
        binding.parent.mkdir()
        changed = deepcopy(mapping)
        changed['routes']['前端开发'] = ['api']
        for mismatch in (dict(saved, mappingBinding=mapping_binding(changed)), dict(saved, device='A'),
                         dict(saved, projectId='elsewhere'), dict(saved, project=str(self.root))):
            binding.write_text(json.dumps(mismatch), encoding='utf-8')
            self.assertRaisesRegex(ValueError, '绑定', self.command, 'confirm', self.draft)
            self.assertEqual(self.profile.read_bytes(), original)
            self.assertFalse(list(self.root.glob('*.backup')))
        binding.write_text(json.dumps(saved), encoding='utf-8')
        self.command('confirm', self.draft)
        current = config.read_profile(self.profile)
        self.assertEqual(current['mapping'], mapping)
        self.assertNotIn('targets', current)
        self.assertEqual(current['worker'], worker)

    def test_keyword_edits_keep_pinned_scope_and_permissions(self):
        mapping = self.scan()
        old = deepcopy(mapping)
        old['components']['web']['keywords'] = ['旧名称']
        self.save_profile(mapping=old, review={'paths': {'web': ['src/*.js']}})
        binding = dict(self.base, mappingBinding=mapping_binding(old))
        (self.state / 'config.json').write_text(json.dumps(binding), encoding='utf-8')
        self.command('confirm', self.draft)
        current = config.read_profile(self.profile)
        self.assertEqual(current['mapping'], mapping)
        self.assertEqual(current['review']['paths'], {'web': ['src/*.js']})

    def test_concurrent_profile_change_is_never_replaced(self):
        self.scan()
        original = self.save_profile()

        def concurrent_edit(*args, **kwargs):
            self.profile.write_bytes(b'concurrent change')
            return NamedTemporaryFile(*args, **kwargs)

        with patch.object(cli, 'NamedTemporaryFile', concurrent_edit):
            self.assertRaises(RuntimeError, self.command, 'confirm', self.draft)
        self.assertEqual(self.profile.read_bytes(), b'concurrent change')
        backup, = self.root.glob('*.backup')
        self.assertEqual(backup.read_bytes(), original)
        self.assertFalse(list(self.root.glob('*.tmp')))

    def test_binding_created_during_confirmation_stops_profile_update(self):
        self.scan()
        original = self.save_profile()

        def bind_previous_project(*args, **kwargs):
            (self.state / 'config.json').write_text(json.dumps(self.base), encoding='utf-8')
            return NamedTemporaryFile(*args, **kwargs)

        with patch.object(cli, 'NamedTemporaryFile', bind_previous_project):
            self.assertRaisesRegex(ValueError, '绑定', self.command, 'confirm', self.draft)
        self.assertEqual(self.profile.read_bytes(), original)
        self.assertFalse(list(self.root.glob('*.tmp')))


if __name__ == '__main__':
    unittest.main()
