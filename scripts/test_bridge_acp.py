# SPDX-License-Identifier: AGPL-3.0-only
"""No online authentication or model. The test Agent is a real child process."""
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import unittest

from bridge_acp import ACP, AuthenticationRequired, Handoff, ProtocolError
from bridge_agents import Registry

PEER = Path(__file__).resolve().parent / 'fixtures' / 'acp_peer.py'


def argv(behavior):
    return [sys.executable, '-I', '-B', '-X', 'utf8', str(PEER), behavior]


class ACPTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.events = []
        self.registry = Registry(self.home)

    def client(self, behavior='normal'):
        return ACP(argv(behavior), self.home, progress=self.events.append, timeout=5, cancel_timeout=0.6)

    def test_open_mode_output_and_reconnect(self):
        for behavior in ('normal', 'legacy'):
            with self.client(behavior) as agent:
                sid = agent.open(mode='plan')
                self.assertEqual(agent.metadata['authMethods'], ['local'])
                response = agent.prompt('读取合成样本')
                self.assertEqual(response.text, '已检查 plan')
                self.assertEqual(response.outcome, 'completed')
            with self.client(behavior) as agent:
                self.assertEqual(agent.open(sid, 'plan'), sid)
                self.assertEqual(agent.prompt('再次读取').text, '已检查 plan')
            self.assertIn('resuming', self.events)
            self.assertIn('responding', self.events)

    def test_incompatible_or_unauthenticated(self):
        with self.assertRaises(ProtocolError):
            with self.client('incompatible'):
                self.fail()
        with self.client('requires-auth') as agent:
            self.assertRaises(AuthenticationRequired, agent.open)
        with self.client() as agent:
            self.assertRaises(ProtocolError, agent.open, mode='unavailable')

    def test_no_load_capability_does_not_create_another_session(self):
        with self.client('no-resume') as agent:
            self.assertRaises(Handoff, agent.open, 'saved')
            self.assertIsNone(agent.session)
            self.assertEqual(agent.number, 1)

    def test_unconfirmed_model_never_gets_a_prompt(self):
        with self.client() as agent:
            agent.timeout = 0.3
            self.assertRaises(ProtocolError, agent.open, model='local/test')
            self.assertEqual(agent.number, 2)

    def test_denies_tool_and_unsupported_filesystem_requests(self):
        with self.client('permission') as agent:
            agent.open(mode='plan')
            result = agent.prompt('合成权限请求')
        self.assertTrue(result.denied)
        self.assertEqual(result.outcome, 'denied')
        self.assertIn('拒绝成功', result.text)
        self.assertIn('denied', self.events)

    def test_cancel_and_wait_for_confirmed_stop(self):
        with self.client('wait') as agent:
            agent.open()
            result = agent.prompt('等待', cancel=lambda: 'responding' in self.events)
            self.assertEqual(result.outcome, 'cancelled')
        self.assertIn('cancelling', self.events)
        self.assertIsNotNone(agent.proc.returncode)

    def test_cancellation_or_connection_loss_cannot_look_successful(self):
        for behavior, error in (('ambiguous', ProtocolError), ('hang', TimeoutError),
                                ('disconnect', ProtocolError), ('wrong-session', ProtocolError),
                                ('drift', ProtocolError)):
            self.events.clear()
            with self.subTest(behavior=behavior), self.client(behavior) as agent:
                agent.open(mode='plan')
                self.assertRaises(error, agent.prompt, '核对',
                                  cancel=lambda: behavior in ('ambiguous', 'hang') and 'responding' in self.events)

    def test_register_probe_enable_disable_replace(self):
        name = '本地评审'
        for bad in ('Codex', 'codex', '../external', 'exe\n'):
            self.assertRaises(ValueError, self.registry.register, bad, argv('normal'))
        self.assertRaises(ValueError, self.registry.register, name, argv('normal'), review=True, mode='plan')
        self.registry.register(name, argv('normal'), review=True, isolated=True, mode='plan')
        grants = {name: ['execute', 'review']}
        self.assertEqual(self.registry.available(grants), {})
        self.assertRaises(ValueError, self.registry.enable, name, True)
        metadata = self.registry.check(name)
        self.assertTrue(metadata['loadSession'])
        self.registry.enable(name, True)
        self.registry.check(name)
        self.assertNotIn('argv', self.registry.summary()[name])
        self.assertEqual(self.registry.available(grants), {name: ['review']})
        self.assertRaises(ValueError, self.registry.register, name, argv('normal'), replace=True)
        self.registry.enable(name, False)
        self.assertFalse(self.registry.available(grants))
        self.registry.register(name, argv('normal'), replace=True)
        self.registry.check(name)
        self.registry.enable(name, True)
        self.assertEqual(self.registry.available(grants), {name: ['execute']})

    def test_login_requirement_is_recorded_and_keeps_agent_disabled(self):
        self.registry.register('A', argv('requires-auth'))
        self.assertRaises(AuthenticationRequired, self.registry.check, 'A')
        self.assertTrue(self.registry.summary()['A']['authenticationRequired'])
        self.assertRaises(ValueError, self.registry.enable, 'A', True)

    def test_program_change_invalidates_registration(self):
        script = self.home / 'isolated copy.py'
        shutil.copyfile(PEER, script)
        args = argv('normal')
        args[-2] = str(script)
        self.registry.register('A', args)
        self.registry.check('A')
        self.registry.enable('A', True)
        self.assertTrue(self.registry.available({'A': ['execute']}))
        script.write_text('# changed', encoding='utf-8')
        self.assertFalse(self.registry.available({'A': ['execute']}))
        self.assertRaises(ValueError, self.registry.check, 'A')
