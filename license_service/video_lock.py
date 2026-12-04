"""Host-local process lock; the OS releases ownership when a worker exits.

All service processes sharing the SQLite file must use this same lock file.
Never expire a live request by wall clock alone.
"""
from contextlib import contextmanager
import os


@contextmanager
def creation_guard(database):
    with open(str(database) + '.video-worker.lock', 'a+b') as handle:
        handle.seek(0)
        if os.name == 'nt':
            import msvcrt
            handle.seek(0, 2)
            if handle.tell() == 0:
                handle.write(b'0')
                handle.flush()
            handle.seek(0)
            lock = lambda: msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            unlock = lambda: msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            lock = lambda: fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            unlock = lambda: fcntl.flock(handle, fcntl.LOCK_UN)
        try:
            lock()
        except (OSError, BlockingIOError):
            yield False
            return
        try:
            yield True
        finally:
            handle.seek(0)
            unlock()
