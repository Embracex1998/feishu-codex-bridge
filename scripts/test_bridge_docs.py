# SPDX-License-Identifier: AGPL-3.0-only
"""Keep the published setup examples executable without accessing any user configuration."""
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import unquote, urlsplit

from bridge_config import validate_profile
from bridge_schema import unique_keys


ROOT = Path(__file__).resolve().parents[1]
GUIDES = [ROOT / name for name in ('README.md', 'ROADMAP.md', 'COOKBOOK.md', 'AGENTS.md')]
GUIDES.extend(sorted((ROOT / 'docs').glob('*.md')))


class Documentation(unittest.TestCase):
    def test_local_files_and_section_links(self):
        for path in GUIDES:
            body = path.read_text(encoding='utf-8')
            for link in re.findall(r'\]\(([^)\s]+)\)', body):
                url = urlsplit(link)
                if url.scheme or url.netloc:
                    continue
                with self.subTest(guide=path.name, link=link):
                    target = (path.parent / unquote(url.path)).resolve() if url.path else path
                    self.assertTrue(target.is_relative_to(ROOT) and target.is_file())
                    if url.fragment:
                        headings = re.findall(r'^#{1,6} (.+)$', target.read_text(encoding='utf-8'), re.M)
                        anchors = [re.sub(r'[^\w -]', '', h.lower()).replace(' ', '-') for h in headings]
                        self.assertIn(unquote(url.fragment), anchors)

    def test_profile_fragments_with_local_placeholders(self):
        with TemporaryDirectory() as temp:
            targets = {'研发': ['fake', 'tblDev'], '测试': ['fake', 'tblQA']}
            for path in GUIDES:
                for snippet in re.findall(r'^```json\n(.*?)\n```$', path.read_text(encoding='utf-8'), re.S | re.M):
                    with self.subTest(guide=path.name, snippet=snippet[:48]):
                        data = json.loads(snippet, object_pairs_hook=unique_keys)
                        data['project'] = temp
                        if 'worker' not in data:
                            data['targets'] = targets
                        for role in ('coordinator', 'worker'):
                            options = data.get(role, {})
                            for name in ('tokenFile', 'caFile', 'certFile', 'keyFile'):
                                if name in options:
                                    options[name] = str(Path(temp) / name)
                            for device in options.get('devices', {}).values():
                                device['tokenHash'] = 'a' * 64
                        validate_profile(data)
