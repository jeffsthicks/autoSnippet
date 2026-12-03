"""Bound the diagnostic logs Lake replays from generated build traces."""

import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
from tempfile import TemporaryDirectory


TRACE_LOG_LIMIT = 1024 * 1024
METADATA_WINDOW = 128 * 1024
MAX_INDEX_TRACE = 16 * 1024 * 1024


def _without_log(stream, size):
    """Recognize Lake's pretty-printed trace without loading its log array."""
    if size <= TRACE_LOG_LIMIT:
        return None
    head = stream.read(METADATA_WINDOW)
    stream.seek(-METADATA_WINDOW, os.SEEK_END)
    tail = stream.read(METADATA_WINDOW)
    log_key = b'\n "log":'
    log_start = head.find(log_key)
    suffix = tail.rfind(b'\n "inputs":')
    if (
        log_start < 0 or suffix < 2 or tail[suffix - 2:suffix] != b"],"
        or not head[log_start + len(log_key):].lstrip().startswith(b"[")
    ):
        return None
    compact = head[:log_start] + log_key + b" []," + tail[suffix:]
    try:
        metadata = json.loads(compact)
    except ValueError:
        return None
    if (
        not isinstance(metadata, dict)
        or metadata.get("schemaVersion") != "2025-09-10"
        or metadata.get("synthetic") is not False
        or not isinstance(metadata.get("inputs"), list)
        or not isinstance(metadata.get("depHash"), str)
        or "outputs" not in metadata
    ):
        return None
    return compact


def read_trace_metadata(path):
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        compact = _without_log(stream, size)
        if compact is not None:
            return json.loads(compact)
        if size > MAX_INDEX_TRACE:
            raise ValueError(f"Oversized Lake trace in an unsupported format: {path}")
        stream.seek(0)
        return json.load(stream)


def _archive_trace(path, stream, original, archive):
    identity = hashlib.sha256(os.fsencode(path)).hexdigest()[:20]
    generation = f"{original.st_ino}-{original.st_mtime_ns}-{original.st_size}"
    backup = archive / identity / generation / path.name
    backup.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(path, backup, follow_symlinks=False)
    except FileExistsError:
        pass
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
        with TemporaryDirectory(dir=backup.parent) as temp:
            copy = Path(temp) / "archive"
            with copy.open("wb") as destination:
                stream.seek(0)
                shutil.copyfileobj(stream, destination, length=1024 * 1024)
                destination.flush()
                os.fsync(destination.fileno())
            copy.replace(backup)
    return backup


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_mode


def _compact_trace(path, archive):
    original = path.lstat()
    if not stat.S_ISREG(original.st_mode) or original.st_size <= TRACE_LOG_LIMIT:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with TemporaryDirectory(dir=path.parent) as temp:
        replacement = Path(temp) / "trace"
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as stream:
            if _identity(os.fstat(fd)) != _identity(original):
                return None
            compact = _without_log(stream, original.st_size)
            if compact is None:
                return None
            with replacement.open("wb") as output:
                output.write(compact)
                output.flush()
                os.fsync(output.fileno())
            if _identity(path.lstat()) != _identity(original):
                return None
            backup = _archive_trace(path, stream, original, archive)
        os.chmod(replacement, stat.S_IMODE(original.st_mode))
        os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
        if _identity(path.lstat()) != _identity(original):
            return None
        replacement.replace(path)
    return backup


def archive_oversized_trace_logs(project, archive):
    """Archive complete traces before clearing cached diagnostics, in place."""
    cache = (Path(project) / ".lake").resolve()
    packages = cache / "packages"
    builds = [cache / "build"]
    if packages.is_dir() and not packages.is_symlink():
        builds.extend(pkg / ".lake/build" for pkg in packages.iterdir() if not pkg.is_symlink())
    archived = []
    for build in builds:
        if not build.is_dir() or build.resolve() != build:
            continue
        for path in build.rglob("*.trace"):
            try:
                backup = _compact_trace(path, Path(archive))
            except FileNotFoundError:
                continue
            if backup is not None:
                archived.append(backup)
    return archived
