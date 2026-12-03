import asyncio
from contextlib import nullcontext
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from autoformalizer import agents, build_memory, process, serial_lean_mcp


class WorkerLimits(unittest.TestCase):
    def test_measured_compilation_qualifies_only_matching_builds_with_headroom(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            log = root / "build.log"
            sample = build_memory.MemorySample(available=100, peak=10)
            seen = []
            def launch(workers, sample):
                seen.append(workers)
                return 0
            def run():
                return build_memory.run_build(["lake", "build"], project, log, root, 100,
                                              lambda: nullcontext(sample), launch)
            log.write_text("Build completed successfully")
            run()
            log.write_text("[1/1] Built Example")
            run()
            run()
            sample.available = 20
            run()
            sample.available, sample.stalled = 100, True
            run()
            sample.stalled = False
            (project / "Example.lean").touch()
            run()
            self.assertEqual(seen, [1, 1, 2, 1, 1, 1])

    def test_thread_overrides_reach_agent_shell_and_mcp(self):
        import tomllib
        config = {"codex": "codex", "mcp_command": ["lean-mcp"], "matcher_model": "astra",
                  "reasoning_effort": "high"}
        for policy in ({"lean_threads": 2}, {"lean_threads": 2, "mcp_python": sys.executable}):
            command = agents.agent_command(config, Path.cwd(), "matcher", Path("response"), worker_policy=policy)
            settings = tomllib.loads("\n".join(command[i + 1] for i, arg in enumerate(command) if arg == "-c"))
            self.assertEqual(settings["shell_environment_policy"]["set"]["LEAN_NUM_THREADS"], "2")
            self.assertEqual(settings["mcp_servers"]["lean"]["env"]["LEAN_NUM_THREADS"], "2")
        for policy in ({"lean_threads": True}, {"lean_threads": 2, "adaptive_build_threads": True}):
            with self.assertRaises(ValueError):
                build_memory.validate_threads(policy)

    def test_linux_cgroup_oom_counter_and_confirmed_parallel_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            proc = root / "proc"
            (proc / "pressure").mkdir(parents=True)
            (proc / "meminfo").write_text("MemAvailable: 800 kB\n")
            (proc / "pressure/memory").write_text("some avg10=0\n")
            (root / "memory.peak").write_text("0")
            (root / "memory.events").write_text("oom_kill 0\n")
            (root / "memory.current").write_text("0")
            (root / "memory.pressure").write_text("some avg10=0\n")
            log = root / "build.log"

            def path(name):
                return proc / name[6:] if isinstance(name, str) and name.startswith("/proc/") else Path(name)

            def launch(workers, sample):
                if workers == 2:
                    (root / "memory.events").write_text("oom_kill 1\n")
                    log.write_text("parallel diagnostics")
                    return 137
                log.write_text("[1/1] Built Example")
                return 0

            with (patch.object(build_memory, "cgroup_directory", return_value=root),
                  patch.object(build_memory, "Path", side_effect=path),
                  patch.object(os, "pread", return_value=b"3", create=True)):
                for _ in range(2):
                    self.assertEqual(build_memory.run_build(["lake", "build"], project, log, root, 24,
                                     lambda: build_memory.linux_sample("worker.slice"), launch), 0)
            attempts = json.loads(Path(str(log) + ".workers.json").read_bytes())["attempts"]
            self.assertEqual([(a["workers"], a["oom"]) for a in attempts], [(2, True), (1, False)])
            self.assertEqual(Path(str(log) + ".parallel-oom").read_text(), "parallel diagnostics")

    @unittest.skipUnless(sys.platform == "linux", "Exercises the Linux systemd worker")
    def test_out_of_memory_preserves_log_and_stops_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            policy = {"memory_mib": 64, "mcp_python": sys.executable}
            (root / "lean-worker.local.json").write_text(json.dumps(policy), encoding="utf-8")
            log = root / "worker.log"
            log.write_text("Existing diagnostics\n", encoding="utf-8")
            check = subprocess.CompletedProcess([], 0, stdout="oom-kill\n", stderr="")
            with (
                patch.dict(os.environ, XDG_RUNTIME_DIR=tmp),
                patch.object(process, "execute", return_value=-signal.SIGKILL) as execute,
                patch.object(process.subprocess, "run", return_value=check) as systemctl,
                self.assertRaisesRegex(RuntimeError, "slice limit 64 MiB"),
            ):
                process.execute_lean({"state_dir": tmp}, ["lake", "build"], cwd=root, log=log)
            args = execute.call_args.args[0]
            self.assertIn("--slice=autoformalizer-lean.slice", args)
            self.assertIn("--property=OOMPolicy=kill", args)
            scope = next(arg.removeprefix("--unit=") for arg in args if arg.startswith("--unit="))
            self.assertIn("MemoryMax=64M", systemctl.call_args_list[0].args[0])
            self.assertEqual(systemctl.call_args_list[-2].args[0][-2:], ["stop", scope])
            self.assertEqual(systemctl.call_args.args[0][-2:], ["reset-failed", scope])
            self.assertIn("Existing diagnostics", log.read_text(encoding="utf-8"))
            self.assertIn("killed under memory pressure", log.read_text(encoding="utf-8"))

    def test_mcp_serializes_overlapping_tool_calls(self):
        calls = []

        class Upstream:
            async def call_tool(self, name, arguments, context):
                calls.append(("start", name))
                await asyncio.sleep(0)
                calls.append(("finish", name))
                return arguments

        server = SimpleNamespace(CancellableMCPServer=Upstream)

        async def exercise():
            instance = server.CancellableMCPServer()
            return await asyncio.gather(
                instance.call_tool("outline", {"value": 1}),
                instance.call_tool("hover", {"value": 2}),
            )

        upstream = SimpleNamespace(server=server, main=lambda: asyncio.run(exercise()))
        with patch.dict(sys.modules, lean_lsp_mcp=upstream), patch.dict(os.environ, LEAN_MCP_PREWARM_FILES="A.lean"):
            self.assertEqual(serial_lean_mcp.main(), [{"value": 1}, {"value": 2}])
            self.assertEqual(os.environ["LEAN_LSP_MAX_OPEN_FILES"], "1")
            self.assertNotIn("LEAN_MCP_PREWARM_FILES", os.environ)
        self.assertEqual(calls, [("start", "outline"), ("finish", "outline"), ("start", "hover"), ("finish", "hover")])
