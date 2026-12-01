"""End-to-end over the real stdio transport (subprocess server), as Claude Code runs it."""
import os
import sys

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def test_create_task_over_stdio_does_not_hang(git_repo, tmp_path):
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "claude_gemini_mcp"],
        env={**os.environ, "CGM_DATA_DIR": str(tmp_path / "data")},
    )

    async def main():
        with anyio.fail_after(60):
            async with stdio_client(params) as (r, w):
                async with ClientSession(r, w) as s:
                    await s.initialize()
                    res = await s.call_tool("create_task", {
                        "repo_path": str(git_repo), "title": "t", "spec": "s",
                        "acceptance_criteria": [{"id": "AC-1", "description": "d", "type": "command", "command": "true"}],
                        "seed_files": {"tests/acc.py": "x"}})
                    return "".join(c.text for c in res.content)

    out = anyio.run(main)
    assert out.startswith("T-0001"), out
