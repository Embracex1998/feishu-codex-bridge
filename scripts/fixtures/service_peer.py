# SPDX-License-Identifier: AGPL-3.0-only
"""Disposable long-running process to exercise user service control and crash recovery."""
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bridge_platform import exclusive  # noqa: E402

root, identity = Path(sys.argv[1]), sys.argv[2]
assert root.name.startswith('bridge-service-')
with exclusive(root / 'process.lock'):
    stop = root / 'stop'
    stop.unlink(missing_ok=True)
    status = root / 'status.json'
    tmp = root / 'status.tmp'
    tmp.write_text(json.dumps(dict(instance=identity, state='运行正常', pid=os.getpid())), encoding='utf-8')
    tmp.replace(status)
    deadline = time.monotonic() + 30
    while not stop.exists() and time.monotonic() < deadline:
        if (root / 'crash').exists():
            os._exit(2)
        time.sleep(0.05)
