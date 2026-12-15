# SPDX-License-Identifier: AGPL-3.0-only
"""Per-user state and process ownership shared by the scanner and the executor."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import shutil
import sys


def state_home(folder):
    if sys.platform == 'darwin':
        base = Path.home() / 'Library' / 'Application Support'
    else:
        base = Path(os.environ.get('LOCALAPPDATA', Path.home()))
    return base / folder


def instance(role, home, project):
    identity = [str(Path(__file__).resolve().parents[1]), role, str(home.resolve()), str(Path(project).resolve())]
    return hashlib.sha256('\0'.join(identity).encode()).hexdigest()


def tool(name, *, platform=None):
    """Prefer native executables, including when launchd starts with a minimal PATH."""
    platform = platform or sys.platform
    if platform == 'win32':
        if binary := shutil.which(name + '.exe'):
            return binary
        wrapper = shutil.which(name)
        if name == 'lark-cli' and wrapper:
            binary = Path(wrapper).parent / 'node_modules' / '@larksuite' / 'cli' / 'bin' / 'lark-cli.exe'
            if binary.is_file():
                return str(binary)
            if Path(wrapper).suffix.lower() in ('.cmd', '.bat', '.ps1'):
                # A Windows command wrapper may reinterpret generated cell text as shell syntax.
                return None
        return wrapper
    if platform != 'darwin':
        return shutil.which(name)
    user = Path.home()
    candidates = []
    if name == 'codex':
        candidates.extend(path / 'Codex.app/Contents/Resources/codex' for path in
                          (Path('/Applications'), user / 'Applications'))
    for exe in candidates:
        if exe.is_file() and os.access(exe, os.X_OK):
            return str(exe)
    if binary := shutil.which(name):
        return binary
    for directory in (Path('/opt/homebrew/bin'), Path('/usr/local/bin'), user / '.local/bin',
                      user / '.npm-global/bin', Path('/usr/bin')):
        exe = directory / name
        if exe.is_file() and os.access(exe, os.X_OK):
            return str(exe)
    return None


def require_tool(name):
    exe = tool(name)
    if not exe:
        raise RuntimeError(f'找不到 {name}，请检查当前用户的运行环境。')
    return exe


@contextmanager
def exclusive(path):
    """The OS releases the lock even on an unclean exit. Never unlink another process's lock."""
    with path.open('a+b') as stream:
        if os.name == 'nt':
            import msvcrt
            if not stream.tell():
                stream.write(b'1')
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                yield
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def running(path):
    if not path.exists():
        return False
    try:
        with exclusive(path):
            return False
    except (BlockingIOError, PermissionError):
        return True
