"""Local Beat heartbeat shared with the standalone container probe."""
import json
import os
import time
from pathlib import Path


HEARTBEAT_MAX_AGE = 60.0
MAX_TICK_INTERVAL = 10.0


def heartbeat_path() -> Path:
    return Path(os.environ.get("BEAT_HEARTBEAT_PATH", "/tmp/campaigner-beat-heartbeat.json"))


def write_heartbeat() -> None:
    path = heartbeat_path()
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"pid": os.getpid(), "time": time.monotonic()}))
    temporary.replace(path)


def check_heartbeat() -> None:
    heartbeat = json.loads(heartbeat_path().read_text())
    pid = heartbeat["pid"]
    if not isinstance(pid, int) or pid <= 0:
        raise ValueError("Invalid Beat heartbeat PID")
    age = time.monotonic() - heartbeat["time"]
    if not 0 <= age <= HEARTBEAT_MAX_AGE:
        raise RuntimeError("Beat heartbeat is stale")
    os.kill(pid, 0)
