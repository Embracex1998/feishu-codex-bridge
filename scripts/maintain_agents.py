# SPDX-License-Identifier: AGPL-3.0-only
"""Refresh only the reviewed guide's main-spec index. Never import instructions from runtime data."""
import argparse
import hashlib
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

ROOT = Path(__file__).resolve().parents[1]
START = '<!-- openspec-index:start -->'
END = '<!-- openspec-index:end -->'


def render(root, guide):
    if guide.count(START) != 1 or guide.count(END) != 1 or guide.index(END) < guide.index(START):
        raise ValueError('AGENTS.md 生成区标记缺失、重复或顺序错误，保留原文件。')
    rows = []
    specs = root / 'openspec' / 'specs'
    if not specs.is_dir():
        raise ValueError('缺少 OpenSpec 主规范目录。')
    for path in sorted(specs.rglob('spec.md'), key=lambda p: p.as_posix()):
        name = path.parent.relative_to(specs).as_posix()
        if not re.fullmatch('[a-z0-9-]+(?:/[a-z0-9-]+)*', name) or path.resolve() != path:
            raise ValueError('规范路径必须为项目内的规范标识。')
        body = path.read_text(encoding='utf-8')
        digest = hashlib.sha256(body.encode()).hexdigest()[:12]
        count = len(re.findall(r'^### Requirement: ', body, re.M))
        cases = len(re.findall(r'^#### Scenario: ', body, re.M))
        rows.append(f'- [{name}]({path.relative_to(root).as_posix()}) · {count} 项需求 · {cases} 个场景 · `{digest}`')
    return (guide.partition(START)[0] + START + '\n' +
            '\n'.join(rows or ['尚无已归档规范。']) + '\n' + END + guide.partition(END)[2])


def refresh(root, write=False):
    path = root / 'AGENTS.md'
    if path.is_symlink():
        raise ValueError('AGENTS.md 不能是链接。')
    raw = path.read_bytes()
    before = raw.decode('utf-8')
    after = render(root, before)
    if after == before:
        return True
    if not write:
        return False
    temp = NamedTemporaryFile(dir=root, suffix='.tmp', delete=False)
    try:
        with temp:
            temp.write(after.encode('utf-8'))
        if path.read_bytes() != raw:
            raise RuntimeError('AGENTS.md 已被其他进程修改，请重新生成。')
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)
    return True


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--write', action='store_true')
    mode.add_argument('--check', action='store_true')
    args = parser.parse_args()
    if not refresh(ROOT, args.write):
        raise SystemExit('规范索引已过期，请运行 python -B -X utf8 scripts/maintain_agents.py --write')
    print('AGENTS.md 与 OpenSpec 主规范一致。')
