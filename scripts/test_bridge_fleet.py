# SPDX-License-Identifier: AGPL-3.0-only
"""Real loopback delivery with synthetic releases, a disposable SQLite queue and two devices."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
import shutil
import ssl
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from bridge_config import validate_profile
from bridge_devices import CODEX, contract, endpoint, validate_devices
from bridge_fleet import Broker, LOST, ONLINE, RESERVE, ref
from bridge_policy import Decision
from bridge_transport import Client, Refused, new_key, serving
import feishu_dispatch as scanner
import feishu_tasks as tasks
from test_task_sessions import item, PUBLISHED

A, B = '开发机 A', '开发机 B'
REVIEWER = '评审助手'
GRANTS = {CODEX: ['review', 'execute', 'simple', 'accept'], REVIEWER: ['review']}
PINS = {'index': '9' * 40, 'desktop': 'a' * 40, 'server': 'b' * 40}


def fleet(root):
    devices = {d: dict(tokenHash=new_key(root / d), slots=2, agents=GRANTS) for d in (A, B)}
    return {'project': str(root), 'targets': {'研发': ['Fake', 'tblA'], '测试': ['Fake', 'tblB']},
            'gitProgress': {'branches': {'desktop': ['main']}},
            'coordinator': dict(projectId='演示', port=9876, devices=devices)}


def client_options(root, device, port):
    return dict(projectId='演示', device=device, slots=2, agents=GRANTS,
                url=f'http://127.0.0.1:{port}', tokenFile=str(root / device))


def proof(offer):
    return {key: offer[key] for key in ('version', 'ticket')}


class DispatchFleet(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.profile = validate_profile(fleet(self.root))
        self.now = 1000
        self.validated = []
        self.allowed = True
        self.restart()
        self.task = replace(item(), digest='f' * 64, session='private', progress='prior')

    def validate(self, task, version):
        self.validated.append((task, version))
        return self.allowed

    def restart(self):
        self.broker = Broker(self.root / 'test.sqlite3', self.profile, PINS, self.validate, clock=lambda: self.now)

    def submit(self, task=None, pub=12, mode='review'):
        task = task or self.task
        version = tasks.token(task, (pub, 0))
        self.broker.submit(task, version, pub, Decision(mode))
        return version

    def heartbeat(self, device, offered=GRANTS, free=2):
        self.broker.heartbeat(device, offered, free)

    def start(self, device, offer):
        return self.broker.request(device, 'start', proof(offer))

    def test_offline_target_and_return(self):
        version = self.submit(replace(self.task, device=B))
        self.heartbeat(A)
        self.heartbeat(B)
        self.now += ONLINE
        self.heartbeat(A)
        self.assertFalse(self.broker.claim(A))
        self.assertEqual(self.broker.status(version), ('等待开发机 B 上线', None))
        self.heartbeat(B)
        offer = self.broker.claim(B)
        self.assertEqual(offer['version'], version)
        self.assertNotIn('task', offer)
        self.assertRaises(Refused, self.start, A, offer)
        data = self.start(B, offer)
        self.assertEqual(data['task']['device'], B)
        for key in ('link', 'progress', 'session'):
            self.assertEqual(data['task'][key], '')
        self.assertEqual(self.validated[0][1], version)
        self.assertRaises(Refused, self.start, B, offer)
        self.assertFalse(self.broker.claim(B))

    def test_agent_and_device_are_both_required(self):
        version = self.submit(replace(self.task, device=B, agent=REVIEWER))
        self.heartbeat(A)
        self.heartbeat(B, {CODEX: ['review']})
        self.assertFalse(self.broker.claim(A))
        self.assertFalse(self.broker.claim(B))
        self.assertIn('Agent', self.broker.status(version)[0])
        self.heartbeat(B, free=0)
        self.assertIn('名额', self.broker.status(version)[0])
        self.heartbeat(B)
        offer = self.broker.claim(B)
        self.assertEqual(offer['agent'], REVIEWER)
        self.start(B, offer)
        self.broker.pulse(B, **proof(offer), phase='denied', thread=str(uuid4()))
        message, link = self.broker.status(version)
        self.assertIn('开发机 B · 评审助手 · 已拒绝额外权限', message)
        self.assertIsNone(link)

    def test_only_agent_and_project_grant_intersection(self):
        self.profile['coordinator']['devices'][A]['agents'] = {CODEX: ['review']}
        self.restart()
        self.submit(replace(self.task, agent=REVIEWER))
        self.heartbeat(A)
        self.heartbeat(B)
        self.assertFalse(self.broker.claim(A))
        self.assertEqual(self.broker.claim(B)['agent'], REVIEWER)
        version = self.submit(replace(item(2), agent=REVIEWER, immediate=True), mode='execute')
        self.assertIn('能力不符', self.broker.status(version)[0])
        self.assertFalse(self.broker.claim(B))

    def test_atomic_contenders_and_replay_after_restart(self):
        version = self.submit()
        self.heartbeat(A)
        self.heartbeat(B)

        def claim(device):
            return device, self.broker.claim(device)
        with ThreadPoolExecutor(max_workers=8) as pool:
            winner, = [(d, o) for d, o in pool.map(claim, (A, B) * 5) if o]
        device, offer = winner
        self.assertEqual(version, offer['version'])
        self.start(device, offer)
        self.restart()
        self.heartbeat(A)
        self.heartbeat(B)
        self.assertEqual(self.submit(), version)
        self.assertRaises(Refused, self.start, device, offer)
        self.assertFalse(self.broker.claim(A) or self.broker.claim(B))
        tid = str(uuid4())
        self.broker.finish(device, **proof(offer), outcome='review', thread=tid)
        self.broker.finish(device, **proof(offer), outcome='review', thread=tid)
        self.assertRaises(Refused, self.broker.finish, device, **proof(offer), outcome='execute', thread=tid)
        self.assertEqual(self.broker.status(version)[1], tid)
        self.restart()
        self.heartbeat(A)
        self.assertFalse(self.broker.claim(A))

    def test_expired_reservation_can_move_but_started_one_cannot(self):
        v = self.submit()
        self.heartbeat(B)
        abandoned = self.broker.claim(B)
        self.now += RESERVE
        self.heartbeat(A)
        other = self.broker.claim(A)
        self.assertNotEqual(abandoned['ticket'], other['ticket'])
        self.heartbeat(B)
        self.assertRaises(Refused, self.start, B, abandoned)
        self.start(A, other)
        self.now += LOST - 1
        self.broker.pulse(A, **proof(other), phase='review')
        self.now += 3
        self.assertIn('评审中', self.broker.status(v)[0])
        self.now += LOST
        self.restart()
        self.assertIn('结果不明', self.broker.status(v)[0])
        self.heartbeat(B)
        new = self.submit(replace(self.task, device=B), 15)
        self.assertIn('原任务停止', self.broker.status(new)[0])
        self.assertFalse(self.broker.claim(B))
        self.broker.handoff(v)
        self.assertEqual(self.broker.claim(B)['version'], new)
        self.assertRaises(Refused, self.broker.finish, A, **proof(other), outcome='review', thread=str(uuid4()))

    def test_unchanged_republication_during_and_after_success(self):
        self.submit()
        self.heartbeat(A)
        job = self.broker.claim(A)
        self.start(A, job)
        same = self.submit(replace(self.task, stamp='new stamp'), 13)
        self.assertFalse(self.broker.claim(A))
        tid = str(uuid4())
        self.broker.finish(A, **proof(job), outcome='review', thread=tid)
        self.assertEqual(self.broker.status(same)[1], tid)
        self.assertIn('相同内容已处理', self.broker.status(same)[0])
        self.assertFalse(self.broker.claim(A))
        another = self.submit(replace(self.task, stamp='newer stamp'), 14)
        self.assertIn('相同内容已处理', self.broker.status(another)[0])
        self.assertFalse(self.broker.claim(A))
        changed = self.submit(replace(self.task, digest='2' * 64), 16)
        self.assertEqual(self.broker.claim(A)['version'], changed)

    def test_clock_rollback_and_late_known_result(self):
        v = self.submit()
        self.heartbeat(A)
        job = self.broker.claim(A)
        self.start(A, job)
        self.now -= 1
        self.assertIn('待核对', self.broker.status(v)[0])
        self.broker.finish(A, **proof(job), outcome='review', thread=str(uuid4()))
        self.assertIn('评审结束', self.broker.status(v)[0])

    def test_withdrawal_preflight_and_guard(self):
        v = self.submit()
        self.heartbeat(A)
        offer = self.broker.claim(A)
        self.allowed = False
        self.assertRaises(Refused, self.start, A, offer)
        self.allowed = True
        self.broker.retire(ref(self.task))
        self.assertIn('撤回', self.broker.status(v)[0])
        self.assertRaises(Refused, self.start, A, offer)
        self.submit(replace(self.task, device=B), 13)
        self.heartbeat(B)
        offer = self.broker.claim(B)
        self.start(B, offer)
        self.allowed = False
        self.assertRaises(Refused, self.broker.request, B, 'guard', proof(offer))
        self.assertFalse(self.broker.claim(A))

    def test_revoked_while_reading_feishu_fails_second_check(self):
        self.submit()
        self.heartbeat(A)
        offer = self.broker.claim(A)

        def revoke(task, version):
            self.broker.retire(ref(task))
            return True
        self.broker.verify = revoke
        self.assertRaises(Refused, self.start, A, offer)

    def test_force_new_operator_requires_implementation_handoff(self):
        v = self.submit(replace(self.task, immediate=True), mode='execute')
        self.heartbeat(B)
        offer = self.broker.claim(B)
        self.start(B, offer)
        self.assertRaises(Refused, self.broker.handoff, v)
        self.broker.finish(B, **proof(offer), outcome='execute', thread=str(uuid4()))
        v2 = self.submit(replace(self.task, device=A), 16)
        self.heartbeat(A)
        self.assertFalse(self.broker.claim(A))
        self.assertIn('交接', self.broker.status(v2)[0])
        self.assertIn(v, [r['version'] for r in self.broker.active(include_previous=True)])
        self.broker.handoff(v)
        self.assertEqual(self.broker.claim(A)['version'], v2)

    def test_reports_from_current_owner_only(self):
        v = self.submit()
        self.heartbeat(A)
        job = self.broker.claim(A)
        self.start(A, job)
        evidence = [dict(name='desktop', sha='b' * 40, status='已合并', target='main')]
        self.assertRaises(Refused, self.broker.report, A, **proof(job), evidence=evidence)
        self.broker.finish(A, **proof(job), outcome='review', thread=str(uuid4()))
        self.assertFalse(self.broker.reports(B)['jobs'])
        self.assertEqual(self.broker.reports(A)['jobs'][0]['version'], v)
        self.assertRaises(Refused, self.broker.report, B, **proof(job), evidence=evidence)
        for bad in (dict(target='secret'), dict(status='伪造'), dict(link='untrusted'), dict(sha='0'),
                    dict(status='已验收', target=''), dict(status='确认验收', target='')):
            self.assertRaises(Refused, self.broker.report, A, **proof(job), evidence=[dict(evidence[0], **bad)])
        self.broker.report(A, **proof(job), evidence=evidence)
        self.assertIn('已合并', self.broker.status(v)[0])
        self.submit(replace(self.task, device=B), 14)
        self.assertRaises(Refused, self.broker.report, A, **proof(job), evidence=evidence)

    def test_legacy_display_requires_a_new_structured_report_from_the_same_owner(self):
        version = self.submit()
        self.heartbeat(A)
        job = self.broker.claim(A)
        self.start(A, job)
        thread = str(uuid4())
        self.broker.finish(A, **proof(job), outcome='review', thread=thread)
        with self.broker.transaction() as db:
            db.execute('UPDATE jobs SET git=? WHERE version=?', ('已合并 · 客户端 main bbbbbbbb', version))
        self.restart()
        legacy, tid = self.broker.delivery(version)
        self.assertEqual(tid, thread)
        self.assertIn('已合并', legacy.text())
        self.assertFalse(legacy.merge)
        entry = dict(name='desktop', sha='b' * 40, status='已合并', target='main')
        self.broker.report(A, **proof(job), evidence=[entry])
        first, _ = self.broker.delivery(version)
        self.assertTrue(first.merge)
        self.assertEqual(first.text(), legacy.text())
        self.restart()
        self.broker.report(A, **proof(job), evidence=[dict(entry, sha='b' * 8 + 'a' * 32)])
        later, _ = self.broker.delivery(version)
        self.assertGreater(later.sequence, first.sequence)
        self.assertNotEqual(later.merge, first.merge)
        self.assertEqual(later.text(), first.text())
        self.broker.handoff(version)
        self.assertFalse(self.broker.delivery(version)[0].merge)

    def test_scope_or_required_component_mismatch_prevents_signoff(self):
        version = self.submit(replace(self.task, route='双端开发'))
        self.heartbeat(A)
        job = self.broker.claim(A)
        self.start(A, job)
        self.broker.finish(A, **proof(job), outcome='review', thread=str(uuid4()))
        evidence = [dict(name='desktop', sha='b' * 40, status='已合并', target='main')]
        self.broker.report(A, **proof(job), evidence=evidence)
        report, _ = self.broker.delivery(version)
        self.assertFalse(report.merge)
        self.assertIn('部分已合并', report.text())
        self.profile['gitProgress']['branches']['server'] = ['main']
        self.restart()
        evidence.append(dict(name='server', sha='c' * 40, status='已合并', target='main'))
        self.assertRaises(Refused, self.broker.report, A, **proof(job), evidence=evidence)
        self.assertFalse(self.broker.delivery(version)[0].merge)

    def test_progress_preview_does_not_requeue_expired_reservations(self):
        version = self.submit()
        self.heartbeat(A)
        self.broker.claim(A)
        self.now += RESERVE + 1
        preview = Broker(self.broker.path, self.profile, PINS, None, clock=lambda: self.now, read_only=True)
        self.assertEqual(preview.active()[0]['stage'], 'reserved')
        self.assertIn('已预约', preview.status(version)[0])
        self.assertEqual(self.broker.active()[0]['stage'], 'waiting')

    def test_capacity_and_serial_acceptance(self):
        for i in range(3):
            self.submit(item(i, route=tasks.ACCEPT))
        self.heartbeat(A)
        self.heartbeat(B)
        self.assertTrue(self.broker.claim(A))
        self.assertFalse(self.broker.claim(B))
        for i in range(4, 7):
            self.submit(item(i))
        self.assertTrue(self.broker.claim(A))
        self.heartbeat(A)
        self.assertFalse(self.broker.claim(A))
        self.assertTrue(self.broker.claim(B))

    def test_scanner_device_snapshot_shows_effective_grants_without_tokens(self):
        self.submit()
        self.heartbeat(A, {CODEX: ['review'], '未授权': ['execute']})
        self.broker.claim(A)
        before = self.broker.devices_status()
        self.assertEqual(before[A], dict(online=True, busy=1, free=1, agents={CODEX: ['review']}))
        self.assertEqual(before[B], dict(online=False, busy=0, free=0, agents={}))
        self.now += ONLINE
        self.assertEqual(self.broker.devices_status()[A], dict(online=False, busy=1, free=0, agents={}))

    def test_client_releases_response_even_when_body_is_rejected(self):
        client = Client(client_options(self.root, B, 9876), self.broker.contract)
        for status, error in ((400, Refused), (403, Refused), (409, Refused), (503, OSError)):
            with self.subTest(status=status), patch('bridge_transport.http.client.HTTPConnection') as factory:
                connection = factory.return_value
                response = connection.getresponse.return_value
                response.status = status
                with self.assertRaises(error):
                    client.call('claim')
                response.read.assert_not_called()
                response.close.assert_called_once_with()
                connection.close.assert_called_once_with()

    def test_loopback_uses_real_transport_and_mismatched_credentials_fail(self):
        self.submit(replace(self.task, device=B))
        with serving(self.broker, {'port': 0}) as port:
            opts = client_options(self.root, B, port)
            worker = validate_profile(dict(project=str(self.root), worker=opts,
                                           gitProgress=self.profile['gitProgress']))
            fingerprint = contract(worker, 'worker', PINS)
            b = Client(opts, fingerprint)
            b.call('heartbeat', offered=GRANTS, free=1)
            offer = b.call('claim')
            for other, scope in ((dict(opts, device=A), fingerprint), (opts, '0' * 64)):
                self.assertRaises(Refused, Client(other, scope).call, 'start', **proof(offer))
            self.assertRaises(Refused, b.call, 'handoff', **proof(offer))
            data = b.call('start', **proof(offer))
            self.assertEqual(data['task']['id'], self.task.id)
            b.call('guard', **proof(offer))
            self.assertRaises(Refused, b.call, 'start', **proof(offer))
            tid = str(uuid4())
            b.call('pulse', **proof(offer), phase='running', thread=tid)
            b.call('finish', **proof(offer), outcome='review', thread=tid)

    def test_configuration_private_keys_and_project_binding(self):
        self.assertRaises(FileExistsError, new_key, self.root / B)
        options = self.profile['coordinator']
        for extra in (dict(bind='0.0.0.0'), dict(keyFile='secret'), dict(port=True),
                      dict(devices={A: options['devices'][B], B: options['devices'][B]})):
            self.assertRaises(ValueError, validate_devices, {'coordinator': dict(options, **extra)})
        for url in ('http://localhost:8080', 'http://example.invalid:123', 'https://token@host:1',
                    'http://127.0.0.1:4/path', 'ftp://127.0.0.1:1'):
            self.assertRaises(ValueError, endpoint, url)
        secure = dict(client_options(self.root, A, 123), url='https://host.invalid:8888')
        ctx = Client(secure, '0' * 64).context
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)
        pending = self.submit()
        self.profile['taskPolicy'] = {}
        self.restart()
        self.heartbeat(A)
        self.assertIn('撤回', self.broker.status(pending)[0])
        self.assertFalse(self.broker.claim(A))
        self.profile['coordinator']['projectId'] = '其他项目'
        self.assertRaises(ValueError, self.restart)

    def test_actual_tls_requires_trusted_server(self):
        tool = shutil.which('openssl')
        if not tool and (git := shutil.which('git')):
            tool = Path(git).parents[1] / 'usr/bin/openssl.exe'
        if not tool or not Path(tool).is_file():
            self.skipTest('openssl is optional for local certificate generation')
        cfg = self.root / 'tls.cnf'
        cfg.write_text('[req]\nprompt=no\ndistinguished_name=dn\nx509_extensions=v3\n'
                       '[dn]\nCN=localhost\n[v3]\nsubjectAltName=IP:127.0.0.1\n'
                       'basicConstraints=critical,CA:TRUE\nkeyUsage=critical,digitalSignature,keyCertSign,keyEncipherment\n'
                       'subjectKeyIdentifier=hash\n', encoding='ascii')
        key, cert = self.root / 'test.key', self.root / 'test.pem'
        subprocess.run([tool, 'req', '-x509', '-config', cfg, '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                        '-keyout', key, '-out', cert], cwd=self.root, capture_output=True, check=True, timeout=20)
        with serving(self.broker, dict(port=0, keyFile=str(key), certFile=str(cert))) as port:
            opts = dict(client_options(self.root, A, port), url=f'https://127.0.0.1:{port}')
            untrusted = Client(opts, self.broker.contract)
            self.assertRaises(ssl.SSLCertVerificationError, untrusted.call, 'claim')
            trusted = Client(dict(opts, caFile=str(cert)), self.broker.contract)
            trusted.call('heartbeat', offered=GRANTS, free=1)
            self.assertTrue(self.broker.connected(A))

    def test_columns_opt_in_and_invalidate_previous_publication(self):
        source = '测试'
        record = {k: None for k in tasks.TEST_FIELDS}
        record.update(PUBLISHED, 问题描述='核对文案', 验收状态='待解决')
        self.assertEqual(tasks.fields(source), tasks.TEST_FIELDS)
        with patch.object(tasks, 'PROFILE', self.profile):
            self.assertEqual(tasks.fields(source)[-2:], tasks.ASSIGNEES)
            self.assertRaises(KeyError, tasks.task_from_record, source, 'recB', record)
            record.update(dict(zip(tasks.ASSIGNEES, [B, REVIEWER])))
            task = tasks.task_from_record(source, 'recB', record)
            self.assertEqual((task.device, task.agent), (B, REVIEWER))
            other = tasks.task_from_record(source, 'recB', dict(record, 指定电脑=A))
            self.assertNotEqual(task.digest, other.digest)
            self.assertFalse(tasks.task_from_record(source, 'recB', dict(record, 指定电脑=[A, B])).ready)
            history = [{'rev': 15, 'field_changes': [{'field_name': '指定电脑'}]},
                       {'rev': 13, 'field_changes': [{'field_name': '发布时间'}]}]
            with patch.object(scanner, 'history', return_value=history):
                self.assertEqual(scanner.revision({}, task), (13, 15))


if __name__ == '__main__':
    unittest.main()
