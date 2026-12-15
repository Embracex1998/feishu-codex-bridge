# SPDX-License-Identifier: AGPL-3.0-only
"""Use temporary directories, local subprocesses and a test LaunchAgents folder only."""
import os
from pathlib import Path
import plistlib
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

import bridge_platform as runtime
import bridge_service as service
from test_bridge_simulation import SimulatedSource


class PlatformTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix='bridge-service-'))).resolve()
        self.lock = self.root / 'process.lock'
        self.enterContext(patch.multiple(service.scanner, LOCK=self.lock, STATUS=self.root / 'status.json',
                                         STOP=self.root / 'stop', CONFIG=self.root / 'config.json'))
        self.enterContext(patch.multiple(service, HOME=self.root, PROFILE=dict(project=str(self.root))))
        self.enterContext(patch.object(service, 'ordinary_user', return_value=True))
        self.scanner = service.Service('scanner')
        self.worker = service.Service('worker')
        self.folder = self.root / '模拟登录项'
        self.login = service.LoginAgent(self.scanner, self.folder)

    def test_lock_has_one_owner_and_other_roles_are_independent(self):
        self.assertFalse(runtime.running(self.lock))
        with runtime.exclusive(self.lock):
            self.assertTrue(runtime.running(self.lock))
            with self.assertRaises(OSError):
                with runtime.exclusive(self.lock):
                    self.fail('double launch')
            with runtime.exclusive(self.root / 'another.lock'):
                self.assertTrue(runtime.running(self.lock))
        self.assertFalse(runtime.running(self.lock))
        self.assertNotEqual(self.scanner.identity, self.worker.identity)

    def test_real_child_start_status_duplicate_stop_and_restart_after_crash(self):
        peer = Path(__file__).resolve().parent / 'fixtures/service_peer.py'
        self.scanner.command = [sys.executable, '-B', '-X', 'utf8', str(peer), str(self.root), self.scanner.identity]
        self.enterContext(patch.object(self.scanner, 'verify'))
        self.addCleanup(self.scanner.stop)
        status = self.scanner.start()
        self.assertTrue(status['running'] and status['matched'])
        pid = status['lastReport']['pid']
        self.assertEqual(self.scanner.start()['lastReport']['pid'], pid)
        self.assertNotEqual(os.getpid(), pid)
        (self.root / 'crash').touch()
        deadline = time.monotonic() + 5
        while runtime.running(self.lock) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(self.scanner.status()['running'])
        (self.root / 'crash').unlink()
        self.assertTrue(self.scanner.start()['matched'])
        self.assertFalse(self.scanner.stop()['running'])
        self.assertFalse(self.scanner.stop()['running'])

    def test_no_stop_of_unknown_instance(self):
        service.scanner.save(self.root / 'status.json', dict(instance='other', pid=os.getpid()))
        with runtime.exclusive(self.lock):
            self.assertRaises(RuntimeError, self.scanner.stop)
        self.assertFalse((self.root / 'stop').exists())

    def test_launchagent_round_trip_and_no_secret_environment(self):
        self.assertEqual(self.login.state(), '未安装')
        with patch.dict(os.environ, SYNTHETIC_PRIVATE_KEY='should-not-leak'):
            agent = service.LoginAgent(self.scanner, self.folder)
            agent.install()
            agent.install()
        self.assertEqual(agent.state(), '已安装')
        self.assertNotIn(b'should-not-leak', agent.path.read_bytes())
        data = plistlib.loads(agent.path.read_bytes())
        self.assertTrue(data['RunAtLoad'])
        self.assertEqual(data['ProgramArguments'][-1], 'run')
        self.assertEqual(Path(data['ProgramArguments'][-2]).name, 'feishu_dispatch.py')
        self.assertNotIn('KeepAlive', data)
        other = service.LoginAgent(self.worker, self.folder)
        other.install()
        self.assertNotEqual(other.path, agent.path)
        if sys.platform == 'darwin':
            subprocess.run(['/usr/bin/plutil', '-lint', str(agent.path), str(other.path)],
                           capture_output=True, check=True, timeout=10)
        agent.uninstall()
        agent.uninstall()
        self.assertEqual(agent.state(), '未安装')
        self.assertTrue(other.path.exists())
        other.uninstall()

    def test_foreign_or_damaged_plist_preserved(self):
        self.folder.mkdir()
        for data in (b'unknown', b'<?xml version="1.0"?><plist><', plistlib.dumps(dict(self.login.definition,
                                                                                     ProgramArguments=['other']))):
            self.login.path.write_bytes(data)
            self.assertRaises(RuntimeError, self.login.install)
            self.assertRaises(RuntimeError, self.login.uninstall)
            self.assertEqual(self.login.path.read_bytes(), data)

    def test_detect_user_tools_and_noninteractive_paths(self):
        with patch.object(runtime.sys, 'platform', 'darwin'), patch.object(Path, 'home', return_value=self.root):
            self.assertEqual(runtime.state_home('Example'), self.root / 'Library/Application Support/Example')
        with patch.object(runtime.sys, 'platform', 'win32'), patch.dict(os.environ, LOCALAPPDATA=str(self.root)):
            self.assertEqual(runtime.state_home('Example'), self.root / 'Example')
        with patch('bridge_platform.shutil.which', return_value=None), \
                patch.object(Path, 'is_file', lambda p: p.as_posix().endswith('Codex.app/Contents/Resources/codex')
                             or p.as_posix() == '/opt/homebrew/bin/lark-cli'), patch.object(os, 'access', return_value=True):
            self.assertEqual(Path(runtime.tool('codex', platform='darwin')).name, 'codex')
            self.assertEqual(Path(runtime.tool('lark-cli', platform='darwin')).as_posix(), '/opt/homebrew/bin/lark-cli')
            self.assertIsNone(runtime.tool('absent', platform='darwin'))
        self.assertEqual(set(service.dependencies({'coordinator': {}}, 'scanner')), {'git', 'lark-cli'})
        self.assertEqual(set(service.dependencies({'coordinator': {}, 'autoFill': {}}, 'scanner')),
                         {'git', 'lark-cli', 'codex'})
        self.assertEqual(set(service.dependencies({'worker': {'agents': {'外部': []}}}, 'worker')), {'git'})


class WakeUp(SimulatedSource):
    def test_no_unobserved_turn_on_wake_or_time_rollback(self):
        self.restart()
        self.publish('recPause', '模拟任务')
        with patch.object(service.scanner.time, 'time', side_effect=[100, 1000, 800, 860]), \
                patch.object(service.scanner, 'execute', return_value={}) as execute:
            self.scan()
            self.scan(900)
            self.scan(60)
            execute.assert_not_called()
            self.scan(60)
            execute.assert_called_once()
