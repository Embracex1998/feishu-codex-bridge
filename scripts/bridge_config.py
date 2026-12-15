# SPDX-License-Identifier: AGPL-3.0-only
"""Machine-local inputs. The coordinator, baseline and bridge may be three different roots."""
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from bridge_schema import mapping_binding, string_list, unique_keys, validate_mapping
from bridge_policy import validate_policy
from bridge_devices import validate_devices
import bridge_autofill

ROOT = Path(__file__).resolve().parents[1]
PROFILE_FILE = ROOT / 'bridge.local.json'
SOURCES = {'研发', '测试'}
DEFAULT_ROLES = ('index', 'desktop', 'server')
DEFAULT_ROUTES = {'仅设计': (), '客户端开发': ('desktop',), '服务端开发': ('server',), '双端开发': ('desktop', 'server')}


def roles(data):
    if 'mapping' not in data:
        return DEFAULT_ROLES
    return ('index', *sorted(data['mapping']['components']))


def routes(data):
    if 'mapping' not in data:
        return DEFAULT_ROUTES
    return {'仅设计': (), **{label: tuple(names) for label, names in data['mapping']['routes'].items()}}


def relative_path(value, *, pattern=False):
    if pattern:
        value = value.removeprefix(':(exclude)')
    return (not value.startswith(('/', '-', '~')) and not any(ch in value for ch in ':\\')
            and not any(part in ('', '.', '..', '.git') for part in value.casefold().split('/'))
            and (pattern or not any(ch in value for ch in '*?[]')))


def validate_customization(data):
    prefix = data.get('worktreePrefix', 'bridge')
    if not isinstance(prefix, str) or not re.fullmatch('[a-z][a-z0-9-]{0,23}', prefix):
        raise ValueError('worktreePrefix 应为小写字母开头的短名称。')
    if 'mapping' in data:
        validate_mapping(data['mapping'])
        if 'repositories' in data:
            raise ValueError('自定义 mapping 已定义组件路径，请移除旧 repositories。')
    layout = data.get('repositories', {})
    if not isinstance(layout, dict) or not set(layout).issubset(DEFAULT_ROLES):
        raise ValueError('repositories 需要按仓库角色配置目录名。')
    names = [layout.get(role, role) for role in DEFAULT_ROLES]
    if (not string_list(names) or any(not re.fullmatch('[a-zA-Z0-9_][a-zA-Z0-9_.-]*', n)
                                     or n.endswith('.') for n in names)
            or len({n.casefold() for n in names}) != len(names)):
        raise ValueError('三个仓库必须使用不同的单层目录名。')
    docs = data.get('documents', ['AGENTS.md', 'README.md'])
    if not string_list(docs) or not all(relative_path(path) for path in docs):
        raise ValueError('documents 应为仓库内文档的相对路径。')
    review = data.get('review', {})
    if not isinstance(review, dict) or not isinstance(review.get('topics', []), list):
        raise ValueError('review.topics 需要提供列表。')
    topics = [*review.get('topics', [])]
    if 'fallback' in review:
        topics.append(review['fallback'])
    for topic in topics:
        if not isinstance(topic, dict) or not all(string_list(topic.get(k)) for k in ('match', 'terms')):
            raise ValueError('审查主题需要 match 与 terms 两组固定短语。')
    if 'boost' in review and review['boost'] != [] and not string_list(review['boost']):
        raise ValueError('review.boost 应为关键词列表。')
    paths = review.get('paths', {})
    if not isinstance(paths, dict) or not set(paths).issubset(roles(data)):
        raise ValueError('review.paths 需要按仓库角色提供检索范围。')
    for patterns in paths.values():
        if (not string_list(patterns) or not all(relative_path(p, pattern=True) for p in patterns)
                or all(p.startswith(':(exclude)') for p in patterns)):
            raise ValueError('检索范围必须包含仓库内的正向路径。')


def validate_targets(targets):
    if not isinstance(targets, dict) or set(targets) != SOURCES:
        raise ValueError('targets 必须分别配置研发和测试两张表。')
    for name, pair in targets.items():
        if (not isinstance(pair, list) or len(pair) != 2 or not all(isinstance(x, str) for x in pair)
                or not re.fullmatch('[A-Za-z0-9]+', pair[0]) or not re.fullmatch('tbl[A-Za-z0-9]+', pair[1])):
            raise ValueError(f'{name} 配置需要有效的 Base token 和表 ID。')
    if targets['研发'] == targets['测试']:
        raise ValueError('研发与测试不能指向同一张表。')
    return targets


def read_profile(path):
    data = json.loads(path.read_text(encoding='utf-8-sig'), object_pairs_hook=unique_keys)
    return validate_profile(data)


def validate_profile(data):
    if not isinstance(data, dict) or not isinstance(data.get('project'), str):
        raise ValueError('请在 bridge.local.json 配置业务项目绝对路径。')
    project = Path(data['project'])
    if not project.is_absolute() or project.resolve() == ROOT:
        raise ValueError('project 应为独立的 Codex 业务项目绝对路径。')
    validate_devices(data)
    if 'worker' not in data or 'coordinator' in data or 'targets' in data:
        validate_targets(data.get('targets'))
    validate_customization(data)
    if 'autoFill' in data:
        if 'worker' in data and 'coordinator' not in data:
            raise ValueError('请只在协调端配置 autoFill。')
        bridge_autofill.validate(data['autoFill'])
    if 'taskPolicy' in data:
        validate_policy(data['taskPolicy'], routes(data))
    progress = data.get('gitProgress', {})
    if not isinstance(progress, dict) or not isinstance(progress.get('links', False), bool):
        raise ValueError('gitProgress 配置无效。')
    branches = progress.get('branches', {})
    if not isinstance(branches, dict) or not set(branches).issubset(roles(data)):
        raise ValueError('Git 进度只跟踪已知的业务仓库。')
    for names in branches.values():
        if not isinstance(names, list) or not names or any(
                not isinstance(b, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/-]{0,150}', b)
                or '..' in b or b.startswith('codex/' + data.get('worktreePrefix', 'bridge') + '-task-') for b in names):
            raise ValueError('请填写明确的目标分支，不能使用任务分支或通配符。')
    links = data.get('links', {})
    if not isinstance(links, dict) or not set(links).issubset(SOURCES):
        raise ValueError('links 仅支持研发和测试的表格链接。')
    for value in links.values():
        if not isinstance(value, str):
            raise ValueError('表格链接必须是字符串。')
        url = urlsplit(value)
        if value and (url.scheme != 'https' or not url.hostname or url.username is not None):
            raise ValueError('表格链接请使用不含登录信息的 HTTPS 地址。')
    for key in ('name', 'context', 'instructions'):
        if not isinstance(data.get(key, ''), str):
            raise ValueError(f'{key} 必须是字符串。')
    folder = data.get('stateFolder', 'FeishuCodexBridge')
    if not isinstance(folder, str) or not re.fullmatch('[A-Za-z][A-Za-z0-9_-]{0,47}', folder):
        raise ValueError('stateFolder 只接受本机应用数据目录下的单个目录名。')
    return data


PROFILE = read_profile(PROFILE_FILE) if PROFILE_FILE.is_file() else {}
MAPPING = PROFILE.get('mapping', {})
COMPONENTS = MAPPING.get('components', {})
ROLES = roles(PROFILE)
ROUTES = routes(PROFILE)
PREFIX = PROFILE.get('worktreePrefix', 'bridge')
DOCUMENTS = PROFILE.get('documents', ['AGENTS.md', 'README.md'])
REPOS = ({'index': '.', **{key: spec['path'] for key, spec in COMPONENTS.items()}} if MAPPING else
         {role: PROFILE.get('repositories', {}).get(role, role) for role in ROLES})
HOME = Path(os.environ.get('LOCALAPPDATA', Path.home())) / PROFILE.get('stateFolder', 'FeishuCodexBridge')


def require_profile():
    if not PROFILE:
        raise RuntimeError('请将 bridge.example.json 复制为 bridge.local.json 并填写本机配置。')
    if not Path(PROFILE['project']).is_dir():
        raise RuntimeError('业务项目目录不存在，请检查 bridge.local.json 的 project。')
    return PROFILE


def check_binding(cfg):
    profile = require_profile()
    if ('worker' in profile and 'coordinator' not in profile
            or Path(cfg['project']).resolve() != Path(profile['project']).resolve()
            or cfg.get('mappingBinding') != mapping_binding(profile.get('mapping'))
            or cfg.get('worktreePrefix', PREFIX) != PREFIX or cfg.get('repositories', REPOS) != REPOS
            or cfg.get('coordinator') != profile.get('coordinator', {}).get('projectId')
            or not profile.get('targets') or cfg['targets'] != profile['targets']):
        raise RuntimeError('业务项目、派单映射或飞书来源与初始化记录不一致，拒绝复用派单历史。')
