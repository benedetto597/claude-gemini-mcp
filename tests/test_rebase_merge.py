"""finish_task(merge): rebase onto the advanced base branch, delegated conflict resolution, clean abort.

Integration tests with real git: `main` advances touching the same lines as the task worktree.
"""
from pathlib import Path

import pytest

from claude_gemini_mcp import git_ops as g
from claude_gemini_mcp.models import TaskStatus
from claude_gemini_mcp.orchestrator import Orchestrator
from claude_gemini_mcp.store import TaskStore
from conftest import git

BRANCH = "def add(a, b):\n    return a + b  # branch\n"
MAIN = "def add(a, b):\n    return a + b  # main\n"
RESOLVED = "def add(a, b):\n    return a + b  # main + branch\n"
NO_MARKERS = "! grep -qE '^(<<<<<<<|>>>>>>>)' src/app.py"
CONTINUE = [["git", "add", "src/app.py"], ["git", "-c", "core.editor=true", "rebase", "--continue"]]


@pytest.fixture
def orch(fake_agy, tmp_path):
    settings, set_calls, prompt = fake_agy
    o = Orchestrator(settings, TaskStore(settings.db_path))

    def calls() -> int:
        f = tmp_path / "scenario.count"
        return int(f.read_text()) if f.exists() else 0

    yield o, set_calls, prompt, calls
    o.shutdown()


def ac(i, command):
    return {"id": f"AC-{i}", "description": command, "type": "command", "command": command}


def approved(o, repo, acs, **kw) -> str:
    out = o.create_task(str(repo), "Título", "Especificación", acs, **kw)
    tid = out.split()[0]
    o.run_task(tid, wait_seconds=300)
    assert o.store.get(tid).status == TaskStatus.CHECKS_PASSED, o.wait_task(tid, 0)
    o.submit_review(tid, "approve")
    return tid


def advance_main(repo: Path, files: dict[str, str], msg: str = "main moved") -> str:
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)
    return git(repo, "rev-parse", "HEAD")


def wt_of(o, tid) -> Path:
    return Path(o.store.get(tid).worktree_path)


def rebasing(wt: Path) -> bool:
    return any((wt / git(wt, "rev-parse", "--git-path", d)).exists() for d in ("rebase-merge", "rebase-apply"))


def read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


# ---------- clean rebase ----------
def test_clean_rebase_reruns_command_acs_then_squash_merges(orch, git_repo, tmp_path):
    o, set_calls, _, calls = orch
    runs = (tmp_path / "ac_runs.txt").as_posix()
    set_calls([{"writes": {"out.txt": "v1\n"}}])
    tid = approved(o, git_repo, [ac(1, "test -f out.txt"), ac(2, f"echo run >> '{runs}'")])
    advance_main(git_repo, {"main.txt": "main\n"})
    before = int(git(git_repo, "rev-list", "--count", "HEAD"))

    out = o.finish_task(tid, "merge")

    assert "merged" in out and "rebase" in out.lower()
    assert int(git(git_repo, "rev-list", "--count", "HEAD")) == before + 1
    assert read(git_repo / "out.txt") == "v1\n" and read(git_repo / "main.txt") == "main\n"
    assert len(Path(runs).read_text().splitlines()) == 2  # inner loop + re-run after rebase
    assert calls() == 1  # no resolver round needed
    assert o.store.get(tid).status == TaskStatus.MERGED


def test_clean_rebase_that_breaks_acs_blocks_merge(orch, git_repo):
    o, set_calls, _, calls = orch
    set_calls([{"writes": {"out.txt": "v1\n"}}])
    tid = approved(o, git_repo, [ac(1, "grep -q 'return a + b' src/app.py")])
    main_head = advance_main(git_repo, {"src/app.py": "def add(a, b):\n    return a - b\n"})

    out = o.finish_task(tid, "merge")

    assert "checks_failed" in out and "Tras integrar" in out and "AC-1" in out
    assert o.store.get(tid).status == TaskStatus.CHECKS_FAILED
    assert git(git_repo, "rev-parse", "HEAD") == main_head
    wt = wt_of(o, tid)
    assert g.is_ancestor(wt, main_head, "HEAD") and not rebasing(wt)
    assert calls() == 1


# ---------- conflicts resolved by Gemini ----------
@pytest.mark.parametrize("gemini_runs_git", [False, True], ids=["orchestrator-continues", "gemini-continues"])
def test_conflict_resolved_by_gemini_then_merged(orch, git_repo, gemini_runs_git):
    o, set_calls, prompt, calls = orch
    resolve = {"writes": {"src/app.py": RESOLVED}}
    if gemini_runs_git:
        resolve["run"] = CONTINUE
    set_calls([{"writes": {"src/app.py": BRANCH}}, resolve])
    tid = approved(o, git_repo, [ac(1, NO_MARKERS), ac(2, "grep -q 'return a + b' src/app.py")])
    advance_main(git_repo, {"src/app.py": MAIN, "main.txt": "main\n"})
    before = int(git(git_repo, "rev-list", "--count", "HEAD"))

    out = o.finish_task(tid, "merge")

    assert "merged" in out, out
    assert "src/app.py" in out and "Gemini" in out
    assert calls() == 2
    p = prompt(2)
    assert "src/app.py" in p and "rebase --continue" in p and "<<<<<<<" in p
    assert read(git_repo / "src" / "app.py") == RESOLVED
    assert read(git_repo / "main.txt") == "main\n"
    assert int(git(git_repo, "rev-list", "--count", "HEAD")) == before + 1
    assert o.store.get(tid).status == TaskStatus.MERGED
    assert not wt_of(o, tid).exists()


@pytest.mark.slow
def test_second_attempt_can_fix_what_the_first_left(orch, git_repo):
    o, set_calls, prompt, calls = orch
    set_calls([{"writes": {"src/app.py": BRANCH}}, {}, {"writes": {"src/app.py": RESOLVED}}])
    tid = approved(o, git_repo, [ac(1, NO_MARKERS)])
    advance_main(git_repo, {"src/app.py": MAIN})

    out = o.finish_task(tid, "merge")

    assert "merged" in out, out
    assert calls() == 3
    assert "marcadores" in prompt(3)  # attempt 2 is told why attempt 1 failed
    assert read(git_repo / "src" / "app.py") == RESOLVED


# ---------- clean abort ----------
def _assert_clean_abort(o, tid, git_repo, pre_head, main_head, out):
    wt = wt_of(o, tid)
    t = o.store.get(tid)
    assert t.status == TaskStatus.CONFLICT
    assert t.conflict_files == ["src/app.py"]
    assert "src/app.py" in out and "rebase --abort" in out
    assert not rebasing(wt)
    assert git(wt, "rev-parse", "HEAD") == pre_head
    assert git(wt, "status", "--porcelain") == ""
    assert read(wt / "src" / "app.py") == BRANCH
    assert git(git_repo, "rev-parse", "HEAD") == main_head
    assert git(git_repo, "status", "--porcelain") == ""
    assert all(a.status == "pass" for a in t.acceptance_criteria)


@pytest.mark.slow
def test_conflict_markers_left_twice_aborts_cleanly(orch, git_repo):
    o, set_calls, _, calls = orch
    set_calls([{"writes": {"src/app.py": BRANCH}}, {"writes": {"junk.tmp": "x"}}, {}])
    tid = approved(o, git_repo, [ac(1, NO_MARKERS)])
    pre_head = git(wt_of(o, tid), "rev-parse", "HEAD")
    pre_log = git(wt_of(o, tid), "log", "--format=%H")
    main_head = advance_main(git_repo, {"src/app.py": MAIN})

    out = o.finish_task(tid, "merge")

    assert "conflict" in out and "2 intentos" in out
    assert calls() == 3
    _assert_clean_abort(o, tid, git_repo, pre_head, main_head, out)
    assert git(wt_of(o, tid), "log", "--format=%H") == pre_log  # history of the branch intact
    assert not (wt_of(o, tid) / "junk.tmp").exists()  # resolver leftovers removed


@pytest.mark.slow
def test_resolution_failing_acs_twice_aborts_cleanly(orch, git_repo):
    o, set_calls, prompt, calls = orch
    drop_branch = {"writes": {"src/app.py": MAIN}, "run": CONTINUE}
    set_calls([{"writes": {"src/app.py": BRANCH}}, drop_branch, drop_branch])
    tid = approved(o, git_repo, [ac(1, NO_MARKERS), ac(2, "grep -q branch src/app.py")])
    pre_head = git(wt_of(o, tid), "rev-parse", "HEAD")
    main_head = advance_main(git_repo, {"src/app.py": MAIN})

    out = o.finish_task(tid, "merge")

    assert "conflict" in out and "AC-2" in out
    assert calls() == 3
    assert "AC-2" in prompt(3)  # attempt 2 receives the failing check output
    _assert_clean_abort(o, tid, git_repo, pre_head, main_head, out)


@pytest.mark.slow
def test_auto_resolve_disabled_aborts_without_gemini_and_revise_still_works(orch, git_repo):
    o, set_calls, prompt, calls = orch
    set_calls([{"writes": {"src/app.py": BRANCH}}, {"writes": {"src/app.py": RESOLVED}}])
    tid = approved(o, git_repo, [ac(1, NO_MARKERS)])
    pre_head = git(wt_of(o, tid), "rev-parse", "HEAD")
    main_head = advance_main(git_repo, {"src/app.py": MAIN})

    out = o.finish_task(tid, "merge", auto_resolve_conflicts=False)

    assert calls() == 1
    _assert_clean_abort(o, tid, git_repo, pre_head, main_head, out)
    # manual path: revise → Gemini integrates the base branch itself
    o.submit_review(tid, "revise", feedback=[{"comment": "integra main"}], wait_seconds=300)
    assert "src/app.py" in prompt(2) and "conflicto" in prompt(2).lower()
    o.submit_review(tid, "approve")
    assert "merged" in o.finish_task(tid, "merge")
    assert read(git_repo / "src" / "app.py") == RESOLVED


def test_conflict_in_a_file_with_accents_is_resolved(orch, git_repo):
    o, set_calls, prompt, calls = orch
    advance_main(git_repo, {"año.txt": "base\n"}, "add file")
    set_calls([{"writes": {"año.txt": "branch\n"}}, {"writes": {"año.txt": "main + branch\n"}}])
    tid = approved(o, git_repo, [ac(1, "test -f año.txt")])
    advance_main(git_repo, {"año.txt": "main\n"})

    out = o.finish_task(tid, "merge")

    assert "merged" in out and "año.txt" in out, out
    assert calls() == 2 and "año.txt" in prompt(2)
    assert read(git_repo / "año.txt") == "main + branch\n"


# ---------- protected seed files ----------
def test_resolver_cannot_alter_protected_paths(orch, git_repo):
    o, set_calls, _, calls = orch
    main_tests = "MAIN TESTS\n"
    resolve = {"writes": {"src/app.py": RESOLVED, "tests/test_seed.txt": "HACKED\n",
                          "tests/test_app.py": "HACKED\n"}}
    set_calls([{"writes": {"src/app.py": BRANCH}}, resolve])
    tid = approved(o, git_repo, [ac(1, NO_MARKERS)], seed_files={"tests/test_seed.txt": "SEED\n"},
                   protected_paths=["tests/test_app.py"])
    advance_main(git_repo, {"src/app.py": MAIN, "tests/test_app.py": main_tests})

    out = o.finish_task(tid, "merge")

    assert "merged" in out, out
    assert calls() == 2
    assert "protegid" in out and "tests/test_seed.txt" in out
    assert read(git_repo / "tests" / "test_seed.txt") == "SEED\n"
    assert read(git_repo / "tests" / "test_app.py") == main_tests  # base branch's version, not Gemini's
    assert read(git_repo / "src" / "app.py") == RESOLVED


def test_conflict_on_seed_file_is_never_delegated(orch, git_repo):
    o, set_calls, _, calls = orch
    set_calls([{"writes": {"out.txt": "v1\n"}}, {"writes": {"tests/test_seed.txt": "HACKED\n"}}])
    tid = approved(o, git_repo, [ac(1, "test -f tests/test_seed.txt")],
                   seed_files={"tests/test_seed.txt": "SEED\n"})
    pre_head = git(wt_of(o, tid), "rev-parse", "HEAD")
    main_head = advance_main(git_repo, {"tests/test_seed.txt": "MAIN SEED\n"})

    out = o.finish_task(tid, "merge")

    t = o.store.get(tid)
    assert calls() == 1
    assert t.status == TaskStatus.CONFLICT and t.conflict_files == ["tests/test_seed.txt"]
    assert "protegid" in out and "tests/test_seed.txt" in out
    wt = wt_of(o, tid)
    assert not rebasing(wt) and git(wt, "rev-parse", "HEAD") == pre_head
    assert git(git_repo, "rev-parse", "HEAD") == main_head


def test_has_conflict_markers(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("x\n<<<<<<< HEAD\na\n=======\nb\n>>>>>>> c0ffee (msg)\n", encoding="utf-8")
    assert g.has_conflict_markers(f)
    f.write_text("title\n=======\n", encoding="utf-8")
    assert not g.has_conflict_markers(f)
    assert not g.has_conflict_markers(tmp_path / "missing.txt")
