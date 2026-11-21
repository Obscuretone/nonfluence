import asyncio
import json
import stat
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from mcp import ClientSession
from mcp.server.stdio import stdio_server

from nonfluence.mcp_server import make_server
from nonfluence.store import Store
from nonfluence.unix_mcp import SocketOutput, serve_unix


class UnixMCPTests(unittest.IsolatedAsyncioTestCase):
    async def test_clients_share_a_worker_and_disconnect_independently(self):
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            store = Store(folder / "pages.sqlite", "personal", write=True)
            socket = folder / "mcp.sock"
            service = asyncio.create_task(serve_unix(make_server(store, None), socket))
            try:
                async with asyncio.timeout(10):
                    while not socket.exists():
                        if service.done():
                            service.result()
                        await asyncio.sleep(0.01)
                    self.assertEqual(stat.S_IMODE(socket.stat().st_mode), 0o600)

                    async def call(operation, arguments):
                        reader, writer = await asyncio.open_unix_connection(socket)
                        async with stdio_server(stdin=reader, stdout=SocketOutput(writer)) as streams:
                            try:
                                async with ClientSession(*streams) as client:
                                    await client.initialize()
                                    result = await client.call_tool(operation, arguments)
                                    self.assertFalse(result.isError, result.content)
                                    return result.structuredContent
                            finally:
                                writer.close()
                                await writer.wait_closed()

                    pages = await asyncio.gather(
                        call("create_page", {"title": "One", "markdown": "First"}),
                        call("create_page", {"title": "Two", "markdown": "Second"}),
                    )
                    read = await call("read_page", {"id": pages[1]["id"]})
                    self.assertEqual(read["markdown"], "Second")
            finally:
                service.cancel()
                await asyncio.gather(service, return_exceptions=True)

    async def test_refuses_a_public_socket_directory(self):
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            folder.chmod(0o755)
            with self.assertRaises(PermissionError):
                await serve_unix(None, folder / "mcp.sock")

    async def test_rejects_excess_connections_and_reclaims_an_idle_slot(self):
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            store = Store(folder / "pages.sqlite", "personal", write=True)
            socket = folder / "mcp.sock"
            service = asyncio.create_task(
                serve_unix(make_server(store, None), socket, max_connections=1, idle_timeout=0.5),
            )
            writers = []
            initialize = {
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26", "capabilities": {},
                    "clientInfo": {"name": "connection-limit-test", "version": "1"},
                },
            }

            async def connect():
                reader, writer = await asyncio.open_unix_connection(socket)
                writers.append(writer)
                return reader, writer

            async def initialize_session(reader, writer):
                writer.write(json.dumps(initialize).encode() + b"\n")
                await writer.drain()
                self.assertIn("result", json.loads(await reader.readline()))

            try:
                async with asyncio.timeout(5):
                    while not socket.exists():
                        if service.done():
                            service.result()
                        await asyncio.sleep(0.01)
                    held, held_writer = await connect()
                    await initialize_session(held, held_writer)
                    refused, _ = await connect()
                    self.assertEqual(await refused.read(), b"")
                    self.assertEqual(await held.read(), b"")
                    next_reader, next_writer = await connect()
                    await initialize_session(next_reader, next_writer)
            finally:
                for writer in writers:
                    writer.close()
                await asyncio.gather(*(writer.wait_closed() for writer in writers), return_exceptions=True)
                service.cancel()
                await asyncio.gather(service, return_exceptions=True)
