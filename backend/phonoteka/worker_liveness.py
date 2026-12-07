"""Keep the worker's transient heartbeat on the optional shared runtime mount."""
import asyncio
import json
import os
from pathlib import Path
import stat
import socket
import sys
from tempfile import NamedTemporaryFile
import time

from . import db
from .publication_signal import runtime_directory


FILENAME = "worker-heartbeat.json"
SETTING = "worker_heartbeat"
MAX_BYTES = 4096
SOCKET_NAME = "worker.sock"


def _probe(directory):
    """A live socket proves idle-worker liveness without refreshing a disk lease.

    None means an older worker has no probe endpoint; an existing but unavailable
    endpoint returns an empty result and must not fall back to a fresh old file.
    """
    path = directory / SOCKET_NAME
    try:
        if not stat.S_ISSOCK(path.lstat().st_mode):
            return {}
    except FileNotFoundError:
        return None
    except OSError:
        return {}
    deadline = time.monotonic() + .5
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(.5)
            connection.connect(str(path))
            raw = bytearray()
            while b"\n" not in raw and len(raw) <= MAX_BYTES:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {}
                connection.settimeout(remaining)
                block = connection.recv(MAX_BYTES + 1 - len(raw))
                if not block:
                    break
                raw.extend(block)
            return _decode(raw) if len(raw) <= MAX_BYTES else {}
    except OSError:
        return {}


class Server:
    """Request-driven liveness on the shared Linux runtime mount, without a timer."""
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.directory = runtime_directory() if sys.platform == "linux" else None
        self.enabled = self.directory is not None
        self.server = None
        self.path = self.directory / SOCKET_NAME if self.enabled else None
        self.identity = None

    async def __aenter__(self):
        if not self.enabled:
            return self
        try:
            previous = self.path.lstat()
            if not stat.S_ISSOCK(previous.st_mode):
                raise RuntimeError("Worker liveness path must be a Unix socket")
            # The caller holds the storage/scheduler guards, so a surviving
            # socket here belongs to the previous dead worker generation.
            self.path.unlink()
        except FileNotFoundError:
            pass
        self.server = await asyncio.start_unix_server(self._reply, path=str(self.path))
        try:
            identity = self.path.lstat()
            self.identity = (identity.st_dev, identity.st_ino)
            os.chmod(self.path, 0o600)
        except BaseException:
            await self.__aexit__()
            raise
        return self

    async def _reply(self, reader, writer):
        try:
            payload = (db.encode(self.snapshot()) + "\n").encode()
            if len(payload) <= MAX_BYTES:
                writer.write(payload)
                await asyncio.wait_for(writer.drain(), 1)
        except (OSError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    async def __aexit__(self, *_):
        if self.server is None:
            return
        self.server.close()
        await self.server.wait_closed()
        try:
            current = self.path.lstat()
            if (current.st_dev, current.st_ino) == self.identity:
                self.path.unlink()
        except FileNotFoundError:
            pass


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

    if sys.platform == "linux":
        probed = _probe(directory)
        if probed is not None:
            return probed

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
