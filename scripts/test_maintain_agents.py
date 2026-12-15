# SPDX-License-Identifier: AGPL-3.0-only
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import maintain_agents as guide


class GuidanceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.doc = self.root / 'AGENTS.md'
        self.spec = self.root / 'openspec/specs/worker/auth/spec.md'
        self.spec.parent.mkdir(parents=True)
        self.spec.write_text('### Requirement: 测试\n#### Scenario: 不复制原文\n', encoding='utf-8')
        self.doc.write_text(f'人工\n{guide.START}\n旧内容\n{guide.END}\n附注\n', encoding='utf-8')

    def test_refresh_is_repeatable_and_tracks_scenario_changes(self):
        self.assertFalse(guide.refresh(self.root))
        guide.refresh(self.root, True)
        result = self.doc.read_text(encoding='utf-8')
        self.assertTrue(result.startswith('人工\n'))
        self.assertTrue(result.endswith('\n附注\n'))
        self.assertIn('worker/auth', result)
        self.assertNotIn('不复制原文', result)
        self.assertTrue(guide.refresh(self.root))
        self.spec.write_text('### Requirement: 测试\n#### Scenario: 新条件\n', encoding='utf-8')
        self.assertFalse(guide.refresh(self.root))

    def test_invalid_markers_reject_without_writing(self):
        for data in ('plain', guide.END + guide.START, guide.START * 2 + guide.END):
            self.doc.write_text(data, encoding='utf-8')
            with self.assertRaises(ValueError):
                guide.refresh(self.root, True)
            self.assertEqual(self.doc.read_text(encoding='utf-8'), data)
