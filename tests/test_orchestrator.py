import json
import time
from pathlib import Path

import pytest

from claude_gemini_mcp import git_ops as g
from claude_gemini_mcp.models import TaskStatus
from claude_gemini_mcp.orchestrator import Orchestrator, ToolError
from claude_gemini_mcp.proc import pid_alive
from claude_gemini_mcp.store import TaskStore
from conftest import agent_started, git, wait_for


@pytest.fixture
def orch(fake_agy):
    settings, set_calls, prompt = fake_agy
    o = Orchestrator(settings, TaskStore(settings.db_path))
    yield o, set_calls, prompt
    o.shutdown()


def ac_cmd(i, command):
    return {"id": f"AC-{i}", "description": command, "type": "command", "command": command}


def ac_rev(i, desc="se ve bien"):
    return {"id": f"AC-{i}", "description": desc, "type": "review"}


def create(o, repo, acs, **kw):
    out = o.create_task(str(repo), "Título", "Especificación", acs, **kw)
    return out.split()[0], out  # first token is task id


def test_create_task_seeds_protected_and_dirty_warning(orch, git_repo):
    o, _, _ = orch
    (git_repo / "dirty.txt").write_text("d", encoding="utf-8")
    tid, out = create(o, git_repo, [ac_cmd(1, "true")], seed_files={"tests/test_acc.py": "SEED\n"})
    assert tid == "T-0001"
    assert "sin commit" in out
    t = o.store.get(tid)
    assert "tests/test_acc.py" in t.protected_paths
    wt = Path(t.worktree_path)
    assert (wt / "tests" / "test_acc.py").read_text(encoding="utf-8") == "SEED\n"
    assert git(wt, "log", "-1", "--format=%s") == "architect: acceptance tests"
    assert not (wt / "dirty.txt").exists()


def test_create_task_not_git_raises(orch, tmp_path):
    o, _, _ = orch
    with pytest.raises(ToolError, match="no es un repo git"):
        o.create_task(str(tmp_path), "t", "s", [ac_cmd(1, "true")])


def test_create_task_invalid_ac_raises(orch, git_repo):
    o, _, _ = orch
    with pytest.raises(ToolError):
        o.create_task(str(git_repo), "t", "s", [{"id": "AC-1", "description": "d", "type": "command"}])


def test_create_task_rejects_seed_outside_worktree(orch, git_repo):
    o, _, _ = orch
    with pytest.raises(ToolError):
        o.create_task(str(git_repo), "t", "s", [ac_cmd(1, "true")], seed_files={"../evil.txt": "x"})


def test_setup_command_failure_sets_setup_error(orch, git_repo):
    o, _, _ = orch
    tid, out = create(o, git_repo, [ac_cmd(1, "true")], setup_command="echo boom-setup; exit 4")
    assert o.store.get(tid).status == TaskStatus.SETUP_ERROR
    assert "boom-setup" in out


def test_copy_untracked_and_setup_artifacts_never_committed(orch, git_repo):
    o, set_calls, _ = orch
    (git_repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
    set_calls([{"writes": {"feature.txt": "f"}}])
    tid, _ = create(o, git_repo, [ac_cmd(1, "test -f .env && test -d builddir")],
                    copy_untracked=[".env"], setup_command="mkdir builddir && echo x > builddir/a")
    out = o.run_task(tid, wait_seconds=300)
    assert "checks_passed" in out
    wt = Path(o.store.get(tid).worktree_path)
    tracked = git(wt, "ls-files")
    assert "feature.txt" in tracked and ".env" not in tracked and "builddir" not in tracked


def test_setup_changes_to_tracked_files_are_not_attributed_to_gemini(orch, git_repo):
    o, set_calls, _ = orch
    set_calls([{"writes": {"out.txt": "ok"}}])
    tid, out = create(o, git_repo, [ac_cmd(1, "grep -q setup src/app.py")], protected_paths=["src"],
                      setup_command="echo '# setup' >> src/app.py && echo x > nuevo.txt")
    t = o.store.get(tid)
    wt = Path(t.worktree_path)
    o.run_task(tid, wait_seconds=300)
    first = o.store.get(tid).history[0]
    assert g.files_in_commit(wt, first.commit) == ["out.txt"]
    assert first.protected_violations == [] and first.files_changed_count == 1
    assert o.store.get(tid).status == TaskStatus.CHECKS_PASSED

    assert g.files_in_commit(wt, t.work_base) == ["src/app.py"], "untracked outputs of the setup stay out"
    assert git(wt, "log", "-1", "--format=%s", t.work_base) == "architect: setup_command changes"
    assert "src/app.py" in out, "get_diff starts after this commit, so create_task has to name the files"


def test_setup_without_tracked_changes_adds_no_commit(orch, git_repo):
    o, _, _ = orch
    tid, out = create(o, git_repo, [ac_cmd(1, "true")], setup_command="echo x > nuevo.txt")
    t = o.store.get(tid)
    assert t.work_base == t.base_commit and t.local_only_paths == ["nuevo.txt"]
    assert "archivos versionados" not in out


def test_full_cycle_revise_then_approve_merge(orch, git_repo):
    o, set_calls, prompt = orch
    set_calls([{"writes": {"out.txt": "v1"}}, {"writes": {"out.txt": "v2"}}])
    tid, _ = create(o, git_repo, [ac_cmd(1, "test -f out.txt"), ac_rev(2)])
    report = o.run_task(tid, wait_seconds=300)
    assert "status: checks_passed" in report and "AC-2 [review] PENDING" in report
    assert "out.txt (+1 −0)" in report

    with pytest.raises(ToolError, match="AC-2"):
        o.submit_review(tid, "approve")

    report = o.submit_review(tid, "revise", feedback=[{"ac_id": "AC-2", "comment": "usa v2 por favor"}],
                             wait_seconds=300)
    assert "ronda 2/3" in report
    assert "usa v2 por favor" in prompt(2)

    o.submit_review(tid, "approve", ac_results={"AC-2": "pass"})
    assert o.store.get(tid).status == TaskStatus.APPROVED
    before = int(git(git_repo, "rev-list", "--count", "HEAD"))
    out = o.finish_task(tid, "merge")
    assert "merged" in out
    assert int(git(git_repo, "rev-list", "--count", "HEAD")) == before + 1
    assert (git_repo / "out.txt").read_text(encoding="utf-8") == "v2"
    assert git(git_repo, "log", "-1", "--format=%s") == "Título (gemini/T-0001)"
    assert not Path(o.store.get(tid).worktree_path).exists()
    assert "gemini/T-0001" not in git(git_repo, "branch", "--list")


def test_cannot_mark_command_ac_via_review(orch, git_repo):
    o, _, _ = orch
    tid, _ = create(o, git_repo, [ac_cmd(1, "false")])
    o.run_task(tid, wait_seconds=300)
    with pytest.raises(ToolError):
        o.submit_review(tid, "approve", ac_results={"AC-1": "pass"})


def test_wait_returns_running_when_slow(orch, git_repo):
    o, set_calls, _ = orch
    set_calls([{"sleep_s": 3}])
    tid, _ = create(o, git_repo, [ac_cmd(1, "true")])
    assert "running" in o.run_task(tid, wait_seconds=0.5)
    with pytest.raises(ToolError):
        o.run_task(tid, wait_seconds=0)
    assert "checks_passed" in o.wait_task(tid, wait_seconds=30)


def test_outer_budget_exhausted(orch, git_repo):
    o, _, _ = orch
    tid, _ = create(o, git_repo, [ac_cmd(1, "false")], max_inner_iterations=1, max_outer_rounds=1)
    o.run_task(tid, wait_seconds=300)
    out = o.submit_review(tid, "revise", feedback=[{"comment": "otra vez"}])
    assert "budget_exhausted" in out
    out = o.submit_review(tid, "revise", feedback=[{"comment": "otra vez"}], extra_rounds=1, wait_seconds=300)
    assert "ronda 2/2" in out


def test_merge_blocked_when_user_tree_dirty(orch, git_repo):
    o, set_calls, _ = orch
    set_calls([{"writes": {"x.txt": "x"}}])
    tid, _ = create(o, git_repo, [ac_cmd(1, "true")])
    o.run_task(tid, wait_seconds=300)
    o.submit_review(tid, "approve")
    (git_repo / "src" / "app.py").write_text("user edit\n", encoding="utf-8")
    out = o.finish_task(tid, "merge")
    assert "merge_blocked" in out
    assert o.store.get(tid).status == TaskStatus.APPROVED
    assert (git_repo / "src" / "app.py").read_text(encoding="utf-8") == "user edit\n"


@pytest.mark.slow
def test_merge_conflict_sets_conflict_and_revise_resolves(orch, git_repo):
    o, set_calls, prompt = orch
    set_calls([{"writes": {"src/app.py": "BRANCH\n"}}, {"writes": {"src/app.py": "RESOLVED\n"}}])
    tid, _ = create(o, git_repo, [ac_cmd(1, "! grep -q '<<<<<<<' src/app.py")])
    o.run_task(tid, wait_seconds=300)
    o.submit_review(tid, "approve")
    (git_repo / "src" / "app.py").write_text("MAIN\n", encoding="utf-8")
    git(git_repo, "commit", "-qam", "main moved")
    out = o.finish_task(tid, "merge", auto_resolve_conflicts=False)
    assert "conflict" in out and "src/app.py" in out
    assert o.store.get(tid).status == TaskStatus.CONFLICT
    o.submit_review(tid, "revise", feedback=[{"comment": "resuelve"}], wait_seconds=300)
    assert "src/app.py" in prompt(2) and "conflicto" in prompt(2).lower()
    o.submit_review(tid, "approve")
    assert "merged" in o.finish_task(tid, "merge")
    assert (git_repo / "src" / "app.py").read_text(encoding="utf-8") == "RESOLVED\n"


def test_discard_removes_branch(orch, git_repo):
    o, _, _ = orch
    tid, _ = create(o, git_repo, [ac_cmd(1, "true")])
    o.finish_task(tid, "discard")
    assert o.store.get(tid).status == TaskStatus.DISCARDED
    assert "gemini/T-0001" not in git(git_repo, "branch", "--list")
    with pytest.raises(ToolError):
        o.finish_task(tid, "keep")


def test_keep_preserves_branch(orch, git_repo):
    o, _, _ = orch
    tid, _ = create(o, git_repo, [ac_cmd(1, "true")])
    o.run_task(tid, wait_seconds=300)
    o.finish_task(tid, "keep")
    assert "gemini/T-0001" in git(git_repo, "branch", "--list")
    assert not Path(o.store.get(tid).worktree_path).exists()


def test_shutdown_marks_interrupted_and_resume(orch, git_repo, tmp_path):
    o, set_calls, _ = orch
    set_calls([{"until": "never"}, {"writes": {"ok.txt": "1"}}])
    tid, _ = create(o, git_repo, [ac_cmd(1, "test -f ok.txt")])
    o.run_task(tid, wait_seconds=0)
    run_file = tmp_path / "scenario.run1.json"
    assert agent_started(run_file)
    o.shutdown()
    assert o.store.get(tid).status == TaskStatus.INTERRUPTED
    run = json.loads(run_file.read_text(encoding="utf-8"))
    assert wait_for(lambda: not pid_alive(run["pid"])) and "end" not in run, \
        "shutdown must kill the agent, not wait for it"
    o.wait_task(tid, wait_seconds=120)  # shutdown stops waiting after 15 s; here the same process goes on
    assert o.store.get(tid).status == TaskStatus.INTERRUPTED
    o2 = Orchestrator(o.settings, o.store)
    out = o2.run_task(tid, wait_seconds=300)
    assert "checks_passed" in out
    assert "iter 2/3" in out


def test_get_diff_log_and_list(orch, git_repo):
    o, set_calls, _ = orch
    set_calls([{"writes": {"out.txt": "hola"}, "stdout": "LOGLINE\n"}])
    tid, _ = create(o, git_repo, [ac_cmd(1, "true")])
    o.run_task(tid, wait_seconds=300)
    assert "+hola" in o.get_diff(tid)
    assert "LOGLINE" in o.get_log(tid, 1, 1)
    assert tid in o.list_tasks()
    with pytest.raises(ToolError):
        o.get_log(tid, 9, 9)


def test_discard_during_checks_is_final_and_fast(orch, git_repo):
    o, _, _ = orch
    tid, _ = create(o, git_repo, [ac_cmd(1, "sleep 25; exit 1")])
    o.run_task(tid, wait_seconds=3)
    start = time.monotonic()
    o.finish_task(tid, "discard")
    assert time.monotonic() - start < 12
    time.sleep(1)
    t = o.store.get(tid)
    assert t.status == TaskStatus.DISCARDED
    assert not Path(t.worktree_path).exists()


def test_run_task_rejected_when_owned_by_other_live_process(orch, git_repo):
    import os
    o, _, _ = orch
    tid, _ = create(o, git_repo, [ac_cmd(1, "true")])
    t = o.store.get(tid)
    t.status = TaskStatus.RUNNING
    t.owner_pid = os.getppid()
    o.store.save(t)
    with pytest.raises(ToolError, match="otra sesión"):
        o.run_task(tid, wait_seconds=0)


def test_existing_branch_gives_tool_error_and_next_id_works(orch, git_repo):
    o, _, _ = orch
    git(git_repo, "branch", "gemini/T-0001")
    with pytest.raises(ToolError, match="gemini/T-0001"):
        o.create_task(str(git_repo), "t", "s", [ac_cmd(1, "true")])
    tid, _ = create(o, git_repo, [ac_cmd(1, "true")])
    assert tid == "T-0002"


def test_get_diff_and_log_capped_by_chars(orch, git_repo):
    o, set_calls, _ = orch
    huge = "x" * 1_000_000
    set_calls([{"writes": {"min.js": huge}, "stdout": huge + "\n"}])
    tid, _ = create(o, git_repo, [ac_cmd(1, "true")])
    o.run_task(tid, wait_seconds=300)
    assert len(o.get_diff(tid)) <= 12_100
    assert len(o.get_log(tid, 1, 1)) <= 12_100
