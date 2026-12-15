# SPDX-License-Identifier: AGPL-3.0-only
"""Advisory scope only. Never alter the publication, dispatch route or permissions."""
import json
import re
import subprocess
from unicodedata import normalize


def _key(text):
    return normalize('NFKC', text).casefold()


def _literal(term):
    # Keep API in “修复API接口”, but never infer it from “rapid”.
    left = r'(?<![a-z0-9_])' if re.match('[a-z0-9_]', term) else ''
    right = r'(?![a-z0-9_])' if re.search('[a-z0-9_]$', term) else ''
    return left + re.escape(term) + right


def _matches(aliases, text):
    if not aliases:
        return
    pattern = '|'.join(_literal(term) for term in sorted(aliases, key=len, reverse=True))
    previous, specific = 0, False
    for hit in re.finditer(pattern, text):
        if re.search(r'[\n,，。；、;和与或]|以及', text[previous:hit.start()]):
            specific = False
        previous = hit.end()
        # Avoid adding the default web component for “管理后台页面” or “移动端按钮”.
        if hit[0] not in ('页面', '按钮', '界面'):
            specific = True
        elif specific:
            continue
        yield hit[0]


def _local(mapping, title, area, detail):
    """Match the longest local aliases first. A shared alias alone is inconclusive."""
    aliases = {}
    for name, component in mapping.get('components', {}).items():
        for word in (name, component['name'], *component['keywords']):
            aliases.setdefault(_key(word), set()).add(frozenset([name]))
    for label, names in mapping.get('routes', {}).items():
        aliases.setdefault(_key(label), set()).add(frozenset(names))

    text = _key('\n'.join([title, area, detail]))
    hits = dict.fromkeys(_matches(aliases, text))
    if not hits:
        return {'components': [], 'reason': '未匹配到组件，范围待确认'}
    chosen = set()
    for term in hits:
        if len(aliases[term]) == 1:
            chosen.update(next(iter(aliases[term])))
    for term in hits:
        if not any(names <= chosen for names in aliases[term]):
            return {'components': [], 'reason': f'“{term}”对应多个组件，范围待确认'}
    if (re.search(r'不改|不涉及|不包含|不动|无需修改|排除|不要改', text)
            or len(chosen) > 1 and re.search(r'或|还是|\bor\b', text)):
        return {'components': [], 'reason': '描述中包含排除或备选范围，请确认具体组件'}
    names = [name for name in mapping['components'] if name in chosen]
    return {'components': names, 'reason': '匹配关键词 ' + '、'.join(list(hits)[:4])}


def suggest(mapping, title, area='', detail='', *, ai=False):
    if ai:
        from bridge_mapping_ai import recommend
        try:
            return recommend(mapping, title, area, detail)
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError):
            result = _local(mapping, title, area, detail)
            result['reason'] = 'AI 推荐失败，已使用本地规则。' + result['reason']
            return result
    return _local(mapping, title, area, detail)


def task_suggestion(task, mapping, *, ai=False):
    if task.route:
        if task.route in ('仅设计', '提交验收'):
            return {'components': [], 'reason': '已指定' + task.route + '，不推断开发范围'}
        names = mapping['routes'].get(task.route)
        if not names:
            return {'components': [], 'reason': '派单选项未配置，请核对映射'}
        return {'components': list(names), 'reason': '按已选派单范围映射'}

    field = '进度说明' if task.source == '研发' else '备注'
    detail = json.loads(task.notes).get(field, '')
    return suggest(mapping, task.title, task.area, detail, ai=ai)
