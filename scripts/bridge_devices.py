# SPDX-License-Identifier: AGPL-3.0-only
"""Machine grants and project identity shared by the scanner and the pulling worker."""
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

from bridge_schema import mapping_binding

CODEX = 'Codex'
MODES = ('review', 'execute', 'accept', 'simple')
ALIAS = re.compile(r'[\u4e00-\u9fffA-Za-z0-9_][\u4e00-\u9fffA-Za-z0-9_ -]{0,39}')
DIGEST = re.compile('[0-9a-f]{64}')


def alias(name):
    return (isinstance(name, str) and ALIAS.fullmatch(name) is not None
            and name == name.strip() and '  ' not in name)


def agents(value, *, empty=False):
    if not isinstance(value, dict) or (not empty and not value) or len(value) > 32:
        raise ValueError('agents 需要按本机 Agent 别名列出允许的能力。')
    for name, modes in value.items():
        if (not alias(name) or not isinstance(modes, list) or not modes
                or any(m not in MODES for m in modes) or len(modes) != len(set(modes))
                or (name != CODEX and set(modes) - {'review', 'execute'})):
            raise ValueError('Agent 名或允许的处理方式无效。')
    return value


def absolute(value):
    return isinstance(value, str) and Path(value).is_absolute()


def endpoint(value):
    if not isinstance(value, str) or any(ord(c) <= 32 for c in value) or '\\' in value:
        raise ValueError('协调端地址无效。')
    url = urlsplit(value)
    if (not url.hostname or url.username is not None or url.path not in ('', '/') or url.query or url.fragment
            or not url.port or url.scheme != 'https' and not (url.scheme == 'http' and url.hostname == '127.0.0.1')):
        raise ValueError('请指定含端口的 HTTPS 地址。仅 127.0.0.1 允许明文。')
    return url


def grant(value):
    if (not isinstance(value, dict) or type(value.get('slots')) is not int
            or not 1 <= value['slots'] <= 10):
        raise ValueError('每台设备需要 1 到 10 个名额。')
    agents(value.get('agents'))


def validate_devices(data):
    for role in ('coordinator', 'worker'):
        if role not in data:
            continue
        options = data[role]
        if not isinstance(options, dict) or not alias(options.get('projectId')):
            raise ValueError(f'{role} 需要项目标识 projectId。')
        if role == 'worker':
            if (set(options) - {'projectId', 'device', 'url', 'tokenFile', 'caFile', 'slots', 'agents'}
                    or not alias(options.get('device')) or not absolute(options.get('tokenFile'))
                    or ('caFile' in options and not absolute(options['caFile']))):
                raise ValueError('worker 需要设备别名、本机令牌绝对路径与协调端地址。')
            endpoint(options.get('url'))
            grant(options)
            continue
        host = options.get('bind', '127.0.0.1')
        if (set(options) - {'projectId', 'bind', 'port', 'certFile', 'keyFile', 'devices'}
                or not isinstance(host, str) or not host or type(options.get('port')) is not int
                or not 1 <= options['port'] <= 65535):
            raise ValueError('协调端需要有效的监听地址与端口。')
        if host != '127.0.0.1' or 'certFile' in options or 'keyFile' in options:
            if not all(absolute(options.get(k)) for k in ('certFile', 'keyFile')):
                raise ValueError('跨设备必须指定本机 TLS 证书和私钥绝对路径。')
        devices = options.get('devices')
        if not isinstance(devices, dict) or not devices or len(devices) > 128:
            raise ValueError('请登记可用的设备和项目权限。')
        hashes = set()
        for name, spec in devices.items():
            grant(spec)
            token = spec.get('tokenHash')
            if (not alias(name) or set(spec) != {'tokenHash', 'agents', 'slots'}
                    or not isinstance(token, str) or not DIGEST.fullmatch(token) or token in hashes):
                raise ValueError('设备需要独立的凭据摘要与有效别名。')
            hashes.add(token)
    if ('worker' in data and 'coordinator' in data
            and data['worker']['projectId'] != data['coordinator']['projectId']):
        raise ValueError('同机角色必须使用相同的项目标识。')


def contract(profile, role, pins):
    """Exclude device-local paths, process commands, Feishu credentials and key material."""
    values = [profile[role]['projectId'], pins, mapping_binding(profile.get('mapping')),
              profile.get('repositories', {}), profile.get('worktreePrefix', 'bridge'),
              profile.get('documents', ['AGENTS.md', 'README.md']), profile.get('taskPolicy'),
              profile.get('gitProgress', {}).get('branches', {})]
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()
