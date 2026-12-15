# SPDX-License-Identifier: AGPL-3.0-only
"""ACP v1 over stdio. The process cannot ask the bridge to run commands, edit files or approve tools."""
from dataclasses import dataclass
from io import BufferedReader
import json
from pathlib import Path
from queue import Empty, Full, Queue
import subprocess
from threading import Event, Thread
from time import monotonic

from bridge_schema import unique_keys

MAX_PACKET = 1024 * 1024
MAX_SUMMARY = 6000


class ProtocolError(RuntimeError):
    pass


class Handoff(ProtocolError):
    """A saved session must remain available until an operator chooses to replace it."""


class AuthenticationRequired(ProtocolError):
    pass


@dataclass(frozen=True)
class Response:
    outcome: str
    text: str
    denied: bool


def identifier(value):
    return isinstance(value, str) and bool(value.strip()) and value.isprintable() and len(value) <= 256


def select_option(options, category):
    matches = [o for o in options if o.get('category') == category and o.get('type') == 'select']
    if len(matches) > 1:
        raise ProtocolError('ACP 存在重复会话选项。')
    return matches[0] if matches else None


def choices(option):
    values = []
    for group in option['options']:
        for item in group.get('options', [group]):
            if identifier(item.get('value')):
                values.append(item['value'])
    return values


class ACP:
    def __init__(self, argv, cwd, *, env=None, progress=None, timeout=45, cancel_timeout=5):
        self.argv, self.cwd, self.env = argv, Path(cwd).resolve(), env
        self.progress = progress or (lambda phase: None)
        self.timeout, self.cancel_timeout = timeout, cancel_timeout
        self.queue = Queue(maxsize=16)
        self.closed = Event()
        self.number = 0
        self.session = self.required_mode = self.required_model = None
        self.metadata = None
        self.denied = False
        self.text = ''
        self.phase = None

    def __enter__(self):
        self.proc = subprocess.Popen(self.argv, cwd=self.cwd, env=self.env, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
                                     creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self.reader = Thread(target=self._read, daemon=True)
        self.reader.start()
        try:
            self.initialize()
            return self
        except BaseException:
            self.close()
            raise

    def close(self):
        self.closed.set()
        self.proc.stdin.close()
        try:
            self.proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=2)
        self.reader.join(timeout=1)

    def __exit__(self, *_):
        self.close()

    def _read(self):
        def enqueue(item):
            while not self.closed.is_set():
                try:
                    self.queue.put(item, timeout=0.2)
                    return
                except Full:
                    pass
        try:
            with BufferedReader(self.proc.stdout) as stream:
                while not self.closed.is_set():
                    line = stream.readline(MAX_PACKET + 1)
                    if not line or len(line) > MAX_PACKET or not line.endswith(b'\n'):
                        break
                    enqueue(line)
        finally:
            enqueue(None)

    def _send(self, **message):
        data = json.dumps(dict(jsonrpc='2.0', **message), ensure_ascii=False, allow_nan=False).encode() + b'\n'
        if len(data) > MAX_PACKET:
            raise ProtocolError('ACP 消息过长。')
        # A broken agent may stop consuming stdin. Avoid an unbounded wait on its pipe.
        errors = []

        def send():
            try:
                view = memoryview(data)
                while view:
                    sent = self.proc.stdin.write(view)
                    if not sent:
                        raise BrokenPipeError()
                    view = view[sent:]
            except (OSError, ValueError) as exc:
                errors.append(exc)
        writer = Thread(target=send, daemon=True)
        writer.start()
        writer.join(timeout=min(self.timeout, 5))
        if writer.is_alive() or errors:
            raise ProtocolError('ACP 发送失败，需核对原会话。')

    def _progress(self, phase):
        if self.phase != phase:
            self.phase = phase
            self.progress(phase)

    def _event(self, packet, collect):
        params = packet.get('params') or {}
        method = packet['method']
        if not isinstance(params, dict) or not isinstance(method, str):
            raise ProtocolError('ACP 事件格式无效。')
        if 'id' in packet:
            # Never forward tool payloads to Feishu or grant any requested capability.
            if method == 'session/request_permission':
                self._send(id=packet['id'], result={'outcome': {'outcome': 'cancelled'}})
            else:
                self._send(id=packet['id'], error={'code': -32601, 'message': 'Not supported'})
            self.denied = True
            self._progress('denied')
            if method == 'session/request_permission' and (
                    not self.session or params.get('sessionId') != self.session):
                raise ProtocolError('ACP 授权请求的会话身份不匹配。')
            return
        if method != 'session/update':
            return
        if not self.session or params.get('sessionId') != self.session:
            raise ProtocolError('ACP 更新与当前会话不匹配。')
        update = params['update']
        kind = update['sessionUpdate']
        if (kind == 'current_mode_update' and self.required_mode
                and update.get('currentModeId') != self.required_mode):
            raise ProtocolError('Agent 改变了本机要求的会话模式。')
        if kind == 'config_option_update':
            self.options = update['configOptions']
            mode = select_option(self.options, 'mode')
            model = select_option(self.options, 'model')
            if self.required_mode and (not mode or mode['currentValue'] != self.required_mode):
                raise ProtocolError('Agent 改变了本机要求的会话模式。')
            if self.required_model and (not model or model['currentValue'] != self.required_model):
                raise ProtocolError('Agent 改变了本机要求的模型。')
        if not collect:
            return  # Do not replay old messages into the new handoff after session/load.
        if kind == 'agent_message_chunk' and update['content']['type'] == 'text':
            chunk = update['content']['text']
            if not isinstance(chunk, str):
                raise ProtocolError('ACP 消息格式无效。')
            self.text = (self.text + chunk)[-MAX_SUMMARY:]
            if not self.denied:
                self._progress('responding')
        # In particular, never store thoughts, tool inputs or raw results.

    def _receive(self, timeout):
        line = self.queue.get(timeout=timeout)
        if line is None:
            raise ProtocolError('ACP 连接中断或消息超限。')
        packet = json.loads(line.decode(), object_pairs_hook=unique_keys)
        if not isinstance(packet, dict) or packet.get('jsonrpc') != '2.0':
            raise ProtocolError('ACP 协议版本或消息格式无效。')
        return packet

    def call(self, method, params, *, cancel=None, timeout=None):
        self.number += 1
        request = self.number
        self._send(id=request, method=method, params=params)
        deadline = monotonic() + (timeout or self.timeout)
        cancelling = False
        turn = method == 'session/prompt'
        while True:
            remaining = deadline - monotonic()
            if turn and not cancelling and (remaining <= 0 or (cancel and cancel())):
                self._send(method='session/cancel', params={'sessionId': self.session})
                self._progress('cancelling')
                cancelling = True
                deadline = monotonic() + self.cancel_timeout
                remaining = self.cancel_timeout
            if remaining <= 0:
                raise TimeoutError('ACP 响应超时，结果不明，请核对原会话。')
            try:
                packet = self._receive(min(remaining, 0.15))
            except Empty:
                continue
            if 'method' in packet:
                self._event(packet, turn)
                continue
            if type(packet.get('id')) is not int or packet['id'] != request:
                raise ProtocolError('ACP 响应编号不匹配。')
            if 'error' in packet:
                if packet['error'].get('code') == -32000:
                    raise AuthenticationRequired('请在本机完成 Agent 登录后再检查。')
                raise ProtocolError(f'ACP {method} 请求失败。')
            result = packet.get('result')
            if not isinstance(result, dict):
                raise ProtocolError('ACP 缺少结果对象。')
            if cancelling and result.get('stopReason') != 'cancelled':
                raise ProtocolError('Agent 未确认中断，需核对原会话。')
            return result

    def initialize(self):
        result = self.call('initialize', dict(protocolVersion=1,
                           clientInfo={'name': 'feishu-codex-bridge', 'version': '1'},
                           clientCapabilities={'fs': {'readTextFile': False, 'writeTextFile': False},
                                               'terminal': False}))
        caps = result.get('agentCapabilities', {})
        auth = result.get('authMethods', [])
        info = result.get('agentInfo') or {}
        if (type(result.get('protocolVersion')) is not int or result['protocolVersion'] != 1
                or not isinstance(caps, dict) or type(caps.get('loadSession', False)) is not bool
                or not isinstance(auth, list) or not isinstance(info, dict)
                or not all(isinstance(a, dict) and identifier(a.get('id')) for a in auth)):
            raise ProtocolError('本机只接受符合 ACP v1 的 Agent。')
        self.metadata = dict(protocolVersion=1, loadSession=caps.get('loadSession', False),
                             authMethods=[a['id'] for a in auth],
                             agentInfo={k: info[k] for k in ('name', 'version') if identifier(info.get(k))})

    def open(self, saved=None, mode=None, model=None):
        params = dict(cwd=str(self.cwd), mcpServers=[])
        if saved is not None:
            if not identifier(saved) or not self.metadata['loadSession']:
                raise Handoff('Agent 无法加载原会话，请由负责人核对交接摘要。')
            self.session = saved
            self._progress('resuming')
            try:
                result = self.call('session/load', dict(params, sessionId=saved))
            except ProtocolError as error:
                raise Handoff('原会话无法加载，请先核对交接摘要。') from error
            if result.get('sessionId', saved) != saved:
                raise Handoff('加载的会话与原会话不符。')
        else:
            result = self.call('session/new', params)
            if not identifier(result.get('sessionId')):
                raise ProtocolError('Agent 未返回可核对的会话 ID。')
            self.session = result['sessionId']
        modes = result.get('modes') or {}
        self.options = result.get('configOptions') or []
        modern = select_option(self.options, 'mode')
        available = (choices(modern) if modern else
                     [m['id'] for m in modes.get('availableModes', []) if identifier(m.get('id'))])
        self.metadata['modes'] = available
        if mode:
            if mode not in available:
                raise ProtocolError('本机授权的会话模式不可用。')
            if modern:
                if modern['currentValue'] != mode:
                    updated = self.call('session/set_config_option',
                                        dict(sessionId=self.session, configId=modern['id'], value=mode))
                    self.options = updated['configOptions']
                    confirmed = select_option(self.options, 'mode')
                    if not confirmed or confirmed['currentValue'] != mode:
                        raise ProtocolError('无法确认 ACP 会话模式。')
            elif modes.get('currentModeId') != mode:
                self.call('session/set_mode', {'sessionId': self.session, 'modeId': mode})
            self.required_mode = mode
        if model:
            # Some agents announce a provisional default while loading their local configuration.
            deadline = monotonic() + self.timeout
            while True:
                option = select_option(self.options, 'model')
                if option and option['currentValue'] == model:
                    self.required_model = model
                    break
                try:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise Empty()
                    self._event(self._receive(remaining), False)
                except Empty:
                    raise ProtocolError('未确认本机指定的模型，未发送任务。') from None
        return self.session

    def prompt(self, text, *, cancel=None, timeout=1800):
        if not self.session:
            raise ProtocolError('尚未建立 ACP 会话。')
        if cancel and cancel():
            return Response('cancelled', '', False)
        self.text = ''
        result = self.call('session/prompt', dict(sessionId=self.session, prompt=[dict(type='text', text=text)]),
                           cancel=cancel, timeout=timeout)
        reason = result.get('stopReason')
        if reason == 'cancelled':
            return Response('denied' if self.denied else 'cancelled', self.text, self.denied)
        if reason not in ('end_turn', 'max_tokens', 'max_turn_requests', 'refusal'):
            raise ProtocolError('无法确认 ACP 回合结果。')
        outcome = 'denied' if self.denied else 'completed' if reason == 'end_turn' else 'failed'
        return Response(outcome, self.text, self.denied)
