"""Select one or two Lean threads between managed Lake builds."""

from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from .files import atomic_json, digest, project_files


class LeanWorkerMemoryError(RuntimeError):
    pass


def validate_threads(policy):
    threads = policy.get("lean_threads", 1)
    if type(threads) is not int or threads < 1:
        raise ValueError("lean_threads must be a positive integer")
    adaptive = policy.get("adaptive_build_threads", False)
    if type(adaptive) is not bool or (adaptive and threads != 1):
        raise ValueError("adaptive_build_threads must be boolean and requires a one-thread baseline")
    return policy


@dataclass
class MemorySample:
    available: int = 0
    current: int = 0
    stalled: bool = False
    peak: int = 0
    oom: bool = False


def choose_workers(profile, limit, sample):
    if profile.get("oom"):
        return 1, "previous memory-limit violation"
    if not profile.get("compiled_serial") or not profile.get("peak_1"):
        return 1, "no measured one-thread compilation"
    estimate = max(2 * profile["peak_1"], profile.get("peak_2", 0))
    if sample.stalled or not sample.available:
        return 1, "memory pressure or unavailable measurements"
    if (sample.current + estimate) * 5 > limit * 4 or estimate * 5 > sample.available * 4:
        return 1, "insufficient memory for two threads"
    return 2, "measured peaks fit with 20% headroom"


def compiled(log):
    with Path(log).open("rb") as lines:
        return any(re.match(rb"^.{0,16}\[\d+/\d+\] Built ", line) for line in lines)


def run_build(command, cwd, log, state, limit, measure, launch):
    signature = digest([sys.platform, command, project_files(cwd), limit])
    history = Path(state) / "lake-build-memory" / (signature + ".local.json")
    profile = json.loads(history.read_bytes()) if history.is_file() else {}
    receipt = Path(str(log) + ".workers.json")
    attempts = []
    while True:
        started = time.monotonic()
        with measure() as sample:
            workers, reason = choose_workers(profile, limit, sample)
            attempt = {"workers": workers, "reason": reason}
            attempts.append(attempt)
            atomic_json(receipt, {"signature": signature, "attempts": attempts})
            try:
                code = launch(workers, sample)
            except LeanWorkerMemoryError as error:
                failure = error
                code = None
            else:
                failure = None
        killed = failure is not None or (bool(code) and sample.oom)
        attempt.update(peak_bytes=sample.peak or None, oom=killed, exit_code=code,
                       elapsed_seconds=round(time.monotonic() - started, 3))
        if killed:
            profile["oom"] = True
        if sample.peak:
            field = f"peak_{workers}"
            profile[field] = max(sample.peak, profile.get(field, 0))
            if workers == 1 and code == 0 and not profile.get("compiled_serial") and compiled(log):
                profile["compiled_serial"] = True
        atomic_json(history, profile)
        atomic_json(receipt, {"signature": signature, "attempts": attempts})
        if not killed:
            return code
        if workers == 1:
            raise failure or LeanWorkerMemoryError(f"Lake exceeded its memory limit. See {log}")
        Path(log).replace(str(log) + ".parallel-oom")


def memory_pressure(path):
    fields = next(line for line in path.read_text().splitlines() if line.startswith("some "))
    return float(dict(item.split("=") for item in fields.split()[1:])["avg10"])


def cgroup_directory(slice_name):
    result = subprocess.run(["systemctl", "--user", "show", "--property=ControlGroup", "--value", slice_name],
                            capture_output=True, text=True, timeout=10, check=True)
    path = Path(result.stdout.strip())
    if not path.is_absolute() or path.name != slice_name or ".." in path.parts:
        raise ValueError("Invalid cgroup path")
    return Path("/sys/fs/cgroup") / path.relative_to("/")


def oom_kills(group):
    return int(dict(line.split() for line in (group / "memory.events").read_text().splitlines())["oom_kill"])


@contextmanager
def linux_sample(slice_name):
    sample = MemorySample()
    with ExitStack() as stack:
        fd = None
        try:
            group = cgroup_directory(slice_name)
            peak_fd = os.open(group / "memory.peak", os.O_RDWR)
            stack.callback(os.close, peak_fd)
            os.write(peak_fd, b"0")
            before = oom_kills(group)
            available = next(line for line in Path("/proc/meminfo").read_text().splitlines()
                             if line.startswith("MemAvailable:"))
            sample.current = int((group / "memory.current").read_text())
            sample.stalled = max(memory_pressure(group / "memory.pressure"), memory_pressure(Path("/proc/pressure/memory"))) >= 1
            sample.available = int(available.split()[1]) * 1024
            fd = peak_fd
        except (OSError, ValueError, KeyError, IndexError, StopIteration, subprocess.SubprocessError):
            pass
        yield sample
        if fd is not None:
            try:
                sample.oom = oom_kills(group) > before
                sample.peak = int(os.pread(fd, 64, 0))
            except (OSError, ValueError, KeyError):
                pass
