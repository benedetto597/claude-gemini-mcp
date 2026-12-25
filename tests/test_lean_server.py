"""The server speaks MCP over stdio with the standard library only and loads its backend on first use."""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from claude_gemini_mcp.proc import pid_alive
from conftest import FAKE_AGY

HEAVY = ("mcp", "pydantic", "pydantic_core", "anyio", "asyncio", "httpx", "starlette", "jsonschema", "sqlite3",
         "claude_gemini_mcp.orchestrator", "claude_gemini_mcp.models", "claude_gemini_mcp.api")
REFERENCE = json.loads((Path(__file__).parent / "data" / "reference_manifest.json").read_text(encoding="utf-8"))
BLOCK_SDK = (
    "import sys\n"
    "class Block:\n"
    "    def find_spec(self, name, path=None, target=None):\n"
    "        if name.split('.')[0] in ('mcp', 'anyio', 'httpx', 'starlette', 'jsonschema'):\n"
    "            raise ImportError('blocked: ' + name)\n"
    "sys.meta_path.insert(0, Block())\n"
    "from claude_gemini_mcp.server import main\n"
    "main()\n"
)


class RawClient:
    """Newline-delimited JSON-RPC over a real server process, without the SDK."""

    def __init__(self, data_dir: Path, args: list[str], env: dict[str, str] | None = None):
        full_env = {**os.environ, "CGM_DATA_DIR": str(data_dir), **(env or {})}
        full_env.pop("CGM_CONFIG", None)
        self.proc = subprocess.Popen([sys.executable, *args], env=full_env, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.lines: queue.Queue = queue.Queue()
        self.pending: dict = {}
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in self.proc.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def raw(self, data: bytes) -> None:
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def send(self, method: str, params: dict | None = None, id=None) -> None:
        msg: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if id is not None:
            msg["id"] = id
        self.raw(json.dumps(msg).encode() + b"\n")

    def recv(self, timeout: float = 60) -> dict:
        line = self.lines.get(timeout=timeout)
        assert line is not None, "server closed stdout"
        return json.loads(line)  # every stdout line must be one JSON message

    def result_of(self, id, timeout: float = 60) -> dict:
        deadline = time.monotonic() + timeout
        while id not in self.pending:
            msg = self.recv(max(0.1, deadline - time.monotonic()))
            self.pending[msg.get("id")] = msg
        return self.pending.pop(id)

    def request(self, method: str, params: dict | None = None, id=1, timeout: float = 60) -> dict:
        self.send(method, params, id)
        return self.result_of(id, timeout)

    def handshake(self, version: str = "2025-06-18") -> dict:
        res = self.request("initialize", {"protocolVersion": version, "capabilities": {},
                                          "clientInfo": {"name": "t", "version": "0"}}, id=0)
        self.send("notifications/initialized")
        return res["result"]

    def tool(self, name: str, args: dict, id=1, timeout: float = 60) -> dict:
        return self.request("tools/call", {"name": name, "arguments": args}, id, timeout)["result"]

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.stdin.close()
            try:
                self.proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()


@pytest.fixture
def client(tmp_path):
    clients = []

    def start(args=("-m", "claude_gemini_mcp"), env=None) -> RawClient:
        c = RawClient(tmp_path / "data", list(args), env)
        clients.append(c)
        return c

    yield start
    for c in clients:
        c.close()


def test_importing_the_server_loads_only_the_standard_library():
    code = (f"import sys, claude_gemini_mcp.server; "
            f"print([m for m in {HEAVY!r} if m in sys.modules])")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "[]"


def test_listing_does_not_touch_the_backend(client, tmp_path):
    c = client()
    info = c.handshake()
    assert info["serverInfo"]["name"] == "gemini-worker"
    assert info["instructions"] == REFERENCE["instructions"]
    assert set(info["capabilities"]) == {"tools", "resources"}
    c.request("tools/list", id=1)
    c.request("resources/list", id=2)
    c.request("resources/templates/list", id=3)
    assert c.request("ping", id=4)["result"] == {}
    assert not (tmp_path / "data").exists(), "the backend must load on the first tool call, not at startup"


def test_manifest_matches_the_published_contract(client):
    c = client()
    c.handshake()

    def by_name(items):
        return {i["name"]: i for i in items}

    tools = by_name(c.request("tools/list", id=1)["result"]["tools"])
    assert list(tools) == [t["name"] for t in REFERENCE["tools"]]
    for ref in REFERENCE["tools"]:
        assert tools[ref["name"]] == ref, ref["name"]
    assert by_name(c.request("resources/list", id=2)["result"]["resources"]) == by_name(REFERENCE["resources"])
    templates = c.request("resources/templates/list", id=3)["result"]["resourceTemplates"]
    assert by_name(templates) == by_name(REFERENCE["resourceTemplates"])


def test_packaged_manifest_is_up_to_date():
    import claude_gemini_mcp
    from claude_gemini_mcp import api

    path = Path(claude_gemini_mcp.__file__).parent / "manifest.json"
    assert json.loads(path.read_text(encoding="utf-8")) == api.build_manifest(), \
        "regenerate it with: python -m claude_gemini_mcp.api"


def test_tool_call_works_without_the_sdk_installed(client):
    c = client(["-c", BLOCK_SDK])
    c.handshake()
    assert c.tool("list_tasks", {}) == {"content": [{"type": "text", "text": "(sin tareas)"}], "isError": False}


@pytest.mark.parametrize("asked, answered", [
    ("2024-11-05", "2024-11-05"), ("2025-03-26", "2025-03-26"), ("2025-06-18", "2025-06-18"),
    ("2025-11-25", "2025-11-25"), ("1999-01-01", "2025-11-25"),
])
def test_protocol_version_negotiation(client, asked, answered):
    assert client().handshake(asked)["protocolVersion"] == answered


def test_protocol_errors_do_not_stop_the_server(client):
    c = client()
    c.handshake()
    c.raw(b"{not json\n")
    err = c.recv()
    assert err["error"]["code"] == -32700 and err["id"] is None
    c.raw(b"\n")  # blank lines are ignored
    c.raw(b"[1, 2]\n")
    assert c.recv()["error"]["code"] == -32600
    assert c.request("no/such/method", id="abc")["error"]["code"] == -32601
    c.send("notifications/whatever")  # unknown notifications get no answer
    c.raw(b'{"jsonrpc":"2.0","id":77,"result":{}}\n')  # neither do responses
    assert c.request("tools/call", {"arguments": {}}, id=8)["error"]["code"] == -32602
    assert c.request("tools/call", {"name": "list_tasks", "arguments": [1]}, id=9)["error"]["code"] == -32602
    assert c.request("resources/read", {}, id=10)["error"]["code"] == -32602
    assert c.request("ping", id=11)["result"] == {}
    assert c.lines.empty() and not c.pending


def test_tool_errors_are_results_with_is_error(client, tmp_path):
    c = client()
    c.handshake()
    unknown = c.tool("nope", {}, id=1)
    assert unknown["isError"] and "nope" in unknown["content"][0]["text"]
    missing = c.tool("run_task", {}, id=2)
    assert missing["isError"] and "task_id" in missing["content"][0]["text"]
    bad = c.tool("finish_task", {"task_id": "T-1", "action": "explode"}, id=3)
    assert bad["isError"] and "action" in bad["content"][0]["text"]
    user = c.tool("create_task", {"repo_path": str(tmp_path), "title": "t", "spec": "ñ → ✓", "acceptance_criteria": [
        {"id": "AC-1", "description": "d", "type": "review"}]}, id=4)
    assert user["isError"] and "no es un repo git" in user["content"][0]["text"]
    read = c.request("resources/read", {"uri": "cgm://tasks/T-9999/log"}, id=5)
    assert "T-9999" in read["error"]["message"]
    assert "error" in c.request("resources/read", {"uri": "cgm://nope"}, id=6)
    ok = c.request("resources/read", {"uri": "cgm://config"}, id=7)["result"]["contents"][0]
    assert ok["uri"] == "cgm://config" and ok["mimeType"] == "application/toml" and ok["text"].startswith("#")


def test_bad_config_is_reported_by_the_tool_and_fixing_it_recovers(client, tmp_path):
    cfg = tmp_path / "data" / "config.toml"
    cfg.parent.mkdir()
    cfg.write_text("no_such_key = 1\n", encoding="utf-8")
    c = client()
    c.handshake()
    res = c.tool("list_tasks", {}, id=1)
    assert res["isError"] and "no_such_key" in res["content"][0]["text"]
    cfg.write_text("", encoding="utf-8")
    assert c.tool("list_tasks", {}, id=2)["isError"] is False


def test_lists_sent_as_json_strings_are_accepted(client, git_repo):
    """Claude sometimes sends arrays/objects as JSON text; plain strings must stay untouched."""
    c = client()
    c.handshake()
    res = c.tool("create_task", {
        "repo_path": str(git_repo), "title": "123", "spec": "[1, 2]",
        "acceptance_criteria": json.dumps([{"id": "AC-1", "description": "d", "type": "review"}]),
        "protected_paths": '["src"]', "unknown_extra": 1})
    assert not res["isError"], res
    assert "123" in c.tool("list_tasks", {"repo_path": str(git_repo)}, id=2)["content"][0]["text"]


def _fake_agy_config(tmp_path: Path, calls: list[dict]) -> dict[str, str]:
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    (data / "config.toml").write_text(
        f"agy_path = {json.dumps(sys.executable)}\nagy_args = [{json.dumps(str(FAKE_AGY))}, \"{{prompt_file}}\"]\n",
        encoding="utf-8")
    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps({"calls": calls}), encoding="utf-8")
    return {"FAKE_AGY_SCENARIO": str(scenario)}


def _running_task(c: RawClient, git_repo: Path, tmp_path: Path) -> tuple[str, int]:
    created = c.tool("create_task", {
        "repo_path": str(git_repo), "title": "slow", "spec": "s",
        "acceptance_criteria": [{"id": "AC-1", "description": "d", "type": "review"}]}, id=100)
    tid = created["content"][0]["text"].split()[0]
    assert "running" in c.tool("run_task", {"task_id": tid, "wait_seconds": 0}, id=101)["content"][0]["text"]
    run_file = tmp_path / "scenario.run1.json"
    deadline = time.monotonic() + 60
    while not (run_file.exists() and run_file.read_text(encoding="utf-8")):
        assert time.monotonic() < deadline, "fake agy did not start"
        time.sleep(0.05)
    return tid, json.loads(run_file.read_text(encoding="utf-8"))["pid"]


def test_requests_run_concurrently_and_cancelled_ones_stay_silent(client, git_repo, tmp_path):
    c = client(env=_fake_agy_config(tmp_path, [{"sleep_s": 8}]))
    c.handshake()
    tid, _ = _running_task(c, git_repo, tmp_path)
    c.send("tools/call", {"name": "wait_task", "arguments": {"task_id": tid, "wait_seconds": 300}}, id=1)
    c.send("tools/call", {"name": "wait_task", "arguments": {"task_id": tid, "wait_seconds": 300}}, id=2)
    c.send("notifications/cancelled", {"requestId": 1, "reason": "test"})
    assert c.request("ping", id=3, timeout=10)["result"] == {}
    assert tid in c.tool("list_tasks", {}, id=4, timeout=10)["content"][0]["text"]
    assert 2 not in c.pending, "wait_task must still be blocking"
    assert "checks_passed" in c.result_of(2, timeout=60)["result"]["content"][0]["text"]
    assert c.request("ping", id=5)["result"] == {}
    assert 1 not in c.pending


def test_closing_stdin_stops_running_work_and_exits(client, git_repo, tmp_path):
    c = client(env=_fake_agy_config(tmp_path, [{"sleep_s": 120}]))
    c.handshake()
    tid, agy_pid = _running_task(c, git_repo, tmp_path)
    c.send("tools/call", {"name": "wait_task", "arguments": {"task_id": tid, "wait_seconds": 500}}, id=1)
    c.proc.stdin.close()
    c.proc.wait(timeout=40)
    deadline = time.monotonic() + 10
    while pid_alive(agy_pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not pid_alive(agy_pid)

    second = client()
    second.handshake()
    assert "interrupted" in second.tool("list_tasks", {})["content"][0]["text"]


def test_stray_prints_do_not_corrupt_the_protocol(client):
    code = ("import claude_gemini_mcp.server as s\n"
            "orig = s.Backend.call_tool\n"
            "def noisy(self, *a, **k):\n"
            "    print('noise on stdout')\n"
            "    return orig(self, *a, **k)\n"
            "s.Backend.call_tool = noisy\n"
            "s.main()\n")
    c = client(["-c", code])
    c.handshake()
    assert c.tool("list_tasks", {})["content"][0]["text"] == "(sin tareas)"
