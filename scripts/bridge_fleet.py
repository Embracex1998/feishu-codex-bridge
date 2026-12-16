# SPDX-License-Identifier: AGPL-3.0-only
"""Single coordinator for pull-based dispatch. No network I/O while holding a write transaction."""
import argparse
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
import json
from pathlib import Path
import secrets
import sqlite3
from threading import RLock
import time
from uuid import UUID

from bridge_autofill import fingerprint
from bridge_devices import CODEX, DIGEST, agents, contract
from bridge_transport import Refused, encode, new_key
from feishu_tasks import Task, token
from git_progress import Delivery, Evidence, SHA, delivery as git_delivery

ONLINE = 45
RESERVE = 60
LOST = 120
PHASES = {'opening': '正在核对发布和工作树', 'running': '处理中', 'review': '只读评审中',
          'editing': '正在核对授权文案', 'denied': '已拒绝额外权限', 'cancelling': '正在中断',
          'responding': '正在生成回复', 'resuming': '正在接续原会话'}
RESULTS = {'review': '评审结束 · 等待负责人决定', 'execute': '本轮结束 · 请复核交付',
           'accept': '验收本轮结束 · 查看报告', 'simple': '已完成修改 · 文案检查通过 · 待复核',
           'blocked': '阻塞 · 保留工作树，请在执行端核对后重新发布',
           'handoff': '待交接 · 请在执行端核对摘要并决定是否新建会话',
           'cancelled': '已中断 · 保留工作树，待核对', 'denied': '已拒绝额外权限 · 请核对原会话',
           'failed': '本轮未完成 · 请在执行端核对', 'stopped': '已确认原执行停止 · 请核对交接后重新发布',
           'unchanged': '相同内容已处理 · 请核对原会话'}
GIT_STATES = ('已合并', '本地已合并，远端待核对', '已推送，合并待核对', '已推送',
              '已提交，远端待核对', '本地已提交')
BUSY = "stage IN ('reserved','running','uncertain')"


def ref(task):
    return task.source + '/' + task.id


def payload(row):
    return json.loads(row['payload'])


def eligible(row, device, available):
    if row['device'] and row['device'] != device:
        return []
    return [name for name, modes in available.items()
            if (not row['agent'] or name == row['agent']) and row['mode'] in modes
            and (not row['acceptance'] or name == CODEX and 'accept' in modes)]


class Broker:
    def __init__(self, path, profile, pins, verify, *, clock=time.time, read_only=False):
        self.path, self.verify, self.clock = path, verify, clock
        self.read_only = read_only
        self.contract = contract(profile, 'coordinator', pins)
        identity = contract(dict(profile, taskPolicy=None, gitProgress={}), 'coordinator', pins)
        self.devices = profile['coordinator']['devices']
        self.branches = profile.get('gitProgress', {}).get('branches', {})
        self.online = {}
        self.mutex = RLock()
        with self.transaction(init=True) as db:
            if not read_only:
                db.execute('CREATE TABLE IF NOT EXISTS binding (identity TEXT PRIMARY KEY)')
                db.execute('INSERT INTO binding SELECT ? WHERE NOT EXISTS (SELECT 1 FROM binding)', (identity,))
            if db.execute('SELECT identity FROM binding').fetchone()[0] != identity:
                raise ValueError('任务队列与当前项目或固定版本不匹配，请核对原队列。')
            if read_only:
                return
            db.execute("""CREATE TABLE IF NOT EXISTS jobs(
                version TEXT PRIMARY KEY, ref TEXT NOT NULL, pub INTEGER NOT NULL, payload TEXT NOT NULL,
                scope TEXT NOT NULL,
                mode TEXT NOT NULL, acceptance INTEGER NOT NULL, device TEXT NOT NULL, agent TEXT NOT NULL,
                current INTEGER NOT NULL DEFAULT 1, stage TEXT NOT NULL DEFAULT 'waiting',
                owner TEXT, actor TEXT, ticket TEXT, pulse REAL, thread TEXT, phase TEXT,
                outcome TEXT, git TEXT, transferred INTEGER NOT NULL DEFAULT 0)""")
            # A legacy jobs.git display has no full commit IDs. Wait for the next device report.
            if 'git_sequence' not in {r['name'] for r in db.execute('PRAGMA table_info(jobs)')}:
                db.execute('ALTER TABLE jobs ADD COLUMN git_sequence INTEGER NOT NULL DEFAULT 0')
                db.execute('ALTER TABLE jobs ADD COLUMN merge_id TEXT')
            db.execute('CREATE UNIQUE INDEX IF NOT EXISTS latest ON jobs(ref) WHERE current=1')
            db.execute('CREATE INDEX IF NOT EXISTS history ON jobs(ref, pub)')
            db.execute('CREATE UNIQUE INDEX IF NOT EXISTS busy ON jobs(ref) WHERE ' + BUSY)
            db.execute("""UPDATE jobs SET current=0, stage='withdrawn'
                          WHERE scope<>? AND stage IN ('waiting','reserved')""", (self.contract,))

    @contextmanager
    def transaction(self, init=False):
        path = Path(self.path).resolve().as_uri() + '?mode=ro' if self.read_only else self.path
        with self.mutex, closing(sqlite3.connect(path, timeout=10, uri=self.read_only)) as db, db:
            db.row_factory = sqlite3.Row
            if self.read_only:
                yield db
                return
            db.execute('BEGIN IMMEDIATE')
            if not init:
                now = self.clock()
                db.execute("""UPDATE jobs SET stage='waiting', owner=NULL, actor=NULL, ticket=NULL
                              WHERE stage='reserved' AND (pulse<=? OR pulse>?)""", (now - RESERVE, now))
                db.execute("""UPDATE jobs SET stage='uncertain' WHERE stage='running'
                              AND (pulse<=? OR pulse>?)""", (now - LOST, now))
            yield db

    def connected(self, name):
        live = self.online.get(name)
        if live and 0 <= self.clock() - live['seen'] < ONLINE:
            return live
        return None

    def devices_status(self):
        result = {}
        with self.transaction() as db:
            active = dict(db.execute("SELECT owner,count(*) FROM jobs WHERE " + BUSY + " GROUP BY owner"))
            for name, spec in self.devices.items():
                online = self.connected(name)
                busy = active.get(name, 0)
                free = min(online['free'], max(0, spec['slots'] - busy)) if online else 0
                actual = {k: sorted(v) for k, v in online['agents'].items() if v} if online else {}
                result[name] = dict(online=bool(online), busy=busy, free=free, agents=actual)
        return result

    def heartbeat(self, device, offered, free):
        spec = self.devices[device]
        if type(free) is not int or not 0 <= free <= 10:
            raise Refused()
        supported = {name: set(modes).intersection(spec['agents'].get(name, []))
                     for name, modes in agents(offered, empty=True).items()}
        with self.mutex:
            self.online[device] = dict(agents=supported, free=min(spec['slots'], free), seen=self.clock())
        return {}

    def retire(self, key, keep=None):
        """Withdraw the offer, never erase an outstanding start or its receipt."""
        with self.transaction() as db:
            db.execute("""UPDATE jobs SET current=0,
                        stage=CASE WHEN stage IN ('waiting','reserved') THEN 'withdrawn' ELSE stage END
                        WHERE ref=? AND current=1 AND version IS NOT ?""", (key, keep))

    def exists(self, version):
        with self.transaction() as db:
            return db.execute('SELECT 1 FROM jobs WHERE version=?', (version,)).fetchone() is not None

    def preserve_prior_claim(self, version):
        """The old ticket can prove progress, but cannot start work under a different fill policy."""
        with self.transaction() as db:
            if not db.execute('SELECT 1 FROM jobs WHERE version=?', (version,)).fetchone():
                return False
            db.execute("""UPDATE jobs SET current=0,stage='withdrawn' WHERE version=? AND current=1
                          AND stage IN ('waiting','reserved')""", (version,))
            return True

    def submit(self, task, version, pub, decision):
        if token(task, (pub, 0)) != version or not (task.ready or task.for_check):
            raise Refused('请重新发布未改动的任务。')
        # Neither prior receipts nor signed Feishu links belong on another device.
        data = encode(dict(task=asdict(replace(task, session='', progress='', link='')),
                           decision=asdict(decision), pub=pub)).decode()
        if len(data.encode()) > 192 * 1024:
            raise ValueError('任务过长。')
        with self.transaction() as db:
            if db.execute('SELECT 1 FROM jobs WHERE version=?', (version,)).fetchone():
                return
            if db.execute('SELECT 1 FROM jobs WHERE ref=? AND pub>=?', (ref(task), pub)).fetchone():
                raise Refused('已记录相同或更新的发布，请核对。')
            db.execute("""UPDATE jobs SET current=0,
                        stage=CASE WHEN stage IN ('waiting','reserved') THEN 'withdrawn' ELSE stage END
                        WHERE ref=? AND current=1""", (ref(task),))
            db.execute("""INSERT INTO jobs(version,ref,pub,payload,scope,mode,acceptance,device,agent)
                          VALUES(?,?,?,?,?,?,?,?,?)""",
                       (version, ref(task), pub, data, self.contract, decision.mode, task.for_check, task.device, task.agent))
            self.skip_duplicate(db, ref(task))

    def skip_duplicate(self, db, key):
        """Also cover a second button click while the first turn is still in flight."""
        row = db.execute("SELECT * FROM jobs WHERE ref=? AND current=1 AND stage='waiting'", (key,)).fetchone()
        if not row:
            return
        previous = self.previous(db, row)
        if (not previous or previous['stage'] != 'done' or previous['outcome'] != previous['mode']
                or any(row[k] != previous[k] for k in ('device', 'agent'))
                or payload(row)['task']['digest'] != payload(previous)['task']['digest']):
            return
        db.execute("""UPDATE jobs SET stage='duplicate',outcome='unchanged',owner=?,actor=?,thread=?
                      WHERE version=?""", (previous['owner'], previous['actor'], previous['thread'], row['version']))

    def previous(self, db, row):
        return db.execute("""SELECT * FROM jobs WHERE ref=? AND pub<? AND stage IN ('running','uncertain','done')
                             ORDER BY pub DESC LIMIT 1""", (row['ref'], row['pub'])).fetchone()

    def choices(self, db, row, device):
        live = self.connected(device)
        if not live or not live['free']:
            return []
        if db.execute('SELECT COUNT(*) FROM jobs WHERE owner=? AND ' + BUSY,
                      (device,)).fetchone()[0] >= self.devices[device]['slots']:
            return []
        if db.execute('SELECT COUNT(*) FROM jobs WHERE acceptance=? AND ' + BUSY,
                      (row['acceptance'],)).fetchone()[0] >= (1 if row['acceptance'] else 10):
            return []
        choices = eligible(row, device, live['agents'])
        previous = self.previous(db, row)
        if previous and previous['stage'] != 'done':
            return []
        # A different machine or program needs an explicit handoff for existing implementation work.
        if previous and not previous['transferred'] and previous['mode'] != 'review':
            return [a for a in choices if previous['owner'] == device and previous['actor'] == a]
        return choices

    def claim(self, device):
        with self.transaction() as db:
            for row in db.execute("SELECT * FROM jobs WHERE current=1 AND stage='waiting' ORDER BY rowid"):
                choices = self.choices(db, row, device)
                if not choices:
                    continue
                actor = choices[0]
                ticket = secrets.token_hex(32)
                db.execute("""UPDATE jobs SET stage='reserved',owner=?,actor=?,ticket=?,pulse=?
                              WHERE version=?""", (device, actor, ticket, self.clock(), row['version']))
                self.online[device]['free'] -= 1
                return dict(version=row['version'], ticket=ticket, agent=actor, mode=row['mode'])
        return {}

    @staticmethod
    def owned(db, device, version, ticket, stages):
        if not all(isinstance(v, str) and DIGEST.fullmatch(v) for v in (version, ticket)):
            raise Refused()
        row = db.execute('SELECT * FROM jobs WHERE version=? AND owner=? AND ticket=?',
                         (version, device, ticket)).fetchone()
        if not row or row['stage'] not in stages:
            raise Refused()
        return row

    def authorize(self, device, version, ticket, *, start):
        def check(db):
            row = self.owned(db, device, version, ticket, ('reserved',) if start else ('running',))
            live = self.connected(device)
            if (not row['current'] or row['scope'] != self.contract or not live
                    or row['actor'] not in eligible(row, device, live['agents'])):
                raise Refused()
            return row
        with self.transaction() as db:
            data = payload(check(db))
        # Query the original release outside SQLite, then recheck everything under a fresh lock.
        if not self.verify(Task(**data['task']), version):
            raise Refused()
        with self.transaction() as db:
            row = check(db)
            if not start:
                return {}
            prior = self.previous(db, row)
            data['previous'] = bool(prior and prior['owner'] == device and prior['actor'] == row['actor'])
            db.execute("UPDATE jobs SET stage='running', pulse=?, phase='opening' WHERE version=?",
                       (self.clock(), version))
        return data  # Commit was durable before the worker got the payload.

    def pulse(self, device, version, ticket, phase=None, thread=None):
        with self.transaction() as db:
            row = self.owned(db, device, version, ticket, ('running', 'uncertain'))
            if phase is not None and phase not in PHASES:
                raise Refused()
            if thread is not None and (str(UUID(thread)) != thread or row['thread'] not in (None, thread)):
                raise Refused()
            db.execute("""UPDATE jobs SET pulse=?, phase=coalesce(?,phase),thread=coalesce(?,thread)
                          WHERE version=?""", (self.clock(), phase, thread, version))
            return {'current': bool(row['current'] and row['stage'] == 'running')}

    def finish(self, device, version, ticket, outcome, thread=None):
        with self.transaction() as db:
            row = self.owned(db, device, version, ticket, ('running', 'uncertain', 'done'))
            if row['stage'] == 'done':
                if row['outcome'] == outcome and row['thread'] == thread:
                    return {}
                raise Refused()
            if (outcome not in ('blocked', 'handoff', 'cancelled', 'denied', 'failed', 'unknown', row['mode'])
                    or thread is not None and str(UUID(thread)) != thread
                    or row['thread'] not in (None, thread) or outcome == row['mode'] and not thread):
                raise Refused()
            stage = 'uncertain' if outcome == 'unknown' else 'done'
            db.execute('UPDATE jobs SET stage=?,outcome=?,thread=?,pulse=? WHERE version=?',
                       (stage, outcome, thread, self.clock(), version))
            if outcome == row['mode']:
                self.skip_duplicate(db, row['ref'])
        return {}

    def reports(self, device, after=0):
        if type(after) is not int or after < 0:
            raise Refused()
        with self.transaction() as db:
            rows = db.execute("""SELECT rowid,version,ticket,thread FROM jobs WHERE rowid>? AND owner=?
                               AND current=1 AND stage='done' AND ticket IS NOT NULL AND outcome=mode AND acceptance=0
                               AND scope=? ORDER BY rowid LIMIT 100""", (after, device, self.contract))
            return {'jobs': [dict(r) for r in rows]}

    def report(self, device, version, ticket, evidence):
        if not isinstance(evidence, list) or len(evidence) > len(self.branches):
            raise Refused()
        entries = {}
        for item in evidence:
            e = Evidence(**item)
            if (e.name in entries or e.name not in self.branches or not SHA.fullmatch(e.sha)
                    or e.link or e.status not in GIT_STATES or type(e.target) is not str
                    or (e.target not in self.branches[e.name] if '已合并' in e.status else bool(e.target))):
                raise Refused()
            entries[e.name] = e
        with self.transaction() as db:
            row = self.owned(db, device, version, ticket, ('done',))
            if (not row['current'] or row['mode'] != row['outcome'] or row['acceptance']
                    or row['scope'] != self.contract):
                raise Refused()
            report = git_delivery(list(entries.values()), payload(row)['task']['route'])
            merge = (fingerprint([device, row['actor'], row['thread'], ticket, report.merge])
                     if report.merge else None)
            db.execute('UPDATE jobs SET git=?, merge_id=?, git_sequence=git_sequence+1 WHERE version=?',
                       (report.message, merge, version))
        return {}

    def request(self, device, action, params):
        if device not in self.devices or not isinstance(params, dict):
            raise Refused()
        if action in ('start', 'guard'):
            return self.authorize(device, start=action == 'start', **params)
        operations = {'heartbeat': self.heartbeat, 'claim': self.claim, 'pulse': self.pulse,
                      'finish': self.finish, 'reports': self.reports, 'report': self.report}
        if action not in operations:
            raise Refused()
        return operations[action](device, **params)

    def wait_reason(self, db, row):
        prior = self.previous(db, row)
        if prior and prior['stage'] != 'done':
            return f"等待 {prior['owner']} 原任务停止 · 待核对"
        supported = [d for d, grant in self.devices.items() if eligible(row, d, grant['agents'])]
        if not supported:
            return '设备或 Agent 未登记或能力不符 · 请重新指派'
        if row['device'] and not self.connected(row['device']):
            return f"等待{row['device']} 上线"
        if not any(self.connected(d) for d in supported):
            return '等待具备所需能力的电脑上线'
        if not any(eligible(row, d, live['agents']) for d in supported if (live := self.connected(d))):
            return '等待匹配的 Agent 启用或上线 · 请核对指派'
        if any(self.choices(db, row, d) for d in supported):
            return '等待领取'
        if prior and not prior['transferred'] and prior['mode'] != 'review':
            return f"等待 {prior['owner']} 的 {prior['actor']} 继续或负责人确认交接"
        return '等待空闲名额'

    def status(self, version):
        report, thread = self.delivery(version)
        return report.text(), thread

    def delivery(self, version):
        with self.transaction() as db:
            row = db.execute('SELECT * FROM jobs WHERE version=?', (version,)).fetchone()
            if not row or not row['current']:
                return Delivery('原预约已撤回 · 请重新发布'), None
            stage = row['stage']
            reason = payload(row)['decision']['reason']
            prefix = merge = ''
            sequence = None
            if stage == 'waiting':
                phase = self.wait_reason(db, row)
            else:
                if stage == 'reserved':
                    phase = '已预约 · 开工前复核'
                elif stage == 'uncertain':
                    phase = '结果不明 · 待核对原会话，禁止重复领取'
                elif stage in ('done', 'duplicate'):
                    phase = row['git'] or RESULTS[row['outcome']]
                    if (stage == 'done' and row['scope'] == self.contract and row['ticket']
                            and not row['transferred'] and 'merge_id' in row.keys() and row['merge_id']):
                        merge, sequence = row['merge_id'], row['git_sequence']
                else:
                    phase = PHASES[row['phase']]
                prefix = f"{row['owner']} · {row['actor']} · "
            report = Delivery(phase, merge, sequence, prefix, ' · ' + reason if reason else '')
            return report, row['thread'] if row['actor'] == CODEX else None

    def active(self, *, include_previous=False):
        with self.transaction() as db:
            query = "SELECT ref,version,stage,owner,actor,outcome,current,transferred FROM jobs WHERE current=1 OR " + BUSY
            if include_previous:
                query += " OR (stage='done' AND transferred=0 AND mode<>'review')"
            return [dict(row) for row in db.execute(query + " ORDER BY rowid")]

    def handoff(self, version):
        with self.transaction() as db:
            row = db.execute('SELECT * FROM jobs WHERE version=?', (version,)).fetchone()
            if not row or row['stage'] not in ('uncertain', 'done'):
                raise Refused('仅能交接已结束或断线待核对的原任务。')
            db.execute("""UPDATE jobs SET stage='done',transferred=1,ticket=NULL,
                          outcome=CASE WHEN stage='uncertain' THEN 'stopped' ELSE outcome END WHERE version=?""",
                       (version,))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cmd = parser.add_subparsers(dest='action', required=True)
    cmd.add_parser('key').add_argument('file', type=Path)
    cmd.add_parser('list')
    handoff = cmd.add_parser('handoff')
    handoff.add_argument('version')
    handoff.add_argument('--confirmed-stopped', action='store_true', required=True)
    args = parser.parse_args()
    if args.action == 'key':
        print('tokenHash', new_key(args.file))
        return
    from feishu_dispatch import CONFIG, HOME, PROFILE, check_binding, load
    cfg = load(CONFIG)
    check_binding(cfg)
    broker = Broker(HOME / 'fleet.sqlite3', PROFILE, cfg['pins'], None)
    if args.action == 'handoff':
        broker.handoff(args.version)
    print(json.dumps(broker.active(include_previous=True), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
