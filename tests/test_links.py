import dataclasses
import json
from pathlib import Path

import anyio
import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from claude_gemini_mcp import git_ops, links
from claude_gemini_mcp.config import load_settings
from claude_gemini_mcp.models import Task, TaskStatus
from claude_gemini_mcp.orchestrator import Orchestrator, ToolError
from claude_gemini_mcp.server import build_server
from claude_gemini_mcp.store import TaskStore
from conftest import git

TRUE_ACS = [{"id": "AC-1", "description": "ok", "type": "command", "command": "true"}]


@pytest.fixture
def orch(fake_agy):
    settings, set_calls, _ = fake_agy
    o = Orchestrator(settings, TaskStore(settings.db_path))
    yield o, set_calls
    o.shutdown()


# ---------- config ----------
def test_config_link_dirs_default_and_valid(tmp_path, monkeypatch):
    monkeypatch.setenv("CGM_DATA_DIR", str(tmp_path))
    assert load_settings().link_dirs == []
    (tmp_path / "config.toml").write_text('link_dirs = ["node_modules", ".venv"]\n', encoding="utf-8")
    assert load_settings().link_dirs == ["node_modules", ".venv"]


@pytest.mark.parametrize("toml_body", [
    'link_dirs = "node_modules"\n',
    'link_dirs = 123\n',
    'link_dirs = ["ok", 42]\n',
    'link_dirs = [true]\n',
])
def test_config_link_dirs_invalid_raises(tmp_path, monkeypatch, toml_body):
    monkeypatch.setenv("CGM_DATA_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(toml_body, encoding="utf-8")
    with pytest.raises(ValueError, match="link_dirs"):
        load_settings()


# ---------- links.py ----------
def test_links_create_detect_and_remove_preserves_target(tmp_path):
    src = tmp_path / "origin"
    src.mkdir()
    (src / "data.txt").write_text("KEEP", encoding="utf-8")
    dst = tmp_path / "linked"

    assert not links.is_dir_link(dst)
    assert not links.is_dir_link(src)
    links.remove_dir_link(dst)  # no-op on missing

    links.create_dir_link(src, dst)
    assert links.is_dir_link(dst)
    assert (dst / "data.txt").read_text(encoding="utf-8") == "KEEP"

    links.remove_dir_link(dst)
    assert not dst.exists()
    assert not links.is_dir_link(dst)
    assert (src / "data.txt").read_text(encoding="utf-8") == "KEEP"


def test_remove_dir_link_ignores_regular_file(tmp_path):
    f = tmp_path / "file.txt"
    f.write_text("hello", encoding="utf-8")
    links.remove_dir_link(f)
    assert f.read_text(encoding="utf-8") == "hello"


# ---------- override vs global ----------
def test_override_vs_global_and_tracked_warning(orch, git_repo):
    o, _ = orch
    (git_repo / "node_modules").mkdir()
    (git_repo / "node_modules" / "a.js").write_text("A", encoding="utf-8")
    (git_repo / "custom_deps").mkdir()
    (git_repo / "custom_deps" / "b.js").write_text("B", encoding="utf-8")

    # Global has: valid dir, missing dir (silent skip), tracked dir "src" (skip with warning)
    o.settings = dataclasses.replace(o.settings, link_dirs=["node_modules", "missing_dir", "src"])
    out = o.create_task(str(git_repo), "T1", "S", TRUE_ACS, link_dirs=None)
    tid1 = out.split()[0]
    t1 = o.store.get(tid1)
    assert t1.link_dirs == ["node_modules"]
    assert "src" in out and "Aviso" in out
    assert "missing_dir" not in out

    # Explicit list overrides global (only custom_deps linked, not node_modules)
    out2 = o.create_task(str(git_repo), "T2", "S", TRUE_ACS, link_dirs=["custom_deps", "custom_deps/"])
    tid2 = out2.split()[0]
    t2 = o.store.get(tid2)
    assert t2.link_dirs == ["custom_deps"]
    wt2 = Path(t2.worktree_path)
    assert links.is_dir_link(wt2 / "custom_deps")
    assert not (wt2 / "node_modules").exists()

    # Empty list overrides global completely
    out3 = o.create_task(str(git_repo), "T3", "S", TRUE_ACS, link_dirs=[])
    tid3 = out3.split()[0]
    t3 = o.store.get(tid3)
    assert t3.link_dirs == []
    assert not (Path(t3.worktree_path) / "node_modules").exists()

    for tid in (tid1, tid2, tid3):
        o.finish_task(tid, "discard")


def test_global_bad_path_rejected_without_trace(orch, git_repo):
    o, _ = orch
    o.settings = dataclasses.replace(o.settings, link_dirs=[".GIT/hooks"])
    with pytest.raises(ToolError):
        o.create_task(str(git_repo), "T", "S", TRUE_ACS, link_dirs=None)
    assert o.store.list(None) == []
    assert git(git_repo, "branch", "--list", "gemini/*") == ""


# ---------- dir with space & special chars ----------
def test_dir_with_space_and_brackets(orch, git_repo):
    o, set_calls = orch
    space_dir = git_repo / "sub dir" / "my deps"
    space_dir.mkdir(parents=True)
    (space_dir / "lib.txt").write_text("LIB", encoding="utf-8")

    # Directory name containing glob brackets; tracked "src" must NOT cause false positive via globbing
    bracket_dir = git_repo / "[s]cache"
    bracket_dir.mkdir()
    (bracket_dir / "c.txt").write_text("C", encoding="utf-8")

    acs = [{
        "id": "AC-1", "description": "check linked", "type": "command",
        "command": 'test -f "sub dir/my deps/lib.txt" && test -f "[s]cache/c.txt"',
    }]
    set_calls([{"writes": {"src/app.py": "ok = True\n"}}])
    out = o.create_task(str(git_repo), "Spaces", "S", acs, link_dirs=["sub dir/my deps", "[s]cache"])
    tid = out.split()[0]
    wt = Path(o.store.get(tid).worktree_path)

    assert links.is_dir_link(wt / "sub dir" / "my deps")
    assert links.is_dir_link(wt / "[s]cache")
    assert git(wt, "status", "--porcelain") == ""
    assert git(git_repo, "status", "--porcelain") == ""

    o.run_task(tid, 60)
    t = o.store.get(tid)
    assert t.status == TaskStatus.CHECKS_PASSED, t.last_error
    assert git(wt, "status", "--porcelain") == ""
    assert git_ops.changed_files(wt, t.base_commit) == ["src/app.py"]

    o.submit_review(tid, "approve")
    o.finish_task(tid, "merge")
    assert (space_dir / "lib.txt").read_text(encoding="utf-8") == "LIB"
    assert (bracket_dir / "c.txt").read_text(encoding="utf-8") == "C"


# ---------- exclude file byte-for-byte preservation ----------
@pytest.mark.parametrize("close_order", [(0, 1), (1, 0)])
def test_exclude_without_trailing_newline_preserved_byte_for_byte(orch, git_repo, close_order):
    o, _ = orch
    (git_repo / "deps").mkdir()
    (git_repo / "deps" / "x").write_text("X", encoding="utf-8")

    excl_path = git_repo / ".git" / "info" / "exclude"
    original = b"# keep me\r\n*.log"  # CRLF and NO trailing newline
    excl_path.write_bytes(original)

    tid_a = o.create_task(str(git_repo), "A", "S", TRUE_ACS, link_dirs=["deps"]).split()[0]
    tid_b = o.create_task(str(git_repo), "B", "S", TRUE_ACS, link_dirs=["deps"]).split()[0]
    tids = [tid_a, tid_b]

    # Close first task: second task's worktree must still have clean git status
    first, second = tids[close_order[0]], tids[close_order[1]]
    o.finish_task(first, "discard")
    wt_second = Path(o.store.get(second).worktree_path)
    assert git(wt_second, "status", "--porcelain") == ""

    # Close second task: exclude file must match original byte for byte
    o.finish_task(second, "discard")
    assert excl_path.read_bytes() == original
    assert (git_repo / "deps" / "x").read_text(encoding="utf-8") == "X"


def test_exclude_missing_file_handled_cleanly(orch, git_repo):
    o, _ = orch
    (git_repo / "deps").mkdir()
    excl_path = git_repo / ".git" / "info" / "exclude"
    if excl_path.exists():
        excl_path.unlink()

    tid = o.create_task(str(git_repo), "T", "S", TRUE_ACS, link_dirs=["deps"]).split()[0]
    wt = Path(o.store.get(tid).worktree_path)
    assert git(wt, "status", "--porcelain") == ""
    o.finish_task(tid, "discard")
    assert not excl_path.exists() or excl_path.read_bytes() == b""


# ---------- rollback & cleanup error paths ----------
def test_link_creation_failure_rolls_back_everything(orch, git_repo, monkeypatch):
    o, _ = orch
    (git_repo / "deps1").mkdir()
    (git_repo / "deps1" / "f").write_text("D1", encoding="utf-8")
    (git_repo / "deps2").mkdir()
    (git_repo / "deps2" / "f").write_text("D2", encoding="utf-8")

    excl_path = git_repo / ".git" / "info" / "exclude"
    before = excl_path.read_bytes() if excl_path.exists() else b""

    real_create = links.create_dir_link
    calls = 0

    def fail_second(src, dst):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("simulated link failure")
        return real_create(src, dst)

    monkeypatch.setattr(links, "create_dir_link", fail_second)
    with pytest.raises(ToolError, match="simulated link failure"):
        o.create_task(str(git_repo), "T", "S", TRUE_ACS, link_dirs=["deps1", "deps2"])

    tasks = o.store.list(None)
    assert len(tasks) == 1
    assert tasks[0].status == TaskStatus.DISCARDED
    assert not Path(tasks[0].worktree_path).exists()
    assert git(git_repo, "branch", "--list", "gemini/*") == ""
    assert (excl_path.read_bytes() if excl_path.exists() else b"") == before
    assert (git_repo / "deps1" / "f").read_text(encoding="utf-8") == "D1"
    assert (git_repo / "deps2" / "f").read_text(encoding="utf-8") == "D2"


def test_merge_cleanup_failure_marks_merged_and_warns(orch, git_repo, monkeypatch):
    o, set_calls = orch
    (git_repo / "deps").mkdir()
    (git_repo / "deps" / "f").write_text("ORIG", encoding="utf-8")
    set_calls([{"writes": {"src/app.py": "merged_change = 1\n"}}])

    tid = o.create_task(str(git_repo), "T", "S", TRUE_ACS, link_dirs=["deps"]).split()[0]
    wt = Path(o.store.get(tid).worktree_path)
    o.run_task(tid, 60)
    o.submit_review(tid, "approve")

    with monkeypatch.context() as m:
        def boom(path):
            raise OSError("locked")
        m.setattr(links, "remove_dir_link", boom)
        out = o.finish_task(tid, "merge")

    sha = git_ops.head_commit(git_repo)
    assert o.store.get(tid).status == TaskStatus.MERGED
    assert sha[:10] in out
    assert "sin eliminar" in out
    assert "eliminados" not in out
    assert wt.exists()
    assert (git_repo / "deps" / "f").read_text(encoding="utf-8") == "ORIG"

    # Cleanup for test hygiene
    git_ops.remove_worktree(git_repo, wt, o.store.get(tid).branch, delete_branch=True, link_dirs=["deps"])
    git_ops.remove_exclude_block(git_repo, tid)
    assert (git_repo / "deps" / "f").read_text(encoding="utf-8") == "ORIG"


def test_task_model_backwards_compatible_without_link_dirs():
    raw = {
        "id": "T-0001", "repo_path": "/r", "base_branch": "main", "base_commit": "abc",
        "branch": "gemini/T-0001", "worktree_path": "/w", "title": "t", "spec": "s",
        "acceptance_criteria": [{"id": "AC-1", "description": "d", "type": "review"}],
    }
    task = Task.model_validate_json(json.dumps(raw))
    assert task.link_dirs == []


def test_server_create_task_accepts_link_dirs(fake_agy, git_repo):
    settings, _, _ = fake_agy
    (git_repo / "deps").mkdir()
    (git_repo / "deps" / "ok.txt").write_text("OK", encoding="utf-8")
    orch = Orchestrator(settings, TaskStore(settings.db_path))
    server = build_server(orch)

    async def run():
        async with create_connected_server_and_client_session(server._mcp_server) as client:
            res = await client.call_tool("create_task", {
                "repo_path": str(git_repo), "title": "t", "spec": "s",
                "acceptance_criteria": [{"id": "AC-1", "description": "d", "type": "review"}],
                "link_dirs": ["deps"],
            })
            assert not res.isError
            tid = "".join(c.text for c in res.content if getattr(c, "type", "") == "text").split()[0]
            assert orch.store.get(tid).link_dirs == ["deps"]
            await client.call_tool("finish_task", {"task_id": tid, "action": "discard"})

    try:
        anyio.run(run)
    finally:
        orch.shutdown()
    assert (git_repo / "deps" / "ok.txt").read_text(encoding="utf-8") == "OK"


# ---------- commit_all with ignored + unignored local paths ----------
def test_commit_all_with_ignored_and_unignored_local_paths(git_repo, tmp_path):
    wt = tmp_path / "wt" / "T-0001"
    git_ops.create_worktree(git_repo, wt, "gemini/T-0001", git_ops.head_commit(git_repo))
    git_ops.add_exclude_block(git_repo, "T-0001", ["node_modules"])
    try:
        (wt / "node_modules").mkdir()
        (wt / "node_modules" / "pkg.js").write_text("PKG", encoding="utf-8")
        (wt / ".env").write_text("SECRET=1\n", encoding="utf-8")
        (wt / "src" / "app.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")

        sha = git_ops.commit_all(wt, "code change", exclude=["node_modules", ".env"])
        assert sha is not None
        assert git_ops.files_in_commit(wt, sha) == ["src/app.py"]
        assert (wt / "node_modules" / "pkg.js").read_text(encoding="utf-8") == "PKG"
        assert (wt / ".env").read_text(encoding="utf-8") == "SECRET=1\n"
    finally:
        git_ops.remove_worktree(git_repo, wt, "gemini/T-0001", delete_branch=True)
        git_ops.remove_exclude_block(git_repo, "T-0001")


# ---------- finish_task exclude cleanup error handling ----------
@pytest.mark.parametrize("exc_factory", [
    lambda: OSError("exclude locked"),
    lambda: git_ops.GitError("exclude git error"),
])
def test_merge_exclude_cleanup_failure_saves_merged_before_cleanup_and_warns(orch, git_repo, monkeypatch, exc_factory):
    o, set_calls = orch
    set_calls([{"writes": {"src/app.py": "merged_excl = 1\n"}}])
    tid = o.create_task(str(git_repo), "T", "S", TRUE_ACS, link_dirs=[]).split()[0]
    o.run_task(tid, 60)
    o.submit_review(tid, "approve")

    seen_status_before_cleanup: list[TaskStatus] = []

    def fail_exclude(repo, task_id):
        seen_status_before_cleanup.append(o.store.get(task_id).status)
        raise exc_factory()

    with monkeypatch.context() as m:
        m.setattr(git_ops, "remove_exclude_block", fail_exclude)
        out = o.finish_task(tid, "merge")

    sha = git_ops.head_commit(git_repo)
    assert seen_status_before_cleanup == [TaskStatus.MERGED]
    assert o.store.get(tid).status == TaskStatus.MERGED
    assert sha[:10] in out
    assert "Aviso" in out
    assert "info/exclude" in out


@pytest.mark.parametrize("action,expected_status", [
    ("discard", TaskStatus.DISCARDED),
    ("keep", TaskStatus.KEPT),
])
@pytest.mark.parametrize("exc_factory", [
    lambda: OSError("exclude busy"),
    lambda: git_ops.GitError("exclude git fail"),
])
def test_discard_and_keep_exclude_cleanup_failure_is_retryable(
    orch, git_repo, monkeypatch, action, expected_status, exc_factory
):
    o, _ = orch
    tid = o.create_task(str(git_repo), "T", "S", TRUE_ACS, link_dirs=[]).split()[0]
    wt = Path(o.store.get(tid).worktree_path)
    excl_path = git_repo / ".git" / "info" / "exclude"
    before = excl_path.read_bytes() if excl_path.exists() else b""
    git_ops.add_exclude_block(git_repo, tid, ["fake_dep"])

    with monkeypatch.context() as m:
        def fail_exclude(repo, task_id):
            raise exc_factory()
        m.setattr(git_ops, "remove_exclude_block", fail_exclude)
        with pytest.raises(ToolError, match="reintentar"):
            o.finish_task(tid, action)

    assert not wt.exists()
    assert o.store.get(tid).status != expected_status
    assert f"claude-gemini-mcp {tid}".encode("utf-8") in excl_path.read_bytes()

    # Retry succeeds even though the worktree was already deleted
    o.finish_task(tid, action)
    assert o.store.get(tid).status == expected_status
    assert excl_path.read_bytes() == before
