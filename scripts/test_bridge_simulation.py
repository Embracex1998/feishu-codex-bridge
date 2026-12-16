# SPDX-License-Identifier: AGPL-3.0-only
"""A disposable Feishu CLI substitute. Tests never load a business account or open a real table."""
from concurrent.futures import Future
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from bridge_config import validate_profile
import feishu_dispatch as scanner
import feishu_tasks as tasks
from test_task_sessions import PUBLISHED, TARGETS


class ImmediatePool:
    @staticmethod
    def submit(func, *args):
        future = Future()
        try:
            future.set_result(func(*args))
        except Exception as exc:
            future.set_exception(exc)
        return future


class SimulatedSource(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory(prefix='bridge-synthetic-')))
        self.profile = dict(project=str(self.home), targets=TARGETS)
        self.cfg = dict(self.profile, publisher='ou_test', since=1, accept='batch', pins={'index': 'a' * 40})
        self.rows, self.history, self.writes = {}, {}, []
        self.schemas = {}
        self.profile_path = self.home / 'bridge.local.json'
        self.enterContext(patch.object(scanner, 'HOME', self.home))
        self.enterContext(patch.object(scanner, 'PROFILE_FILE', self.profile_path))
        self.enterContext(patch.object(scanner, 'STOP', self.home / 'stop'))
        self.enterContext(patch.object(scanner, 'PROFILE', self.profile))
        self.enterContext(patch.object(tasks, 'PROFILE', self.profile))
        self.identity = self.enterContext(patch.object(scanner, 'identity', return_value='ou_test'))
        self.enterContext(patch.object(scanner, 'lark', self.api))
        self.enterContext(patch.object(scanner, 'fetch',
                                       side_effect=lambda **kw: tasks.fetch(self.api, **kw)))
        for name in ('verified_editor', 'revision'):
            method = getattr(scanner, name)
            self.enterContext(patch.object(scanner, name,
                                           side_effect=lambda cfg, task, fn=method: fn(cfg, task, self.api)))
        self.editor = 'ou_test'
        self.failure = ''
        self.now = 0
        self.enterContext(patch.object(scanner, 'time', wraps=scanner.time)).monotonic.side_effect = lambda: self.now

    def restart(self):
        validate_profile(self.profile)
        self.profile_path.write_text(json.dumps(self.profile), encoding='utf-8')
        self.monitor = scanner.Monitor(self.cfg, getattr(self, 'repos', {}), ImmediatePool())

    def publish(self, key, title, source='研发', **values):
        new = dict(PUBLISHED, **values)
        new['阶段/任务' if source == '研发' else '问题描述'] = title
        if key not in self.rows:
            self.rows[key] = (source, {})
            self.history[key] = []
        self.edit(key, new)

    def edit(self, key, values):
        row = self.rows[key][1]
        changes = [{'field_name': k, 'before': row.get(k), 'after': v} for k, v in values.items()]
        row.update(values)
        entries = self.history[key]
        entries.insert(0, dict(rev=len(entries) + 10, create_time=1704067200, field_changes=changes))

    def schema(self, source):
        rules = self.profile.get('autoFill', {}).get(source, {})
        columns = []
        for name in tasks.fields(source):
            rule = rules.get(name)
            if isinstance(rule, dict):
                columns.append(dict(name=name, type='select', multiple=False,
                                    options=[dict(name=value) for value in rule['choices']]))
            else:
                columns.append(dict(name=name, type='text'))
        return columns

    def api(self, domain, command, *args):
        def arg(key):
            return args[args.index(key) + 1]
        if (domain, command) == ('api', 'GET'):
            record = args[0].split('/')[-1]
            self.assertIn(record, self.rows)
            return {'record': dict(record_id=record, last_modified_by={'id': self.editor})}
        self.assertEqual(domain, 'base')
        source, = [s for s, (b, t) in TARGETS.items() if b == arg('--base-token') and t == arg('--table-id')]
        if command == '+field-list':
            columns = self.schemas.get(source, self.schema(source))
            return deepcopy(dict(fields=columns, total=len(columns)))
        if command == '+record-list':
            columns = [args[i + 1] for i, k in enumerate(args) if k == '--field-id']
            ids = [k for k, (s, _) in self.rows.items() if s == source]
            data = [[self.rows[k][1].get(c) for c in columns] for k in ids]
            return deepcopy(dict(data=data, record_id_list=ids, fields=columns, has_more=False))
        if command == '+record-history-list':
            return dict(items=deepcopy(self.history[arg('--record-id')]), has_more=False)
        data = json.loads(arg('--json'))
        if command == '+record-batch-update':
            (key, values), = data['update_records'].items()
            self.assertLessEqual(set(values), self.profile['autoFill'][source].keys())
            if self.failure == 'before':
                raise TimeoutError()
        else:
            self.assertEqual(command, '+record-upsert')
            key, values = arg('--record-id'), data
            self.assertLessEqual(set(values), {'Codex 执行状态', 'Codex 会话'})
        self.assertEqual(self.rows[key][0], source)
        self.writes.append((key, command, values))
        self.edit(key, values)
        if command == '+record-batch-update' and self.failure == 'after':
            raise TimeoutError()
        return {}

    def scan(self, seconds=60, errors=0):
        self.now += seconds
        metrics = self.monitor.cycle()
        self.assertEqual(metrics['errors'], errors)
        return metrics

    def preview(self):
        path = self.home / 'synthetic.json'
        scanner.save(path, dict(self.cfg, repos=str(self.home), owner='synthetic'))
        files = [self.monitor.book, self.home / 'fleet.sqlite3']
        before = {p: p.read_bytes() for p in files if p.exists()}
        writes = len(self.writes)
        with (patch.object(scanner, 'CONFIG', path), patch.object(scanner, 'check_binding'),
              patch.object(scanner, 'check_threads'),
              patch.object(scanner.sessions, 'baseline', return_value=(self.monitor.repos, self.cfg['pins'])),
              patch.object(sys, 'argv', ['feishu_dispatch.py', 'progress']),
              redirect_stdout(StringIO()) as output):
            scanner.main()
        self.assertEqual({p: p.read_bytes() for p in files if p.exists()}, before)
        self.assertEqual(len(self.writes), writes)
        return output.getvalue()
