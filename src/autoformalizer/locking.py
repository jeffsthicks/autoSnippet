"""Closing the file releases its OS lock, including after a crash."""

from contextlib import contextmanager
import errno
import os
import time

if os.name == "nt":
    import msvcrt
else:
    import fcntl


def _try_lock(stream):
    try:
        if os.name == "nt":
            # The byte may be beyond EOF, so legacy empty lock files also work.
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        if error.errno in (errno.EACCES, errno.EAGAIN):
            return False
        raise
    return True


@contextmanager
def worker_lock(path, *, wait=False, preview=False, busy="This run already has an active worker"):
    try:
        stream = path.open("rb" if preview else "a+b")
    except FileNotFoundError:
        if not preview:
            raise
        yield
        return
    with stream:
        while not _try_lock(stream):
            if not wait:
                raise ValueError(busy)
            time.sleep(0.1)
        yield


def worker_active(path):
    try:
        with path.open("rb") as stream:
            return not _try_lock(stream)
    except FileNotFoundError:
        return False
