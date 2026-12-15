# SPDX-License-Identifier: AGPL-3.0-only
"""Per-user state and process ownership shared by the scanner and the executor."""
from contextlib import contextmanager
import os
from pathlib import Path
import sys


def state_home(folder):
    if sys.platform == 'darwin':
        base = Path.home() / 'Library' / 'Application Support'
    else:
        base = Path(os.environ.get('LOCALAPPDATA', Path.home()))
    return base / folder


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
