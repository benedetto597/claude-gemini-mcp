"""Thin wrappers around the git CLI."""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

TRUNC_MARKER = "…[truncado, ver get_log/get_diff]"
_FALLBACK_IDENTITY = ["-c", "user.name=claude-gemini-mcp", "-c", "user.email=noreply@localhost"]


class GitError(RuntimeError):
    pass


@dataclass(frozen=True)
class FileStat:
    path: str
    added: int
    deleted: int


def _run(args: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, stdin=subprocess.DEVNULL,
        encoding="utf-8", errors="replace",
    )
    if check and proc.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc


def run_git(args: list[str], cwd: Path) -> str:
    return _run(args, cwd).stdout.strip()


def _identity(cwd: Path) -> list[str]:
    name = _run(["config", "user.name"], cwd, check=False).stdout.strip()
    email = _run(["config", "user.email"], cwd, check=False).stdout.strip()
    return [] if name and email else list(_FALLBACK_IDENTITY)


def is_git_repo(path: Path) -> bool:
    if not Path(path).is_dir():
        return False
    proc = _run(["rev-parse", "--is-inside-work-tree"], path, check=False)
    if proc.returncode != 0 or proc.stdout.strip() != "true":
        return False
    top = Path(run_git(["rev-parse", "--show-toplevel"], path)).resolve()
    return top == Path(path).resolve()


def current_branch(repo: Path) -> str:
    return run_git(["rev-parse", "--abbrev-ref", "HEAD"], repo)


def head_commit(repo: Path) -> str:
    return run_git(["rev-parse", "HEAD"], repo)


def is_clean(repo: Path) -> bool:
    return run_git(["status", "--porcelain"], repo) == ""


def create_worktree(repo: Path, worktree: Path, branch: str, base_commit: str) -> None:
    Path(worktree).parent.mkdir(parents=True, exist_ok=True)
    run_git(["worktree", "add", "-b", branch, str(worktree), base_commit], repo)


def _merging(worktree: Path) -> bool:
    return _run(["rev-parse", "-q", "--verify", "MERGE_HEAD"], worktree, check=False).returncode == 0


def commit_all(worktree: Path, message: str, exclude: list[str] | None = None) -> str | None:
    specs = [f":(exclude){e.rstrip('/')}" for e in [".cgm", *(exclude or [])]]
    run_git(["add", "-A", "--", ".", *specs], worktree)
    nothing_staged = _run(["diff", "--cached", "--quiet"], worktree, check=False).returncode == 0
    if nothing_staged and not _merging(worktree):
        return None
    run_git([*_identity(worktree), "commit", "-q", "-m", message], worktree)
    return head_commit(worktree)


def files_in_commit(worktree: Path, commit: str) -> list[str]:
    out = run_git(["diff-tree", "--root", "--no-commit-id", "--no-renames", "--name-only", "-r", commit], worktree)
    return [line for line in out.splitlines() if line]


def changed_files(worktree: Path, from_ref: str, to_ref: str = "HEAD") -> list[str]:
    out = run_git(["diff", "--name-only", "--no-renames", from_ref, to_ref], worktree)
    return [line for line in out.splitlines() if line]


def restore_paths(worktree: Path, paths: list[str], ref: str) -> None:
    for p in paths:
        exists = _run(["cat-file", "-e", f"{ref}:{p}"], worktree, check=False).returncode == 0
        if exists:
            run_git(["checkout", ref, "--", p], worktree)
        else:
            target = Path(worktree) / p
            if target.exists():
                target.unlink()


def diff_stats(worktree: Path, base_commit: str) -> list[FileStat]:
    out = run_git(["diff", "--numstat", "--no-renames", base_commit, "HEAD"], worktree)
    stats = []
    for line in out.splitlines():
        added, deleted, path = line.split("\t", 2)
        stats.append(FileStat(path, int(added) if added != "-" else 0, int(deleted) if deleted != "-" else 0))
    return stats


def diff(worktree: Path, base_commit: str, path: str | None, max_lines: int) -> str:
    args = ["diff", "--no-color", base_commit, "HEAD"]
    if path:
        args += ["--", path]
    lines = _run(args, worktree).stdout.splitlines()
    if len(lines) > max_lines:
        return "\n".join(lines[:max_lines] + [f"{TRUNC_MARKER} ({len(lines) - max_lines} líneas más)"])
    return "\n".join(lines)


def untracked_paths(worktree: Path) -> list[str]:
    out = _run(["status", "--porcelain", "--untracked-files=normal"], worktree).stdout
    return [line[3:].strip().strip('"') for line in out.splitlines() if line.startswith("?? ")]


def conflicted_files(worktree: Path) -> list[str]:
    out = run_git(["diff", "--name-only", "--diff-filter=U"], worktree)
    return [line for line in out.splitlines() if line]


def merge_base_into(worktree: Path, base_branch: str, abort_on_conflict: bool = True) -> bool:
    proc = _run([*_identity(worktree), "merge", "--no-edit", base_branch], worktree, check=False)
    if proc.returncode != 0:
        if abort_on_conflict:
            _run(["merge", "--abort"], worktree, check=False)
        return False
    return True


def squash_merge(repo: Path, branch: str, message: str) -> str:
    proc = _run(["merge", "--squash", branch], repo, check=False)
    if proc.returncode != 0:
        _run(["reset", "--merge"], repo, check=False)
        raise GitError(f"squash merge falló: {proc.stderr.strip() or proc.stdout.strip()}")
    run_git([*_identity(repo), "commit", "-q", "-m", message], repo)
    return head_commit(repo)


def remove_worktree(repo: Path, worktree: Path, branch: str, delete_branch: bool) -> None:
    if Path(worktree).exists():
        _run(["worktree", "remove", "--force", str(worktree)], repo, check=False)
    _run(["worktree", "prune"], repo, check=False)
    if delete_branch:
        _run(["branch", "-D", branch], repo, check=False)
