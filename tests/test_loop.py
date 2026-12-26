import dataclasses

import pytest

from claude_gemini_mcp import git_ops as g
from claude_gemini_mcp.loop import matches_protected, run_inner_loop
from claude_gemini_mcp.models import AcceptanceCriterion, Task, TaskStatus
from claude_gemini_mcp.store import TaskStore


@pytest.fixture
def setup(git_repo, tmp_path, fake_agy):
    settings, set_calls, prompt = fake_agy
    store = TaskStore(settings.db_path)

    def make(acs, protected=None, max_inner=3):
        tid = store.next_id()
        wt = settings.worktrees_dir / "repo" / tid
        base = g.head_commit(git_repo)
        g.create_worktree(git_repo, wt, f"gemini/{tid}", base)
        t = Task(id=tid, repo_path=str(git_repo), base_branch="main", base_commit=base,
                 branch=f"gemini/{tid}", worktree_path=str(wt), title="t", spec="s",
                 acceptance_criteria=acs, protected_paths=protected or [],
                 max_inner_iterations=max_inner, outer_round=1)
        store.save(t)
        return t

    return settings, set_calls, prompt, store, make


def cmd(ac_id, command):
    return AcceptanceCriterion(id=ac_id, description=command, type="command", command=command)


def test_matches_protected():
    assert matches_protected("tests/test_app.py", ["tests/*"])
    assert matches_protected("tests/sub/x.py", ["tests/"])
    assert matches_protected("a.txt", ["a.txt"])
    assert not matches_protected("src/a.py", ["tests/*"])


def test_passes_first_iteration(setup):
    settings, set_calls, _, store, make = setup
    t = make([cmd("AC-1", "test -f out.txt")])
    set_calls([{"writes": {"out.txt": "ok"}}])
    t = run_inner_loop(t, settings, store)
    assert t.status == TaskStatus.CHECKS_PASSED
    assert len(t.history) == 1 and t.history[0].commit
    assert store.get(t.id).status == TaskStatus.CHECKS_PASSED


def test_fixes_on_second_iteration(setup):
    settings, set_calls, prompt, store, make = setup
    t = make([cmd("AC-1", "cat out.txt; grep -q ok out.txt")])
    set_calls([{"writes": {"out.txt": "wrong-content"}}, {"writes": {"out.txt": "ok"}}])
    t = run_inner_loop(t, settings, store)
    assert t.status == TaskStatus.CHECKS_PASSED
    assert [h.iteration for h in t.history] == [1, 2]
    assert t.history[0].failed_acs == ["AC-1"]
    assert "wrong-content" in prompt(2)


def test_budget_exhausted_checks_failed(setup):
    settings, set_calls, _, store, make = setup
    t = make([cmd("AC-1", "test -f never.txt")])
    t = run_inner_loop(t, settings, store)
    assert t.status == TaskStatus.CHECKS_FAILED
    assert len(t.history) == 3


def test_protected_violation_restored(setup):
    settings, set_calls, _, store, make = setup
    t = make([cmd("AC-1", "grep -q HACKED tests/test_app.py")], protected=["tests/*"], max_inner=1)
    set_calls([{"writes": {"tests/test_app.py": "HACKED\n"}}])
    t = run_inner_loop(t, settings, store)
    wt = t.worktree_path
    assert open(f"{wt}/tests/test_app.py", encoding="utf-8").read() == "ORIGINAL\n"
    assert t.history[0].protected_violations == ["tests/test_app.py"]
    assert t.status == TaskStatus.CHECKS_FAILED
    assert g.is_clean(g.Path(wt))


def test_protected_violation_with_accents_restored(setup):
    settings, set_calls, _, store, make = setup
    t = make([cmd("AC-1", "true")], protected=["tests"], max_inner=1)
    wt = g.Path(t.worktree_path)
    (wt / "tests" / "año.txt").write_text("ORIGINAL\n", encoding="utf-8")
    g.commit_all(wt, "seed")
    set_calls([{"writes": {"tests/año.txt": "HACKED\n", "tests/ñandú.txt": "NEW\n"}}])
    t = run_inner_loop(t, settings, store)
    assert (wt / "tests" / "año.txt").read_text(encoding="utf-8") == "ORIGINAL\n"
    assert not (wt / "tests" / "ñandú.txt").exists()
    assert sorted(t.history[0].protected_violations) == ["tests/año.txt", "tests/ñandú.txt"]
    assert g.is_clean(wt)


def test_no_changes_iteration_commit_none(setup):
    settings, set_calls, _, store, make = setup
    t = make([cmd("AC-1", "true")])
    set_calls([{}])
    t = run_inner_loop(t, settings, store)
    assert t.history[0].commit is None
    assert t.status == TaskStatus.CHECKS_PASSED


def test_agent_missing_binary_agent_error(setup):
    settings, _, _, store, make = setup
    t = make([cmd("AC-1", "true")])
    s = dataclasses.replace(settings, agy_path="no-such-agy")
    t = run_inner_loop(t, s, store)
    assert t.status == TaskStatus.AGENT_ERROR
    assert "agy no encontrado" in t.last_error
    assert t.history[0].commit is None


def test_incomplete_iteration_records_the_commit_of_its_partial_work(setup):
    settings, set_calls, _, store, make = setup
    t = make([cmd("AC-1", "true")])
    set_calls([{"writes": {"parcial.txt": "x"}, "exit_code": 1}])
    t = run_inner_loop(t, settings, store)
    wt = g.Path(t.worktree_path)
    assert t.status == TaskStatus.AGENT_ERROR
    assert t.history[0].commit == g.head_commit(wt)
    assert g.files_in_commit(wt, t.history[0].commit) == ["parcial.txt"]


def test_review_only_task_passes_after_one_iteration(setup):
    settings, _, _, store, make = setup
    t = make([AcceptanceCriterion(id="AC-1", description="bonito", type="review")])
    t = run_inner_loop(t, settings, store)
    assert t.status == TaskStatus.CHECKS_PASSED and len(t.history) == 1


def test_should_stop_interrupts(setup):
    settings, _, _, store, make = setup
    t = make([cmd("AC-1", "test -f never.txt")])
    t = run_inner_loop(t, settings, store, should_stop=lambda: True)
    assert t.status == TaskStatus.INTERRUPTED


def test_matches_protected_dir_without_trailing_slash():
    assert matches_protected("tests/test_a.py", ["tests"])
    assert not matches_protected("tests_other/a.py", ["tests"])
