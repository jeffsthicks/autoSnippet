"""Own the Windows subprocess tree from its first instruction until cleanup."""

import os
from contextlib import closing, nullcontext
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

import psutil
import pywintypes
import win32api
import win32con
import win32event
import win32job

from .windows_worker import check_memory_events, confirm_enrollments, limited_job, worker_slot


def _enroll_brokered_children(job, root):
    # Store app aliases can be activated by Windows outside the inherited job.
    try:
        children = root.children(recursive=True)
    except psutil.NoSuchProcess:
        return
    members = set(win32job.QueryInformationJobObject(job, win32job.JobObjectBasicProcessIdList))
    for process in children:
        if process.pid in members:
            continue
        rights = (win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE
                  | win32con.PROCESS_QUERY_INFORMATION | win32con.SYNCHRONIZE)
        try:
            handle = win32api.OpenProcess(rights, False, process.pid)
            try:
                # Keep this PID bound to the opened process while checking for reuse.
                if process.is_running() and not win32job.IsProcessInJob(handle, job):
                    win32job.AssignProcessToJobObject(job, handle)
            except pywintypes.error as error:
                # During teardown Windows may deny assignment shortly before the
                # process handle signals. A live, unassigned process still fails the run.
                grace_ms = 100 if error.winerror == 5 else 0
                if (win32event.WaitForSingleObject(handle, grace_ms) != win32event.WAIT_OBJECT_0
                        and not win32job.IsProcessInJob(handle, job)):
                    raise
            finally:
                handle.Close()
        except pywintypes.error as error:
            if process.is_running():
                raise RuntimeError(
                    f"Cannot apply the shared memory limit to Windows-brokered child {process.pid}. "
                    f"Use the worker's native executable rather than a Store execution alias. {error}"
                ) from error


def _wait(child, root, job, port, limit_mib, timeout, enrollment):
    # A Windows infinite handle wait can defer Python's Ctrl-C handler indefinitely.
    deadline = time.monotonic() + timeout if timeout else None
    while True:
        check_memory_events(port, limit_mib)
        _enroll_brokered_children(job, root)
        confirm_enrollments(job, *enrollment)
        interval = 0.2
        if deadline is not None:
            interval = min(interval, max(0, deadline - time.monotonic()))
        try:
            code = child.wait(timeout=interval)
        except subprocess.TimeoutExpired:
            check_memory_events(port, limit_mib)
            if deadline is not None and time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(child.args, timeout) from None
        else:
            check_memory_events(port, limit_mib)
            return code


def _stop_tree(job, child):
    # Windows app execution aliases (including Store Python) can start a
    # brokered process outside the job. Freeze launchers before enumerating
    # their children so a live launcher cannot race the cancellation.
    members = []
    try:
        pending = [psutil.Process(child.pid)]
        while pending:
            process = pending.pop()
            members.append(process)
            try:
                process.suspend()
            except psutil.NoSuchProcess:
                continue
            except psutil.AccessDenied:
                pass  # Restricted children can still be terminated through the job.
            try:
                pending.extend(process.children())
            except psutil.NoSuchProcess:
                pass
    except psutil.NoSuchProcess:
        pass
    finally:
        win32job.TerminateJobObject(job, 1)
        child.kill()  # Covers failure to assign the suspended root as well.
        for process in reversed(members):
            try:
                process.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        _, alive = psutil.wait_procs(members, timeout=10)
        child.wait()
        if alive:
            raise RuntimeError(f"Could not stop child processes: {[p.pid for p in alive]}")


def _run_command(command, timeout, limit_mib, sample=None, **options):
    flags = win32con.CREATE_SUSPENDED | subprocess.CREATE_NEW_PROCESS_GROUP
    name = "Local\\autoformalizer-enroll-" + uuid.uuid4().hex
    options["env"] = {**options["env"], "AUTOFORMALIZER_WINDOWS_ENROLLMENT": name}
    with (
        limited_job(limit_mib) as (job, port),
        closing(win32event.CreateEvent(None, False, False, name)) as request,
        subprocess.Popen(command, creationflags=flags, **options) as child,
    ):
        try:
            # Assign before resuming so ordinary children inherit all job limits.
            handle = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, child.pid)
            try:
                win32job.AssignProcessToJobObject(job, handle)
            finally:
                handle.Close()
            root = psutil.Process(child.pid)
            root.resume()
            return _wait(child, root, job, port, limit_mib, timeout, (request, name))
        except BaseException:
            _stop_tree(job, child)
            raise
        finally:
            if sample is not None:
                try:
                    info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
                    sample.peak = info["PeakJobMemoryUsed"]
                except pywintypes.error:
                    pass


def _select_lake(command, project, env, timeout, limit_mib):
    # Resolve only Elan's hard-linked proxy. A configured custom Lake stays in use.
    # Use the project's pin, including Elan overrides, for the entire worker tree.
    if not (Path(project) / "lean-toolchain").is_file():
        return command
    launches_lake = Path(command[0]).name.lower() in ("lake", "lake.exe")
    lake = shutil.which(command[0] if launches_lake else "lake.exe", path=env.get("PATH"))
    if lake is None:
        return command
    elan = Path(lake).with_name("elan.exe")
    if not elan.is_file() or not elan.samefile(lake):
        return command
    with tempfile.TemporaryFile() as result, tempfile.TemporaryFile() as errors:
        code = _run_command([str(elan), "which", "lake"], timeout, limit_mib, cwd=project, env=env,
                            stdin=subprocess.DEVNULL, stdout=result, stderr=errors)
        if code:
            errors.seek(0)
            raise RuntimeError(f"Elan could not locate Lake for {project}: {errors.read().decode('utf-8', 'replace').strip()}")
        result.seek(0)
        native_lake = Path(result.read().decode("utf-8").strip())
    if not native_lake.is_absolute() or not native_lake.is_file():
        raise RuntimeError(f"Elan returned an invalid Lake executable for {project}: {native_lake}")
    env["PATH"] = str(native_lake.parent) + os.pathsep + env.get("PATH", "")
    return [str(native_lake), *command[1:]] if launches_lake else command


def run_in_job(command, timeout, windows_job=None, **options):
    env = (options["env"] if options["env"] is not None else os.environ).copy()
    options["env"] = env
    if Path(command[0]) == Path(sys.executable):
        # Select the venv with CPython's own launcher variable while starting
        # the native image directly, including for Store-backed venvs.
        command = [win32api.GetModuleFileName(None), *command[1:]]
        env["__PYVENV_LAUNCHER__"] = sys.executable
    with (worker_slot() if windows_job is None else nullcontext(windows_job[0])) as limit_mib:
        started = time.monotonic()
        command = _select_lake(command, options["cwd"], env, timeout, limit_mib)
        if timeout:
            remaining = timeout - (time.monotonic() - started)
            if remaining <= 0:
                raise subprocess.TimeoutExpired(command, timeout)
        else:
            remaining = 0
        sample = windows_job[1] if windows_job is not None else None
        return _run_command(command, remaining, limit_mib, sample=sample, **options)
