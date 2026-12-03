"""Per-user admission and committed-memory limits for native Windows workers."""

from contextlib import ExitStack, closing, contextmanager
import ctypes
from ctypes import wintypes
import json
from pathlib import Path
import time

import pywintypes
import win32api
import win32event
import win32file
import win32job

from .build_memory import LeanWorkerMemoryError, MemorySample, validate_threads
from .locking import worker_lock


def policy_path():
    return Path.home() / ".config/autoformalizer/worker.local.json"


def read_worker_policy(path):
    try:
        contents = path.read_bytes()
    except FileNotFoundError:
        contents = Path(__file__).with_name("windows-worker.example.json").read_bytes()
    try:
        policy = json.loads(contents)
    except ValueError as error:
        raise ValueError(f"Invalid Windows worker policy {path}: {error}") from error
    if not isinstance(policy, dict) or policy.keys() - {"commit_limit_mib", "lean_threads", "adaptive_build_threads"}:
        raise ValueError(f"Invalid Windows worker settings in {path}")
    limit = policy.get("commit_limit_mib")
    if type(limit) is not int or not 1 <= limit <= ctypes.c_size_t(-1).value // (1024 * 1024):
        raise ValueError(f"commit_limit_mib in {path} must be a positive whole MiB value that fits this Python installation")
    return validate_threads(policy)


def read_commit_limit(path):
    return read_worker_policy(path)["commit_limit_mib"]


@contextmanager
def windows_sample():
    sample = MemorySample()
    try:
        memory = win32api.GlobalMemoryStatusEx()
        sample.available = min(memory["AvailPhys"], memory["AvailPageFile"])
    except (OSError, pywintypes.error):
        pass
    yield sample


class _CompletionPortAssociation(ctypes.Structure):
    _fields_ = [("CompletionKey", wintypes.LPVOID), ("CompletionPort", wintypes.HANDLE)]


# Job messages carry a process ID in the OVERLAPPED slot, not a PyOVERLAPPED.
_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
_kernel.SetInformationJobObject.restype = wintypes.BOOL
_kernel.GetQueuedCompletionStatus.argtypes = [
    wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(ctypes.c_size_t),
    ctypes.POINTER(wintypes.LPVOID), wintypes.DWORD,
]
_kernel.GetQueuedCompletionStatus.restype = wintypes.BOOL


def check_memory_events(port, limit_mib):
    message, key, pid = wintypes.DWORD(), ctypes.c_size_t(), wintypes.LPVOID()
    while _kernel.GetQueuedCompletionStatus(int(port), ctypes.byref(message), ctypes.byref(key), ctypes.byref(pid), 0):
        if message.value == win32job.JOB_OBJECT_MSG_JOB_MEMORY_LIMIT:
            raise LeanWorkerMemoryError(
                f"Windows reported a job memory-limit violation in process {pid.value}. "
                f"The shared worker limit is {limit_mib} MiB. The worker was stopped. The draft is retained."
            )
    error = ctypes.get_last_error()
    if error != win32event.WAIT_TIMEOUT:
        raise ctypes.WinError(error)


@contextmanager
def worker_slot():
    # Store Python virtualizes AppData. The profile directory gives Store and
    # desktop installations the same policy and the same OS lock.
    directory = Path.home() / ".config/autoformalizer"
    directory.mkdir(parents=True, exist_ok=True)
    with worker_lock(directory / "worker.lock", wait=True):
        yield read_commit_limit(policy_path())


@contextmanager
def limited_job(limit_mib):
    with ExitStack() as handles:
        port = win32file.CreateIoCompletionPort(-1, None, 0, 1)
        handles.callback(port.Close)
        job = win32job.CreateJobObject(None, "")
        handles.callback(job.Close)
        association = _CompletionPortAssociation(None, int(port))
        if not _kernel.SetInformationJobObject(int(job), win32job.JobObjectAssociateCompletionPortInformation,
                                                ctypes.byref(association), ctypes.sizeof(association)):
            raise ctypes.WinError(ctypes.get_last_error())
        info_class = win32job.JobObjectExtendedLimitInformation
        limits = win32job.QueryInformationJobObject(job, info_class)
        limits["BasicLimitInformation"]["LimitFlags"] |= (
            win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | win32job.JOB_OBJECT_LIMIT_JOB_MEMORY
        )
        limits["JobMemoryLimit"] = limit_mib * 1024 * 1024
        win32job.SetInformationJobObject(job, info_class, limits)
        yield job, port


def confirm_enrollments(job, request, name):
    if win32event.WaitForSingleObject(request, 0) != win32event.WAIT_OBJECT_0:
        return
    for pid in win32job.QueryInformationJobObject(job, win32job.JobObjectBasicProcessIdList):
        try:
            ready = win32event.OpenEvent(win32event.EVENT_MODIFY_STATE, False, f"{name}-{pid}")
        except pywintypes.error as error:
            if error.winerror == 2:
                continue
            raise
        try:
            win32event.SetEvent(ready)
        finally:
            ready.Close()


def wait_for_enrollment(name, pid):
    with (
        closing(win32event.OpenEvent(win32event.EVENT_MODIFY_STATE, False, name)) as request,
        closing(win32event.CreateEvent(None, True, False, f"{name}-{pid}")) as ready,
    ):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            win32event.SetEvent(request)
            if win32event.WaitForSingleObject(ready, 250) == win32event.WAIT_OBJECT_0:
                return
        raise RuntimeError(f"The Windows worker could not confirm enrollment of process {pid}")
