import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from autoformalizer.agents import lean_mcp_launch
from autoformalizer.files import copy_project
from autoformalizer.process import execute
from autoformalizer.verify import lake_environment

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/arithmetic/project"
MCP = os.environ.get("AUTOFORMALIZER_TEST_MCP")
LAKE = os.environ.get("AUTOFORMALIZER_TEST_LAKE")


async def diagnostics(project):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    command, args, env = lean_mcp_launch([MCP], project)
    server = StdioServerParameters(command=command, args=args, cwd=str(project), env={**os.environ, **env})
    reports = []
    async with asyncio.timeout(100), stdio_client(server) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            for filename in ("Formalization.lean", "Invalid.lean"):
                result = await session.call_tool("lean_diagnostic_messages", {"file_path": str(project / filename)})
                if result.is_error:
                    raise RuntimeError(str(result.content))
                reports.append(result.structured_content["result"])
    return reports


@unittest.skipUnless(MCP and LAKE, "Set AUTOFORMALIZER_TEST_MCP and AUTOFORMALIZER_TEST_LAKE for Lean LSP integration")
class LeanMCPIntegration(unittest.TestCase):
    def test_local_diagnostics_with_native_paths(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("AUTOFORMALIZER_TEST_ROOT")) as temp:
            project = Path(temp) / "Lean project α"
            copy_project(EXAMPLE, project)
            (project / "Invalid.lean").write_text("theorem invalid : False := True.intro\n", encoding="utf-8")
            output, errors = Path(temp) / "reports.json", Path(temp) / "worker.log"
            # Exercise the same process containment and toolchain lookup as an author.
            code = execute([sys.executable, "-B", str(Path(__file__).resolve()), str(project)], cwd=project,
                           log=output, stderr=errors, timeout=110, env=lake_environment({"lake": LAKE}))
            self.assertEqual(code, 0, errors.read_bytes())
            reports = json.loads(output.read_bytes())
            self.assertEqual(len(reports), 2)
            for report, valid in zip(reports, (True, False)):
                self.assertFalse(report["partial"], report)
                self.assertEqual(report["success"], valid, report)
                self.assertEqual(any(item["severity"] == "error" for item in report["items"]), not valid)


if __name__ == "__main__":
    print(json.dumps(asyncio.run(diagnostics(Path(sys.argv[1])))))
