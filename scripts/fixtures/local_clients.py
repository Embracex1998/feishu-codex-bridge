# SPDX-License-Identifier: AGPL-3.0-only
"""Disposable client homes with no inherited credentials, remote Git transports or online models."""
import os
import time


def isolated_env(root):
    keys = ('PATH', 'COMSPEC', 'SYSTEMROOT', 'PATHEXT', 'WINDIR', 'SYSTEMDRIVE', 'LANG')
    env = {k: v for k, v in os.environ.items() if k.upper() in keys}
    env.update({k: str(root) for k in ('USERPROFILE', 'HOME', 'APPDATA', 'LOCALAPPDATA', 'TEMP', 'TMP',
                                      'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME', 'XDG_STATE_HOME')})
    env.update(HTTP_PROXY='http://127.0.0.1:1', HTTPS_PROXY='http://127.0.0.1:1', NO_PROXY='127.0.0.1,localhost')
    # Some clients probe for plugin updates using Git even without starting a model turn.
    env.update(DO_NOT_TRACK='1', GIT_ALLOW_PROTOCOL='file', GIT_TERMINAL_PROMPT='0',
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
    return env


def native_env(root, port):
    home = root / 'codex'
    home.mkdir()
    env = isolated_env(root)
    env.update(CODEX_HOME=str(home), GIT_AUTHOR_NAME='Test', GIT_AUTHOR_EMAIL='test@example.invalid',
               GIT_COMMITTER_NAME='Test', GIT_COMMITTER_EMAIL='test@example.invalid')
    (home / 'config.toml').write_text(f'''model = "bridge-local"
model_provider = "synthetic"
check_for_update_on_startup = false
web_search = "disabled"
[model_providers.synthetic]
name = "Local"
base_url = "http://127.0.0.1:{port}/v1"
wire_api = "responses"
requires_openai_auth = false
supports_websockets = false
request_max_retries = 0
stream_max_retries = 0
stream_idle_timeout_ms = 5000
[analytics]
enabled = false
''', encoding='utf-8')
    return env


def cleanup(root):
    # On Windows a client may release its temporary files just after stdio exits.
    deadline = time.monotonic() + 30
    while True:
        try:
            return root.cleanup()
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.2)
