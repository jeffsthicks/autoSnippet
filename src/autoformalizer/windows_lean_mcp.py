"""Run the installed Lean MCP CLI with one tool call in flight on Windows."""

import asyncio
from contextlib import contextmanager
import os
from pathlib import Path


def serial_tool_calls():
    slot = asyncio.Lock()

    async def dispatch(ctx, call_next):
        if ctx.method == "tools/call":
            async with slot:
                return await call_next(ctx)
        return await call_next(ctx)

    return dispatch


@contextmanager
def managed_lean_launch():
    """Enroll Lake before it can spawn its LSP worker tree under a nested MCP job."""
    name = os.environ.get("AUTOFORMALIZER_WINDOWS_ENROLLMENT")
    if not name:
        yield
        return
    import psutil
    import win32con
    from .windows_worker import wait_for_enrollment

    spawn = asyncio.create_subprocess_exec

    async def launch(program, *args, **kwargs):
        if Path(os.fsdecode(program)).stem.lower() not in {"lake", "lean"}:
            return await spawn(program, *args, **kwargs)
        flags = kwargs.get("creationflags", 0)
        kwargs["creationflags"] = flags | win32con.CREATE_SUSPENDED
        child = await spawn(program, *args, **kwargs)
        try:
            await asyncio.to_thread(wait_for_enrollment, name, child.pid)
            if not flags & win32con.CREATE_SUSPENDED:
                psutil.Process(child.pid).resume()
        except BaseException:
            try:
                child.kill()
            except ProcessLookupError:
                pass
            await child.wait()
            raise
        return child

    try:
        wait_for_enrollment(name, os.getpid())
        asyncio.create_subprocess_exec = launch
        yield
    finally:
        asyncio.create_subprocess_exec = spawn


def main():
    import lean_lsp_mcp

    # The pinned CLI creates its server internally. Add SDK middleware at that
    # factory while retaining its argument parsing, tool registry and shutdown.
    create_server = lean_lsp_mcp.create_server

    def create_worker_server():
        server = create_server()
        server.middleware.append(serial_tool_calls())
        return server

    lean_lsp_mcp.create_server = create_worker_server
    try:
        with managed_lean_launch():
            return lean_lsp_mcp.main()
    finally:
        lean_lsp_mcp.create_server = create_server


if __name__ == "__main__":
    raise SystemExit(main())
