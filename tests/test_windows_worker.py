import asyncio
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
from autoformalizer.windows_lean_mcp import managed_lean_launch, serial_tool_calls

if os.name == "nt":
    from autoformalizer.process import execute
    from autoformalizer.windows_worker import LeanWorkerMemoryError, read_commit_limit


class ToolSchedulingTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(os.name == "nt", "native Windows worker enrollment")
    async def test_lean_resumes_only_after_worker_confirms_membership(self):
        import win32con

        events = []
        child = Mock(pid=123, wait=AsyncMock())

        async def spawn(program, *args, **kwargs):
            events.append(("spawn", kwargs["creationflags"]))
            return child

        def confirm(name, pid):
            events.append(("confirm", pid))

        with (patch.dict(os.environ, {"AUTOFORMALIZER_WINDOWS_ENROLLMENT": "fixture"}),
              patch.object(asyncio, "create_subprocess_exec", spawn),
              patch("autoformalizer.windows_worker.wait_for_enrollment", side_effect=confirm) as enrollment,
              patch("psutil.Process") as process):
            process.return_value.resume.side_effect = lambda: events.append(("resume", child.pid))
            with managed_lean_launch():
                self.assertIs(await asyncio.create_subprocess_exec("lake.exe", "serve"), child)
                self.assertEqual(events, [("confirm", os.getpid()), ("spawn", win32con.CREATE_SUSPENDED),
                                          ("confirm", child.pid), ("resume", child.pid)])
                enrollment.side_effect = RuntimeError("enrollment timed out")
                with self.assertRaisesRegex(RuntimeError, "enrollment timed out"):
                    await asyncio.create_subprocess_exec("lean")
                child.kill.assert_called_once_with()
                child.wait.assert_awaited_once_with()
                process.return_value.resume.assert_called_once_with()
            self.assertIs(asyncio.create_subprocess_exec, spawn)

    async def test_calls_take_turns_while_notifications_pass_through(self):
        middleware = serial_tool_calls()
        release = asyncio.Event()
        entered = asyncio.Event()
        seen = []

        async def handle(ctx):
            seen.append(ctx.name)
            if ctx.name == "first":
                entered.set()
                await release.wait()
            return ctx.name

        async def dispatch(method, name):
            return await middleware(SimpleNamespace(method=method, name=name), handle)

        async with asyncio.timeout(2):
            first = asyncio.create_task(dispatch("tools/call", "first"))
            await entered.wait()
            second = asyncio.create_task(dispatch("tools/call", "second"))
            await asyncio.sleep(0)
            self.assertEqual(await dispatch("notifications/cancelled", "notification"), "notification")
            self.assertEqual(seen, ["first", "notification"])
            release.set()
            self.assertEqual(await asyncio.gather(first, second), ["first", "second"])


# MEM_COMMIT charges the Windows job without touching hundreds of MiB of RAM.
ALLOCATOR = """
import ctypes, os, pathlib, subprocess, sys, time, win32api, win32job
deadline = time.monotonic() + 7
while win32job.QueryInformationJobObject(None, win32job.JobObjectExtendedLimitInformation)["JobMemoryLimit"] != 192 * 2**20:
    assert time.monotonic() < deadline, "worker did not enter the limited job"
    time.sleep(0.05)
allocate = ctypes.windll.kernel32.VirtualAlloc
allocate.restype = ctypes.c_void_p
amount = 96 * 2**20
if sys.argv[1] == "parent":
    assert allocate(None, amount, 0x3000, 0x04), "parent allocation should fit"
    pathlib.Path("draft.lean").write_text("-- retained")
    native_python = win32api.GetModuleFileName(None)
    env = {**os.environ, "__PYVENV_LAUNCHER__": sys.executable}
    sys.exit(subprocess.run([native_python, __file__, "child"], env=env).returncode)
pathlib.Path("child-ready").touch()
if allocate(None, amount, 0x3000, 0x04):
    sys.exit("shared allocation unexpectedly succeeded")
time.sleep(5)
"""


@unittest.skipUnless(os.name == "nt", "native Windows worker policy")
class WindowsWorkerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("AUTOFORMALIZER_TEST_ROOT"))
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.policy = self.root / ".config/autoformalizer/worker.local.json"
        self.policy.parent.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {"USERPROFILE": str(self.root)}))

    def test_assignment_failure_only_ignores_a_signaled_process_handle(self):
        from autoformalizer import windows_process as worker

        child = Mock(pid=123, is_running=Mock(return_value=True))
        root, job = Mock(), Mock()
        root.children.return_value = [child]
        denied = worker.pywintypes.error(5, "AssignProcessToJobObject", "Access is denied.")
        with (patch.object(worker.win32api, "OpenProcess") as opened,
              patch.object(worker.win32job, "QueryInformationJobObject", return_value=[]),
              patch.object(worker.win32job, "IsProcessInJob", return_value=False),
              patch.object(worker.win32job, "AssignProcessToJobObject", side_effect=denied),
              patch.object(worker.win32event, "WaitForSingleObject") as wait):
            wait.return_value = worker.win32event.WAIT_OBJECT_0
            worker._enroll_brokered_children(job, root)
            wait.assert_called_once_with(opened.return_value, 100)
            wait.return_value = worker.win32event.WAIT_TIMEOUT
            with self.assertRaisesRegex(RuntimeError, "Cannot apply the shared memory limit"):
                worker._enroll_brokered_children(job, root)

    def test_packaged_default_and_invalid_config(self):
        self.assertEqual(read_commit_limit(self.policy), 16384)
        for value in (0, -1, True, 1.5, "16", ctypes.c_size_t(-1).value):
            with self.subTest(value=value):
                self.policy.write_text(json.dumps({"commit_limit_mib": value}), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "commit_limit_mib"):
                    read_commit_limit(self.policy)
        for contents in ('{"swap_mib": 512}', "{", "[]"):
            with self.subTest(contents=contents):
                self.policy.write_text(contents, encoding="utf-8")
                with self.assertRaises(ValueError):
                    execute([sys.executable, "-c", "open('started','w').close()"],
                            cwd=self.root, log=self.root / "invalid.log")
                self.assertFalse((self.root / "started").exists())

    def test_shared_limit_stops_worker_and_retains_draft(self):
        self.policy.write_text('{"commit_limit_mib": 192}', encoding="utf-8")
        script = self.root / "allocate.py"
        script.write_text(ALLOCATOR, encoding="utf-8")
        log = self.root / "events.log"
        errors = self.root / "stderr.log"
        with self.assertRaisesRegex(LeanWorkerMemoryError, "192 MiB"):
            execute([sys.executable, str(script), "parent"], cwd=self.root,
                    log=log, stderr=errors, timeout=18)
        self.assertTrue((self.root / "child-ready").exists())
        self.assertEqual((self.root / "draft.lean").read_text(encoding="utf-8"), "-- retained")
        self.assertIn("job memory-limit violation", errors.read_text(encoding="utf-8"))
        self.assertNotIn("memory-limit violation", log.read_text(encoding="utf-8"))
        self.assertEqual(execute([sys.executable, "-c", "pass"], cwd=self.root, log=log, timeout=10), 0)

    def test_adaptive_job_measures_peak_and_retries_a_real_limit_violation(self):
        from autoformalizer.process import execute_lean_worker, lean_worker_policy

        self.policy.write_text('{"commit_limit_mib": 256, "adaptive_build_threads": true}')
        project = self.root / "project"
        project.mkdir()
        command = [sys.executable, "-c", """
import ctypes, os, time
if os.environ["LEAN_NUM_THREADS"] == "2":
    assert not ctypes.windll.kernel32.VirtualAlloc(None, 300 * 2**20, 0x3000, 0x04)
    time.sleep(5)
else:
    print("[1/1] Built Fixture")
"""]
        log = self.root / "build.log"
        for _ in range(2):
            self.assertEqual(execute_lean_worker(lean_worker_policy({}), command, lake_build=True,
                             state_dir=self.root, cwd=project, log=log, timeout=20), 0)
        attempts = json.loads(Path(str(log) + ".workers.json").read_bytes())["attempts"]
        self.assertEqual([(a["workers"], a["oom"]) for a in attempts], [(2, True), (1, False)])
        self.assertGreater(attempts[-1]["peak_bytes"], 0)
        self.assertIn("memory-limit violation", Path(str(log) + ".parallel-oom").read_text())

    @unittest.skipUnless("windowsapps" in sys._base_executable.lower(), "requires a Windows Store execution alias")
    def test_store_alias_child_must_join_the_job_or_stop(self):
        from autoformalizer.locking import worker_active
        self.policy.write_text('{"commit_limit_mib": 192}', encoding="utf-8")
        script = self.root / "store_child.py"
        script.write_text("""
import sys, time, win32job
from pathlib import Path
from autoformalizer.locking import worker_lock
with worker_lock(Path("store-child.lock")):
    for _ in range(80):
        limits = win32job.QueryInformationJobObject(None, win32job.JobObjectExtendedLimitInformation)
        if limits["JobMemoryLimit"] == 192 * 2**20:
            Path("inside-job").touch()
            sys.exit(0)
        time.sleep(0.05)
sys.exit("Store child continued outside the job")
""", encoding="utf-8")
        parent = ("import os, subprocess, sys; "
                  "env = {**os.environ, '__PYVENV_LAUNCHER__': sys.executable}; "
                  "sys.exit(subprocess.run(sys.argv[1:], env=env).returncode)")
        try:
            code = execute([sys.executable, "-c", parent, sys._base_executable, str(script)],
                           cwd=self.root, log=self.root / "store.log", timeout=10)
        except RuntimeError as error:
            self.assertIn("Cannot apply the shared memory limit", str(error))
        else:
            self.assertEqual(code, 0, (self.root / "store.log").read_bytes())
            self.assertTrue((self.root / "inside-job").exists())
        self.assertFalse(worker_active(self.root / "store-child.lock"))

    def test_independent_runs_take_turns_across_processes(self):
        program = """
from pathlib import Path
import sys
from autoformalizer.process import execute
root, name = Path(sys.argv[1]), sys.argv[2]
(root / (name + ".waiting")).touch()
code = '''
import sys, time
from pathlib import Path
Path("started").touch()
while sys.argv[1] == "one" and not Path("release").exists():
    time.sleep(0.05)
'''
sys.exit(execute([sys.executable, "-c", code, name], cwd=root/name, log=root/(name+".log"), timeout=12))
"""
        def wait_for(path):
            deadline = time.monotonic() + 7
            while not path.exists():
                self.assertLess(time.monotonic(), deadline, f"Timed out waiting for {path}")
                time.sleep(0.02)
        for name in ("one", "two"):
            (self.root / name).mkdir()
        env = {**os.environ, "PYTHONPATH": str(SRC)}
        with subprocess.Popen([sys.executable, "-c", program, str(self.root), "one"], env=env) as first:
            try:
                wait_for(self.root / "one/started")
                with subprocess.Popen([sys.executable, "-c", program, str(self.root), "two"], env=env) as second:
                    try:
                        wait_for(self.root / "two.waiting")
                        with self.assertRaises(subprocess.TimeoutExpired):
                            second.wait(timeout=0.5)
                        self.assertFalse((self.root / "two/started").exists())
                    finally:
                        (self.root / "one/release").touch()
                    self.assertEqual(second.wait(timeout=8), 0)
            finally:
                (self.root / "one/release").touch()
            self.assertEqual(first.wait(timeout=8), 0)
        self.assertTrue((self.root / "two/started").exists())
