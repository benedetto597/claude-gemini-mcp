import dataclasses
from pathlib import Path

import pytest

from claude_gemini_mcp import git_ops, links
from claude_gemini_mcp.models import TaskStatus
from claude_gemini_mcp.orchestrator import Orchestrator, ToolError
from claude_gemini_mcp.store import TaskStore
from conftest import git

ACS = [{"id": "AC-1", "description": "ok", "type": "command", "command": "test -f node_modules/pkg/index.js"}]


@pytest.fixture
def orch(fake_agy):
    settings, set_calls, _ = fake_agy
    o = Orchestrator(settings, TaskStore(settings.db_path))
    yield o, set_calls
    o.shutdown()


@pytest.fixture
def repo(git_repo):
    (git_repo / "node_modules" / "pkg").mkdir(parents=True)
    (git_repo / "node_modules" / "pkg" / "index.js").write_text("REAL", encoding="utf-8")
    return git_repo


def create(o, repo, **kw):
    kw.setdefault("link_dirs", ["node_modules"])
    tid = o.create_task(str(repo), "T", "S", ACS, **kw).split()[0]
    return tid, Path(o.store.get(tid).worktree_path)


def intact(repo):
    return (repo / "node_modules" / "pkg" / "index.js").read_text(encoding="utf-8") == "REAL"


def exclude(repo):
    p = repo / ".git" / "info" / "exclude"
    return p.read_bytes() if p.exists() else b""


@pytest.mark.parametrize("action", ["discard", "keep", "merge"])
def test_lifecycle_keeps_original(orch, repo, action):
    o, set_calls = orch
    before = exclude(repo)
    set_calls([{"writes": {"src/app.py": "changed = 1\n"}}])
    tid, wt = create(o, repo)
    assert links.is_dir_link(wt / "node_modules")
    assert not links.is_dir_link(repo / "node_modules")
    assert (wt / "node_modules" / "pkg" / "index.js").read_text(encoding="utf-8") == "REAL"
    assert git(wt, "status", "--porcelain") == ""
    o.run_task(tid, 300)
    t = o.store.get(tid)
    assert t.status == TaskStatus.CHECKS_PASSED, t.last_error
    assert git(wt, "status", "--porcelain") == ""
    assert git_ops.changed_files(wt, t.base_commit) == ["src/app.py"]
    if action == "merge":
        o.submit_review(tid, "approve")
    out = o.finish_task(tid, action)
    assert o.store.get(tid).status.value in {"discarded", "kept", "merged"}, out
    assert not wt.exists()
    assert intact(repo)
    assert exclude(repo) == before


def test_two_tasks_independent_exclude(orch, repo):
    o, _ = orch
    a, _ = create(o, repo)
    b, wt_b = create(o, repo)
    o.finish_task(a, "discard")
    assert git(wt_b, "status", "--porcelain") == ""
    assert (wt_b / "node_modules" / "pkg" / "index.js").exists()
    o.finish_task(b, "discard")
    assert intact(repo)


@pytest.mark.parametrize("bad", ["../x", "/abs", "C:/x", ".git", ".GIT/hooks", ".", "missing", "src", "src/app.py"])
def test_bad_paths_rejected_without_trace(orch, repo, bad):
    o, _ = orch
    with pytest.raises(ToolError):
        create(o, repo, link_dirs=[bad])
    assert o.store.list(None) == []
    assert git(repo, "branch", "--list", "gemini/*") == ""


def test_link_escaping_repo_rejected(orch, repo, tmp_path):
    o, _ = orch
    outside = tmp_path / "outside"
    outside.mkdir()
    links.create_dir_link(outside, repo / "esc")
    with pytest.raises(ToolError):
        create(o, repo, link_dirs=["esc"])


@pytest.mark.parametrize("kw", [
    {"seed_files": {"node_modules/pkg/index.js": "EVIL"}},
    {"copy_untracked": ["node_modules/pkg"]},
    {"link_dirs": ["node_modules", "node_modules/pkg"]},
])
def test_overlap_rejected(orch, repo, kw):
    o, _ = orch
    with pytest.raises(ToolError):
        create(o, repo, **kw)
    assert intact(repo)


def test_global_default_missing_skipped_and_empty_list_overrides(orch, repo):
    o, _ = orch
    o.settings = dataclasses.replace(o.settings, link_dirs=["node_modules", "nope"])
    tid, wt = create(o, repo, link_dirs=None)
    assert o.store.get(tid).link_dirs == ["node_modules"]
    assert links.is_dir_link(wt / "node_modules")
    _, wt2 = create(o, repo, link_dirs=[])
    assert not (wt2 / "node_modules").exists()


def test_failed_unlink_aborts_removal(orch, repo, monkeypatch):
    o, _ = orch
    tid, wt = create(o, repo)
    with monkeypatch.context() as m:
        def boom(path):
            raise OSError("in use")
        m.setattr(links, "remove_dir_link", boom)
        with pytest.raises(ToolError):
            o.finish_task(tid, "discard")
    assert wt.exists() and intact(repo)
    assert o.store.get(tid).status != TaskStatus.DISCARDED
    o.finish_task(tid, "discard")
    assert not wt.exists() and intact(repo)


def test_real_directory_is_not_removed_by_remove_dir_link(tmp_path):
    d = tmp_path / "real"
    d.mkdir()
    (d / "f").write_text("x", encoding="utf-8")
    links.remove_dir_link(d)
    assert (d / "f").exists()
