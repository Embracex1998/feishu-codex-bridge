# SPDX-License-Identifier: AGPL-3.0-only
"""No live profile, Codex session, Feishu request or worker required."""
from argparse import Namespace
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import bridge_config as settings
import bridge_sessions as sessions
import feishu_dispatch as dispatch
from test_task_sessions import item, TARGETS


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.file = self.root / 'bridge.local.json'
        self.good = dict(project=str(self.root), targets=TARGETS, links={'研发': 'https://example.invalid/view'})
        self.cfg = dict(self.good, publisher='ou_test')
        self.enterContext(patch.object(settings, 'PROFILE', self.good))

    def parse(self, **changes):
        self.file.write_text(json.dumps(self.good | changes), encoding='utf-8-sig')
        return settings.read_profile(self.file)

    def test_working_directory_is_separate_and_bom_supported(self):
        self.assertEqual(self.parse(), self.good)
        for bad in ('.', str(settings.ROOT)):
            self.assertRaises(ValueError, self.parse, project=bad)
        self.assertRaises(ValueError, self.parse, stateFolder='../outside')
        self.assertRaises(ValueError, self.parse, links={'测试': 'file:///tmp/private'})

    def test_invalid_missing_or_reused_table_ids_fail(self):
        for bad in (None, {}, {'研发': TARGETS['研发']}, dict(TARGETS, 测试=TARGETS['研发']),
                    dict(TARGETS, 研发=['Dev', 'bad']), dict(TARGETS, 研发=['--unsafe', 'tblDev'])):
            self.assertRaises(ValueError, self.parse, targets=bad)

    def test_prevent_reusing_history_on_different_project_or_table(self):
        settings.check_binding(self.cfg)
        self.assertRaises(RuntimeError, settings.check_binding, dict(self.cfg, project=str(self.root.parent)))
        self.assertRaises(RuntimeError, settings.check_binding, dict(self.cfg, targets={}))

    def test_example_can_be_configured_using_only_local_values(self):
        sample = json.loads((settings.ROOT / 'bridge.example.json').read_text(encoding='utf-8'))
        sample.update(self.good)
        self.assertEqual(self.parse(**sample), sample)

    def test_reject_path_traversal_and_invalid_review_topics(self):
        for path in ('../file', '/private', 'C:/private', '.git/config', ':!file', 'file\nextra', '--config'):
            self.assertRaises(ValueError, self.parse, documents=[path])
            self.assertRaises(ValueError, self.parse, review={'paths': {'index': [path]}})
        for invalid in ({'topics': [{'match': ['x'], 'terms': []}]}, {'boost': 'wrong'},
                        {'paths': {'server': [':(exclude)src/ignore']}}, {'paths': {'other': ['file']}}):
            self.assertRaises(ValueError, self.parse, review=invalid)

    def test_custom_worktree_prefix_cannot_be_a_delivery_branch(self):
        self.assertRaises(ValueError, self.parse, worktreePrefix='../../outside')
        self.assertRaises(ValueError, self.parse, worktreePrefix='pilot',
                          gitProgress={'branches': {'index': ['codex/pilot-task-a']}})
        with patch.object(sessions, 'PREFIX', 'pilot'), patch.object(sessions, 'ROOT', self.root):
            self.assertEqual(sessions.destination(item(), None).name, 'pilot-task-reca1')
            self.assertEqual(sessions.destination(None, 'run').name, 'pilot-check-run')

    def test_repository_mapping_is_used_for_submodule_pins(self):
        for bad in ({'server': 'desktop'}, {'backend': 'api'}, {'server': '../api'}, {'index': 'a/b'}):
            self.assertRaises(ValueError, self.parse, repositories=bad)
        layout = {'index': 'workspace', 'desktop': 'client', 'server': 'api'}
        (self.root / 'workspace' / '.git').mkdir(parents=True)
        def fake_git(repo, *args):
            if '--show-toplevel' in args:
                return str(repo)
            if 'ls-tree' in args:
                self.assertIn(args[-1], ('client', 'api'))
                return '160000 commit ' + 'a' * 40 + '\t' + args[-1]
            return 'a' * 40
        with patch.object(sessions, 'REPOS', layout), patch.object(sessions, 'git', fake_git):
            roots, _ = sessions.baseline(self.root, 'aaaaaaa')
            self.assertEqual(roots, {role: self.root / path for role, path in layout.items()})

    def test_manual_action_excludes_live_worker(self):
        with patch.object(dispatch, 'HOME', self.root), patch.object(dispatch, 'running', return_value=True):
            with self.assertRaisesRegex(RuntimeError, '正在接单'):
                with sessions.manual_guard(Namespace(prepare=True)):
                    self.fail('worker is already running')

    def test_manual_selection_requires_operator_identity_and_unedited_publication(self):
        with patch.object(dispatch, 'load', return_value=self.cfg), \
                patch.object(dispatch, 'identity', return_value=self.cfg['publisher']) as identity, \
                patch.object(dispatch, 'revision', return_value=(10, 0)) as revision, \
                patch.object(dispatch, 'verified_editor', return_value=True) as verified, \
                patch.object(sessions, 'fetch_records', return_value=[
                    item(), replace(item(2), publisher='ou_other'), replace(item(3), release='草稿')]):
            self.assertEqual(sessions.fetch(), [item()])
            verified.return_value = False
            self.assertEqual(sessions.fetch(), [])
            verified.return_value = True
            revision.return_value = (10, 11)
            self.assertEqual(sessions.fetch(), [])
            identity.return_value = 'ou_other'
            self.assertRaises(RuntimeError, sessions.fetch)

    def test_missing_profile_is_not_a_default_project(self):
        with patch.object(settings, 'PROFILE', {}):
            self.assertRaises(RuntimeError, settings.require_profile)
