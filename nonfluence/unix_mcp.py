"""Reuse the stdio MCP protocol on a private Unix socket."""

import asyncio
import os
import stat

from anyio import BrokenResourceError
from mcp.server.stdio import stdio_server


class SocketOutput:
    def __init__(self, writer):
        self.writer = writer

    async def write(self, text):
        self.writer.write(text.encode("utf-8"))

    async def flush(self):
        await self.writer.drain()


async def read_lines(reader, idle_timeout):
    while True:
        try:
            line = await asyncio.wait_for(reader.readline(), idle_timeout)
        except TimeoutError:
            return
        if not line:
            return
        yield line


async def serve_unix(server, path, *, max_connections=12, idle_timeout=30 * 60):
    directory = path.parent.stat()
    if directory.st_uid != os.geteuid() or directory.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise PermissionError("The MCP socket directory must be private to the server account.")
    # FastMCP uses this same SDK server for its built-in stdio transport.
    protocol = server._mcp_server
    initialization = protocol.create_initialization_options()
    active = 0

    async def handle_connection(reader, writer):
        nonlocal active
        if active >= max_connections:
            writer.close()
            return
        active += 1
        try:
            async with stdio_server(
                stdin=read_lines(reader, idle_timeout), stdout=SocketOutput(writer),
            ) as (incoming, outgoing):
                await protocol.run(incoming, outgoing, initialization)
        except* (ConnectionError, BrokenResourceError, ValueError):
            pass
        finally:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=5)
            except (ConnectionError, TimeoutError):
                writer.transport.abort()
            finally:
                active -= 1

    listener = await asyncio.start_unix_server(
        handle_connection, path, limit=2 * 1024 * 1024, backlog=max_connections,
    )
    try:
        path.chmod(0o600)
        async with listener:
            await listener.serve_forever()
    finally:
        path.unlink(missing_ok=True)
