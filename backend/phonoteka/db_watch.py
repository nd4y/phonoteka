"""Commit notifications for the catalogue, with no idle timers."""
import asyncio
from collections import defaultdict
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import sys
from threading import Lock

from .publication_signal import FileWatch, _CLOSE_WRITE, _file, runtime_directory


LINUX = sys.platform.startswith('linux')
_local = defaultdict(set)
_guard = Lock()


def _names(path):
    path = Path(path).resolve()
    name = 'catalogue-' + hashlib.sha256(os.fsencode(path)).hexdigest()[:24]
    return runtime_directory() or path.parent, name + '.lock', name + '.wake'


@contextmanager
def before_commit(path, changed):
    if not changed:
        yield
        return
    if not LINUX:
        yield
        with _guard:
            for loop, event in _local.get(Path(path).resolve(), ()):
                loop.call_soon_threadsafe(event.set)
        return

    import fcntl

    directory, lock_name, marker_name = _names(path)
    with _file(directory, lock_name, os.O_RDWR | os.O_CREAT) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # Notify before crossing the commit boundary. Even if a publisher is
        # interrupted at commit, readers wake and wait on the writer's lock.
        with _file(directory, marker_name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC) as marker:
            os.write(marker, b'\n')
        yield


class Watch:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.event = asyncio.Event()
        self.native = None

    async def __aenter__(self):
        self.loop = asyncio.get_running_loop()
        if LINUX:
            self.directory, self.lock_name, marker_name = _names(self.path)
            self.native = FileWatch(self.directory, marker_name, _CLOSE_WRITE).__enter__()
        else:
            with _guard:
                _local[self.path].add((self.loop, self.event))
        return self

    async def __aexit__(self, *_):
        if self.native is not None:
            self.native.__exit__(None, None, None)
        else:
            with _guard:
                listeners = _local[self.path]
                listeners.remove((self.loop, self.event))
                if not listeners:
                    del _local[self.path]

    def _barrier(self):
        import fcntl

        with _file(self.directory, self.lock_name, os.O_RDONLY) as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)

    async def wait(self, timeout=None):
        """Block until a commit hint or one explicit deadline."""
        if self.native is None:
            try:
                await asyncio.wait_for(self.event.wait(), timeout)
            except asyncio.TimeoutError:
                return False
            self.event.clear()
            return True
        deadline = None if timeout is None else self.loop.time() + timeout
        while True:
            if self.native.wait(0):
                await asyncio.to_thread(self._barrier)
                return True
            remaining = None if deadline is None else deadline - self.loop.time()
            if remaining is not None and remaining <= 0:
                return False
            self.event.clear()
            self.loop.add_reader(self.native.fd, self.event.set)
            try:
                await asyncio.wait_for(self.event.wait(), remaining)
            except asyncio.TimeoutError:
                return False
            finally:
                self.loop.remove_reader(self.native.fd)
