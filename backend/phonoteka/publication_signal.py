"""Cross-process wakeups for committed Ready publications on a shared Linux runtime mount."""
from contextlib import contextmanager
import ctypes
import errno
import os
from pathlib import Path
import select
import struct
import time


PUBLICATION_KINDS = ('publish', 'rollback_ready')
PUBLICATION_STATES = ('succeeded', 'completed_with_errors', 'cancelled_partial')
LOCK = 'publication.lock'
MARKER = 'publication.wake'
_CLOSE_WRITE = 0x00000008
MOVED_TO = 0x00000080
_WATCH_LOST = 0x00000400 | 0x00000800 | 0x00008000
_OVERFLOW = 0x00004000
_ONLY_DIRECTORY = 0x01000000
_DONT_FOLLOW = 0x02000000
_EVENT = struct.Struct('=iIII')


def runtime_directory():
    value = os.environ.get('PHONOTEKA_RUNTIME_DIR')
    if value and not Path(value).is_absolute():
        raise ValueError('PHONOTEKA_RUNTIME_DIR must be absolute')
    return Path(value) if value else None


@contextmanager
def _file(directory, name, flags):
    fd = os.open(directory / name, flags | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        yield fd
    finally:
        os.close(fd)


def initialize():
    directory = runtime_directory()
    if directory is not None:
        with _file(directory, LOCK, os.O_RDWR | os.O_CREAT):
            pass


def mark(conn, kind, state):
    if kind in PUBLICATION_KINDS and state in PUBLICATION_STATES:
        conn.publication_changed = True


@contextmanager
def before_commit(conn):
    directory = runtime_directory() if getattr(conn, 'publication_changed', False) else None
    if directory is None:
        yield
        return
    import fcntl

    with _file(directory, LOCK, os.O_RDWR | os.O_CREAT) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # A subscriber already watching hears this even if the publisher dies
        # at commit. It waits for the lock before reading committed state.
        with _file(directory, MARKER, os.O_WRONLY | os.O_CREAT | os.O_TRUNC) as marker:
            os.write(marker, b'\n')
        yield


class FileWatch:
    def __init__(self, directory, filename, event_mask):
        self.directory = Path(directory)
        self.name = os.fsencode(filename)
        self.event_mask = event_mask
        self.fd = self.reader = self.writer = None

    def __enter__(self):
        libc = ctypes.CDLL(None, use_errno=True)
        add = libc.inotify_add_watch
        add.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32)
        fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if fd < 0:
            raise OSError(ctypes.get_errno(), 'inotify_init1')
        self.fd = fd
        try:
            mask = self.event_mask | _WATCH_LOST | _ONLY_DIRECTORY | _DONT_FOLLOW
            if add(fd, os.fsencode(self.directory), mask) < 0:
                raise OSError(ctypes.get_errno(), 'inotify_add_watch')
            self.reader, self.writer = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *_):
        handles = (self.writer, self.reader, self.fd)
        self.writer = self.reader = self.fd = None
        for handle in handles:
            if handle is not None:
                os.close(handle)

    def interrupt(self):
        if self.writer is not None:
            try:
                os.write(self.writer, b'\n')
            except BlockingIOError:
                pass

    def wait(self, timeout=None):
        deadline = time.monotonic() + timeout if timeout is not None else None
        while True:
            remaining = max(0, deadline - time.monotonic()) if deadline is not None else None
            ready, _, _ = select.select([self.reader, self.fd], [], [], remaining)
            if not ready or self.reader in ready:
                return False
            data = os.read(self.fd, 65536)
            offset = 0
            dirty = False
            while offset < len(data):
                _, mask, _, length = _EVENT.unpack_from(data, offset)
                offset += _EVENT.size
                name = data[offset:offset + length].split(b'\0', 1)[0]
                offset += length
                if mask & _WATCH_LOST:
                    raise OSError(errno.ESTALE, 'publication runtime watch lost')
                dirty |= bool(mask & _OVERFLOW or (mask & self.event_mask and name == self.name))
            if dirty:
                return True
            if deadline is not None and time.monotonic() >= deadline:
                return False


class PublicationWatch(FileWatch):
    def __init__(self, directory):
        super().__init__(directory, MARKER, _CLOSE_WRITE)

    def barrier(self):
        import fcntl

        with _file(self.directory, LOCK, os.O_RDONLY) as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
