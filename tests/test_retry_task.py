import dataclasses
import os
import subprocess
import sys
from pathlib import Path

import pytest

from claude_gemini_mcp.loop import resolve_model
from claude_gemini_mcp.models import IterationRecord, Task, TaskStatus
from claude_gemini_mcp.orchestrator import Orchestrator, ToolError
from claude_gemini_mcp.store import TaskStore
from conftest import git

AGENT_FAIL = {"exit_code": 1}


@pytest.fixture
def orch(fake_agy):
    settings, set_calls, prompt = fake_agy
    o = Orchestrator(settings, TaskStore(settings.db_path))
    yield o, set_calls, prompt
    o.shutdown()


def create(o, repo, command="true", review=False, **kw):
    acs = [{"id": "AC-1", "description": "d", "type": "command", "command": command}]
    if review:
        acs.append({"id": "AC-2", "description": "r", "type": "review"})
    return o.create_task(str(repo), "Título", "Especificación", acs, **kw).split()[0]


def calls_made(settings):
    counter = settings.data_dir.parent / "scenario.count"
    return int(counter.read_text()) if counter.exists() else 0


@pytest.mark.slow
def test_timeout_then_retry_keeps_previous_work(orch, git_repo):
    o, set_calls, prompt = orch
    o.settings = dataclasses.replace(o.settings, agy_timeout_s=6)
    set_calls([
        {"writes": {"one.txt": "1"}},
        {"writes": {"two.txt": "2"}, "sleep_after_s": 60},
        {"writes": {"three.txt": "3"}},
    ])
    tid = create(o, git_repo, "test -f one.txt && test -f two.txt && test -f three.txt", review=True)
    out = o.run_task(tid, wait_seconds=90)
    t = o.store.get(tid)
    assert t.status == TaskStatus.AGENT_ERROR, out
    assert "timeout" in t.last_error
    wt, branch = Path(t.worktree_path), t.branch
    old_head = git(wt, "rev-parse", "HEAD")
    old_commits = git(wt, "rev-list", f"{t.base_commit}..HEAD").splitlines()
    assert len(old_commits) == 2
    old_log = (o.settings.runs_dir / tid / "r1-i1.log").read_bytes()

    o.settings = dataclasses.replace(o.settings, agy_timeout_s=30)
    out = o.retry_task(tid, extra_instructions="  Termina three.txt  ", wait_seconds=300)
    t = o.store.get(tid)
    assert t.status == TaskStatus.CHECKS_PASSED, out
    assert "checks_passed" in out
    assert (Path(t.worktree_path), t.branch) == (wt, branch)
    assert git(wt, "rev-parse", "--abbrev-ref", "HEAD") == branch
    git(wt, "merge-base", "--is-ancestor", old_head, "HEAD")
    assert set(old_commits) <= set(git(wt, "rev-list", "HEAD").splitlines())
    assert [(h.round, h.iteration) for h in t.history] == [(1, 1), (1, 2), (1, 3)]
    assert (o.settings.runs_dir / tid / "r1-i1.log").read_bytes() == old_log
    assert "Termina three.txt" in prompt(3)
    assert "Termina three.txt" in (wt / ".cgm" / "prompt.md").read_text(encoding="utf-8")
    assert "Termina three.txt" not in prompt(2)
    assert len(git(git_repo, "worktree", "list").splitlines()) == 2
    o.submit_review(tid, "approve", {"AC-2": "pass"})
    assert "merged" in o.finish_task(tid, "merge")
    for name in ("one.txt", "two.txt", "three.txt"):
        assert (git_repo / name).exists()


def test_retry_without_budget_requires_reset(orch, git_repo):
    o, set_calls, _ = orch
    set_calls([{"writes": {"a.txt": "1"}}, {"writes": {"ok.txt": "1"}}])
    tid = create(o, git_repo, "test -f ok.txt", max_inner_iterations=1)
    o.run_task(tid, wait_seconds=300)
    before = o.store.get(tid)
    assert before.status == TaskStatus.CHECKS_FAILED
    with pytest.raises(ToolError, match="reset_budget=True"):
        o.retry_task(tid, extra_instructions="no se guarda")
    assert o.store.get(tid) == before
    out = o.retry_task(tid, reset_budget=True, wait_seconds=300)
    t = o.store.get(tid)
    assert t.status == TaskStatus.CHECKS_PASSED, out
    assert t.outer_round == 1
    assert [h.iteration for h in t.history] == [1, 2]
    assert (Path(t.worktree_path) / "a.txt").exists()


def test_reset_budget_grants_full_budget_and_revise_clears_it(orch, git_repo):
    o, set_calls, _ = orch
    set_calls([AGENT_FAIL, {"writes": {"x.txt": "1"}}])
    tid = create(o, git_repo, "test -f never.txt", max_inner_iterations=2)
    o.run_task(tid, wait_seconds=300)
    o.retry_task(tid, reset_budget=True, wait_seconds=300)
    t = o.store.get(tid)
    assert t.status == TaskStatus.CHECKS_FAILED
    assert [h.iteration for h in t.history] == [1, 2, 3]
    assert t.iteration_offset == 1
    o.submit_review(tid, "revise", feedback=[{"comment": "c"}], wait_seconds=300)
    t = o.store.get(tid)
    assert t.iteration_offset == 0
    assert [h.iteration for h in t.history if h.round == 2] == [1, 2]


def test_retry_after_agent_error_does_not_spend_a_round(orch, git_repo):
    o, set_calls, _ = orch
    set_calls([AGENT_FAIL, AGENT_FAIL, {}])
    tid = create(o, git_repo, max_outer_rounds=1)
    o.run_task(tid, wait_seconds=300)
    for expected in (TaskStatus.AGENT_ERROR, TaskStatus.CHECKS_PASSED):
        assert o.store.get(tid).status == TaskStatus.AGENT_ERROR
        o.retry_task(tid, wait_seconds=300)
        t = o.store.get(tid)
        assert (t.status, t.outer_round) == (expected, 1)
    assert [(h.round, h.iteration) for h in t.history] == [(1, 1), (1, 2), (1, 3)]


def test_retry_appends_to_feedback_and_note_once(orch, git_repo):
    o, set_calls, prompt = orch
    set_calls([{"writes": {"a.txt": "1"}}, AGENT_FAIL, AGENT_FAIL, {"writes": {"b.txt": "1"}}])
    tid = create(o, git_repo, review=True, max_inner_iterations=4)
    o.run_task(tid, wait_seconds=300)
    o.submit_review(tid, "revise", feedback=[{"ac_id": "AC-2", "comment": "feedback original"}], wait_seconds=300)
    o.retry_task(tid, extra_instructions="pista uno", wait_seconds=300)
    o.retry_task(tid, extra_instructions="   ", wait_seconds=300)
    t = o.store.get(tid)
    assert t.status == TaskStatus.CHECKS_PASSED
    assert "feedback original" in prompt(4) and "pista uno" in prompt(4)
    assert len(t.feedback) == 3  # original + resume note + one hint
    assert t.outer_round == 2


def test_retry_resets_review_acs(orch, git_repo):
    o, set_calls, _ = orch
    set_calls([AGENT_FAIL, {}])
    tid = create(o, git_repo, review=True)
    o.run_task(tid, wait_seconds=300)
    t = o.store.get(tid)
    t.ac("AC-2").status = "pass"
    o.store.save(t)
    o.retry_task(tid, wait_seconds=300)
    assert o.store.get(tid).ac("AC-2").status == "pending"


@pytest.mark.parametrize("status", [TaskStatus.INTERRUPTED, TaskStatus.AGENT_ERROR, TaskStatus.RUNNING])
def test_retry_allowed_when_owner_is_dead(orch, git_repo, status):
    o, _, _ = orch
    tid = create(o, git_repo)
    t = o.store.get(tid)
    t.status, t.outer_round, t.owner_pid = status, 1, 999_999_9
    o.store.save(t)
    o.retry_task(tid, wait_seconds=300)
    assert o.store.get(tid).status == TaskStatus.CHECKS_PASSED


def test_retry_blocked_by_live_pid_of_other_session(orch, git_repo):
    o, _, _ = orch
    tid = create(o, git_repo)
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        t = o.store.get(tid)
        t.status, t.outer_round, t.owner_pid = TaskStatus.RUNNING, 1, other.pid
        o.store.save(t)
        before = o.store.get(tid)
        with pytest.raises(ToolError, match="otra sesión"):
            o.retry_task(tid, extra_instructions="x", reset_budget=True)
        assert o.store.get(tid) == before
        assert calls_made(o.settings) == 0
    finally:
        other.kill()
        other.wait()
    o.retry_task(tid, wait_seconds=300)
    assert o.store.get(tid).status == TaskStatus.CHECKS_PASSED


def test_retry_blocked_while_running_here(orch, git_repo):
    o, set_calls, _ = orch
    set_calls([{"sleep_s": 20}])
    tid = create(o, git_repo)
    o.run_task(tid, wait_seconds=0)
    with pytest.raises(ToolError, match="ya está corriendo"):
        o.retry_task(tid)


def test_claim_only_one_session_wins(orch, git_repo):
    o, _, _ = orch
    tid = create(o, git_repo)
    t = o.store.get(tid)
    t.status, t.outer_round, t.owner_pid = TaskStatus.AGENT_ERROR, 1, 999_999_9
    o.store.save(t)
    results = []
    copies = [o.store.get(tid), o.store.get(tid)]
    for pid, c in zip((111, 222), copies):
        expected = (c.status, c.owner_pid, c.updated_at)
        c.status, c.owner_pid = TaskStatus.RUNNING, pid
        results.append(TaskStore(o.settings.db_path).claim(c, *expected))
    assert results == [True, False]
    assert o.store.get(tid).owner_pid == 111


def test_retry_aborts_when_claim_is_lost(orch, git_repo, monkeypatch):
    o, _, _ = orch
    tid = create(o, git_repo)
    t = o.store.get(tid)
    t.status, t.outer_round = TaskStatus.AGENT_ERROR, 1
    o.store.save(t)
    monkeypatch.setattr(o.store, "claim", lambda *a, **k: False)
    with pytest.raises(ToolError, match="otra sesión"):
        o.retry_task(tid)
    assert o.store.get(tid).status == TaskStatus.AGENT_ERROR
    assert calls_made(o.settings) == 0


@pytest.mark.parametrize("status", [
    TaskStatus.CREATED, TaskStatus.SETUP_ERROR, TaskStatus.CHECKS_PASSED, TaskStatus.CONFLICT,
    TaskStatus.APPROVED, TaskStatus.REJECTED, TaskStatus.MERGED, TaskStatus.KEPT, TaskStatus.DISCARDED])
def test_retry_rejects_other_states(orch, git_repo, status):
    o, _, _ = orch
    tid = create(o, git_repo)
    t = o.store.get(tid)
    t.status = status
    o.store.save(t)
    with pytest.raises(ToolError, match=f"retry_task no aplica en estado {status.value}"):
        o.retry_task(tid)


def test_retry_requires_worktree_and_branch(orch, git_repo):
    o, _, _ = orch
    tid = create(o, git_repo)
    t = o.store.get(tid)
    t.status, t.outer_round = TaskStatus.AGENT_ERROR, 1
    o.store.save(t)
    wt = Path(t.worktree_path)
    git(wt, "checkout", "-q", "-b", "otra")
    with pytest.raises(ToolError, match="rama"):
        o.retry_task(tid)
    git(git_repo, "worktree", "remove", "--force", str(wt))
    with pytest.raises(ToolError, match="worktree"):
        o.retry_task(tid)
    assert o.store.get(tid).status == TaskStatus.AGENT_ERROR


def test_uncommitted_work_is_kept(orch, git_repo):
    o, _, _ = orch
    tid = create(o, git_repo, "test -f loose.txt")
    t = o.store.get(tid)
    t.status, t.outer_round, t.owner_pid = TaskStatus.RUNNING, 1, 999_999_9
    o.store.save(t)
    wt = Path(t.worktree_path)
    (wt / "loose.txt").write_text("x", encoding="utf-8")
    o.retry_task(tid, wait_seconds=300)
    assert o.store.get(tid).status == TaskStatus.CHECKS_PASSED
    assert "loose.txt" in git(wt, "ls-files")


def test_protected_paths_reverted_in_incomplete_iteration(orch, git_repo):
    o, set_calls, _ = orch
    set_calls([{"writes": {"tests/test_app.py": "HACKED\n", "src/new.py": "x = 1\n"}, "exit_code": 1}, {}])
    tid = create(o, git_repo, "grep -q ORIGINAL tests/test_app.py && test -f src/new.py",
                 protected_paths=["tests"])
    o.run_task(tid, wait_seconds=300)
    t = o.store.get(tid)
    assert t.status == TaskStatus.AGENT_ERROR
    assert t.history[0].protected_violations == ["tests/test_app.py"]
    assert t.history[0].files_changed_count == 1
    wt = Path(t.worktree_path)
    assert (wt / "tests" / "test_app.py").read_text(encoding="utf-8") == "ORIGINAL\n"
    o.retry_task(tid, wait_seconds=300)
    assert o.store.get(tid).status == TaskStatus.CHECKS_PASSED


def _record(i, ok=True, failed=("AC-1",)):
    return IterationRecord(round=1, iteration=i, commit=None, agent_ok=ok, failed_acs=list(failed))


def test_fallback_model_is_relative_to_offset(settings):
    base = dict(id="T-0001", repo_path="r", base_branch="main", base_commit="c", branch="b", worktree_path="w",
                title="t", spec="s", outer_round=1, model="fast", fallback_model="strong",
                acceptance_criteria=[{"id": "AC-1", "description": "d", "type": "command", "command": "x"}])
    t = Task(**base, iteration_offset=2, history=[_record(1), _record(2)])
    assert resolve_model(t, settings, 3) == "fast"
    t.history += [_record(3), _record(4)]
    assert resolve_model(t, settings, 5) == "strong"
    assert Task(**base).iteration_offset == 0


def test_retry_tool_registered_with_schema(settings):
    import anyio
    from mcp_client import connect

    o = Orchestrator(settings, TaskStore(settings.db_path))

    async def list_tools():
        async with connect(o) as client:
            return (await client.list_tools()).tools

    tools = {t.name: t for t in anyio.run(list_tools)}
    schema = tools["retry_task"].inputSchema
    assert {"task_id", "extra_instructions", "reset_budget"} <= set(schema["properties"])
    assert schema["required"] == ["task_id"]
    assert schema["properties"]["reset_budget"]["default"] is False
    o.shutdown()


def test_retry_from_foreign_parent_pid(orch, git_repo):
    o, _, _ = orch
    tid = create(o, git_repo)
    t = o.store.get(tid)
    t.status, t.outer_round, t.owner_pid = TaskStatus.RUNNING, 1, os.getppid()
    o.store.save(t)
    with pytest.raises(ToolError, match="otra sesión"):
        o.retry_task(tid)
