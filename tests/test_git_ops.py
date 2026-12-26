import os

import pytest

from claude_gemini_mcp import git_ops as g
from conftest import git


@pytest.fixture
def wt(git_repo, tmp_path):
    path = tmp_path / "wt dir" / "T-0001"
    g.create_worktree(git_repo, path, "gemini/T-0001", g.head_commit(git_repo))
    return path


def test_create_worktree_branch_from_head(git_repo, wt):
    assert g.current_branch(wt) == "gemini/T-0001"
    assert g.head_commit(wt) == g.head_commit(git_repo)
    assert (wt / "src" / "app.py").exists()
    assert g.current_branch(git_repo) == "main"


def test_commit_all_excludes_cgm_dir(wt):
    (wt / ".cgm").mkdir()
    (wt / ".cgm" / "prompt.md").write_text("p", encoding="utf-8")
    (wt / "new.txt").write_text("n", encoding="utf-8")
    sha = g.commit_all(wt, "gemini: r1 i1")
    assert sha
    files = g.files_in_commit(wt, sha)
    assert files == ["new.txt"]


def test_commit_all_nothing_returns_none(wt):
    assert g.commit_all(wt, "nothing") is None


def test_commit_all_without_identity(tmp_path, monkeypatch):
    empty = tmp_path / "empty.gitconfig"
    empty.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for k in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "EMAIL"):
        monkeypatch.delenv(k, raising=False)
    repo = tmp_path / "noid"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "a").write_text("a", encoding="utf-8")
    assert g.commit_all(repo, "x")
    assert git(repo, "log", "-1", "--format=%an") == "claude-gemini-mcp"


def test_restore_paths_reverts_modified_and_deletes_new(wt):
    base = g.head_commit(wt)
    (wt / "tests" / "test_app.py").write_text("HACKED\n", encoding="utf-8")
    (wt / "tests" / "new_test.py").write_text("x", encoding="utf-8")
    g.commit_all(wt, "change")
    g.restore_paths(wt, ["tests/test_app.py", "tests/new_test.py"], base)
    assert (wt / "tests" / "test_app.py").read_text(encoding="utf-8") == "ORIGINAL\n"
    assert not (wt / "tests" / "new_test.py").exists()


def test_diff_stats_counts(wt):
    base = g.head_commit(wt)
    (wt / "src" / "app.py").write_text("def add(a, b):\n    return a + b\n\nX = 1\nY = 2\n", encoding="utf-8")
    g.commit_all(wt, "c")
    stats = g.diff_stats(wt, base)
    assert stats == [g.FileStat("src/app.py", 3, 0)]


def test_diff_truncates_at_max_lines(wt):
    base = g.head_commit(wt)
    (wt / "big.txt").write_text("\n".join(f"line {i}" for i in range(500)), encoding="utf-8")
    g.commit_all(wt, "c")
    out = g.diff(wt, base, None, 50)
    assert len(out.splitlines()) <= 51
    assert "truncado" in out
    assert "big.txt" in g.diff(wt, base, "big.txt", 10)


def test_merge_base_into_conflict_returns_false_and_clean(git_repo, wt):
    (git_repo / "src" / "app.py").write_text("MAIN\n", encoding="utf-8")
    git(git_repo, "commit", "-qam", "main change")
    (wt / "src" / "app.py").write_text("BRANCH\n", encoding="utf-8")
    g.commit_all(wt, "branch change")
    assert g.merge_base_into(wt, "main") is False
    assert g.is_clean(wt)


def test_merge_base_into_ok(git_repo, wt):
    (git_repo / "other.txt").write_text("o", encoding="utf-8")
    git(git_repo, "add", "-A")
    git(git_repo, "commit", "-qm", "main other")
    (wt / "mine.txt").write_text("m", encoding="utf-8")
    g.commit_all(wt, "mine")
    assert g.merge_base_into(wt, "main") is True
    assert (wt / "other.txt").exists()


def test_squash_merge_creates_single_commit(git_repo, wt):
    before = int(git(git_repo, "rev-list", "--count", "HEAD"))
    (wt / "a.txt").write_text("a", encoding="utf-8")
    g.commit_all(wt, "i1")
    (wt / "b.txt").write_text("b", encoding="utf-8")
    g.commit_all(wt, "i2")
    sha = g.squash_merge(git_repo, "gemini/T-0001", "Title (gemini/T-0001)\n\nAC-1 pass")
    assert int(git(git_repo, "rev-list", "--count", "HEAD")) == before + 1
    assert git(git_repo, "log", "-1", "--format=%an") == "Test User"
    assert sha == g.head_commit(git_repo)
    assert (git_repo / "a.txt").exists() and (git_repo / "b.txt").exists()


def test_remove_worktree_deletes_branch(git_repo, wt):
    g.remove_worktree(git_repo, wt, "gemini/T-0001", delete_branch=True)
    assert not wt.exists()
    assert "gemini/T-0001" not in git(git_repo, "branch", "--list")


def test_is_git_repo(git_repo, tmp_path):
    assert g.is_git_repo(git_repo)
    assert not g.is_git_repo(tmp_path)


def test_changed_files_across_commits(wt):
    before = g.head_commit(wt)
    (wt / "a.txt").write_text("a", encoding="utf-8")
    g.commit_all(wt, "1")
    (wt / "src" / "app.py").unlink()
    g.commit_all(wt, "2")
    assert sorted(g.changed_files(wt, before)) == ["a.txt", "src/app.py"]


def test_commit_all_exclude_paths(wt):
    (wt / ".env").write_text("SECRET=1", encoding="utf-8")
    (wt / "venvdir").mkdir()
    (wt / "venvdir" / "x").write_text("x", encoding="utf-8")
    (wt / "real.txt").write_text("r", encoding="utf-8")
    sha = g.commit_all(wt, "c", exclude=[".env", "venvdir/"])
    assert g.files_in_commit(wt, sha) == ["real.txt"]


def test_untracked_paths(wt):
    (wt / "venvdir").mkdir()
    (wt / "venvdir" / "x").write_text("x", encoding="utf-8")
    (wt / "f.txt").write_text("f", encoding="utf-8")
    assert sorted(g.untracked_paths(wt)) == ["f.txt", "venvdir/"]


def test_untracked_paths_are_the_real_names(wt):
    names = ["con espacio.txt", "ñandú.txt", " empieza con espacio.txt"]
    if os.name != "nt":  # not allowed in Windows file names
        names += ['con "comillas".txt', "con\nsalto.txt"]
    for name in names:
        (wt / name).write_text("x", encoding="utf-8")
    (wt / "año nuevo").mkdir()
    (wt / "año nuevo" / "x").write_text("x", encoding="utf-8")
    assert sorted(g.untracked_paths(wt)) == sorted([*names, "año nuevo/"])
    assert g.commit_all(wt, "c", exclude=g.untracked_paths(wt)) is None


def test_commit_listings_use_the_real_names(wt):
    before = g.head_commit(wt)
    names = [" empieza con espacio.txt", "tests/año.txt"]
    if os.name != "nt":  # not allowed in Windows file names
        names += ['con "comillas".txt', "con\nsalto.txt"]
    for name in names:
        (wt / name).write_text("x\n", encoding="utf-8")
    sha = g.commit_all(wt, "c")
    assert sorted(g.files_in_commit(wt, sha)) == sorted(names)
    assert sorted(g.changed_files(wt, before)) == sorted(names)
    stats = sorted(g.diff_stats(wt, before), key=lambda s: s.path)
    assert stats == [g.FileStat(name, 1, 0) for name in sorted(names)]


def test_conflicted_files_are_the_real_names(git_repo, wt):
    (git_repo / "año.txt").write_text("MAIN\n", encoding="utf-8")
    git(git_repo, "add", "-A")
    git(git_repo, "commit", "-qm", "main change")
    (wt / "año.txt").write_text("BRANCH\n", encoding="utf-8")
    g.commit_all(wt, "branch change")
    assert g.merge_base_into(wt, "main", abort_on_conflict=False) is False
    assert g.conflicted_files(wt) == ["año.txt"]


def test_merge_keep_conflicts_lists_files(git_repo, wt):
    (git_repo / "src" / "app.py").write_text("MAIN\n", encoding="utf-8")
    git(git_repo, "commit", "-qam", "main change")
    (wt / "src" / "app.py").write_text("BRANCH\n", encoding="utf-8")
    g.commit_all(wt, "branch change")
    assert g.merge_base_into(wt, "main", abort_on_conflict=False) is False
    assert g.conflicted_files(wt) == ["src/app.py"]
    (wt / "src" / "app.py").write_text("RESOLVED\n", encoding="utf-8")
    assert g.commit_all(wt, "resolve")
    assert g.conflicted_files(wt) == []
    assert "MAIN" not in (wt / "src" / "app.py").read_text(encoding="utf-8")


def test_net_base_with_seed_merged_base_and_errors(git_repo, wt, tmp_path):
    # Seed commit ahead of main (work_base != base_commit)
    (wt / "seed.py").write_text("SEED\n", encoding="utf-8")
    work_base = g.commit_all(wt, "architect: acceptance tests")
    assert work_base is not None

    # Task commit
    (wt / "feat.txt").write_text("f\n", encoding="utf-8")
    g.commit_all(wt, "feat")

    # Main advances without being merged into wt -> net_base stays work_base
    (git_repo / "unrelated.txt").write_text("u\n", encoding="utf-8")
    git(git_repo, "add", "unrelated.txt")
    git(git_repo, "commit", "-q", "-m", "main moved")
    main_head = g.head_commit(git_repo)
    assert g.net_base(wt, work_base, "main") == work_base

    # Integrate main into wt -> merge-base is now main_head (not ancestor of work_base)
    assert g.merge_base_into(wt, "main") is True
    assert g.net_base(wt, work_base, "main") == main_head

    # Any git error falls back to work_base
    assert g.net_base(wt, work_base, "nonexistent-branch-xyz") == work_base
    assert g.net_base(tmp_path, work_base, "main") == work_base


def test_repo_folder_goes_with_its_last_worktree(git_repo, tmp_path):
    folder = tmp_path / "worktrees" / "my_repo"
    base = g.head_commit(git_repo)
    for tid in ("T-0001", "T-0002"):
        g.create_worktree(git_repo, folder / tid, f"gemini/{tid}", base)
    g.remove_worktree(git_repo, folder / "T-0001", "gemini/T-0001", delete_branch=True)
    assert (folder / "T-0002" / "src" / "app.py").is_file(), "another task is still open"
    g.remove_worktree(git_repo, folder / "T-0002", "gemini/T-0002", delete_branch=True)
    assert not folder.exists() and folder.parent.is_dir()
