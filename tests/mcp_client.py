"""In-memory SDK client connected to the server under test."""
from contextlib import asynccontextmanager

from mcp.shared.memory import create_connected_server_and_client_session

from claude_gemini_mcp.orchestrator import Orchestrator
from claude_gemini_mcp.server import build_server


@asynccontextmanager
async def connect(orch: Orchestrator):
    async with create_connected_server_and_client_session(build_server(orch)._mcp_server) as client:
        yield client
