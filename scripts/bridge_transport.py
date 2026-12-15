# SPDX-License-Identifier: AGPL-3.0-only
"""Bounded request/response transport. Clients never accept redirects or use a proxy."""
from contextlib import closing, contextmanager
from hashlib import sha256
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import ssl
import threading

from bridge_devices import DIGEST, endpoint
from bridge_schema import unique_keys

LIMIT = 512 * 1024
PATH = '/bridge/v1'


class Refused(RuntimeError):
    """A stale or ineligible request. No task payload may be returned."""


def new_key(path):
    token = secrets.token_hex(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='ascii') as stream:
        stream.write(token + '\n')
    return sha256(token.encode()).hexdigest()


def encode(value):
    data = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()
    if len(data) > LIMIT:
        raise ValueError('消息超过大小限制。')
    return data


def decode(data):
    if len(data) > LIMIT:
        raise ValueError('消息超过大小限制。')
    result = json.loads(data.decode(), object_pairs_hook=unique_keys)
    if not isinstance(result, dict):
        raise ValueError('消息需要 JSON 对象。')
    return result


class Client:
    def __init__(self, options, contract):
        self.url = endpoint(options['url'])
        self.context = (ssl.create_default_context(cafile=options.get('caFile'))
                        if self.url.scheme == 'https' else None)
        self.device = options['device']
        self.contract = contract
        self.token = Path(options['tokenFile']).read_text(encoding='ascii').strip()
        if not DIGEST.fullmatch(self.token):
            raise ValueError('无法读取设备凭据。')

    def call(self, action, **params):
        host, port = self.url.hostname, self.url.port
        timeout = 210 if action in ('start', 'guard') else 8
        if self.context:
            conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=self.context)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        try:
            body = encode(dict(device=self.device, contract=self.contract, action=action, params=params))
            conn.request('POST', PATH, body, {'Content-Type': 'application/json',
                                              'Authorization': 'Bearer ' + self.token})
            # When the server closes after a request, the response owns its detached socket.
            with closing(conn.getresponse()) as result:
                if result.status in (400, 403, 409):
                    raise Refused('设备授权、项目版本或领取凭据不匹配。')
                if result.status != 200:
                    raise OSError('协调端暂时不可用。')
                return decode(result.read(LIMIT + 1))
        except http.client.HTTPException as err:
            raise OSError('协调端通信中断。') from err
        finally:
            conn.close()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Never persist raw requests, tokens, record ids or task data.

    def reply(self, status, data=b'{}'):
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        try:
            sizes = self.headers.get_all('Content-Length') or []
            if (self.path != PATH or 'Transfer-Encoding' in self.headers or len(sizes) != 1
                    or not 0 < int(sizes[0]) <= LIMIT or self.headers.get_content_type() != 'application/json'):
                return self.reply(400)
            message = decode(self.rfile.read(int(sizes[0])))
            device = message['device']
            spec = self.server.broker.devices.get(device)
            auth = self.headers.get('Authorization', '')
            token = auth.removeprefix('Bearer ')
            if (not spec or not auth.startswith('Bearer ') or not DIGEST.fullmatch(token)
                    or not hmac.compare_digest(spec['tokenHash'], sha256(token.encode()).hexdigest())
                    or message['contract'] != self.server.broker.contract):
                return self.reply(403)
            data = encode(self.server.broker.request(device, message['action'], message['params']))
        except Refused:
            return self.reply(409)
        except (KeyError, TypeError, ValueError, RecursionError, OverflowError):
            return self.reply(400)
        except Exception:
            return self.reply(503)
        self.reply(200, data)


class Server(ThreadingHTTPServer):
    daemon_threads = False
    request_queue_size = 32

    def __init__(self, *args):
        self.capacity = threading.BoundedSemaphore(self.request_queue_size)
        super().__init__(*args)

    def get_request(self):
        sock, addr = super().get_request()
        sock.settimeout(12)
        return sock, addr

    def process_request(self, sock, addr):
        if not self.capacity.acquire(blocking=False):
            sock.close()
            return
        try:
            super().process_request(sock, addr)
        except Exception:
            self.capacity.release()
            raise

    def process_request_thread(self, sock, addr):
        try:
            if self.tls:
                try:
                    sock = self.tls.wrap_socket(sock, server_side=True)
                except OSError:
                    sock.close()
                    return
            super().process_request_thread(sock, addr)
        finally:
            self.capacity.release()

    def handle_error(self, request, client_address):
        pass  # A disconnected client may have left an uncertain receipt.


@contextmanager
def serving(broker, options):
    host = options.get('bind', '127.0.0.1')
    tls = None
    if host != '127.0.0.1' or 'certFile' in options or 'keyFile' in options:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(options['certFile'], options['keyFile'])
    with Server((host, options['port']), Handler) as server:
        server.tls = tls
        server.broker = broker
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.1})
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()
