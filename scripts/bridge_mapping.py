# SPDX-License-Identifier: AGPL-3.0-only
"""自动扫描映射。草稿、离线试配与正式启用相互独立。"""
import argparse
import json
from pathlib import Path
import subprocess
import sys
from tempfile import NamedTemporaryFile
from uuid import uuid4

from bridge_discovery import discover, gitlinks, linked
from bridge_schema import mapping_binding, unique_keys, validate_mapping
from bridge_suggest import suggest


def read_draft(path):
    draft = json.loads(path.read_text(encoding='utf-8-sig'), object_pairs_hook=unique_keys)
    if (not isinstance(draft, dict) or set(draft) != {'project', 'mapping'}
            or not isinstance(draft['project'], str) or not Path(draft['project']).is_absolute()):
        raise ValueError('草稿需要扫描时的项目绝对路径 project 和映射 mapping。')
    validate_mapping(draft['mapping'])
    return draft


def scan(root, ai=False):
    mapping = discover(root)
    if not mapping['components']:
        raise ValueError('没有发现可识别的组件，请检查项目根目录和项目清单。')
    validate_mapping(mapping)
    if ai:
        from bridge_mapping_ai import refine
        try:
            proposal = refine(mapping)
            validate_mapping(proposal)
            mapping = proposal
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError):
            print('AI 映射建议不可用，已保留本地识别结果。', file=sys.stderr)
    return {'project': str(root.resolve()), 'mapping': mapping}


def verify_locations(project, mapping):
    if linked(project) or not project.is_dir():
        raise ValueError('请核对业务项目实际目录。')
    links = gitlinks(project)
    for name, spec in mapping['components'].items():
        target = project
        for part in Path(spec['path']).parts:
            target /= part
            if linked(target):
                raise ValueError(f'{name} 路径包含符号链接或联接点。')
            if spec['kind'] == 'directory' and ((target / '.git').exists() or linked(target / '.git')):
                raise ValueError(f'{name} 位于独立仓库中，请核对组件类型。')
        if spec['kind'] == 'repository':
            if spec['path'] not in links:
                raise ValueError(f'{name} 不是当前根仓库索引中的子模块。')
        elif not target.is_dir() or any(
                target.is_relative_to(project / link) or (project / link).is_relative_to(target) for link in links):
            raise ValueError(f'{name} 组件目录不存在或与 Git 子模块重叠。')


def verify_bindings(state_dir, profile, mapping):
    worker = profile.get('worker', {})
    checks = (
        (state_dir / 'config.json', {'targets': profile.get('targets'),
                                     'coordinator': profile.get('coordinator', {}).get('projectId')}),
        (state_dir / 'worker-state' / 'executor.json', {k: worker.get(k) for k in ('device', 'projectId')}),
    )
    for path, expected in checks:
        if not path.exists():
            continue
        saved = json.loads(path.read_text(encoding='utf-8-sig'), object_pairs_hook=unique_keys)
        if (not isinstance(saved, dict) or saved.get('mappingBinding') != mapping_binding(mapping)
                or not isinstance(saved.get('project'), str)
                or Path(saved['project']).resolve() != Path(profile['project']).resolve()
                or any(saved.get(k) != value or value is None and k != 'coordinator'
                       for k, value in expected.items())):
            raise ValueError('现有扫描器或执行端绑定了其他项目、设备、表格或范围，已保留原配置。请核对运行与迁移说明。')


def confirm(draft, profile_path, state_dir):
    """Validate before writing and preserve a byte-exact local backup."""
    from bridge_config import validate_profile
    if not profile_path.is_file() or linked(profile_path):
        raise ValueError('请先准备本机 bridge.local.json 并填写 project 和对应角色的配置。')
    original = profile_path.read_bytes()
    profile = validate_profile(json.loads(original.decode('utf-8-sig'), object_pairs_hook=unique_keys))
    project = Path(profile['project'])
    if project.resolve() != Path(draft['project']).resolve():
        raise ValueError('草稿与本机配置指向不同项目，请重新扫描。')
    mapping = draft['mapping']
    validate_mapping(mapping)
    verify_locations(project, mapping)
    verify_bindings(state_dir, profile, mapping)
    if profile.get('mapping') == mapping:
        print('配置已经使用这份映射。')
        return

    # A recycled role ID must not silently inherit source-reading or Git permissions.
    previous = profile.get('mapping', {}).get('components', {})
    keep = {'index'}
    for key, spec in mapping['components'].items():
        old = previous.get(key, {})
        if old.get('path') == spec['path'] and old.get('kind') == spec['kind']:
            keep.add(key)
    profile.pop('repositories', None)
    for section, field in (('gitProgress', 'branches'), ('review', 'paths')):
        options = profile.get(section, {}).get(field, {})
        for key in list(options):
            if key not in keep:
                del options[key]
                print(f'不沿用旧组件设置 {section}.{field}.{key}，可在确认后按新组件 ID 配置。')
    profile['mapping'] = mapping
    validate_profile(profile)
    backup = profile_path.with_suffix(f'.{uuid4().hex[:10]}.backup')
    with backup.open('xb') as output:
        output.write(original)
    output = NamedTemporaryFile(dir=profile_path.parent, suffix='.tmp', delete=False)
    temp = Path(output.name)
    try:
        with output:
            output.write((json.dumps(profile, indent=2, ensure_ascii=False) + '\n').encode())
        if profile_path.read_bytes() != original:
            raise RuntimeError('写入前配置发生变化，已保留最新文件。')
        verify_bindings(state_dir, profile, mapping)
        temp.replace(profile_path)
    finally:
        temp.unlink(missing_ok=True)
    print(f'已启用 {len(mapping["components"])} 个组件。原配置备份在 {backup}')
    print('请核对飞书两张表的 Codex 派单选项（未自动改表）')
    print('、'.join(['仅设计', *mapping['routes'], '提交验收']))


def show(draft):
    print('项目', draft['project'])
    for key, item in draft['mapping']['components'].items():
        kind = '子模块' if item['kind'] == 'repository' else '目录'
        stack = ' / '.join(item.get('stack', [])) or '未识别技术栈'
        print(f"  {key} · {item['name']} · {kind} {item['path']} · {stack}")
    print('建议的飞书派单选项')
    for label, names in draft['mapping']['routes'].items():
        print(f"  {label} → {' + '.join(names)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True, dest='command')
    preview = commands.add_parser('scan', help='只读扫描业务项目，可输出可编辑的本地草稿')
    preview.add_argument('root', type=Path)
    preview.add_argument('--output', type=Path, help='新建草稿文件，不覆盖已有文件')
    preview.add_argument('--ai', action='store_true', help='将组件相对路径、技术栈和标签交给 Codex 优化语义')
    query = commands.add_parser('suggest', help='离线试配一句任务描述，不读取飞书')
    query.add_argument('title')
    query.add_argument('--area', default='', help='所属模块或类型')
    query.add_argument('--detail', default='', help='进度说明或备注')
    query.add_argument('--draft', type=Path, help='使用指定草稿，默认读取本机已确认映射')
    query.add_argument('--ai', action='store_true', help='将任务描述和映射标签交给 Codex 推荐范围')
    for cmd in (query, preview):
        cmd.add_argument('--json', action='store_true', help='以 JSON 输出')
    apply = commands.add_parser('confirm', help='核对并启用草稿，备份原 bridge.local.json')
    apply.add_argument('draft', type=Path)
    args = parser.parse_args()
    if args.command == 'scan':
        if args.output and args.output.resolve() == Path(__file__).resolve().parents[1] / 'bridge.local.json':
            raise ValueError('扫描草稿请另存为 bridge.mapping.local.json，使用 confirm 确认后再启用。')
        if args.output and (args.output.exists() or args.output.is_symlink()):
            raise ValueError('草稿文件已经存在，请换用新文件名。')
        draft = scan(args.root, args.ai)
        raw = json.dumps(draft, ensure_ascii=False, indent=2)
        if args.output:
            with args.output.open('x', encoding='utf-8') as output:
                output.write(raw + '\n')
        if args.json:
            print(raw)
        else:
            show(draft)
            if args.output:
                print(f'请核对草稿 {args.output}，确认前不会启用。')
    elif args.command == 'suggest':
        if args.draft:
            mapping = read_draft(args.draft)['mapping']
        else:
            from bridge_config import MAPPING as mapping
            if not mapping:
                raise ValueError('没有已确认的映射，可用 --draft 指定扫描草稿。')
        result = suggest(mapping, args.title, args.area, args.detail, ai=args.ai)
        result['routes'] = [label for label, names in mapping['routes'].items()
                            if set(names) == set(result['components'])]
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print('建议组件', ' + '.join(result['components']) or '待确认')
            print('可选派单', '、'.join(result['routes']) or '无完全匹配的选项')
            print(result['reason'], '· 仅供参考，未派单')
    else:
        from bridge_config import HOME, PROFILE_FILE
        confirm(read_draft(args.draft), PROFILE_FILE, HOME)


if __name__ == '__main__':
    try:
        main()
    except (RuntimeError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f'自动扫描映射未完成。{error}', file=sys.stderr)
        sys.exit(1)
