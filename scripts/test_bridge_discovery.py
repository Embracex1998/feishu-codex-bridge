# SPDX-License-Identifier: AGPL-3.0-only
"""Discovery only inspects local files. No Feishu or Codex session is required."""
import json
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from bridge_config import validate_mapping
from bridge_discovery import discover


class Discovery(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def add(self, name, data=''):
        file = self.root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(data, encoding='utf-8')

    def scan(self):
        result = discover(self.root)
        validate_mapping(result)
        return result['components'], result['routes']

    def test_mixed_stack_in_uncommitted_workspace(self):
        self.add('package.json', '{"workspaces":["apps/*"]}')
        self.add('apps/web/package.json', '{"dependencies":{"vue":"3"},"devDependencies":{"vite":"5"}}')
        self.add('apps/web/vite.config.ts')
        self.add('api/pom.xml')
        self.add('admin/package.json', '{"dependencies":{"react":"19"}}')
        self.add('docs/guide.md')
        self.add('mobile/pubspec.yaml')
        with patch('subprocess.run', side_effect=AssertionError('No parent repository query')):
            components, routes = self.scan()
            self.assertEqual(self.scan(), (components, routes))
        self.assertEqual(set(components), {'admin', 'api', 'docs', 'mobile', 'web'})
        self.assertEqual(components['web']['path'], 'apps/web')
        self.assertCountEqual(components['web']['stack'], ['JavaScript', 'Vue', 'Vite'])
        self.assertIn('接口', components['api']['keywords'])
        self.assertEqual(components['admin']['name'], '管理后台')
        self.assertIn('Flutter', components['mobile']['stack'])
        self.assertEqual(routes['全栈开发'], ['web', 'api'])
        self.assertEqual(routes['文档维护'], ['docs'])

    def test_single_app_keeps_root_and_only_interprets_known_hints(self):
        self.add('pyproject.toml')
        self.add('README.md', '# 订单管理后台 SECRET\n\n# 前端开发')
        self.add('docs/notes.md')
        self.add('src/main.py')
        components, routes = self.scan()
        self.assertEqual(len(components), 1)
        app = components[routes['管理后台开发'][0]]
        self.assertEqual((app['path'], app['kind'], app['stack']), ('.', 'directory', ['Python']))
        self.assertNotIn('SECRET', json.dumps(components))

    def test_malformed_manifest_and_ignored_content(self):
        self.add('tool/package.json', '{"dependencies":')
        self.add('tool/README.md', ' ' * 4096 + '管理后台')
        for path in ('node_modules', '.venv', 'tmp', '.private', 'secrets', 'target', 'dist', 'tests'):
            self.add(f'{path}/admin/package.json')
        self.add('nested/.git/config')
        self.add('nested/web/package.json')
        self.add('api/package.json')
        self.add('other/api/package.json')
        with patch('bridge_discovery.linked', side_effect=lambda p: p.name == 'api'):
            components, routes = self.scan()
        self.assertEqual(list(components), ['tool'])
        self.assertEqual(components['tool']['stack'], ['JavaScript'])
        self.assertEqual(routes, {'tool开发': ['tool']})

    def test_pinned_gitlinks_include_uninitialized_and_exclude_linked_parents(self):
        (self.root / '.git').mkdir()
        self.add('libs/client/.git', 'gitdir: ../../.git/modules/libs/client')
        self.add('libs/client/package.json', '{"dependencies":{"electron":"1"}}')
        self.add('index/pyproject.toml')
        index = (b'160000 hash 0\tlibs/client\0' b'160000 hash 0\tserver\0'
                 b'160000 hash 1\tconflict\0' b'160000 hash 0\tjump/here\0'
                 b'100644 hash 0\tindex/pyproject.toml\0')
        with patch('subprocess.run', return_value=CompletedProcess([], 0, index)) as run, \
                patch('bridge_discovery.linked', side_effect=lambda p: p.name == 'jump'):
            components, routes = self.scan()
        self.assertEqual(set(components), {'client', 'server', 'app-index'})
        self.assertEqual(routes['双端开发'], ['client', 'server'])
        for role in routes['双端开发']:
            self.assertEqual(components[role]['kind'], 'repository')
        self.assertIn('Electron', components['client']['stack'])
        self.assertEqual(components['app-index']['kind'], 'directory')
        self.assertEqual(run.call_args.kwargs['cwd'], self.root)
        self.assertIn('--git-dir=.git', run.call_args.args[0])
        with patch('subprocess.run', return_value=CompletedProcess([], 1)):
            self.assertRaisesRegex(RuntimeError, 'Git 索引', discover, self.root)

    def test_stable_unique_ids_and_unambiguous_labels(self):
        for path in ('apps/web', 'portal/web', 'api', '42', 'receipts', 'started', 'a' * 60):
            self.add(f'{path}/package.json', '{}')
        components, routes = self.scan()
        self.assertEqual(len(components), 7)
        self.assertEqual(components['web']['path'], 'apps/web')
        self.assertEqual(components['web-2']['path'], 'portal/web')
        self.assertEqual({keys[0] for keys in routes.values()}, set(components))
        self.assertNotIn('全栈开发', routes)

    def test_archives_do_not_shadow_live_pair_and_explicit_roots_still_work(self):
        self.add('desktop/package.json', '{}')
        self.add('server/requirements.txt')
        for name in ('archive', 'nested/Archives', 'backup', 'Backups', '归档', '旧资料/备份'):
            self.add(f'{name}/old/desktop/package.json', '{}')
            self.add(f'{name}/old/server/requirements.txt')
        components, routes = self.scan()
        self.assertEqual(set(components), {'desktop', 'server'})
        self.assertEqual(routes['双端开发'], ['desktop', 'server'])
        self.assertEqual(discover(self.root / 'archive')['routes']['双端开发'], ['desktop', 'server'])

    def test_native_gitlink_pair_survives_other_web_tooling(self):
        (self.root / '.git').mkdir()
        self.add('tools/report/package.json', '{"dependencies":{"vite":"1"}}')
        self.add('archive/server-copy/pyproject.toml')
        index = b'160000 sha 0\tdesktop\0' b'160000 sha 0\tserver\0'
        with patch('subprocess.run', return_value=CompletedProcess([], 0, index)):
            components, routes = self.scan()
        self.assertEqual(set(components), {'desktop', 'server', 'report'})
        self.assertEqual(routes['客户端开发'], ['desktop'])
        self.assertEqual(routes['服务端开发'], ['server'])
        self.assertEqual(routes['双端开发'], ['desktop', 'server'])
        self.assertNotIn('全栈开发', routes)

    def test_ambiguous_native_pair_has_no_combined_route(self):
        for folder in ('desktop', 'client', 'server', 'web'):
            self.add(f'{folder}/package.json', '{}')
        _, routes = self.scan()
        self.assertNotIn('双端开发', routes)
        self.assertNotIn('全栈开发', routes)

    def test_readme_in_asset_directory_does_not_invent_an_application(self):
        self.add('assets/banners/README.md', '# 管理后台图片交付')
        self.add('assets/banners/hero.png')
        self.add('components/ops/README.md', '# 管理后台应用')
        self.add('components/ops/package.json', '{}')
        components, routes = self.scan()
        self.assertEqual(set(components), {'ops'})
        self.assertEqual(routes['管理后台开发'], ['ops'])

    def test_archived_gitlinks_skip_discovery_without_claiming_the_parent(self):
        (self.root / '.git').mkdir()
        self.add('desktop/package.json')
        index = b'160000 sha 0\tArchive/desktop\0' b'160000 sha 0\tserver\0'
        with patch('subprocess.run', return_value=CompletedProcess([], 0, index)):
            components, routes = self.scan()
        self.assertEqual(set(components), {'desktop', 'server'})
        self.assertEqual(routes['双端开发'], ['desktop', 'server'])

    def test_manifests_inside_named_wrapper_win_over_parent_directory(self):
        self.add('frontend/shop/package.json', '{"dependencies":{"vue":"3"}}')
        self.add('frontend/admin/package.json', '{}')
        self.add('server/requirements.txt')
        components, routes = self.scan()
        self.assertEqual(set(components), {'shop', 'admin', 'server'})
        self.assertEqual(routes['全栈开发'], ['shop', 'server'])

    def test_missing_empty_and_excessive_results_are_never_partial(self):
        self.assertRaises(ValueError, discover, self.root / 'missing')
        self.assertEqual(discover(self.root), {'components': {}, 'routes': {}})
        for n in range(65):
            self.add(f'part{n}/go.mod')
        self.assertRaisesRegex(ValueError, '64', discover, self.root)
