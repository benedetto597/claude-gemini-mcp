import anyio
from mcp.shared.memory import create_connected_server_and_client_session

from claude_gemini_mcp.orchestrator import Orchestrator
from claude_gemini_mcp.server import build_server
from claude_gemini_mcp.store import TaskStore

EXPECTED = {
    "create_task", "run_task", "retry_task", "wait_task",
    "get_diff", "get_log", "submit_review", "finish_task",
    "list_artifacts", "list_tasks", "wait_any", "wait_all",
}


def _text(result) -> str:
    return "".join(c.text for c in result.content if getattr(c, "type", "") == "text")


def _with_client(settings, fn):
    orch = Orchestrator(settings, TaskStore(settings.db_path))
    server = build_server(orch)

    async def main():
        async with create_connected_server_and_client_session(server._mcp_server) as client:
            return await fn(client)

    try:
        return anyio.run(main)
    finally:
        orch.shutdown()


def test_server_lists_tools(settings):
    async def fn(client):
        return {t.name for t in (await client.list_tools()).tools}
    assert _with_client(settings, fn) == EXPECTED


def test_list_tasks_tool_roundtrip(settings):
    async def fn(client):
        return _text(await client.call_tool("list_tasks", {}))
    assert _with_client(settings, fn) == "(sin tareas)"


def test_tool_error_returned_as_error(settings, tmp_path):
    async def fn(client):
        return await client.call_tool("create_task", {
            "repo_path": str(tmp_path), "title": "t", "spec": "s",
            "acceptance_criteria": [{"id": "AC-1", "description": "d", "type": "review"}]})
    res = _with_client(settings, fn)
    assert res.isError and "no es un repo git" in _text(res)


def test_full_flow_through_tools(fake_agy, git_repo):
    settings, set_calls, _ = fake_agy
    set_calls([{"writes": {"out.txt": "ok"}}])

    async def fn(client):
        created = _text(await client.call_tool("create_task", {
            "repo_path": str(git_repo), "title": "t", "spec": "s",
            "acceptance_criteria": [{"id": "AC-1", "description": "d", "type": "command", "command": "test -f out.txt"}]}))
        tid = created.split()[0]
        report = _text(await client.call_tool("run_task", {"task_id": tid, "wait_seconds": 60}))
        approve = _text(await client.call_tool("submit_review", {"task_id": tid, "verdict": "approve"}))
        merged = _text(await client.call_tool("finish_task", {"task_id": tid, "action": "merge"}))
        return report, approve, merged

    report, approve, merged = _with_client(settings, fn)
    assert "checks_passed" in report and "approved" in approve and "merged" in merged
    assert (git_repo / "out.txt").exists()
