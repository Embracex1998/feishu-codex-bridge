# SPDX-License-Identifier: AGPL-3.0-only
"""Exercise custom routes and fixed commits in isolated offline projects."""
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import bridge_config as settings
from bridge_mapping import scan
import bridge_sessions as sessions
import feishu_dispatch as worker
import feishu_tasks
from test_task_sessions import ASSIGN, PUBLISHED, TARGETS, sample


class MappedSessions(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project = self.root / 'project'
        for filename in ('apps/web/package.json', 'api/go.mod', 'admin/package.json', 'README.md'):
            path = self.project / filename
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('{}', encoding='utf-8')
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(patch.object(sessions, 'ROOT', self.root / 'trees'))
        self.enterContext(patch.object(sessions, 'DOCUMENTS', ['README.md']))
        self.mapping = scan(self.project)['mapping']
        self.profile = dict(project=str(self.project), targets=TARGETS, mapping=self.mapping)
        self.pins = {name: 'a' * 40 for name in settings.roles(self.profile)}
        self.repos = {name: self.project for name in self.pins}
        self.use_mapping()

    def use_mapping(self):
        parts = self.mapping['components']
        layout = {'index': '.', **{key: data['path'] for key, data in parts.items()}}
        routes = {'仅设计': (), **{key: tuple(ids) for key, ids in self.mapping['routes'].items()}}
        self.enterContext(patch.multiple(settings, PROFILE=self.profile, REPOS=layout))
        self.enterContext(patch.multiple(sessions, MAPPING=self.mapping, COMPONENTS=parts,
                                         CODE=settings.roles(self.profile)[1:], REPOS=layout, ROUTES=routes))
        self.enterContext(patch.multiple(worker, MAPPING=self.mapping, REPOS=layout, ROUTES=routes))
        self.enterContext(patch.object(feishu_tasks, 'ROUTES', routes))

    def test_confirmed_scope_is_shared_by_manual_and_automatic_dispatch(self):
        tasks = sample([PUBLISHED | {'阶段/任务': '修改页面和接口', ASSIGN: label, '进度说明': note}
                        for label, note in [('', '立即执行'), ('全栈开发', ''), ('全栈开发', '立即执行'),
                                            ('客户端开发', '立即执行')]])
        self.assertFalse(tasks[-1].ready)
        self.assertRaises(ValueError, sessions.select, tasks, [tasks[-1].id])
        self.assertTrue(worker.block_reason(tasks[-1]))
        for task, code in zip(tasks[:3], [(), (), ('web', 'api')], strict=True):
            self.assertEqual(sessions.select(tasks, [task.id]), [(task, code)])
            folder, state, body = sessions.plan(task, code, None, self.pins)
            folder.mkdir(parents=True)
            sessions.save(folder, dict(state, stage='ready'))
            def fake_git(path, *args):
                if args == ('rev-parse', '--show-toplevel'):
                    return str(path)
                if args == ('sparse-checkout', 'list'):
                    return '\n'.join(sessions.sparse_patterns(path.name))
                if args == ('branch', '--show-current'):
                    return f'codex/{folder.name}-{path.name}'
                if args == ('rev-parse', 'HEAD'):
                    return self.pins[path.name]
                self.assertEqual(args, ('status', '--porcelain'))
                return ''
            with patch.object(worker, 'free_space') as space, patch.object(sessions, 'git', fake_git):
                _, info, actual = worker.workspace(dict(pins=self.pins, owner='owner'), task, self.repos)
                self.assertEqual(info['code'], list(code))
                self.assertEqual(space.call_args.args[-1], ['index', *code])
                self.assertEqual(actual, body)
                if code:
                    self.assertIn('web/apps/web', body)
                    self.assertIn('api/api', body)
                    self.assertNotIn('admin/admin', body)
                else:
                    self.assertIn('只读调研与评审', body)

    def test_scope_binding_survives_name_edits_but_not_retargeting(self):
        folder, state, body = sessions.plan(None, sessions.CODE, 'batch', self.pins)
        self.assertIn('admin/admin', body)
        folder.mkdir(parents=True)
        sessions.save(folder, dict(state, stage='ready'))
        cfg = dict(self.profile, mappingBinding=state['mappingBinding'])
        self.mapping['components']['web']['name'] = '新版前端'
        self.mapping['components']['web']['keywords'] = ['新关键词']
        settings.check_binding(cfg)
        self.assertEqual(sessions.plan(None, sessions.CODE, 'batch', self.pins)[1], state)
        self.assertEqual(sessions.restore(folder)['stage'], 'ready')
        self.mapping['routes']['前端开发'] = ['admin']
        self.assertRaises(RuntimeError, settings.check_binding, cfg)
        self.assertRaises(RuntimeError, sessions.restore, folder)

    def test_custom_review_and_progress_settings_only_accept_mapped_roles(self):
        profile = dict(self.profile, review={'paths': {'web': ['src/*.js']}},
                       gitProgress={'branches': {'index': ['main'], 'api': ['main']}})
        settings.validate_profile(profile)
        for change in (dict(repositories={}), dict(review={'paths': {'desktop': ['src/*.js']}}),
                       dict(gitProgress={'branches': {'other': ['main']}})):
            self.assertRaises(ValueError, settings.validate_profile, profile | change)

    def test_fresh_scanner_persists_project_root_and_mapping(self):
        args = Mock(repos=self.project, index=self.pins['index'], accept='test',
                    owner='12345678-1234-1234-1234-123456789012')
        config = self.root / 'config.json'
        with patch.multiple(worker, CONFIG=config, HOME=self.root, running=lambda: False,
                            identity=lambda: 'ou_test', check_threads=Mock(), fetch=Mock(return_value=[])), \
                patch.multiple(sessions, PROJECT=self.project,
                               baseline=Mock(return_value=(self.repos, self.pins))):
            worker.configure(args)
        saved = json.loads(config.read_text(encoding='utf-8'))
        self.assertEqual(saved['repos'], str(self.project))
        self.assertEqual(saved['repositories']['web'], 'apps/web')
        settings.check_binding(saved)
        self.assertRaises(RuntimeError, settings.check_binding, dict(saved, mappingBinding=None))

    def test_real_git_directory_and_gitlink_pins_and_sparse_patterns(self):
        # Local temporary Git objects only. Never touch the user's worktree registry.
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}
        env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_AUTHOR_NAME='test', GIT_AUTHOR_EMAIL='test@example.invalid',
                   GIT_COMMITTER_NAME='test', GIT_COMMITTER_EMAIL='test@example.invalid')
        self.enterContext(patch.dict(os.environ, env, clear=True))
        git = sessions.git
        sub = self.project / 'api'
        chinese = self.project / '应用 目录' / '管理后台'
        chinese.mkdir(parents=True)
        (chinese / 'package.json').write_text('{}', encoding='utf-8')
        git(sub, 'init', '-q')
        git(sub, 'add', 'go.mod')
        git(sub, 'commit', '-qm', 'test')
        subpin = git(sub, 'rev-parse', 'HEAD')
        git(self.project, 'init', '-q')
        git(self.project, 'add', 'README.md', 'apps', 'admin', '应用 目录')
        git(self.project, 'update-index', '--add', '--cacheinfo', f'160000,{subpin},api')
        git(self.project, 'commit', '-qm', 'test')
        self.mapping.update(scan(self.project)['mapping'])
        self.use_mapping()
        self.assertEqual(self.mapping['components']['api']['kind'], 'repository')
        pin = git(self.project, 'rev-parse', 'HEAD')
        repos, pins = sessions.baseline(self.project, pin[:12])
        self.assertEqual(pins, {**dict(index=pin, api=subpin, admin=pin, web=pin), 'admin-2': pin})
        self.assertEqual(repos, {**dict(self.repos, api=sub), 'admin-2': self.project})
        for name in ('web', 'admin-2', 'index'):
            git(self.project, 'sparse-checkout', 'set', '--no-cone', '--', *sessions.sparse_patterns(name))
            sessions.check_sparse(self.project, name)
            self.assertEqual((self.project / 'apps/web/package.json').exists(), name == 'web')
            self.assertEqual((self.project / 'README.md').exists(), name == 'index')
            self.assertEqual((chinese / 'package.json').exists(), name == 'admin-2')
            self.assertFalse((self.project / 'admin/package.json').exists())
        self.assertRaises(RuntimeError, sessions.check_sparse, self.project, 'web')
        git(self.project, 'sparse-checkout', 'disable')
        self.assertRaises(RuntimeError, sessions.check_sparse, self.project, 'index')
        with patch.dict(sessions.REPOS, web='unknown'):
            self.assertRaises(ValueError, sessions.baseline, self.project, pin)
        with patch.dict(sessions.REPOS, api='admin'):
            self.assertRaises(ValueError, sessions.baseline, self.project, pin)

    def test_single_root_uses_full_component_tree_and_scoped_index(self):
        root = self.root / 'standalone'
        root.mkdir()
        (root / 'pyproject.toml').touch()
        self.mapping.clear()
        self.mapping.update(scan(root)['mapping'])
        self.use_mapping()
        key, = sessions.CODE
        self.assertEqual(sessions.directory_path(key), '.')
        self.assertEqual(sessions.component_location(key), key)
        self.assertEqual(sessions.sparse_patterns(key), [])
        self.assertEqual(sessions.sparse_patterns('index'), ['/README.md'])


if __name__ == '__main__':
    unittest.main()
