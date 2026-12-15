# SPDX-License-Identifier: AGPL-3.0-only
"""Read the project's two Feishu sources. This command never claims or edits a row."""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field as data_field
import hashlib
import json
import re
import subprocess
import sys
from typing import Callable

from bridge_config import MAPPING, PROFILE, ROUTES, require_profile
from bridge_suggest import task_suggestion
from bridge_policy import decide
from bridge_devices import alias
import bridge_autofill as fill
from bridge_platform import require_tool

ASSIGN = 'Codex 派单'
ACCEPT = '提交验收'
RELEASE_FIELDS = ('发布状态', '发布时间', '发布人', 'Codex 执行状态', 'Codex 会话')
DEV_FIELDS = ('阶段/任务', '状态', '所属模块', '责任人', '依赖', '验收标准', '进度说明', '版本号',
              '计划完成', '关联阶段', '关联问题', ASSIGN, *RELEASE_FIELDS)
TEST_FIELDS = ('问题描述', '验收状态', '类型', '研发回复', '备注', '图片', '提出日期', '解决日期',
               '父记录', ASSIGN, *RELEASE_FIELDS)
SOURCE_FIELDS = {'研发': DEV_FIELDS, '测试': TEST_FIELDS}
ASSIGNEES = ('指定电脑', '指定 Agent')
RECORD_ID = re.compile(r'rec[A-Za-z0-9]+')
PAGE_SIZE = 200

# Accept an instruction at a line/clause boundary, not a substring of a sentence.
_IMMEDIATE = re.compile(
    r'(?:^|[，,。；;！!])\s*(?:请\s*)?(?:【\s*立即执行\s*】|立即执行(?=\s*(?:[：:，,。；;！!]|$)))'
    r'|(?<=\s)【\s*立即执行\s*】\s*$'
)
_REVIEW_ONLY = re.compile(
    r'禁止|严禁|切勿|请勿|勿执行|不要|不可|不准|不许|不允许|不应|不得|不能|不必|不需要|无需|无须|'
    r'暂不|先不|不执行|不实施|不改|不动|不做|不开发|不落地|不接受|不授权|不批准|别动|别执行|'
    r'暂停|暂缓|撤回|取消执行|推迟|稍后|尚未确认|(?:待|先|等待)(?:确认|批准|审批|同意|评审|授权)|等我|'
    r'是否|能否|可否|可以吗|行不行|[?？]|立即执行】?[吗么呢]|'
    r'如果|假如|若|条件|除非|只要|一旦|否则|有空再|有时间再|才(?:可|能|允许|执行)|'
    r'(?:通过|审批|评审|验证|验收|同意|批准|确认|授权|完成|解决|结束|满足|允许|上线|发布|准备好)(?:之|以)?后|'
    r'(?:仅|只|先)(?:限|需|要|能|做|作|进行|允许|提供|给|出|生成|输出){0,2}'
    r'(?:只读|评审|审查|调研|研究|分析|看|讨论|评估|方案|设计|建议|检查|核对|报告|结论)|'
    r'只读|只看|仅供|示例|举例|例如|比如|引用|样例|范例|原话|按钮文案|文案为|文案是|'
    r'立即执行】?(?:的)?(?:按钮|选项|标签|文案|字样|字段|作为|这几个字)|'
    r'(?:点击|单击|按钮|文案|文字|标题|示范|例子|示意|写成|改成|改为|显示|输入|提示|链接|命名)(?:是|为)?[：:]?【?立即执行'
)
_QUOTED = re.compile(r'''[“‘「『"'`][^“”‘’「」『』"'`]*立即执行|```|~~~''')


@dataclass(frozen=True)
class Task:
    source: str
    id: str
    title: str
    status: str
    area: str
    review: str
    acceptance: str
    link: str
    route: str
    notes: str
    release: str = '草稿'
    stamp: str = ''
    publisher: str = ''
    progress: str = ''
    session: str = ''
    digest: str = ''
    immediate: bool = False
    device: str = ''
    agent: str = ''
    cells: dict = data_field(default_factory=dict)
    core: str = ''
    prior_digest: str = ''

    @property
    def published(self):
        return self.release == '已发布' and bool(self.stamp and self.publisher)

    @property
    def ready(self):
        # Publication is the dispatch action. A blank scope is review-only.
        return (self.published and bool(self.title) and not self.review and
                (self.route in ROUTES or (not self.route and not self.immediate)))

    @property
    def for_check(self):
        return self.published and self.route == ACCEPT and not self.review


def cli_path() -> str:
    return require_tool('lark-cli')


def lark(*args):
    try:
        result = subprocess.run([cli_path(), *args, '--as', 'user', '--format', 'json'],
                                capture_output=True, encoding='utf-8', errors='replace', timeout=60,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except subprocess.TimeoutExpired:
        # TimeoutExpired includes CLI arguments such as table tokens and write payloads.
        raise RuntimeError('飞书命令超时，请稍后重试。') from None
    if result.returncode:
        raise RuntimeError(f'飞书读取失败（{args[0]} {args[1]}），请检查当前账号权限或连接。')
    reply = json.loads(result.stdout)
    if not reply.get('ok') or not isinstance(reply.get('data'), dict):
        raise RuntimeError('飞书响应缺少数据，已停止读取。')
    return reply['data']


def rows(read: Callable, base: str, table: str, fields: tuple[str, ...]):
    if not re.fullmatch(r'[A-Za-z0-9]+', base) or not re.fullmatch(r'tbl[A-Za-z0-9]+', table):
        raise ValueError('无法确认表格标识。')
    args = ['base', '+record-list', '--base-token', base, '--table-id', table]
    for field in fields:
        args.extend(('--field-id', field))
    seen = set()
    revision = None
    offset = 0
    while True:
        page = read(*args, '--offset', str(offset), '--limit', str(PAGE_SIZE))
        columns = page['fields']
        if not set(fields).issubset(columns) or len(columns) != len(set(columns)):
            raise ValueError('飞书列名已变化，请核对原表。')
        if offset and revision != page.get('rev'):
            raise ValueError('翻页过程中表格被修改，请重新读取。')
        revision = page.get('rev')
        for id_, data in zip(page['record_id_list'], page['data'], strict=True):
            if not RECORD_ID.fullmatch(id_) or id_ in seen:
                raise ValueError('记录标识无效或重复，请重新读取。')
            seen.add(id_)
            yield id_, dict(zip(columns, data, strict=True))
        if page['has_more'] is False:
            return
        if page['has_more'] is not True or not page['data']:
            raise ValueError('无法确认记录是否完整。')
        offset += len(page['data'])


def text(value):
    if value is None:
        return ''
    if isinstance(value, list):
        return '、'.join(text(item) for item in value)
    if not isinstance(value, str):
        raise ValueError('任务字段格式已变化，请核对原表。')
    return ' '.join(value.split())


def immediate_requested(title, description=None) -> bool:
    """Only explicit directives in the two original author fields can enable implementation."""
    parts = []
    for field in (title, description):
        if field is None:
            continue
        for part in field if isinstance(field, list) else [field]:
            if not isinstance(part, str):
                return False
            parts.append(part)
    raw = '\n'.join(parts)
    count = raw.count('立即执行')
    if not count or _REVIEW_ONLY.search(''.join(raw.split())):
        return False
    # Quoted examples, code blocks or a second, non-imperative use make the request ambiguous.
    if _QUOTED.search(raw):
        return False
    return sum(1 for line in raw.splitlines() for _ in _IMMEDIATE.finditer(line)) == count


def resolve_targets():
    profile = require_profile()
    if 'targets' not in profile or 'worker' in profile and 'coordinator' not in profile:
        raise RuntimeError('执行端不读取飞书，请在协调端核对原表。')
    return profile['targets']


def fields(source):
    base = base_fields(source)
    extra = PROFILE.get('autoFill', {}).get(source, {})
    if set(extra).intersection(base) - {'验收标准', '所属模块', '类型'}:
        raise ValueError('原表控制列不允许自动补全。')
    return base + tuple(k for k in extra if k not in base)


def base_fields(source):
    return SOURCE_FIELDS[source] + (ASSIGNEES if 'coordinator' in PROFILE else ())


def field_report(read, source, base, table):
    """Report only required column names and configured fill types, never record data or IDs."""
    required = fields(source)
    result = read('base', '+field-list', '--base-token', base, '--table-id', table)
    columns = result.get('fields')
    if (not isinstance(columns, list) or result.get('total', len(columns)) != len(columns)
            or not all(isinstance(c, dict) and isinstance(c.get('name'), str) for c in columns)):
        raise ValueError(f'{source} 表字段清单不完整，请核对表格权限和字段。')
    lookup = {c['name']: c for c in columns}
    if len(lookup) != len(columns):
        raise ValueError(f'{source} 表字段重名，无法唯一识别。')
    issues = [f'缺少列 {name}' for name in required if name not in lookup]
    enabled = {}
    for name, rule in PROFILE.get('autoFill', {}).get(source, {}).items():
        if name in lookup:
            enabled[name] = lookup[name].get('type')
            if problem := fill.field_problem(name, rule, lookup[name]):
                issues.append(problem)
    return dict(ok=not issues, total=len(columns), required=len(required), autoFill=enabled, problems=issues)


def token(task, rev):
    raw = json.dumps([task.source, task.id, task.publisher, task.stamp, task.digest, rev])
    return hashlib.sha256(raw.encode()).hexdigest()


def image_metadata(value):
    """Never copy expiring download URLs into handoffs or compare them for edits."""
    if not value:
        return []
    attachments = value if isinstance(value, list) else [value]
    images = []
    for part in attachments:
        if isinstance(part, dict):
            token = part.get('file_token') or part.get('fileToken') or part.get('token')
            images.append({'token': token, 'name': part.get('name'), 'size': part.get('size')})
        elif isinstance(part, str) and re.fullmatch('[A-Za-z0-9_-]+', part):
            images.append({'token': part})
        else:
            images.append({'token': None})
    return images


def task_from_record(source, id_, rec):
    release = text(rec['发布状态']) or '草稿'
    title_field, detail_field = ('阶段/任务', '进度说明') if source == '研发' else ('问题描述', '备注')
    title = text(rec[title_field])
    if not title and release != '已发布':
        return None
    route = text(rec[ASSIGN])
    people = rec['发布人']
    publisher = ''
    if isinstance(people, list) and len(people) == 1 and isinstance(people[0], dict):
        identifier = people[0].get('id')
        if isinstance(identifier, str):
            publisher = identifier.strip()
    value = rec['发布时间']
    stamp = str(value).strip() if type(value) in (str, int, float) else ''
    business = {k: rec[k] for k in fields(source) if k not in RELEASE_FIELDS}
    if source == '测试':
        business['图片'] = image_metadata(business['图片'])
    cells = {k: fill.cell(business[k]) for k in PROFILE.get('autoFill', {}).get(source, {})}
    core = fill.fingerprint({k: v for k, v in business.items() if k not in cells})
    digest = fill.digest(core, cells)
    # Retain the original field representations (including select lists) for old receipts only.
    prior_digest = fill.fingerprint({k: business[k] for k in base_fields(source)
                                     if k in business}) if cells else ''
    review = []
    device, agent = (text(business.get(name)) for name in ASSIGNEES)
    if any(v and not alias(v) for v in (device, agent)):
        review.append('指派列仅接受单个已登记别名')
    link = PROFILE.get('links', {}).get(source, '')
    if source == '研发':
        area, acceptance = text(rec['所属模块']), text(rec['验收标准'])
        state = text(rec['状态'])
        if route == ACCEPT:
            if state == '延期':
                review.append('延期')
        else:
            if state not in ('未开始', ''):
                review.append(state)
            if not state and not route and release != '已发布':
                review.append('未填状态')
            if rec['责任人']:
                review.append('已有责任人')
            if not route and text(rec['依赖']):
                review.append('有依赖需核对')
            if route != '仅设计' and (area == '部署运维' or '现场' in title):
                review.append('现场或运维事项')
        notes = {key: text(rec[key]) for key in ('依赖', '进度说明', '版本号') if rec[key]}
    else:
        area, acceptance = text(rec['类型']), ''
        state = text(rec['验收状态'])
        if (state != '待解决' and (route != ACCEPT or state == '暂不')
                and not (release == '已发布' and not state)):
            review.append(state or '未填验收状态')
        if not review and not route and text(rec['研发回复']):
            review.append('已有研发回复，先核对')
        notes = {key: text(rec[key]) for key in ('研发回复', '备注') if rec[key]}
        if business['图片']:
            # Identity is used for the local edit digest, never passed to the model.
            notes['图片'] = [{k: v for k, v in image.items() if k in ('name', 'size')}
                             for image in business['图片']]
    if not title:
        review.append('缺少任务标题' if source == '研发' else '缺少问题描述')
    extra = {k: v for k, v in cells.items() if v and k not in SOURCE_FIELDS[source]}
    if extra:
        notes['补充业务资料（可能由 AI 生成，需核实）'] = extra
    return Task(source, id_, title, state, area, '、'.join(review), acceptance, link, route,
                json.dumps(notes, ensure_ascii=False), release=release, stamp=stamp, publisher=publisher,
                progress=text(rec['Codex 执行状态']), session=text(rec['Codex 会话']), digest=digest,
                immediate=bool(route) and immediate_requested(rec[title_field], rec[detail_field]),
                device=device, agent=agent, cells=cells, core=core if cells else '', prior_digest=prior_digest)


def fetch(read=lark, *, targets=None):
    if targets is None:
        targets = resolve_targets()
    if not set(targets).issubset(SOURCE_FIELDS):
        raise ValueError('无法识别的飞书任务来源。')
    items = []
    for source, (base, table) in targets.items():
        if source in PROFILE.get('autoFill', {}):
            # The scanner reuses fetch for the final re-read before sending a generated patch.
            report = field_report(read, source, base, table)
            if not report['ok']:
                raise ValueError(f'{source} 表补全配置不匹配。' + '、'.join(report['problems']))
        for id_, rec in rows(read, base, table, fields(source)):
            task = task_from_record(source, id_, rec)
            if task is not None:
                items.append(task)
    return items


def main():
    parser = argparse.ArgumentParser(description='只读核对飞书研发任务和测试问题，不派单、不回写。')
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument('--all', action='store_true', help='也列出在途、已处理及待确认项')
    scope.add_argument('--record', help='仅预览指定记录 ID，可查看草稿')
    scope.add_argument('--check-fields', action='store_true', help='仅读取字段定义，核对必需列与补全配置')
    parser.add_argument('--ai', action='store_true',
                        help='配合 --record，将该条未派单任务的标题、模块、说明与映射交给 Codex 推荐范围')
    parser.add_argument('--decision', action='store_true', help='配合 --record 按 taskPolicy 预览处理建议，可能请求模型')
    parser.add_argument('--fill', action='store_true', help='配合 --record 预览原行空白业务列的 AI 补全，不写入')
    parser.add_argument('--json', action='store_true', help='按 JSON 输出')
    args = parser.parse_args()
    if args.ai and not (args.record and MAPPING):
        parser.error('--ai 需要已确认的项目映射和 --record 记录 ID。')
    if args.decision and (not args.record or 'taskPolicy' not in PROFILE):
        parser.error('--decision 需要 taskPolicy 和 --record 记录 ID。')
    if args.fill and (not args.record or 'autoFill' not in PROFILE):
        parser.error('--fill 需要 autoFill 和 --record 记录 ID。')
    if args.record is not None and not RECORD_ID.fullmatch(args.record):
        parser.error('--record 需要有效的记录 ID。')
    if args.check_fields:
        reports = {source: field_report(lark, source, *pair) for source, pair in resolve_targets().items()}
        if args.json:
            print(json.dumps(reports, ensure_ascii=False, indent=2))
        else:
            for source, report in reports.items():
                print(f"{source} · 共 {report['total']} 列 · 需要 {report['required']} 列 · "
                      + ('字段匹配' if report['ok'] else '、'.join(report['problems'])))
        if not all(report['ok'] for report in reports.values()):
            raise SystemExit(1)
        return
    items = fetch()
    if args.record:
        selected = [item for item in items if item.id == args.record]
        if len(selected) != 1:
            raise ValueError('记录不存在或无法唯一识别。')
    else:
        selected = [item for item in items if args.all or item.route or item.release == '已发布']
    decision = decide(selected[0], PROFILE['taskPolicy'], ROUTES) if args.decision else None
    if args.fill and not selected[0].cells:
        parser.error('此来源没有启用 autoFill。')
    proposal = fill.suggest(selected[0], PROFILE['autoFill'][selected[0].source]) if args.fill else None
    if args.json:
        rows = [asdict(t) for t in selected]
        if proposal is not None:
            rows[0]['autoFill'] = proposal
        if decision:
            rows[0]['decision'] = asdict(decision)
        if MAPPING:
            for row, task in zip(rows, selected):
                row['suggestion'] = task_suggestion(task, MAPPING, ai=args.ai)
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    print(f'共 {len(items)} 条有效记录，评审、设计或开发 {sum(t.ready for t in items)} 条，'
          f'提交验收 {sum(t.for_check for t in items)} 条。本次只预览。')
    for task in selected:
        label = task.release + ' · ' + (task.route or ('默认只读评审' if task.published else '未派单'))
        if task.release == '已发布' and not task.published:
            label += ' · 缺少发布时间或唯一发布人'
        elif task.route and (task.ready or task.for_check):
            label += ' · 已请求立即执行' if task.immediate else ' · 本轮只读评审'
        if task.review:
            label += ' · ' + task.review
        print(f'[{task.source} · {label}] {task.id}  {task.title}')
        if proposal is not None:
            print('  补全预览', json.dumps(proposal, ensure_ascii=False))
        if decision:
            print('  ' + ' · '.join(filter(None, [decision.mode, decision.reason, decision.advice])))
        if MAPPING:
            result = task_suggestion(task, MAPPING, ai=args.ai)
            names = result['components']
            parts = []
            if names:
                parts.append(('指定组件 ' if task.route else '建议组件 ') + '、'.join(names))
                if not task.route:
                    labels = [label for label, ids in MAPPING['routes'].items() if set(ids) == set(names)]
                    parts.append('可选派单 ' + '、'.join(labels) if labels else '未配置对应的派单选项')
            print('  ' + ' · '.join([*parts, result['reason']]))


if __name__ == '__main__':
    try:
        main()
    except (KeyError, TypeError, ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        print(f'无法生成完整清单。{exc}', file=sys.stderr)
        sys.exit(1)
