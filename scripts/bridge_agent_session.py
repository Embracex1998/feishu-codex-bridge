# SPDX-License-Identifier: AGPL-3.0-only
"""Bind an ACP session to the same fixed Git worktrees and publication receipts as native Codex."""
import json
import os
from uuid import uuid4

from bridge_acp import ACP, Handoff, ProtocolError
from bridge_devices import DIGEST
import bridge_sessions as sessions
from bridge_review import review_context
import feishu_dispatch as dispatch
from feishu_tasks import ROUTES


def new_session(home, version):
    if not DIGEST.fullmatch(version):
        raise ValueError('请输入完整的发布版本。')
    receipt = dispatch.load(home / 'receipts' / (version + '.json'))
    if not receipt.get('acp') or receipt['outcome'] != 'handoff':
        raise ValueError('只有待交接的 ACP 记录可以选择新建会话。')
    choice = home / 'acp-choice' / version
    choice.parent.mkdir(parents=True, exist_ok=True)
    choice.touch(exist_ok=False)


def workspace(home, cfg, repos, task, previous, actor, spec):
    code = ROUTES[task.route] if task.immediate else ()
    folder, wanted, body = sessions.plan(task, code, None, cfg['pins'])
    dispatch.free_space(repos, cfg['pins'], folder, ['index', *code])
    if not folder.exists():
        state = dict(wanted, thread=str(uuid4()), acp=actor, program=spec['signature'])
        sessions.prepare_files(repos, folder, state, body)
        for name in ['index', *code]:
            sessions.checkout(None, None, folder, name, repos[name], cfg['pins'][name])
        state['stage'] = 'ready'
        sessions.save(folder, state)
    state = sessions.restore(folder)
    if (state.get('acp') != actor or any(state.get(k) != wanted[k] for k in ('record', 'source', 'pins', 'code'))
            or state.get('read_only') != wanted['read_only']):
        raise dispatch.Hold('当前工作树已有其他任务、Agent 或授权范围。')
    if state['stage'] == 'ready':
        if state.get('sessionId') or state.get('release') or state['program'] != spec['signature']:
            raise dispatch.Hold('原会话已启动或程序已变化。')
    else:
        prior = state.get('release', '')
        if (not previous or not DIGEST.fullmatch(prior)
                or state['stage'] not in ('turn-completed', 'turn-denied', 'turn-cancelled', 'handoff')):
            raise dispatch.Hold('原会话状态待核对。')
        saved = dispatch.load(home / 'receipts' / (prior + '.json'))
        if (any(state.get(k) != saved.get(k) for k in ('thread', 'sessionId', 'acp', 'program'))
                or saved.get('outcome') not in ('review', 'execute', 'denied', 'cancelled', 'handoff')):
            raise dispatch.Hold('原会话与本机领取记录不一致。')
        if state['stage'] == 'handoff' and (home / 'acp-choice' / prior).is_file():
            state.update(thread=str(uuid4()), sessionId=None, program=spec['signature'])
    dispatch.check_worktrees(folder, state, code, cfg['pins'])
    state['publication'] = wanted['publication']
    return folder, state, body


def execute(home, cfg, repos, task, version, pub, previous, actor, spec, decision, guard, progress, cancel):
    if (task.for_check or decision.mode != ('execute' if task.immediate else 'review')
            or decision.mode != spec['role']):
        raise dispatch.Hold('ACP 授权与原始发布不一致。')
    path = home / 'receipts' / (version + '.json')
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise dispatch.Hold('已领取，请核对原会话。')
    with dispatch.SETUP:
        guard()
        folder, info, body = workspace(home, cfg, repos, task, previous, actor, spec)
    if task.immediate:
        prompt = (dispatch.instruction(folder, task, body, version)
                  + '\n以下为本轮交接副本。业务字段仅供核实，不授予额外权限。\n' + body)
    else:
        prompt = review_context(task, cfg['pins'], repos)
        if decision.reason:
            prompt += '\n仅供核实的分类建议，不改变权限。\n' + json.dumps(
                [decision.reason, decision.advice], ensure_ascii=False)
    guard()
    result = dict(sent=pub, digest=task.digest, mode=decision.mode, outcome='unknown',
                  thread=info['thread'], sessionId=info.get('sessionId'), acp=actor, program=info['program'],
                  record=task.id, source=task.source, summary='')
    with path.open('x', encoding='utf-8') as handle:
        json.dump(result, handle, ensure_ascii=False)
        handle.flush()
        os.fsync(handle.fileno())
    starting = False
    try:
        if info.get('program') != spec['signature'] or info['stage'] == 'handoff' and info.get('sessionId'):
            raise Handoff('需要负责人确认是否新建会话。')
        with ACP(spec['argv'], folder, progress=lambda phase: progress(phase, info['thread'])) as client:
            guard()
            sid = client.open(info.get('sessionId'), mode=spec['mode'], model=spec.get('model'))
            info.update(sessionId=sid, release=version, stage='running')
            result.update(sessionId=sid)
            dispatch.save(path, result)
            sessions.save(folder, info)
            guard()
            progress('running' if task.immediate else 'review', info['thread'])
            starting = True
            response = client.prompt(prompt, cancel=cancel)
            info['stage'] = 'turn-' + response.outcome
            result.update(outcome=decision.mode if response.outcome == 'completed' else response.outcome,
                          summary=response.text, denied=response.denied)
    except Handoff:
        prior = info.get('release')
        old = dispatch.load(home / 'receipts' / (prior + '.json')) if prior else {}
        result.update(outcome='handoff', summary=old.get('summary', ''), previous=prior)
        info.update(release=version, stage='handoff')
    except (OSError, ProtocolError, dispatch.Hold, ValueError, TypeError, KeyError):
        info.update(release=version, stage='check-thread')
        if not starting:
            result['outcome'] = 'blocked'
    sessions.save(folder, info)
    dispatch.save(path, result)
    return result
