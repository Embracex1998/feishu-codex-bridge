# SPDX-License-Identifier: AGPL-3.0-only
"""Read local project markers and propose an editable mapping. No project code is run."""
from collections import Counter
import json
import os
from pathlib import Path
import re
import subprocess

from bridge_schema import component_segment, mapping_text
from bridge_platform import require_tool


SKIP = {
    'node_modules', 'bower_components', 'vendor', 'third_party', 'third-party', 'venv', '__pycache__',
    'dist', 'build', 'target', 'coverage', 'out', 'bin', 'obj', 'generated', 'cache', 'tmp', 'temp',
    'logs', 'fixtures', 'test', 'tests', 'secrets', 'credentials', 'keys', 'worktrees', 'pods',
}
ARCHIVE_DIRS = {'archive', 'archives', 'backup', 'backups', '归档', '备份'}
DEVICE = re.compile(r'(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)', re.I)
ROLES = {
    'web': ('Web 前端', '前端开发', ['前端', 'web', '网页', '页面', '按钮', '界面']),
    'admin': ('管理后台', '管理后台开发', ['管理后台', '后台管理', '管理端', 'admin', '控制台']),
    'api': ('后端', '后端开发', ['后端', 'api', '接口', '服务端']),
    'mobile': ('移动端', '移动端开发', ['移动端', '手机端', 'mobile', 'Android', 'iOS', 'Flutter']),
    'desktop': ('客户端', '客户端开发', ['客户端', '桌面端', 'desktop', 'client']),
    'server': ('服务端', '服务端开发', ['服务端', 'server', '后端', '接口']),
    'docs': ('文档', '文档维护', ['文档', '说明书', 'docs', 'README']),
    'scripts': ('项目脚本', '脚本开发', ['脚本', 'scripts']),
}
ALIASES = {
    'frontend': 'web', 'front-end': 'web', 'website': 'web', 'dashboard': 'admin', 'console': 'admin',
    'backend': 'api', 'back-end': 'api', 'client': 'desktop', 'android': 'mobile', 'ios': 'mobile',
    'flutter': 'mobile', 'doc': 'docs', 'documentation': 'docs',
    '前端': 'web', '后台管理': 'admin', '管理后台': 'admin', '后端': 'api', '移动端': 'mobile',
    '客户端': 'desktop', '服务端': 'server', '文档': 'docs', '脚本': 'scripts',
}
MARKERS = {
    'pom.xml': 'Java / Maven', 'build.gradle': 'Gradle', 'build.gradle.kts': 'Gradle',
    'pyproject.toml': 'Python', 'setup.py': 'Python', 'requirements.txt': 'Python', 'manage.py': 'Django',
    'go.mod': 'Go', 'cargo.toml': 'Rust', 'pubspec.yaml': 'Flutter', 'package.swift': 'Swift',
    'composer.json': 'PHP', 'gemfile': 'Ruby', 'tsconfig.json': 'TypeScript', 'package.json': 'JavaScript',
}


def eligible(name):
    return name.lower() not in SKIP and component_segment(name)


def linked(path):
    return path.is_symlink() or path.is_junction()


def gitlinks(root):
    # Explicit --git-dir avoids probing a parent project for a non-repository preview.
    marker = root / '.git'
    if linked(marker) or not marker.exists():
        return set()
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}
    result = subprocess.run(
        [require_tool('git'), '--git-dir=.git', '--work-tree=.', '-c', 'core.fsmonitor=false', 'ls-files', '--stage', '-z'],
        cwd=root, capture_output=True, timeout=30, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        env=dict(env, GIT_OPTIONAL_LOCKS='0', GIT_NO_LAZY_FETCH='1', GIT_TERMINAL_PROMPT='0'))
    if result.returncode:
        raise RuntimeError('无法读取项目的 Git 索引，请核对仓库状态。')
    paths = set()
    for entry in result.stdout.split(b'\0'):
        if not entry.startswith(b'160000 '):
            continue
        header, _, raw = entry.partition(b'\t')
        parts = raw.decode('utf-8', errors='replace').split('/')
        if header.endswith(b' 0') and all(eligible(p) for p in parts):
            target = root
            for part in parts:
                target /= part
                if linked(target):
                    break
            else:
                paths.add('/'.join(parts))
    return paths


def read_head(file, limit):
    if not file or linked(file) or not file.is_file():
        return ''
    with file.open('rb') as stream:
        return stream.read(limit).decode('utf-8-sig', errors='replace')


def technology(files):
    stack = [tool for file, tool in MARKERS.items() if file in files]
    if any(file.endswith(('.csproj', '.sln')) for file in files):
        stack.append('.NET')
    if any(file.startswith('vite.config.') for file in files):
        stack.append('Vite')
    if 'package.json' in files:
        try:
            manifest = json.loads(read_head(files['package.json'], 96 * 1024))
        except (ValueError, RecursionError):
            manifest = {}
        for group in ('dependencies', 'devDependencies'):
            deps = manifest.get(group) if isinstance(manifest, dict) else None
            if isinstance(deps, dict):
                tools = {'vue': 'Vue', 'react': 'React', 'next': 'Next.js', 'vite': 'Vite',
                         'express': 'Express', '@nestjs/core': 'NestJS', 'electron': 'Electron'}
                stack.extend(tool for key, tool in tools.items() if key in deps)
    return list(dict.fromkeys(stack))


def named_role(folder):
    name = folder.name.lower()
    if name in ROLES or name in ALIASES:
        return ALIASES.get(name, name)
    for word in re.split('[-_.]', name):
        if word in ROLES or word in ALIASES:
            return ALIASES.get(word, word)
    return ''


def role_for(folder, files, stack):
    if known := named_role(folder):
        return known
    # Interpret only known hints. Never copy README or manifest content into the proposal.
    readme = next((files[key] for key in ('readme.md', 'readme.rst', 'readme.txt', 'readme') if key in files), None)
    heading = read_head(readme, 2048).strip().split('\n', 1)[0]
    roles = [role for role, pattern in (
        ('admin', r'管理后台|管理端|\badmin\b'), ('web', r'前端|\bfront[ -]?end\b'),
        ('api', r'后端|服务端|\b(?:api|back[ -]?end)\b'), ('mobile', r'移动端|\bmobile\b'),
        ('desktop', r'桌面端|客户端|\bdesktop\b')) if re.search(pattern, heading, re.I)]
    if len(roles) == 1:
        return roles[0]
    for role, tools in [('mobile', {'Flutter'}), ('desktop', {'Electron'}),
                        ('api', {'Express', 'NestJS', 'Django'}), ('web', {'Vue', 'React', 'Next.js', 'Vite'})]:
        if tools.intersection(stack):
            return role
    return ''


def identify(path, used, role):
    stem = re.sub('[^a-z0-9_-]+', '-', path.name.lower()).strip('-') or role or 'app'
    if not stem[0].isalpha() or stem in {'index', 'started', 'receipts'} or DEVICE.match(stem):
        stem = 'app-' + stem
    key = stem[:40]
    serial = 1
    while key in used:
        serial += 1
        key = f'{stem[:36]}-{serial}'
    return key


def discover(root: Path) -> dict:
    """Find independent Git components and non-overlapping project directories."""
    root = root.absolute()
    if linked(root) or not root.is_dir():
        raise ValueError('请提供实际项目目录，不能是符号链接或联接点。')
    links = gitlinks(root)
    candidates = {}
    visited = 0

    def inspect(folder):
        nonlocal visited
        visited += 1
        if visited > 4096:
            raise ValueError('扫描目录过多，请缩小扫描范围。')
        relative = folder.relative_to(root).as_posix()
        repo = relative in links
        if not repo and folder != root and (linked(folder / '.git') or (folder / '.git').exists()):
            return
        files, children = {}, []
        for entry in folder.iterdir():
            if not eligible(entry.name) or linked(entry):
                continue
            if entry.is_dir():
                if entry.name.lower() not in ARCHIVE_DIRS:
                    children.append(entry)
            elif entry.is_file():
                files[entry.name.lower()] = entry
        stack = technology(files)
        role = role_for(folder, files, stack)
        if role == 'docs' and any(name.endswith('.md') for name in files):
            stack.append('Markdown')
        if not stack and (role or folder == root or folder.name.lower() in ('src', 'scripts')):
            for ext, tech in [('.py', 'Python'), ('.ts', 'TypeScript'), ('.js', 'JavaScript'), ('.java', 'Java')]:
                if any(name.endswith(ext) for name in files):
                    stack.append(tech)
        has_links = any(link.startswith(relative + '/') for link in links)
        if repo or (folder != root and stack and not has_links):
            candidates[relative] = (role, stack)
            return
        before = len(candidates)
        if len(folder.relative_to(root).parts) < 4:
            for child in children:
                if not (stack or role) or child.name.lower() not in ('src', 'scripts', 'lib'):
                    inspect(child)
        # A README may mention the application its screenshots depict without containing its code.
        if folder != root and named_role(folder) and not has_links and len(candidates) == before:
            candidates[relative] = (role, stack)
        if folder == root and stack and not links and all(r == 'docs' for r, _ in candidates.values()):
            candidates.clear()
            candidates['.'] = (role, stack)

    inspect(root)
    for link in links:
        if not any(part.lower() in ARCHIVE_DIRS for part in link.split('/')):
            candidates.setdefault(link, (role_for(Path(link), {}, []), []))
    if len(candidates) > 64:
        raise ValueError('发现超过 64 个组件，请缩小扫描范围。')
    if len({path.lower() for path in candidates}) != len(candidates):
        raise ValueError('存在仅大小写不同的组件路径，请先核对。')
    counts = Counter(role for role, _ in candidates.values())
    components, routes, unique = {}, {}, {}
    for path, (role, stack) in sorted(candidates.items()):
        if len(path) > 240:
            raise ValueError('组件相对路径超过 240 个字符，请缩小扫描范围。')
        key = identify(Path(path), components, role)
        name, label, words = ROLES.get(role, (key, key + '开发', []))
        basename = Path(path).name
        if (not role and not basename.isascii() and mapping_text(basename)
                and len(basename) <= 44 and '立即执行' not in basename):
            name, label = basename, basename + '开发'
        if role and counts[role] > 1:
            name = f'{name} {key}'
            label = f'{key}开发'
        elif role:
            unique[role] = key
        if label in routes:
            name, label = key, key + '开发'
        keywords = list({term.casefold(): term for term in [key, *words]}.values())
        components[key] = dict(path=path, kind='repository' if path in links else 'directory',
                               name=name, keywords=keywords, stack=stack)
        routes[label] = [key]
    if counts['web'] + counts['desktop'] == counts['api'] + counts['server'] == 1:
        client = 'web' if 'web' in unique else 'desktop'
        server = 'api' if 'api' in unique else 'server'
        routes['全栈开发' if client == 'web' else '双端开发'] = [unique[client], unique[server]]
    else:
        # Extra tooling must not hide a unique native pair. Never guess across product families.
        for client, server, label in (('desktop', 'server', '双端开发'), ('web', 'api', '全栈开发')):
            if client in unique and server in unique:
                routes[label] = [unique[client], unique[server]]
    return dict(components=components, routes=routes)
