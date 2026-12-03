import _thread
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
from autoformalizer import app
from autoformalizer.files import atomic_json
from autoformalizer.locking import worker_active
from autoformalizer.process import execute


# The grandchild keeps a real OS lock and survives a graceful Unix SIGTERM.
LEAF = """
from pathlib import Path
import signal, time
from autoformalizer.locking import worker_lock
signal.signal(signal.SIGTERM, signal.SIG_IGN)
with worker_lock(Path('run.lock')):
    Path('ready').touch()
    time.sleep(20)
"""
PARENT = """
import os, subprocess, sys, time
python = sys.executable
env = os.environ.copy()
if os.name == 'nt':
    import win32api
    python = win32api.GetModuleFileName(None)
    env['__PYVENV_LAUNCHER__'] = sys.executable
subprocess.Popen([python, '-c', sys.argv[1]], env=env)
if len(sys.argv) > 2:
    from pathlib import Path
    deadline = time.monotonic() + 5
    while not Path('ready').exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    sys.exit(int(sys.argv[2]))
time.sleep(20)
"""


class ProcessTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("AUTOFORMALIZER_TEST_ROOT"), prefix="formalizer test ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.log = self.root / "output.log"

    def test_arguments_unicode_stdin_logs_and_exit_code(self):
        text = "∀ α\r\nline two\n"
        argument = 'dir with spaces/β & "quotes" %name%'
        errors = self.root / "stderr.log"
        script = ("import sys; sys.stderr.buffer.write(sys.argv[1].encode('utf-8')); "
                  "sys.stdout.buffer.write(sys.stdin.buffer.read()); sys.exit(9)")
        result = execute([sys.executable, "-c", script, argument], cwd=self.root, log=self.log, stderr=errors, stdin=text)
        self.assertEqual(result, 9)
        self.assertEqual(self.log.read_bytes(), text.encode("utf-8"))
        self.assertEqual(errors.read_bytes(), argument.encode("utf-8"))

    def run_tree(self, timeout, *args):
        return execute([sys.executable, "-c", PARENT, LEAF, *args], env={**os.environ, "PYTHONPATH": str(SRC)},
                       cwd=self.root, log=self.log, timeout=timeout, stdin="α" * 100000)

    def assert_tree_stopped(self):
        self.assertTrue((self.root / "ready").exists(), self.log.read_bytes())
        deadline = time.monotonic() + 2
        while worker_active(self.root / "run.lock") and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertFalse(worker_active(self.root / "run.lock"))

    def test_timeout_stops_descendant_even_when_leader_exits(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            self.run_tree(timeout=3)
        self.assert_tree_stopped()

    def test_foreground_exit_stops_helpers_and_preserves_exit_code(self):
        for code in (0, 7):
            with self.subTest(exit_code=code):
                self.assertEqual(self.run_tree(10, str(code)), code)
                self.assert_tree_stopped()
                (self.root / "ready").unlink()

    def test_interrupt_stops_descendant_and_releases_run(self):
        atomic_json(self.root / "run.json", {"status": "formalizing"})
        observed = []
        def interrupt():
            deadline = time.monotonic() + 8
            while not (self.root / "ready").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            if (self.root / "ready").exists():
                observed.append(app.status(self.root)["worker_active"])
                try:
                    app.continue_run(self.root)
                except ValueError as error:
                    observed.append(str(error))
                if os.name == "nt":
                    _thread.interrupt_main()
                else:
                    os.kill(os.getpid(), signal.SIGINT)
        watcher = threading.Thread(target=interrupt)
        watcher.start()
        try:
            with self.assertRaises(KeyboardInterrupt):
                self.run_tree(timeout=0)
        finally:
            watcher.join()
        self.assertEqual(observed, [True, "This run already has an active worker"])
        self.assert_tree_stopped()
