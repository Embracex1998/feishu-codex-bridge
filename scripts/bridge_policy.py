# SPDX-License-Identifier: AGPL-3.0-only
"""Advisory classification and a deliberately small, deterministic text editor."""
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile

from bridge_schema import component_segment, mapping_text

CRITERIA = ('clear', 'bounded', 'verifiable', 'reversible')
RISK = re.compile('权限|认证|鉴权|登录凭证|密钥|密码|支付|转账|部署|发布上线|生产|现场|删库|绕过|安全校验|授权|回滚|执行命令')
# Plain language only. No paths, code, Markdown, newlines, or additional directives.
WORD = r'[\u4e00-\u9fffA-Za-z0-9 ]{1,32}'
EDIT = re.compile(rf'(?:请)?(?:把|将)(?P<target>[^“”"「」]{{1,48}}?)的[“"「](?P<old>{WORD})[”"」]'
                  rf'(?:改为|修改为|改成|替换为)[“"「](?P<new>{WORD})[”"」][。！!]?')


def validate_policy(policy, routes):
    if (not isinstance(policy, dict) or set(policy) - {'autoExecute', 'targets'}
            or type(policy.get('autoExecute', False)) is not bool):
        raise ValueError('taskPolicy 只接受布尔值 autoExecute 和 targets。')
    entries = policy.get('targets', {})
    if not isinstance(entries, dict) or len(entries) > 64 or (policy.get('autoExecute') and not entries):
        raise ValueError('自动修正需要事先指定允许的文案文件。')
    for alias, spec in entries.items():
        if (not mapping_text(alias) or not isinstance(spec, dict) or set(spec) != {'route', 'file'}
                or not isinstance(spec['route'], str) or len(routes.get(spec['route'], ())) != 1):
            raise ValueError('文案目标只能使用明确的单组件派单选项。')
        path = spec['file']
        if (not isinstance(path, str) or len(path) > 240 or not all(map(component_segment, path.split('/')))
                or Path(path).suffix.lower() not in ('.md', '.txt') or Path(path).name.lower() in
                ('agents.md', 'claude.md', 'gemini.md', 'copilot-instructions.md')):
            raise ValueError('文案目标需要组件内单个普通 Markdown 或纯文本文件。')


@dataclass(frozen=True)
class Decision:
    mode: str
    reason: str = ''
    advice: str = ''


@dataclass(frozen=True)
class Edit:
    component: str
    path: str
    old: str
    new: str


def candidate(task, policy, routes):
    """Recompute from the original record and local policy, including on a remote worker."""
    if (not task.ready or task.immediate or task.review or task.acceptance or task.for_check
            or json.loads(task.notes) or RISK.search(task.title + task.area)):
        return None
    match = EDIT.fullmatch(task.title)
    if not match or match['old'].strip() != match['old'] or match['new'].strip() != match['new']:
        return None
    if match['old'] == match['new']:
        return None
    spec = policy.get('targets', {}).get(match['target'])
    if not spec or task.route and task.route != spec['route']:
        return None
    component, = routes[spec['route']]
    return Edit(component, spec['file'], match['old'], match['new'])


def classify(task):
    from bridge_mapping_ai import _ask, _object
    notes = json.loads(task.notes)
    data = {'title': task.title, 'module': task.area, 'scope': task.route, 'acceptance': task.acceptance,
            'detail': notes.get('进度说明' if task.source == '研发' else '备注', '')}
    schema = _object(action={'type': 'string', 'enum': ['simple', 'review', 'clarify']},
                     reason={'type': 'string'}, **{k: {'type': 'boolean'} for k in CRITERIA})
    answer = _ask('给出处理建议。simple 仅用于明确、范围有限、可验证且易撤销的单处文案改字。'
                  '涉及权限或有风险选 review，目标不明确选 clarify。依次判断 clear、bounded、verifiable、'
                  'reversible。不确定视为否。reason 用 40 字内中文说一句理由或澄清问题，不复述敏感内容。', data, schema)
    if (answer['action'] not in ('simple', 'review', 'clarify') or not mapping_text(answer['reason'])
            or any(type(answer[k]) is not bool for k in CRITERIA)):
        raise ValueError('AI 建议无效。')
    return answer


def decide(task, policy, routes):
    if task.immediate:
        return Decision('accept' if task.for_check else 'execute')
    if policy is None or task.for_check or task.route == '仅设计' or not task.ready:
        return Decision('review')
    if RISK.search(task.title + task.area + task.notes + task.acceptance):
        return Decision('review', '待评审 · 涉及权限、数据或运行环境')
    if re.search('只读|只评审|仅评审|先评审|不执行|不修改|暂缓|不要改', task.title + task.notes + task.acceptance):
        return Decision('review', '按要求仅评审')
    try:
        answer = classify(task)
    except (OSError, RuntimeError, TypeError, ValueError, KeyError):
        return Decision('review', '待评审 · AI 建议不可用')
    # Model prose stays in the read-only handoff. Only fixed operator messages reach the table.
    if answer['action'] == 'clarify':
        return Decision('review', '待确认 · 请补充目标、范围和验收标准', answer['reason'])
    if answer['action'] != 'simple' or not all(answer[k] is True for k in CRITERIA):
        return Decision('review', '待评审 · AI 未确认范围、可验证性或可撤销性', answer['reason'])
    if not candidate(task, policy, routes):
        return Decision('review', '待评审 · 不符合本机单处文案授权', answer['reason'])
    if not policy.get('autoExecute'):
        return Decision('review', '建议修正文案 · 目标明确，自动执行未开启', answer['reason'])
    return Decision('simple', '单处文案 · 范围已授权且可验证、可撤销', answer['reason'])


class Blocked(RuntimeError):
    """A fixed, non-sensitive reason safe to report."""


def edit_file(folder, edit, pins, version, guard):
    """Make one exact replacement. Use no commands or paths supplied by the model."""
    from bridge_sessions import component_location, git
    tree = folder / edit.component
    path = folder / component_location(edit.component) / edit.path
    relative = path.relative_to(tree).as_posix()
    evidence = folder / f'文案检查-{version}.json'
    audit = {'component': edit.component, 'path': relative, 'pin': pins[edit.component], 'status': '待核对'}

    def checked_bytes():
        node = folder
        for part in path.relative_to(folder).parts:
            node /= part
            if node.is_symlink() or node.is_junction():
                raise Blocked('目标路径包含链接')
        if not path.is_file() or not path.resolve().is_relative_to(tree.resolve()):
            raise Blocked('目标不存在或超出组件范围')
        info = path.stat()
        if info.st_nlink != 1 or info.st_size > 1024 * 1024:
            raise Blocked('目标不是允许大小的独立文件')
        if (git(tree, 'rev-parse', 'HEAD') != pins[edit.component] or git(tree, 'status', '--porcelain')
                or not git(tree, 'ls-files', '--stage', '--', relative).startswith('100644 ')):
            raise Blocked('文件未受版本控制、存在本机修改或版本变化')
        return path.read_bytes()

    with evidence.open('x', encoding='utf-8') as stream:
        json.dump(audit, stream, ensure_ascii=False)
    try:
        original = checked_bytes()
        if b'\0' in original:
            raise Blocked('目标不是纯文本')
        body = original.decode('utf-8')
        if body.find(edit.old) < 0 or body.find(edit.old) != body.rfind(edit.old):
            raise Blocked('旧文案没有唯一匹配')
        changed = body.replace(edit.old, edit.new, 1).encode('utf-8')
        audit.update(before=sha256(original).hexdigest(), after=sha256(changed).hexdigest())
        guard()
        if checked_bytes() != original:
            raise Blocked('写入前目标内容变化')
        tmp = NamedTemporaryFile(dir=path.parent, delete=False)
        try:
            with tmp:
                tmp.write(changed)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.chmod(tmp.name, stat.S_IMODE(path.stat().st_mode))
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
        if (path.read_bytes() != changed or git(tree, 'rev-parse', 'HEAD') != pins[edit.component]
                or git(tree, 'diff', '--no-ext-diff', '--no-textconv', '--name-only', '-z', 'HEAD') != relative + '\0'
                or git(tree, 'ls-files', '--others', '--exclude-standard')):
            raise Blocked('变更超出预期或内容校验失败')
        # A preserved CRLF in a repository without text normalization is not a trailing space.
        git(tree, '-c', 'core.whitespace=cr-at-eol', 'diff', '--no-ext-diff', '--no-textconv',
            '--check', 'HEAD', '--', relative)
        audit['status'] = '检查通过'
    except Blocked as error:
        audit['status'] = str(error)
        raise
    except (OSError, RuntimeError, UnicodeError) as error:
        audit['status'] = '本机文件或 Git 检查失败'
        raise Blocked(audit['status']) from error
    finally:
        evidence.write_text(json.dumps(audit, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
