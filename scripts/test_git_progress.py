# SPDX-License-Identifier: AGPL-3.0-only
"""Offline evidence checks for real and local relay remotes."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import bridge_sessions as sessions
from git_progress import Evidence, Progress, heads, project_url, render, worktrees
from test_task_sessions import item


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(sessions, 'ROOT', self.root / 'worktrees'))
        self.enterContext(patch('subprocess.Popen', side_effect=AssertionError('Offline only')))
        self.task = item()
        self.pin, self.sha, self.other, self.merge = (x * 40 for x in 'abcd')
        self.pins = {'desktop': self.pin}
        self.cfg = {'project': str(self.root / 'product'), 'pins': self.pins}
        self.repo = self.root / 'baseline'
        self.product = Path(self.cfg['project']) / sessions.REPOS['desktop']
        self.relay = self.root / 'relay'
        self.relay.mkdir()
        self.options = {'branches': {'desktop': ['main', 'release/1.2.3']}, 'links': True}
        self.branch = 'codex/' + sessions.PREFIX + '-task-' + self.task.id.lower()
        self.folder, session, _ = sessions.plan(self.task, (), None, dict(self.pins, index=self.pin, server=self.pin))
        self.cfg['pins'] = session['pins']
        self.path = self.folder / 'desktop'
        self.path.mkdir(parents=True)
        self.state = {'thread': 'test', 'result': '评审结束'}
        sessions.save(self.folder, dict(session, thread='test', stage='turn-completed', code=[]))
        self.registry = f'worktree {self.path}\0HEAD {self.sha}\0branch refs/heads/{self.branch}\0\0'
        self.progress = Progress(self.cfg, {'desktop': self.repo}, self.options)
        self.refs = {}
        self.staging = False
        self.network = 0
        self.git = self.enterContext(patch('git_progress.git', side_effect=self.command))

    def command(self, repo, op, *args):
        if op == 'worktree':
            self.assertEqual(repo, self.repo)
            return self.registry
        if op == 'remote':
            return 'https://git.example.invalid/team/desktop.git' if repo == self.product else str(self.relay)
        if op == 'ls-remote':
            self.assertEqual(repo, self.product)
            self.network += 1
            return '\n'.join(f'{oid}\trefs/heads/{branch}' for branch, oid in self.refs.items())
        if op == 'merge-base':
            return args[1:] == (self.pin, self.sha)
        if op == 'for-each-ref':
            if not self.staging:
                return ''
            if repo == self.repo:
                return f'{self.other}\trefs/heads/{self.branch}-rebased'
            return f'{self.merge}\trefs/heads/main'
        if op == 'log':
            return f'{self.merge}\t{self.pin} {self.other}\t1234\tMerge {self.task.id}: demo'
        if op == 'show':
            return '1230'
        self.fail(f'Unexpected Git operation {op}')

    def describe(self):
        return self.progress.describe(self.task, self.state)

    def test_review_with_later_worktree_and_local_commit(self):
        self.assertEqual(self.describe(), '本地已提交 · 客户端 bbbbbbbb')
        self.assertNotIn('https', self.describe())
        self.assertEqual(self.network, 1)

    def test_push_then_release_merge_with_existing_review(self):
        self.refs[self.branch] = self.sha
        self.assertIn('已推送 · 客户端', self.describe())
        self.refs['release/1.2.3'] = self.sha
        self.progress.reset()
        text = self.describe()
        self.assertIn('已合并 · 客户端 1.2.3', text)
        self.assertIn('https://git.example.invalid/team/desktop/-/commit/' + self.sha, text)
        self.assertEqual(self.network, 2)

    def test_descendant_on_target_counts_as_merged(self):
        self.refs['main'] = self.merge
        with patch.object(self.progress, 'contains', return_value=True):
            self.assertIn('已合并 · 客户端 main', self.describe())

    def test_local_relay_merge_never_implies_remote_success(self):
        self.staging = True
        self.refs['main'] = self.pin
        self.assertIn('本地已合并，远端待核对', self.describe())
        self.assertNotIn('https://', self.describe())
        self.refs['main'] = self.merge
        self.progress.reset()
        self.assertIn('已合并 · 客户端 main dddddddd', self.describe())

    def shared_progress(self):
        self.product = Path(self.cfg['project'])
        components = {'web': {'kind': 'directory'}, 'api': {'kind': 'directory'}}
        repos = dict.fromkeys(['index', *components], self.repo)
        with patch('git_progress.COMPONENTS', components):
            return Progress(self.cfg, repos, {'branches': dict.fromkeys(repos, ['main'])})

    def test_shared_worktrees_and_pushes_require_exact_branch(self):
        progress = self.shared_progress()
        for name in ('web', 'index'):
            with self.subTest(name=name):
                path = self.folder / name
                path.mkdir()
                prefix = f'worktree {path}\0HEAD {self.sha}\0branch refs/heads/{self.branch}'
                self.registry = prefix + '-api\0\0'
                self.assertIsNone(progress.inspect(name, self.folder, self.task.id, self.pin))
                self.registry = prefix + f'-{name}\0\0'
                self.refs = {self.branch + '-api': self.sha, self.branch + f'-{name}-other': self.sha}
                progress.reset()
                self.assertEqual(progress.inspect(name, self.folder, self.task.id, self.pin).status, '本地已提交')
                self.refs[self.branch + '-' + name] = self.sha
                progress.reset()
                self.assertEqual(progress.inspect(name, self.folder, self.task.id, self.pin).status, '已推送')

    def test_shared_relay_merge_needs_the_actual_component_commit(self):
        progress = self.shared_progress()
        self.staging = True
        self.refs['main'] = self.merge
        path = self.folder / 'web'
        path.mkdir()
        self.registry = f'worktree {path}\0HEAD {self.sha}\0branch refs/heads/{self.branch}-web\0\0'
        # The merge names this record but has a different task branch as its second parent.
        self.assertEqual(progress.inspect('web', self.folder, self.task.id, self.pin).status, '本地已提交')
        self.other = self.sha
        progress.reset()
        actual = progress.inspect('web', self.folder, self.task.id, self.pin)
        self.assertEqual((actual.status, actual.sha), ('已合并', self.merge))

    def test_mapped_independent_repository_retains_rebased_relay_detection(self):
        components = {'desktop': {'kind': 'repository'}, 'web': {'kind': 'directory'}}
        with patch('git_progress.COMPONENTS', components):
            progress = Progress(self.cfg, {'desktop': self.repo}, self.options)
        self.staging = True
        evidence = progress.inspect('desktop', self.folder, self.task.id, self.pin)
        self.assertEqual(evidence.status, '本地已合并，远端待核对')

    def test_no_mixing_with_different_record_or_baseline(self):
        self.refs[self.branch + '0'] = self.sha
        self.assertIn('本地已提交', self.describe())
        self.registry = self.registry.replace(self.branch, self.branch + '0')
        self.progress.reset()
        self.assertEqual('', self.describe())
        self.registry = self.registry.replace(self.branch + '0', self.branch).replace(self.sha, self.pin)
        self.progress.reset()
        self.assertEqual('', self.describe())

    def test_thread_and_publication_must_match(self):
        self.assertEqual('', self.progress.describe(self.task, {'thread': 'other'}))
        saved = sessions.restore(self.folder)
        sessions.save(self.folder, dict(saved, publication='different'))
        self.assertEqual('', self.describe())
        self.git.assert_not_called()

    def test_unknown_descendant_never_claims_merge(self):
        self.refs['main'] = self.other
        with patch.object(self.progress, 'contains', return_value=None):
            self.assertIn('远端待核对', self.describe())

    def test_mixed_delivery_is_not_fully_merged(self):
        result = render([Evidence('desktop', self.sha, '已合并', 'main'),
                         Evidence('index', self.other, '本地已提交')], False)
        self.assertTrue(result.startswith('部分已合并'))
        self.assertIn('索引 本地已提交', result)

    def test_bad_or_untrusted_remote_metadata(self):
        for url in ('file:///repo', 'https://user:pw@example.invalid/team', 'https://example.invalid/p?q=x'):
            self.assertRaises(RuntimeError, project_url, url)
        self.assertRaises(RuntimeError, heads, 'bad\trefs/heads/main')
        self.assertEqual({}, worktrees('worktree /foo\0HEAD ' + self.sha + '\0detached\0\0'))
