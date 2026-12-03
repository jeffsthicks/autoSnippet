"""Run the pinned Lean MCP server with one tool call in flight."""

import asyncio
import os
import sys


def main():
    # Keep the upstream CLI, transport, tool registration, and shutdown.
    os.environ["LEAN_LSP_MAX_OPEN_FILES"] = "1"
    os.environ.pop("LEAN_MCP_PREWARM_FILES", None)
    from lean_lsp_mcp import main as run_mcp, server

    class SerialToolServer(server.CancellableMCPServer):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.tool_lock = asyncio.Lock()

        async def call_tool(self, name, arguments, context=None):
            async with self.tool_lock:
                return await super().call_tool(name, arguments, context)

    server.CancellableMCPServer = SerialToolServer
    return run_mcp()


if __name__ == "__main__":
    sys.exit(main())
