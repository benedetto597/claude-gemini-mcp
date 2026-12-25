"""Extra unit/integration tests for retry_task edge cases."""
from __future__ import annotations

import json
import sqlite3

from pathlib import Path

import anyio
import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from pydantic import ValidationError

from claude_gemini_mcp.models import AcceptanceCriterion, Task, TaskStatus
from claude_gemini_mcp.orchestrator import Orchestrator, ToolError
from claude_gemini_mcp.server import build_server
from claude_gemini_mcp.store import TaskStore
from conftest import git


def test_created_state_suggests_run_task(fake_agy, git_repo):
    settings, _, _ = fake_agy
    o = Orchestrator(settings, TaskStore(settings.db_path))
    try:
        tid = o.create_task(
            str(git_repo), "t", "s",
            [{"id": "AC-1", "description": "d", "type": "review"}],
        ).split()[0]
        with pytest.raises(ToolError, match="run_task"):
            o.retry_task(tid)
    finally:
        o.shutdown()


def test_legacy_task_without_iteration_offset_loads_with_zero(tmp_path):
    store = TaskStore(tmp_path / "state.db")
    t = Task(
        id="T-0001", repo_path="r", base_branch="main", base_commit="abc",
        branch="gemini/T-0001", worktree_path="w", title="legacy", spec="s",
        acceptance_criteria=[AcceptanceCriterion(id="AC-1", description="d", type="review")],
    )
    raw = json.loads(t.model_dump_json())
    raw.pop("iteration_offset", None)
    with sqlite3.connect(store.db_path) as c:
        c.execute(
            "INSERT INTO tasks(id, repo_path, status, data, updated_at) VALUES (?,?,?,?,?)",
            (t.id, t.repo_path, t.status.value, json.dumps(raw), t.updated_at),
        )
    loaded = store.get("T-0001")
    assert loaded.iteration_offset == 0


def test_iteration_offset_rejects_negative():
    with pytest.raises(ValidationError):
        Task(
            id="T-0001", repo_path="r", base_branch="main", base_commit="abc",
            branch="gemini/T-0001", worktree_path="w", title="t", spec="s",
            acceptance_criteria=[AcceptanceCriterion(id="AC-1", description="d", type="review")],
            iteration_offset=-1,
        )


@pytest.mark.parametrize("final_status", [TaskStatus.MERGED, TaskStatus.KEPT, TaskStatus.DISCARDED])
def test_claim_never_updates_closed_task(tmp_path, final_status):
    store = TaskStore(tmp_path / "state.db")
    t = Task(
        id="T-0001", repo_path="r", base_branch="main", base_commit="abc",
        branch="gemini/T-0001", worktree_path="w", title="t", spec="s",
        acceptance_criteria=[AcceptanceCriterion(id="AC-1", description="d", type="review")],
        status=final_status, owner_pid=None,
    )
    store.save(t)
    saved = store.get("T-0001")
    expected = (saved.status, saved.owner_pid, saved.updated_at)
    saved.status = TaskStatus.RUNNING
    saved.owner_pid = 12345
    assert store.claim(saved, *expected) is False
    assert store.get("T-0001").status == final_status


def test_claim_matches_null_pid_atomically(tmp_path):
    store = TaskStore(tmp_path / "state.db")
    t = Task(
        id="T-0001", repo_path="r", base_branch="main", base_commit="abc",
        branch="gemini/T-0001", worktree_path="w", title="t", spec="s",
        acceptance_criteria=[AcceptanceCriterion(id="AC-1", description="d", type="review")],
        status=TaskStatus.INTERRUPTED, owner_pid=None,
    )
    store.save(t)
    c1, c2 = store.get("T-0001"), store.get("T-0001")
    exp1 = (c1.status, c1.owner_pid, c1.updated_at)
    exp2 = (c2.status, c2.owner_pid, c2.updated_at)
    c1.status, c1.owner_pid = TaskStatus.RUNNING, 1001
    c2.status, c2.owner_pid = TaskStatus.RUNNING, 1002
    assert store.claim(c1, *exp1) is True
    assert store.claim(c2, *exp2) is False
    assert store.get("T-0001").owner_pid == 1001


def test_retry_sets_outer_round_to_1_when_zero(fake_agy, git_repo):
    settings, set_calls, _ = fake_agy
    set_calls([{"writes": {"ok.txt": "1"}}])
    o = Orchestrator(settings, TaskStore(settings.db_path))
    try:
        tid = o.create_task(
            str(git_repo), "t", "s",
            [{"id": "AC-1", "description": "d", "type": "review"}],
        ).split()[0]
        t = o.store.get(tid)
        t.status = TaskStatus.INTERRUPTED
        t.outer_round = 0
        o.store.save(t)
        o.retry_task(tid, wait_seconds=300)
        after = o.store.get(tid)
        assert after.outer_round == 1
        assert after.status == TaskStatus.CHECKS_PASSED
    finally:
        o.shutdown()


def test_mcp_retry_task_roundtrip(fake_agy, git_repo):
    settings, set_calls, _ = fake_agy
    set_calls([{"exit_code": 1}, {"writes": {"out.txt": "ok"}}])
    orch = Orchestrator(settings, TaskStore(settings.db_path))
    server = build_server(orch)

    async def run():
        async with create_connected_server_and_client_session(server._mcp_server) as client:
            created = await client.call_tool("create_task", {
                "repo_path": str(git_repo), "title": "t", "spec": "s",
                "acceptance_criteria": [{"id": "AC-1", "description": "d", "type": "command", "command": "test -f out.txt"}],
            })
            tid = "".join(c.text for c in created.content if getattr(c, "type", "") == "text").split()[0]
            first = await client.call_tool("run_task", {"task_id": tid, "wait_seconds": 300})
            first_txt = "".join(c.text for c in first.content if getattr(c, "type", "") == "text")
            resumed = await client.call_tool("retry_task", {
                "task_id": tid,
                "extra_instructions": "crea out.txt",
                "reset_budget": False,
                "wait_seconds": 300,
            })
            resumed_txt = "".join(c.text for c in resumed.content if getattr(c, "type", "") == "text")
            return first_txt, resumed_txt

    try:
        first_txt, resumed_txt = anyio.run(run)
        assert "agent_error" in first_txt
        assert "checks_passed" in resumed_txt
    finally:
        orch.shutdown()


def _setup_conflict_with_base_protected_change(
    o: Orchestrator,
    set_calls,
    git_repo: Path,
    *,
    base_test_content: str | None = "BASE_UPDATED\n",
    second_call: dict,
    third_call: dict | None = None,
) -> str:
    calls = [
        {"writes": {"src/app.py": "def add(a, b):\n    return a + b  # task_change\n"}},
        second_call,
    ]
    if third_call is not None:
        calls.append(third_call)
    set_calls(calls)
    tid = o.create_task(
        str(git_repo),
        "t",
        "s",
        [{
            "id": "AC-1",
            "description": "resolved",
            "type": "command",
            "command": "! grep -q '<<<<<<<' src/app.py && grep -q task_change src/app.py",
        }],
        protected_paths=["tests"],
    ).split()[0]
    o.run_task(tid, wait_seconds=300)
    assert o.store.get(tid).status == TaskStatus.CHECKS_PASSED
    o.submit_review(tid, "approve")

    (git_repo / "src" / "app.py").write_text(
        "def add(a, b):\n    return a + b  # base_change\n", encoding="utf-8"
    )
    test_file = git_repo / "tests" / "test_app.py"
    if base_test_content is None:
        test_file.unlink()
    else:
        test_file.write_text(base_test_content, encoding="utf-8")
    git(git_repo, "add", "-A")
    git(git_repo, "commit", "-q", "-m", "base update")

    out = o.finish_task(tid, "merge", auto_resolve_conflicts=False)
    assert "conflict" in out
    assert o.store.get(tid).status == TaskStatus.CONFLICT
    return tid


@pytest.mark.parametrize("exit_code", [0, 1])
def test_merge_conflict_preserves_base_protected_file(fake_agy, git_repo, exit_code):
    settings, set_calls, _ = fake_agy
    resolved_app = "def add(a, b):\n    return a + b  # task_change + base_change\n"
    second_call = (
        {"writes": {"src/app.py": resolved_app}, "exit_code": 0}
        if exit_code == 0
        else {"writes": {"src/app.py": "def add(a, b):\n    return a + b  # partial\n"}, "exit_code": 1}
    )
    third_call = {"writes": {"src/app.py": resolved_app}, "exit_code": 0} if exit_code == 1 else None

    o = Orchestrator(settings, TaskStore(settings.db_path))
    try:
        tid = _setup_conflict_with_base_protected_change(
            o, set_calls, git_repo, second_call=second_call, third_call=third_call,
        )
        o.submit_review(tid, "revise", wait_seconds=300)
        t = o.store.get(tid)
        wt = Path(t.worktree_path)
        assert (wt / "tests" / "test_app.py").read_text(encoding="utf-8") == "BASE_UPDATED\n"
        assert t.history[-1].protected_violations == []

        if exit_code == 1:
            assert t.status == TaskStatus.AGENT_ERROR
            o.retry_task(tid, wait_seconds=300)
            t = o.store.get(tid)
            assert t.status == TaskStatus.CHECKS_PASSED
            assert (wt / "tests" / "test_app.py").read_text(encoding="utf-8") == "BASE_UPDATED\n"
            assert t.history[-1].protected_violations == []
        else:
            assert t.status == TaskStatus.CHECKS_PASSED

        o.submit_review(tid, "approve")
        assert "merged" in o.finish_task(tid, "merge")
        assert (git_repo / "tests" / "test_app.py").read_text(encoding="utf-8") == "BASE_UPDATED\n"
    finally:
        o.shutdown()


@pytest.mark.parametrize("exit_code", [0, 1])
def test_merge_conflict_reverts_tampered_protected_file_to_base(fake_agy, git_repo, exit_code):
    settings, set_calls, _ = fake_agy
    resolved_app = "def add(a, b):\n    return a + b  # task_change + base_change\n"
    second_call = {
        "writes": {
            "src/app.py": resolved_app if exit_code == 0 else "def add(a, b):\n    return a + b  # partial\n",
            "tests/test_app.py": "HACKED\n",
        },
        "exit_code": exit_code,
    }
    third_call = {"writes": {"src/app.py": resolved_app}, "exit_code": 0} if exit_code == 1 else None

    o = Orchestrator(settings, TaskStore(settings.db_path))
    try:
        tid = _setup_conflict_with_base_protected_change(
            o, set_calls, git_repo, second_call=second_call, third_call=third_call,
        )
        o.submit_review(tid, "revise", wait_seconds=300)
        t = o.store.get(tid)
        wt = Path(t.worktree_path)
        assert (wt / "tests" / "test_app.py").read_text(encoding="utf-8") == "BASE_UPDATED\n"
        assert t.history[-1].protected_violations == ["tests/test_app.py"]

        if exit_code == 1:
            assert t.status == TaskStatus.AGENT_ERROR
            o.retry_task(tid, wait_seconds=300)
            t = o.store.get(tid)
            assert t.status == TaskStatus.CHECKS_PASSED
            assert (wt / "tests" / "test_app.py").read_text(encoding="utf-8") == "BASE_UPDATED\n"
            assert t.history[-1].protected_violations == []
        else:
            assert t.status == TaskStatus.CHECKS_PASSED

        o.submit_review(tid, "approve")
        assert "merged" in o.finish_task(tid, "merge")
        assert (git_repo / "tests" / "test_app.py").read_text(encoding="utf-8") == "BASE_UPDATED\n"
    finally:
        o.shutdown()


@pytest.mark.parametrize("tamper", [False, True])
def test_merge_conflict_base_deletes_protected_file(fake_agy, git_repo, tamper):
    settings, set_calls, _ = fake_agy
    resolved_app = "def add(a, b):\n    return a + b  # task_change + base_change\n"
    writes = {"src/app.py": resolved_app}
    if tamper:
        writes["tests/test_app.py"] = "RECREATED\n"
    o = Orchestrator(settings, TaskStore(settings.db_path))
    try:
        tid = _setup_conflict_with_base_protected_change(
            o, set_calls, git_repo, base_test_content=None, second_call={"writes": writes},
        )
        o.submit_review(tid, "revise", wait_seconds=300)
        t = o.store.get(tid)
        wt = Path(t.worktree_path)
        assert not (wt / "tests" / "test_app.py").exists()
        assert t.history[-1].protected_violations == (["tests/test_app.py"] if tamper else [])
    finally:
        o.shutdown()


def test_merge_conflict_reverts_untouched_protected_file_to_before(fake_agy, git_repo):
    settings, set_calls, _ = fake_agy
    resolved_app = "def add(a, b):\n    return a + b  # task_change + base_change\n"
    o = Orchestrator(settings, TaskStore(settings.db_path))
    try:
        tid = _setup_conflict_with_base_protected_change(
            o, set_calls, git_repo,
            second_call={"writes": {"src/app.py": resolved_app, "tests/extra_hack.py": "x = 1\n"}},
        )
        o.submit_review(tid, "revise", wait_seconds=300)
        t = o.store.get(tid)
        wt = Path(t.worktree_path)
        assert (wt / "tests" / "test_app.py").read_text(encoding="utf-8") == "BASE_UPDATED\n"
        assert not (wt / "tests" / "extra_hack.py").exists()
        assert t.history[-1].protected_violations == ["tests/extra_hack.py"]
    finally:
        o.shutdown()


def test_merge_conflict_both_branches_changed_protected_file_not_reverted(fake_agy, git_repo):
    settings, set_calls, _ = fake_agy
    (git_repo / "tests" / "shared.py").write_text("L1\nL2\nL3\nL4\nL5\n", encoding="utf-8")
    git(git_repo, "add", "-A")
    git(git_repo, "commit", "-q", "-m", "add shared")

    resolved_app = "def add(a, b):\n    return a + b  # task_change + base_change\n"
    set_calls([
        {"writes": {"src/app.py": "def add(a, b):\n    return a + b  # task_change\n"}},
        {"writes": {"src/app.py": resolved_app}},
    ])
    o = Orchestrator(settings, TaskStore(settings.db_path))
    try:
        tid = o.create_task(
            str(git_repo),
            "t",
            "s",
            [{
                "id": "AC-1",
                "description": "resolved",
                "type": "command",
                "command": "! grep -q '<<<<<<<' src/app.py && grep -q task_change src/app.py",
            }],
            protected_paths=["tests"],
            seed_files={"tests/shared.py": "L1_TASK\nL2\nL3\nL4\nL5\n"},
        ).split()[0]
        o.run_task(tid, wait_seconds=300)
        assert o.store.get(tid).status == TaskStatus.CHECKS_PASSED
        o.submit_review(tid, "approve")

        (git_repo / "src" / "app.py").write_text(
            "def add(a, b):\n    return a + b  # base_change\n", encoding="utf-8"
        )
        (git_repo / "tests" / "shared.py").write_text("L1\nL2\nL3\nL4\nL5_BASE\n", encoding="utf-8")
        git(git_repo, "add", "-A")
        git(git_repo, "commit", "-q", "-m", "base changes shared and app")

        assert "conflict" in o.finish_task(tid, "merge", auto_resolve_conflicts=False)
        o.submit_review(tid, "revise", wait_seconds=300)
        t = o.store.get(tid)
        wt = Path(t.worktree_path)
        assert t.status == TaskStatus.CHECKS_PASSED
        assert t.history[-1].protected_violations == []
        assert (wt / "tests" / "shared.py").read_text(encoding="utf-8") == "L1_TASK\nL2\nL3\nL4\nL5_BASE\n"
    finally:
        o.shutdown()
