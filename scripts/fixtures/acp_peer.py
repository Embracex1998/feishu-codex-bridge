# SPDX-License-Identifier: AGPL-3.0-only
"""A deterministic out-of-process ACP peer for the offline integration tests."""
from pathlib import Path
import json
import sys
import time


def read():
    return json.loads(sys.stdin.buffer.readline())


def send(**message):
    wire = json.dumps(dict(jsonrpc='2.0', **message), ensure_ascii=False)
    sys.stdout.buffer.write(wire.encode() + b'\n')
    sys.stdout.buffer.flush()


def event(kind, **values):
    send(method='session/update', params={'sessionId': sid, 'update': dict(sessionUpdate=kind, **values)})


def update():
    return {'configOptions': [dict(id='mode', type='select', category='mode', currentValue=mode,
                              options=[dict(value='plan'), dict(value='build')])]}


def prompt(packet):
    text = packet['params']['prompt'][0]['text']
    assert packet['params']['sessionId'] == sid
    event('agent_thought_chunk', content={'type': 'text', 'text': 'never persist this'})
    event('agent_message_chunk', content={'type': 'text', 'text': '已检查 ' + mode})
    if behavior == 'wrong-session':
        send(method='session/update', params={'sessionId': 'other', 'update': {}})
    if behavior == 'disconnect':
        sys.exit(1)
    if behavior == 'drift':
        event('current_mode_update', currentModeId='build')
    if behavior == 'permission':
        send(id=41, method='session/request_permission',
             params=dict(sessionId=sid, options=[dict(optionId='allow', kind='allow_once')]))
        answer = read()
        assert answer['id'] == 41 and answer['result']['outcome'] == {'outcome': 'cancelled'}
        send(id=42, method='fs/write_text_file', params=dict(sessionId=sid))
        assert read()['error']['code'] == -32601
        event('agent_message_chunk', content={'type': 'text', 'text': ' 拒绝成功'})
    if behavior in ('wait', 'hang', 'ambiguous'):
        cancel = read()
        assert cancel['params']['sessionId'] == sid and cancel['method'] == 'session/cancel' and 'id' not in cancel
        if behavior == 'hang':
            time.sleep(8)
        if behavior == 'wait':
            return {'stopReason': 'cancelled'}
    if behavior == 'modify' and mode == 'build':
        # Only a disposable fixture containing this marker may be changed.
        path = Path('desktop') / 'sample.txt'
        assert path.read_text(encoding='utf-8') == 'before' and '立即执行' in text
        path.write_text('after', encoding='utf-8')
    return {'stopReason': 'end_turn'}


def main():
    global sid, mode
    sid = 'local-session-01'
    mode = 'build'
    while True:
        try:
            packet = read()
        except json.JSONDecodeError:
            return
        assert packet['jsonrpc'] == '2.0'
        method = packet['method']
        params = packet['params']
        if method == 'initialize':
            assert params['clientCapabilities']['terminal'] is False
            assert not any(params['clientCapabilities']['fs'].values())
            result = dict(protocolVersion=2 if behavior == 'incompatible' else 1,
                          agentCapabilities={'loadSession': behavior != 'no-resume'},
                          agentInfo={'name': 'synthetic', 'version': '1'}, authMethods=[{'id': 'local'}])
        elif method in ('session/new', 'session/load'):
            assert Path(params['cwd']).resolve() == Path.cwd().resolve()
            assert not params['mcpServers']
            if behavior == 'requires-auth':
                send(id=packet['id'], error={'code': -32000, 'message': 'Sign in'})
                continue
            if behavior == 'legacy':
                result = {'modes': {'currentModeId': mode, 'availableModes': [dict(id='plan'), dict(id='build')]}}
            else:
                result = update()
            if method == 'session/load':
                assert params['sessionId'] == sid
                event('agent_message_chunk', content={'type': 'text', 'text': 'old answer'})
            else:
                result['sessionId'] = sid
        elif method in ('session/set_mode', 'session/set_config_option'):
            mode = params.get('modeId') or params['value']
            assert params['sessionId'] == sid
            result = update() if method == 'session/set_config_option' else {}
        elif method == 'session/prompt':
            result = prompt(packet)
        else:
            raise AssertionError(method)
        send(id=packet['id'], result=result)


if __name__ == '__main__':
    behavior = sys.argv[1]
    main()
