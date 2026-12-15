# SPDX-License-Identifier: AGPL-3.0-only
"""Local Agent allowlist. No executable, flag or credential is supplied by a remote task."""
import argparse
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile, TemporaryDirectory

from bridge_acp import ACP, AuthenticationRequired, identifier
from bridge_codex import Codex
from bridge_config import HOME
from bridge_devices import CODEX, alias
from bridge_schema import unique_keys


@lru_cache(maxsize=96)
def file_hash(path, identity):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def signature(argv):
    if (not isinstance(argv, list) or not 1 <= len(argv) <= 32 or not all(
            isinstance(a, str) and a and a.isprintable() and len(a) <= 2048 for a in argv)):
        raise ValueError('请提供本机可执行程序及固定参数。')
    exe = Path(argv[0])
    if (not exe.is_absolute() or not exe.is_file() or not os.access(exe, os.X_OK)
            or exe.suffix.lower() in ('.cmd', '.bat', '.ps1') or os.name == 'nt' and exe.suffix.lower() != '.exe'):
        raise ValueError('需要本机可直接执行的绝对路径，不能使用命令行包装脚本。')
    values = [argv]
    for arg in argv:
        p = Path(arg)
        if p.is_absolute() and p.is_file():
            stat = p.stat()
            values.append(file_hash(p.resolve(), (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)))
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def launch_spec(spec):
    if (not isinstance(spec, dict) or spec.get('role') not in ('review', 'execute')
            or spec.get('signature') != signature(spec.get('argv'))
            or any(spec.get(k) is not None and not identifier(spec[k]) for k in ('mode', 'model'))):
        raise ValueError('Agent 命令或文件已变化，请重新登记并检查。')
    if spec['role'] == 'review' and (not spec.get('mode') or spec.get('isolated') is not True):
        raise ValueError('只读 Agent 必须确认宿主隔离且指定评审模式。')
    return spec


def native_available():
    return bool(shutil.which('codex.exe') or shutil.which('codex'))


class Registry:
    def __init__(self, home=HOME):
        self.path = home / 'agents.json'

    def read(self):
        if not self.path.exists():
            return {CODEX: {'enabled': True}}
        entries = json.loads(self.path.read_text(encoding='utf-8'), object_pairs_hook=unique_keys)
        if not isinstance(entries, dict) or CODEX not in entries or not all(
                alias(k) and isinstance(v, dict) and type(v.get('enabled')) is bool for k, v in entries.items()):
            raise ValueError('本机 Agent 登记表无效。')
        return entries

    def save(self, entries):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode='w', dir=self.path.parent, delete=False, encoding='utf-8') as out:
            json.dump(entries, out, ensure_ascii=False, indent=2)
        Path(out.name).replace(self.path)

    def register(self, name, argv, *, review=False, isolated=False, mode=None, model=None, replace=False):
        entries = self.read()
        if not alias(name) or name.casefold() == CODEX.casefold():
            raise ValueError('请输入独立的 Agent 别名。')
        if name in entries and (not replace or entries[name]['enabled']):
            raise ValueError('同名 Agent 已存在，替换前请先停用。')
        spec = dict(enabled=False, role='review' if review else 'execute', mode=mode, model=model,
                    isolated=isolated, argv=argv, signature=signature(argv))
        entries[name] = launch_spec(spec)
        self.save(entries)

    def check(self, name, *, env=None):
        entries = self.read()
        spec = entries[name]
        if name == CODEX:
            with TemporaryDirectory() as root, Codex(Path(root)):
                return {'native': True, 'available': True}
        enabled = spec['enabled']
        spec['enabled'] = False
        spec.pop('checked', None)
        self.save(entries)
        launch_spec(spec)
        with TemporaryDirectory(prefix='bridge-probe-') as root, ACP(spec['argv'], root, env=env) as client:
            try:
                client.open(mode=spec['mode'], model=spec.get('model'))
            except AuthenticationRequired:
                spec['authenticationRequired'] = True
                spec['capabilities'] = client.metadata
                self.save(entries)
                raise
            spec['capabilities'] = client.metadata
        spec.update(checked=spec['signature'], authenticationRequired=False, enabled=enabled)
        self.save(entries)
        return spec['capabilities']

    def enable(self, name, enabled):
        entries = self.read()
        spec = entries[name]
        if enabled and name != CODEX:
            launch_spec(spec)
            if spec.get('checked') != spec['signature'] or spec.get('authenticationRequired') is not False:
                raise ValueError('请先成功检查本机 Agent 连接。')
        spec['enabled'] = enabled
        self.save(entries)

    def resolve(self, name, role):
        spec = self.read().get(name)
        if not spec or not spec['enabled']:
            raise ValueError('Agent 未登记或已停用。')
        if name == CODEX:
            if not native_available():
                raise ValueError('本机缺少 Codex。')
        else:
            launch_spec(spec)
            if (role != spec['role'] or spec.get('checked') != spec['signature']
                    or spec.get('authenticationRequired') is not False):
                raise ValueError('Agent 能力、权限或检查记录不匹配。')
        return spec

    def available(self, grants):
        result = {}
        for name, modes in grants.items():
            for role in modes:
                try:
                    self.resolve(name, role)
                except (OSError, ValueError, TypeError, KeyError):
                    continue
                result.setdefault(name, []).append(role)
        return result

    def summary(self):
        return {k: {name: val for name, val in spec.items()
                    if name in ('enabled', 'role', 'mode', 'model', 'capabilities', 'authenticationRequired')}
                for k, spec in self.read().items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cmds = parser.add_subparsers(dest='action', required=True)
    cmds.add_parser('list')
    add = cmds.add_parser('register')
    add.add_argument('name')
    add.add_argument('executable', type=Path)
    add.add_argument('--arg', action='append', default=[])
    add.add_argument('--mode')
    add.add_argument('--model', help='发送任务前要求 Agent 报告此模型 ID')
    add.add_argument('--replace', action='store_true')
    access = add.add_mutually_exclusive_group(required=True)
    access.add_argument('--isolated-read-only', action='store_true', help='已独立确认系统级只读隔离')
    access.add_argument('--allow-execute', action='store_true', help='只用于明确授权的实施任务')
    for action in ('check', 'enable', 'disable'):
        cmds.add_parser(action).add_argument('name')
    args = parser.parse_args()
    registry = Registry()
    if args.action == 'register':
        registry.register(args.name, [str(args.executable), *args.arg], review=args.isolated_read_only,
                          isolated=args.isolated_read_only, mode=args.mode, model=args.model, replace=args.replace)
    elif args.action == 'check':
        print(json.dumps(registry.check(args.name), ensure_ascii=False, indent=2))
        return
    elif args.action in ('enable', 'disable'):
        registry.enable(args.name, args.action == 'enable')
    print(json.dumps(registry.summary(), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
