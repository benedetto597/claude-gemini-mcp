"""SDK client connected in memory (OS pipes) to the server under test."""
import os
import threading
from contextlib import asynccontextmanager

import anyio
from mcp import ClientSession
from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCMessage

from claude_gemini_mcp.orchestrator import Orchestrator

try:
    from claude_gemini_mcp.server import Backend, serve
except ImportError:  # until the lean server lands
    Backend = serve = None


@asynccontextmanager
async def connect(orch: Orchestrator):
    if serve is None:
        from mcp.shared.memory import create_connected_server_and_client_session

        from claude_gemini_mcp.server import build_server
        async with create_connected_server_and_client_session(build_server(orch)._mcp_server) as client:
            yield client
        return
    srv_in, to_srv = os.pipe()
    from_srv, srv_out = os.pipe()
    f_in, f_out = os.fdopen(srv_in, "rb"), os.fdopen(srv_out, "wb")
    writer, reader = os.fdopen(to_srv, "wb", buffering=0), os.fdopen(from_srv, "rb")

    def run_server() -> None:
        try:
            serve(Backend(orch), f_in, f_out)
        finally:
            f_out.close()

    thread = threading.Thread(target=run_server, daemon=True)
    thread.start()
    in_send, in_recv = anyio.create_memory_object_stream(16)
    out_send, out_recv = anyio.create_memory_object_stream(16)

    async def pump_in() -> None:
        async with in_send:
            while line := await anyio.to_thread.run_sync(reader.readline):
                await in_send.send(SessionMessage(JSONRPCMessage.model_validate_json(line)))

    async def pump_out() -> None:
        async for msg in out_recv:
            data = msg.message.model_dump_json(by_alias=True, exclude_none=True).encode() + b"\n"
            await anyio.to_thread.run_sync(writer.write, data)

    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(pump_in)
            tg.start_soon(pump_out)
            try:
                async with ClientSession(in_recv, out_send) as client:
                    await client.initialize()
                    yield client
            finally:
                writer.close()  # EOF: serve() returns and closes its end
    finally:
        thread.join(timeout=10)
        f_in.close()
        reader.close()
