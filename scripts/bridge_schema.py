# SPDX-License-Identifier: AGPL-3.0-only
"""Shared mapping schema. Drafts can be validated without loading a live Feishu profile."""
import hashlib
import json
from pathlib import PureWindowsPath
import re


def unique_keys(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError('JSON 中存在重复字段，请核对配置。')
        data[key] = value
    return data


def mapping_text(value):
    return (isinstance(value, str) and 0 < len(value) <= 48 and value == ' '.join(value.split())
            and value.isprintable())


def component_segment(name):
    return (bool(re.fullmatch(r'[a-zA-Z0-9_\u4e00-\u9fff][a-zA-Z0-9_. \u4e00-\u9fff-]*', name))
            and not name.endswith(('.', ' ')) and not PureWindowsPath(name).is_reserved())


def validate_mapping(mapping):
    if not isinstance(mapping, dict) or set(mapping) != {'components', 'routes'}:
        raise ValueError('mapping 需要 components 和 routes。')
    components, routes = mapping['components'], mapping['routes']
    if not isinstance(components, dict) or not 1 <= len(components) <= 64:
        raise ValueError('请配置 1 至 64 个组件。')
    paths = []
    for key, spec in components.items():
        if (not isinstance(key, str) or not re.fullmatch('[a-z][a-z0-9_-]{0,39}', key)
                or key in ('index', 'started', 'receipts') or PureWindowsPath(key).is_reserved()):
            raise ValueError('组件 ID 请使用小写字母开头的短名称，避开保留名。')
        if (not isinstance(spec, dict) or set(spec) - {'path', 'kind', 'name', 'keywords', 'stack'}
                or spec.get('kind') not in ('repository', 'directory') or not mapping_text(spec.get('name'))):
            raise ValueError(f'请核对 {key} 组件的类型、名称和字段。')
        path = spec.get('path')
        if (not isinstance(path, str) or len(path) > 240
                or (path == '.' and spec['kind'] != 'directory')
                or (path != '.' and not all(map(component_segment, path.split('/'))))):
            raise ValueError(f'{key} 需要安全的仓库内相对路径。')
        location = PureWindowsPath(path.casefold())
        if any(location.is_relative_to(p) or p.is_relative_to(location) for p in paths):
            raise ValueError('映射路径不能重复或相互包含。')
        paths.append(location)
        for field in ('keywords', 'stack'):
            terms = spec.get(field, [])
            if (not isinstance(terms, list) or len(terms) > 20 or not all(map(mapping_text, terms))
                    or (field == 'keywords' and not terms)):
                raise ValueError(f'请核对 {key} 的 {field} 列表。')
    if not isinstance(routes, dict) or not 1 <= len(routes) <= 256:
        raise ValueError('需要 1 至 256 个派单选项。')
    for label, names in routes.items():
        if (not mapping_text(label) or label in ('仅设计', '提交验收') or '立即执行' in label or '、' in label
                or not string_list(names) or len(set(names)) != len(names) or not set(names) <= components.keys()):
            raise ValueError('派单选项含保留名、未知或重复组件，请核对 routes。')


def mapping_binding(mapping):
    """Only changes affecting the scope of an authorized release invalidate the binding."""
    if not mapping:
        return None
    shape = {key: (spec['kind'], spec['path']) for key, spec in mapping['components'].items()}
    return hashlib.sha256(json.dumps([shape, mapping['routes']], sort_keys=True).encode()).hexdigest()


def string_list(items):
    return (isinstance(items, list) and bool(items) and all(isinstance(s, str) and s.strip()
            and len(s) <= 256 and not re.search(r'[\x00-\x1f]', s) for s in items))
