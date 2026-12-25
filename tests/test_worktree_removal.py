"""remove_worktree must really delete the folder, or say it could not (git gives up on long paths)."""
import os
import sys

import pytest

from claude_gemini_mcp import git_ops as g
from claude_gemini_mcp import links
from conftest import git

win_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows file semantics")


def _worktree(repo, root, tid="T-0001"):
    wt = root / "worktrees" / "my_repo" / tid
    g.create_worktree(repo, wt, f"gemini/{tid}", g.head_commit(repo))
    return wt


def _long(path):
    return f"\\\\?\\{path}" if sys.platform == "win32" else str(path)


@win_only
def test_paths_longer_than_max_path_are_deleted_without_following_links(git_repo, tmp_path):
    wt = _worktree(git_repo, tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    deep = wt / "node_modules"
    links_parent = deep / "@scope"
    links_parent.mkdir(parents=True)
    links.create_dir_link(outside, links_parent / "pkg")
    while len(str(deep)) < 300:
        deep = deep / ("d" * 40)
    os.makedirs(_long(deep))
    readonly = _long(deep / "f.js")
    with open(readonly, "w", encoding="utf-8") as fh:
        fh.write("1")
    os.chmod(readonly, 0o444)

    g.remove_worktree(git_repo, wt, "gemini/T-0001", delete_branch=True)

    assert not wt.exists() and not wt.parent.exists()
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert "gemini/T-0001" not in git(git_repo, "branch", "--list", "gemini/*")
    assert "T-0001" not in git(git_repo, "worktree", "list")


@win_only
def test_file_in_use_is_reported_and_a_second_attempt_finishes(git_repo, tmp_path):
    wt = _worktree(git_repo, tmp_path)
    (wt / "node_modules").mkdir()
    with open(wt / "node_modules" / "busy.js", "w", encoding="utf-8"):
        with pytest.raises(g.GitError, match="busy.js"):
            g.remove_worktree(git_repo, wt, "gemini/T-0001", delete_branch=False)
        assert wt.exists()
    g.remove_worktree(git_repo, wt, "gemini/T-0001", delete_branch=True)
    assert not wt.exists() and not wt.parent.exists()
    assert git(git_repo, "branch", "--list", "gemini/*") == ""


def test_other_worktrees_and_the_repo_are_untouched(git_repo, tmp_path):
    first, second = _worktree(git_repo, tmp_path), _worktree(git_repo, tmp_path, "T-0002")
    (second / "new.txt").write_text("wip", encoding="utf-8")
    g.remove_worktree(git_repo, first, "gemini/T-0001", delete_branch=True)
    assert (second / "new.txt").read_text(encoding="utf-8") == "wip"
    assert g.current_branch(second) == "gemini/T-0002"
    assert (git_repo / "src" / "app.py").is_file() and g.is_clean(git_repo)


@win_only
@pytest.mark.parametrize("where", ["node_modules", "node_modules/@scope/pkg"])
def test_files_outside_the_worktree_survive(git_repo, tmp_path, where):
    """`git worktree remove --force` (seen with git 2.53) follows junctions and empties their target."""
    outside = tmp_path / "outside"
    (outside / "sub").mkdir(parents=True)
    (outside / "sub" / "keep.txt").write_text("keep", encoding="utf-8")
    wt = _worktree(git_repo, tmp_path)
    (wt / where).parent.mkdir(parents=True, exist_ok=True)
    links.create_dir_link(outside, wt / where)

    g.remove_worktree(git_repo, wt, "gemini/T-0001", delete_branch=True)

    assert not wt.exists()
    assert (outside / "sub" / "keep.txt").read_text(encoding="utf-8") == "keep"


@win_only
def test_npm_workspace_links_do_not_stop_the_removal(git_repo, tmp_path):
    """npm workspaces link node_modules/@x/web -> apps/web; git deletes apps/ first and chokes on the broken link."""
    (git_repo / "apps" / "web").mkdir(parents=True)
    (git_repo / "apps" / "web" / "a.js").write_text("1", encoding="utf-8")
    git(git_repo, "add", "-A")
    git(git_repo, "commit", "-q", "-m", "workspace")
    wt = _worktree(git_repo, tmp_path)
    scope = wt / "node_modules" / "@x"
    scope.mkdir(parents=True)
    links.create_dir_link(wt / "apps" / "web", scope / "web")
    (wt / "node_modules" / "z.js").write_text("1", encoding="utf-8")

    g.remove_worktree(git_repo, wt, "gemini/T-0001", delete_branch=True)

    assert not wt.exists()
    assert (git_repo / "apps" / "web" / "a.js").is_file()
