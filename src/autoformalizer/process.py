from contextlib import ExitStack
from functools import partial
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time

from . import build_memory
from .build_memory import LeanWorkerMemoryError
from .lake_traces import archive_oversized_trace_logs


def log_tail(path, limit):
    with Path(path).open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        stream.seek(max(0, size - 4 * limit))
        return stream.read(4 * limit).decode("utf-8", errors="replace")[-limit:]


def execute(command, *, cwd, log, timeout=0, stdin=None, env=None, stderr=None, windows_job=None):
    """Run a command and end its process group when the foreground command finishes."""
    log = Path(log)
    log.parent.mkdir(parents=True, exist_ok=True)
    with ExitStack() as files:
        output = files.enter_context(log.open("wb"))
        errors = files.enter_context(Path(stderr).open("wb")) if stderr else subprocess.STDOUT
        input_file = subprocess.DEVNULL
        if stdin is not None:
            # A full stdin pipe can block a Windows wait before its timeout starts.
            input_file = files.enter_context(tempfile.TemporaryFile())
            input_file.write(stdin.encode("utf-8"))
            input_file.seek(0)
        options = dict(cwd=cwd, env=env, stdin=input_file, stdout=output, stderr=errors)
        if os.name == "nt":
            from .windows_process import run_in_job
            try:
                return run_in_job(command, timeout, windows_job=windows_job, **options)
            except LeanWorkerMemoryError as error:
                diagnostic = errors if stderr else output
                diagnostic.seek(0, os.SEEK_END)
                diagnostic.write(("\n" + str(error) + "\n").encode("utf-8"))
                raise
        child = subprocess.Popen(command, start_new_session=True, **options)
        try:
            return child.wait(timeout=timeout or None)
        except BaseException:
            try:
                os.killpg(child.pid, signal.SIGTERM)
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
            except ProcessLookupError:
                pass
            raise
        finally:
            # The leader can finish successfully while helpers still hold files and locks.
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()


def lean_worker_policy(config):
    if os.name == "nt":
        from .windows_worker import policy_path, read_worker_policy
        policy = read_worker_policy(policy_path())
        return policy if "lean_threads" in policy or policy.get("adaptive_build_threads") else None
    state = config.get("state_dir")
    if not state:
        return None
    path = Path(state) / "lean-worker.local.json"
    try:
        policy = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if (
        not isinstance(policy, dict)
        or policy.keys() - {"memory_mib", "mcp_python", "lean_threads", "adaptive_build_threads"}
        or type(policy["memory_mib"]) is not int
        or policy["memory_mib"] <= 0
        or not isinstance(policy["mcp_python"], str)
        or not Path(policy["mcp_python"]).is_absolute()
    ):
        raise ValueError(f"{path} requires positive memory_mib and an absolute mcp_python path")
    return build_memory.validate_threads(policy)


def execute_lean(config, command, **kwargs):
    build = command[0] == config.get("lake") and (command[1:2] == ["build"] or command[1:3] == ["--allow-empty", "build"])
    return execute_lean_worker(lean_worker_policy(config), command, state_dir=config.get("state_dir"),
                               lake_build=build, **kwargs)


def execute_lean_worker(policy, command, *, state_dir=None, lake_build=False, **kwargs):
    if policy is None:
        return execute(command, **kwargs)
    adaptive = lake_build and state_dir and policy.get("adaptive_build_threads")
    if "lean_threads" in policy or policy.get("adaptive_build_threads"):
        env = kwargs.get("env")
        kwargs["env"] = {**(os.environ if env is None else env), "LEAN_NUM_THREADS": str(policy.get("lean_threads", 1))}

    def adaptive_build(limit_mib, measure, run):
        timeout = kwargs.get("timeout")
        deadline = time.monotonic() + timeout if timeout else None

        def launch(threads, sample):
            options = {**kwargs, "env": {**kwargs["env"], "LEAN_NUM_THREADS": str(threads)}}
            if deadline is not None:
                options["timeout"] = deadline - time.monotonic()
                if options["timeout"] <= 0:
                    raise subprocess.TimeoutExpired(command, timeout)
            return run(sample, options)

        return build_memory.run_build(command, kwargs["cwd"], kwargs["log"], state_dir, limit_mib * 2**20, measure, launch)

    if os.name == "nt":
        if not adaptive:
            return execute(command, **kwargs)
        from .windows_worker import worker_slot, windows_sample
        with worker_slot() as limit:
            return adaptive_build(limit, windows_sample,
                                  lambda sample, options: execute(command, windows_job=(limit, sample), **options))

    runtime_dir = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    from .locking import worker_lock
    with worker_lock(runtime_dir / "autoformalizer-lean.lock", wait=True):
        slice_name = "autoformalizer-lean.slice"
        limit = policy["memory_mib"]
        setup = subprocess.run(
            ["systemctl", "--user", "set-property", "--runtime", slice_name,
             f"MemoryMax={limit}M", "MemorySwapMax=512M"],
            capture_output=True, text=True, timeout=10,
        )
        if setup.returncode:
            raise RuntimeError("Could not set the Lean worker memory limit. " + setup.stderr.strip())
        if state_dir:
            archive = Path(state_dir) / "lake-trace-archives"
            archive_oversized_trace_logs(kwargs["cwd"], archive)
        if adaptive:
            code = adaptive_build(limit, partial(build_memory.linux_sample, slice_name),
                                  lambda sample, options: run_scope(command, slice_name, limit, **options))
        else:
            code = run_scope(command, slice_name, limit, **kwargs)
        if code == 0 and state_dir:
            archive_oversized_trace_logs(kwargs["cwd"], archive)
        return code


def run_scope(command, slice_name, limit, **kwargs):
    scope = f"autoformalizer-lean-{os.getpid()}-{os.urandom(6).hex()}.scope"
    code = None
    try:
        code = execute(
            ["systemd-run", "--user", "--scope", "--quiet", "--expand-environment=no",
             "--unit=" + scope, "--slice=" + slice_name, "--property=OOMPolicy=kill", "--", *command],
            **kwargs,
        )
        if code in (-signal.SIGKILL, 128 + signal.SIGKILL):
            result = subprocess.run(
                ["systemctl", "--user", "show", "--property=Result", "--value", scope],
                capture_output=True, text=True, timeout=10,
            )
            if result.stdout.strip() == "oom-kill":
                message = f"Lean worker killed under memory pressure (slice limit {limit} MiB)"
                log = kwargs.get("stderr") or kwargs["log"]
                with Path(log).open("a", encoding="utf-8") as stream:
                    stream.write("\n" + message + "\n")
                raise LeanWorkerMemoryError(f"{message}. See {log}")
    finally:
        subprocess.run(
            ["systemctl", "--user", "stop", scope], capture_output=True, timeout=15,
        )
        if code in (-signal.SIGKILL, 128 + signal.SIGKILL):
            subprocess.run(
                ["systemctl", "--user", "reset-failed", scope], capture_output=True, timeout=10,
            )
    return code
