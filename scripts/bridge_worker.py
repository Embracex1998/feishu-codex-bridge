# SPDX-License-Identifier: AGPL-3.0-only
"""Pull work from one coordinator. The worker never authenticates to Feishu or accepts command lines."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
from threading import Event
import time
from uuid import UUID

import bridge_agent_session
from bridge_agents import Registry
from bridge_codex import Codex
from bridge_config import (HOME, MAPPING, PREFIX, PROFILE, PROFILE_FILE, REPOS, check_binding,
                           mapping_binding, read_profile, require_profile)
from bridge_devices import CODEX, DIGEST, contract
from bridge_platform import exclusive, instance, running
from bridge_policy import Decision
import bridge_sessions as sessions
from bridge_transport import Client, Refused
import feishu_dispatch as dispatch
from feishu_tasks import RECORD_ID, Task, token
from git_progress import Progress

ROOT = HOME / 'worker-state'
CONFIG = ROOT / 'executor.json'
STATUS = ROOT / 'status.json'
STOP = ROOT / 'stop'
LOCK = ROOT / 'executor.lock'
LOG = logging.getLogger('feishu_codex_bridge.executor')
POLL = 8


def configure(args):
    profile = require_profile()
    options = profile['worker']
    ROOT.mkdir(parents=True, exist_ok=True)
    if CONFIG.exists() or running(LOCK):
        raise RuntimeError('已有执行端配置或进程，保留原状态。')
    _, pins = sessions.baseline(args.repos.resolve(), args.index)
    owner = None
    native = options['agents'].get(CODEX)
    if native:
        if not args.owner:
            raise ValueError('原生 Codex 执行端需要 --owner。')
        owner = str(UUID(args.owner))
        if 'accept' in native:
            if not args.accept:
                raise ValueError('验收能力需要预先准备的 --accept。')
            dispatch.check_threads(owner, args.accept, pins)
        else:
            with Codex(sessions.PROJECT) as api:
                api.project_for(sessions.PROJECT)
                if Path(api.read(owner)['cwd']).resolve() != sessions.PROJECT:
                    raise ValueError('原生 Codex 协调会话与本机项目不匹配。')
    Client(options, contract(profile, 'worker', pins))  # Verify the local token and trust store without sending it.
    cfg = dict(repos=str(args.repos.resolve()), pins=pins, owner=owner, accept=args.accept, project=str(sessions.PROJECT),
               projectId=options['projectId'], device=options['device'], worktreePrefix=PREFIX,
               repositories=REPOS, mappingBinding=mapping_binding(MAPPING))
    if 'coordinator' in profile and dispatch.CONFIG.is_file():
        coordinator = dispatch.load(dispatch.CONFIG)
        check_binding(coordinator)
        if coordinator['pins'] != pins:
            raise ValueError('同机执行端与协调端固定版本不匹配。')
    dispatch.save(CONFIG, cfg)
    print('本机执行端已配置', options['device'])


def check():
    cfg = dispatch.load(CONFIG)
    options = require_profile()['worker']
    if (cfg['projectId'] != options['projectId'] or cfg['device'] != options['device']
            or cfg['mappingBinding'] != mapping_binding(MAPPING) or cfg['worktreePrefix'] != PREFIX
            or cfg['repositories'] != REPOS or Path(cfg['project']).resolve() != sessions.PROJECT):
        raise ValueError('执行端身份、授权映射或目录发生变化。')
    native = options['agents'].get(CODEX)
    if native and (not cfg['owner'] or 'accept' in native and not cfg['accept']):
        raise ValueError('缺少本机原生会话。')
    repos, pins = sessions.baseline(Path(cfg['repos']), cfg['pins']['index'])
    if pins != cfg['pins']:
        raise ValueError('本机工作树固定版本不匹配。')
    return cfg, repos


def ticket(offer):
    return {k: offer[k] for k in ('version', 'ticket')}


def valid_offer(offer):
    if not all(isinstance(offer.get(k), str) and DIGEST.fullmatch(offer[k]) for k in ('version', 'ticket')):
        raise Refused('领取凭据格式无效。')


def validate_release(data, offer, device):
    task, decision = Task(**data['task']), Decision(**data['decision'])
    if (not RECORD_ID.fullmatch(task.id) or task.source not in ('研发', '测试')
            or task.device and task.device != device or task.agent and task.agent != offer['agent']
            or not task.published or type(task.immediate) is not bool or not DIGEST.fullmatch(task.digest)
            or type(data['pub']) is not int or data['pub'] <= 0 or type(data['previous']) is not bool
            or token(task, (data['pub'], 0)) != offer['version'] or decision.mode != offer['mode']
            or dispatch.block_reason(task, data['previous'])):
        raise dispatch.Hold('任务与本机授权、版本或实际指派不一致。')
    return task, decision


@dataclass
class Job:
    offer: dict
    started: Event
    cancelled: Event


class Worker:
    def __init__(self, profile, cfg, repos, home, pool, *, profile_path=PROFILE_FILE):
        self.profile, self.cfg, self.repos = profile, cfg, repos
        self.profile_path = profile_path
        self.home, self.root, self.pool = home, home / 'worker-state', pool
        self.options = profile['worker']
        self.slots = self.options['slots']
        self.registry = Registry(home)
        self.client = Client(self.options, contract(profile, 'worker', cfg['pins']))
        self.jobs = {}
        self.progress = Progress(cfg, repos, profile.get('gitProgress', {}))
        self.reporting = None
        self.next_report = 0
        for folder in ('pending', 'evidence', 'cancel'):
            (self.root / folder).mkdir(parents=True, exist_ok=True)

    def ready(self):
        if read_profile(self.profile_path) != self.profile:
            raise ValueError('本机授权已变化，请重启执行端。')
        return self.registry.available(self.options['agents'])

    def enter(self, offer):
        valid_offer(offer)
        actor, mode = offer['agent'], offer['mode']
        if mode not in self.ready().get(actor, ()):
            raise Refused()
        version = offer['version']
        if version in self.jobs:
            raise Refused()
        job = Job(offer, Event(), Event())
        self.jobs[version] = (job, self.pool.submit(self.perform, job))

    def perform(self, job):
        offer = job.offer
        version, actor, mode = offer['version'], offer['agent'], offer['mode']
        keys = ticket(offer)
        spec = self.registry.resolve(actor, mode)
        pending = self.root / 'pending' / (version + '.json')
        cancel_file = self.root / 'cancel' / version

        def cancelled():
            return job.cancelled.is_set() or cancel_file.exists()

        def guard():
            if (cancelled() or mode not in self.ready().get(actor, ())
                    or self.registry.resolve(actor, mode) != spec):
                raise dispatch.Hold('已停止或本机能力发生变化。')
            try:
                self.client.call('guard', **keys)
            except (OSError, Refused) as err:
                raise dispatch.Hold('原发布或指派无法复核。') from err

        def notify(phase, thread):
            try:
                if not self.client.call('pulse', **keys, phase=phase, thread=thread)['current']:
                    job.cancelled.set()
            except (OSError, Refused):
                # A failed progress update cannot make a running turn safe to repeat.
                LOG.warning('执行进度暂时无法送达')

        if pending.exists():
            raise Refused('原执行凭据尚未核对。')
        data = self.client.call('start', **keys)
        job.started.set()
        dispatch.save(pending, keys)
        result = {'outcome': 'blocked', 'thread': None}
        try:
            task, decision = validate_release(data, offer, self.options['device'])
            if task.for_check and (actor != CODEX or 'accept' not in self.options['agents'][actor]):
                raise dispatch.Hold('执行端未授权验收。')
            if self.progress.branches and not task.for_check:
                proof = {k: getattr(task, k) for k in ('source', 'id', 'publisher', 'stamp', 'digest', 'route')}
                dispatch.save(self.root / 'evidence' / (version + '.json'), proof)
            args = (self.cfg, self.repos, task, version, data['pub'], data['previous'])
            if actor == CODEX:
                result = dispatch.execute(*args, decision=decision, guard=guard, progress=notify, cancel=cancelled)
            else:
                result = bridge_agent_session.execute(self.home, *args, actor, spec, decision, guard, notify, cancelled)
        except dispatch.Hold:
            LOG.warning('原任务需要负责人核对')
        except Exception:
            LOG.exception('本机任务中断，保留原工作树与凭据')
            result = self.recover_result(version)
        self.deliver(pending, keys, result)

    def recover_result(self, version):
        path = self.home / 'receipts' / (version + '.json')
        if path.exists():
            result = dispatch.load(path)
            if 'outcome' in result:
                return result
        return {'outcome': 'unknown', 'thread': None}

    def deliver(self, pending, keys, result):
        message = dict(keys, outcome=result['outcome'], thread=result.get('thread'))
        dispatch.save(pending, message)
        self.client.call('finish', **message)
        pending.unlink()

    def replay_receipts(self):
        """Retry only acknowledgments. Never call start, create a worktree or prompt an agent here."""
        for path in (self.root / 'pending').glob('*.json'):
            if path.stem in self.jobs:
                continue
            data = dispatch.load(path)
            valid_offer(data)
            if data['version'] != path.stem:
                raise ValueError('待送达的凭据与文件名不一致。')
            result = data if 'outcome' in data else self.recover_result(path.stem)
            try:
                self.deliver(path, ticket(data), result)
            except Refused:
                # An explicit handoff revokes the old ticket. Keep a copy outside the retry queue.
                path.rename(path.with_suffix('.rejected'))

    def reports(self):
        self.progress.reset()
        after = 0
        errors = 0
        while True:
            batch = self.client.call('reports', after=after)['jobs']
            for item in batch:
                valid_offer(item)
                if item['rowid'] <= after:
                    raise Refused()
                after = item['rowid']
                path = self.root / 'evidence' / (item['version'] + '.json')
                if not path.is_file():
                    continue
                record = dispatch.load(path)
                if not RECORD_ID.fullmatch(record['id']):
                    raise Refused()
                task = Task(**record, release='已发布', title='', status='', area='', review='',
                            acceptance='', link='', notes='{}')
                try:
                    entries = self.progress.evidence(task, item)
                    evidence = [dict(asdict(e), link='') for e in entries]
                    self.client.call('report', **ticket(item), evidence=evidence)
                except (OSError, RuntimeError, ValueError, KeyError):
                    errors += 1
            if len(batch) < 100:
                return errors

    def tick(self, *, draining=False):
        errors = 0
        for version, (job, future) in list(self.jobs.items()):
            if future.done():
                del self.jobs[version]
                try:
                    future.result()
                except Exception:
                    errors += 1
                    LOG.warning('领取或回执异常，下一轮仅核对凭据')
            elif job.started.is_set():
                try:
                    result = self.client.call('pulse', **ticket(job.offer))
                    if not result['current']:
                        job.cancelled.set()
                except Refused:
                    job.cancelled.set()
                    errors += 1
        free = 0 if draining else self.slots - len(self.jobs)
        available = self.ready()
        self.client.call('heartbeat', offered=available, free=free)
        self.replay_receipts()
        for _ in range(free):
            offer = self.client.call('claim')
            if not offer:
                break
            self.enter(offer)
        if self.reporting and self.reporting.done():
            try:
                errors += self.reporting.result()
            except Exception:
                errors += 1
            self.reporting = None
        if self.progress.branches and not draining and not self.reporting and time.monotonic() >= self.next_report:
            self.reporting = self.pool.submit(self.reports)
            self.next_report = time.monotonic() + 60
        return dict(active=list(self.jobs), agents=available, errors=errors)


def run():
    with exclusive(LOCK):
        cfg, repos = check()
        STOP.unlink(missing_ok=True)
        report = dict(pid=os.getpid(), started=dispatch.stamp(), state='启动中',
                      instance=instance('worker', HOME, cfg['project']))
        dispatch.save(STATUS, report)
        try:
            with ThreadPoolExecutor(max_workers=PROFILE['worker']['slots'] + 1) as pool:
                worker = Worker(PROFILE, cfg, repos, HOME, pool)
                while not STOP.exists() or worker.jobs:
                    try:
                        state = worker.tick(draining=STOP.exists())
                        report.update(state, state='执行端待核对' if state['errors'] else '执行端在线')
                    except (Refused, OSError, ValueError, KeyError):
                        report.update(state='协调端不可用或本机授权变化', errors=1)
                    report.update(checked=dispatch.stamp())
                    dispatch.save(STATUS, report)
                    due = time.monotonic() + POLL
                    while time.monotonic() < due and (not STOP.exists() or worker.jobs):
                        time.sleep(0.4)
        finally:
            report.update(state='已停止', stopped=dispatch.stamp())
            dispatch.save(STATUS, report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    init = commands.add_parser('configure')
    init.add_argument('--repos', type=Path, required=True)
    init.add_argument('--index', required=True)
    init.add_argument('--owner')
    init.add_argument('--accept')
    for cmd in ('run', 'check', 'status', 'stop'):
        commands.add_parser(cmd)
    for cmd in ('summary', 'cancel', 'new-session'):
        sub = commands.add_parser(cmd)
        sub.add_argument('version')
        if cmd == 'new-session':
            sub.add_argument('--confirmed-stopped', action='store_true', required=True)
    args = parser.parse_args()
    if hasattr(args, 'version') and not DIGEST.fullmatch(args.version):
        parser.error('请使用本机状态或协调端 list 输出的完整发布版本。')
    if args.action == 'configure':
        configure(args)
    elif args.action == 'check':
        cfg, _ = check()
        worker = Worker(PROFILE, cfg, {}, HOME, None)
        print('已核对本机项目和凭据。可用能力', worker.ready())
    elif args.action == 'status':
        print('进程锁', '运行中' if running(LOCK) else '未运行')
        if STATUS.exists():
            print(json.dumps(dispatch.load(STATUS), ensure_ascii=False, indent=2))
    elif args.action == 'stop':
        if running(LOCK):
            STOP.touch()
            print('已请求停止接单，等待已启动任务。')
    elif args.action == 'cancel':
        if not running(LOCK) or not (ROOT / 'pending' / (args.version + '.json')).is_file():
            raise RuntimeError('本机未找到正在处理的发布。')
        (ROOT / 'cancel' / args.version).touch()
        print('已请求中断，等待执行端确认。')
    elif args.action == 'summary':
        result = dispatch.get_receipt(args.version)
        if not result:
            raise ValueError('本机没有该发布的执行凭据。')
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.action == 'new-session':
        bridge_agent_session.new_session(HOME, args.version)
        print('已记录选择，重新发布后在原工作树新建会话。')
    else:
        ROOT.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(ROOT / 'executor.log', maxBytes=512000, backupCount=2, encoding='utf-8')
        logging.basicConfig(level=logging.INFO, handlers=[handler], format='%(asctime)s %(levelname)s %(message)s')
        run()


if __name__ == '__main__':
    main()
