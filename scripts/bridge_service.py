# SPDX-License-Identifier: AGPL-3.0-only
"""Control the current user's scanner or executor, without a system daemon or PID-based termination."""
import argparse
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
from tempfile import NamedTemporaryFile
from threading import Thread
import time
from xml.parsers.expat import ExpatError

from bridge_agents import Registry
from bridge_codex import app_server_environment
from bridge_config import HOME, PROFILE, ROOT, check_binding, require_profile
from bridge_devices import CODEX
from bridge_platform import instance, running, tool
import feishu_dispatch as scanner
import bridge_worker as executor


def ordinary_user():
    if os.name == 'nt':
        import ctypes
        return not ctypes.windll.shell32.IsUserAnAdmin()
    return os.geteuid() != 0


def dependencies(profile, role):
    names = ['git']
    if role == 'scanner':
        names.append('lark-cli')
        if 'coordinator' not in profile or 'taskPolicy' in profile or 'autoFill' in profile:
            names.append('codex')
    elif CODEX in profile.get('worker', {}).get('agents', {}):
        names.append('codex')
    return {name: tool(name) for name in names}


def launch_environment(tools):
    # launchd does not read shell profiles. Only pass executable search paths and an explicit Codex home.
    paths = [str(Path(exe).parent) for exe in tools.values() if exe]
    paths.extend(str(Path(path)) for path in os.get_exec_path() if path and Path(path).is_absolute())
    env = {'PATH': os.pathsep.join(dict.fromkeys(paths))}
    if os.environ.get('CODEX_HOME') and Path(os.environ['CODEX_HOME']).is_absolute():
        env['CODEX_HOME'] = os.environ['CODEX_HOME']
    return env


class LoginAgent:
    """Install only at next login. Removing the plist leaves active turns alone."""
    def __init__(self, service, directory=None):
        self.directory = directory or Path.home() / 'Library' / 'LaunchAgents'
        label = f'io.github.embracex1998.feishu-bridge.{service.role}.{service.identity[:16]}'
        self.path = self.directory / (label + '.plist')
        self.definition = dict(Label=label, ProgramArguments=service.command, RunAtLoad=True,
                               WorkingDirectory=str(ROOT), ProcessType='Background',
                               EnvironmentVariables=launch_environment(service.tools))

    def state(self):
        if (self.directory.is_symlink() or self.path.is_symlink() or
                self.directory.exists() and not self.directory.is_dir()):
            return '同名文件占用'
        if not self.path.exists():
            return '未安装'
        if not self.path.is_file() or self.path.stat().st_size > 65536:
            return '同名文件占用'
        if sys.platform == 'darwin' and self.path.stat().st_uid != os.getuid():
            return '同名文件占用'
        try:
            data = plistlib.loads(self.path.read_bytes())
        except (ValueError, TypeError, plistlib.InvalidFileException, OverflowError, ExpatError):
            return '同名文件占用'
        if not isinstance(data, dict) or set(data) != set(self.definition):
            return '同名文件占用'
        if any(data.get(k) != v for k, v in self.definition.items() if k != 'EnvironmentVariables'):
            return '同名文件占用'
        env = data['EnvironmentVariables']
        if not isinstance(env, dict) or set(env) - {'PATH', 'CODEX_HOME'}:
            return '同名文件占用'
        return '已安装' if env == self.definition['EnvironmentVariables'] else '已安装，工具路径有变化'

    def install(self):
        current = self.state()
        if current == '已安装':
            return
        if current != '未安装':
            raise RuntimeError('保留现有登录项，请先核对同名文件或已变更的路径。')
        self.directory.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=self.directory, delete=False) as f:
            plistlib.dump(self.definition, f)
        tmp = Path(f.name)
        try:
            # Do not replace an unrelated item created between the check and installation.
            os.link(tmp, self.path)
        finally:
            tmp.unlink()
        if self.state() != '已安装':
            raise RuntimeError('登录项复核失败。')

    def uninstall(self):
        state = self.state()
        if state == '未安装':
            return
        if not state.startswith('已安装'):
            raise RuntimeError('已有其他登录项，原文件已保留。')
        self.path.unlink()


class Service:
    def __init__(self, role):
        self.role = role
        self.module = scanner if role == 'scanner' else executor
        self.command = [sys.executable, '-B', '-X', 'utf8', str(Path(self.module.__file__).resolve()), 'run']
        self.identity = instance(role, HOME, PROFILE.get('project', ROOT))
        self.tools = dependencies(PROFILE, role)

    def doctor(self):
        result = dict(python=sys.version.split()[0], role=self.role, stateDirectory=str(self.module.STATUS.parent),
                      regularUser=ordinary_user(), tools=self.tools, localProfile=bool(PROFILE),
                      configured=self.module.CONFIG.is_file())
        if self.role == 'worker' and 'worker' in PROFILE:
            result['availableAgents'] = Registry().available(PROFILE['worker']['agents'])
        return result

    def verify(self):
        profile = require_profile()
        if sys.version_info < (3, 12) or not ordinary_user():
            raise RuntimeError('请使用普通用户与 Python 3.12 或更高版本。')
        if missing := [name for name, path in self.tools.items() if not path]:
            raise RuntimeError('找不到本机依赖 ' + '、'.join(missing))
        if not self.module.CONFIG.is_file():
            raise RuntimeError('请先执行该角色的 configure 命令。')
        if self.role == 'scanner':
            check_binding(scanner.load(scanner.CONFIG))
        else:
            if 'worker' not in profile:
                raise RuntimeError('请先配置本机 worker。')
            executor.check()
            if not Registry().available(profile['worker']['agents']):
                raise RuntimeError('没有本机可用且已启用的 Agent。')

    def status(self):
        report = scanner.load(self.module.STATUS) if self.module.STATUS.is_file() else {}
        live = running(self.module.LOCK)
        own = report.get('instance') == self.identity
        result = dict(role=self.role, running=live, matched=own,
                      state=report.get('state', '启动中') if live and own else '其他实例占用' if live else '未运行')
        if own:
            result['lastReport'] = report
        if sys.platform == 'darwin':
            result['login'] = LoginAgent(self).state()
        return result

    def start(self, timeout=20):
        self.verify()
        current = self.status()
        if current['running']:
            if current['matched']:
                return current
            raise RuntimeError('运行目录由其他实例占用，未启动新进程。')
        env = app_server_environment() | launch_environment(self.tools)
        child = subprocess.Popen(self.command, cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=os.name != 'nt',
                                 creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        Thread(target=child.wait, daemon=True).start()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = self.status()
            if (state['running'] and state['matched'] and state['lastReport'].get('pid') == child.pid
                    and state['state'] != '启动中'):
                return state
            if child.poll() is not None:
                raise RuntimeError('启动进程已退出，请核对本机日志和单实例锁。')
            time.sleep(0.2)
        state = self.status()
        if state['running'] and state['matched']:
            return state
        raise RuntimeError('未能确认启动状态，请先检查进程锁与日志。')

    def stop(self, timeout=12):
        state = self.status()
        if not state['running']:
            return state
        if not state['matched'] or not ordinary_user():
            raise RuntimeError('仅可停止本用户与本项目匹配的实例。')
        self.module.STOP.touch()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and running(self.module.LOCK):
            time.sleep(0.2)
        state = self.status()
        if state['running']:
            state['state'] = '已请求停止，等待正在处理的任务'
        return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('doctor', 'status', 'start', 'stop', 'install', 'uninstall'))
    parser.add_argument('--role', default='scanner', choices=('scanner', 'worker'))
    args = parser.parse_args()
    service = Service(args.role)
    if args.action in ('install', 'uninstall'):
        if sys.platform != 'darwin' or not ordinary_user():
            raise RuntimeError('此登录启动命令仅用于 macOS 普通用户，Windows 扫描器请使用 feishu_dispatch.ps1。')
        agent = LoginAgent(service)
        if args.action == 'install':
            service.verify()
            agent.install()
        else:
            agent.uninstall()
        print(agent.state(), agent.path, '下次登录生效，当前服务不变。')
        return
    result = getattr(service, args.action)()
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (KeyError, ValueError, OSError, RuntimeError) as exc:
        sys.exit(f'操作未完成。{exc}')
