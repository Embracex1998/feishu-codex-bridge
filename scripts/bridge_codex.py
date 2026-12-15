# SPDX-License-Identifier: AGPL-3.0-only
"""Local Codex App Server client for the manual and Feishu dispatch paths."""
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import threading
from time import monotonic
import uuid


def app_server_environment():
    """An independent stdio server cannot reuse its parent Desktop session's runtime."""
    parent_only = {
        'CODEX_APP_TOOLS_PIPE_PATH', 'CODEX_APP_RUNTIME_CLI_PATH',
        'CODEX_WINDOWS_REGISTERED_CORE', 'CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY',
        'CODEX_INTERNAL_ORIGINATOR_OVERRIDE', 'CODEX_THREAD_ID', 'CODEX_SESSION_ID', 'CODEX_TOOL_CALL_ID',
    }
    return {k: v for k, v in os.environ.items() if k.upper() not in parent_only}


class ThreadBusy(RuntimeError):
    """The thread is open for writing in another client."""


class Codex:
    def __init__(self, cwd):
        self.cwd = Path(cwd)
        self.events = queue.Queue()
        self.finished = {}
        self.cancel = None

    def __enter__(self):
        exe = shutil.which('codex.exe') or shutil.which('codex')
        if not exe:
            raise RuntimeError('找不到 Codex 命令行。')
        self.proc = subprocess.Popen([exe, 'app-server', '--listen', 'stdio://'], cwd=self.cwd,
                                     env=app_server_environment(),
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        def receive():
            try:
                # The reader owns the pipe. Closing it from the controller can
                # block if a Windows child still holds the other end open.
                with self.proc.stdout as stream:
                    for line in stream:
                        self.events.put(line)
            finally:
                self.events.put(None)

        self.reader = threading.Thread(target=receive, daemon=True)
        self.reader.start()
        try:
            self.call('initialize', {'clientInfo': {'name': 'feishu_codex_bridge', 'version': '0.1.0'},
                                     'capabilities': {'experimentalApi': True}})
            self.send({'method': 'initialized'})
            return self
        except BaseException:
            self.close()
            raise

    def send(self, obj):
        self.proc.stdin.write(json.dumps(obj, ensure_ascii=False).encode('utf-8') + b'\n')
        self.proc.stdin.flush()

    def receive(self, timeout):
        try:
            line = self.events.get(timeout=timeout)
        except queue.Empty as error:
            raise TimeoutError('等待本地 Codex 响应超时，请按已有会话 ID 核对。') from error
        if line is None:
            raise RuntimeError('本地 Codex 连接已断开。')
        packet = json.loads(line)
        if 'method' in packet and 'id' in packet:
            # No approval, credential or tool request is auto-accepted.
            self.send({'id': packet['id'], 'error': {'code': -32601, 'message': 'Open the thread to respond.'}})
        if packet.get('method') == 'turn/completed':
            params = packet['params']
            self.finished[(params['threadId'], params['turn']['id'])] = params['turn']['status']
        return packet

    def call(self, method, params):
        key = uuid.uuid4().hex
        self.send({'id': key, 'method': method, 'params': params})
        while True:
            packet = self.receive(90)
            if packet.get('id') == key:
                if 'error' in packet:
                    if 'active writer' in packet['error'].get('message', '').lower():
                        raise ThreadBusy('会话正在其他客户端使用，请在原会话核对。')
                    raise RuntimeError(f"Codex {method} 失败，错误码 {packet['error']['code']}。")
                return packet['result']

    def read(self, tid):
        return self.call('thread/read', {'threadId': tid, 'includeTurns': False})['thread']

    def link(self, tid, path):
        path = str(Path(path).resolve())
        record = self.call('thread/attachment/add', {
            'threadId': tid, 'attachmentType': 'worktree', 'identityKey': path,
            'payload': {'path': path}
        })['attachment']
        if record['attachmentType'] != 'worktree' or record['payload']['path'] != path:
            raise RuntimeError('工作树关联校验失败。')

    def project_for(self, root):
        """Select the desktop project by its exact root, never by folder name or cwd prefix."""
        root = Path(root).resolve()
        projects, cursors = set(), set()
        cursor = None
        while True:
            page = self.call('project/list', {'cursor': cursor, 'limit': 100})
            for entry in page['data']:
                if any(Path(r['path']).resolve() == root for r in entry['roots']):
                    projects.add(entry['id'])
            cursor = page.get('nextCursor')
            if not cursor:
                break
            if cursor in cursors:
                raise RuntimeError('Codex 项目列表分页异常。')
            cursors.add(cursor)
        if len(projects) != 1:
            raise RuntimeError('请核对 Codex 桌面端的工作区根目录，未能唯一匹配当前项目。')
        return projects.pop()

    def create(self, title, *, project_id, read_only=False):
        # Thread-level developer instructions survive desktop follow-ups.
        # Dispatch-specific instructions belong in the current turn only.
        reply = self.call('thread/start', {
            'cwd': str(self.cwd), 'sandbox': 'read-only' if read_only else 'workspace-write', 'ephemeral': False,
            'approvalPolicy': 'never', 'projectId': project_id,
            'useSearchMcp': False,
        })
        if read_only and (reply['sandbox']['type'] != 'readOnly' or reply['sandbox'].get('networkAccess')):
            raise RuntimeError('创建只读评审会话失败。')
        thread = reply['thread']
        tid = thread['id']
        if (thread['ephemeral'] or Path(thread['cwd']).resolve() != self.cwd.resolve()
                or thread.get('projectId') != project_id):
            raise RuntimeError('Codex 返回的工作树目录或项目归属不一致。')
        self.call('thread/name/set', {'threadId': tid, 'name': title})
        return tid

    def _resume(self, tid, *, review):
        response = self.call('thread/resume', {
            'threadId': tid, 'cwd': str(self.cwd), 'sandbox': 'read-only' if review else 'workspace-write',
            'approvalPolicy': 'never', 'useSearchMcp': False,
        })
        thread = response['thread']
        if (thread['id'] != tid or thread['status']['type'] != 'idle' or
                Path(response['cwd']).resolve() != self.cwd.resolve() or
                Path(thread['cwd']).resolve() != self.cwd.resolve()):
            raise RuntimeError('恢复的会话、状态或独立工作目录不匹配，已停止。')
        policy = response['sandbox']
        if review and (policy['type'] != 'readOnly' or policy.get('networkAccess')):
            raise RuntimeError('未能确认只读评审环境，已停止。')

    def resume_review(self, tid):
        self._resume(tid, review=True)

    def resume_execution(self, tid):
        self._resume(tid, review=False)

    def review(self, tid, prompt):
        return self._turn(tid, prompt, sandboxPolicy={'type': 'readOnly', 'networkAccess': False},
                          approvalPolicy='never')

    def run(self, tid, prompt):
        # A successful resume can still report the prior turn's read-only
        # policy. Pin the writable scope to this worktree for this turn only.
        return self._turn(tid, prompt,
                          sandboxPolicy={'type': 'workspaceWrite', 'writableRoots': [str(self.cwd.resolve())],
                                         'networkAccess': False, 'excludeTmpdirEnvVar': True, 'excludeSlashTmp': True},
                          approvalPolicy='never')

    def _turn(self, tid, prompt, **policy):
        turn = self.call('turn/start', {'threadId': tid, 'cwd': str(self.cwd.resolve()), 'input': [
            {'type': 'text', 'text': prompt, 'text_elements': []}
        ], **policy})['turn']
        key = (tid, turn['id'])
        deadline = None
        while key not in self.finished:
            if self.cancel and self.cancel() and not deadline:
                self.call('turn/interrupt', {'threadId': tid, 'turnId': turn['id']})
                deadline = monotonic() + 30
                continue
            if deadline and monotonic() >= deadline:
                raise TimeoutError('未收到 Codex 中断确认。')
            try:
                self.receive(0.5 if self.cancel else None)
            except TimeoutError:
                if not self.cancel:
                    raise
        return self.finished[key]

    def close(self):
        try:
            self.proc.stdin.close()
        except BrokenPipeError:
            pass
        try:
            self.proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            self.proc.wait(timeout=5)
        self.reader.join(timeout=2)

    def __exit__(self, *args):
        self.close()
