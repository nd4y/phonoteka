"""Keep the worker's transient heartbeat on the optional shared runtime mount."""
import json
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile
import time

from . import db
from .publication_signal import runtime_directory


FILENAME = "worker-heartbeat.json"
SETTING = "worker_heartbeat"
MAX_BYTES = 4096


def _decode(raw):
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    at = value.get("at") if isinstance(value, dict) else None
    return value if type(at) in (int, float) and 0 <= at < float("inf") else {}


def read(db_path, conn=None):
    directory = runtime_directory()
    if directory is None:
        if conn is not None:
            row = conn.execute("SELECT value FROM settings WHERE key=?", (SETTING,)).fetchone()
            return _decode(row[0]) if row else {}
        return _decode(db.setting(db_path, SETTING, "{}"))

    # Missing runtime state means the writer has not reported yet. An old
    # SQLite heartbeat cannot certify the new worker has finished recovery.
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        with os.fdopen(os.open(directory / FILENAME, flags), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return {}
            raw = stream.read(MAX_BYTES + 1)
    except OSError:
        return {}
    return _decode(raw) if len(raw) <= MAX_BYTES else {}


def write(db_path, heartbeat):
    directory = runtime_directory()
    if directory is None:
        db.set_setting(db_path, SETTING, db.encode(heartbeat))
        return

    # Both paths are on the volatile mount. Never publish a partially written
    # heartbeat and never require a disk flush for liveness.
    stream = NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, prefix=".worker-heartbeat-", delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write(db.encode(heartbeat))
        os.replace(temporary, directory / FILENAME)
    finally:
        temporary.unlink(missing_ok=True)


def online(heartbeat, now=None):
    now = time.time() if now is None else now
    return now - heartbeat.get("at", 0) < 30 and heartbeat.get("state") != "stopped"


def health():
    from .config import Settings

    return 0 if online(read(Settings.from_env().db_path)) else 1


if __name__ == "__main__":
    raise SystemExit(health())
