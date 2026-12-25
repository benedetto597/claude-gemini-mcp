"""Thin wrappers around the git CLI."""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from . import links
from .artifacts import BINARY_MEDIA_EXTENSIONS, format_size, is_binary_media_path

TRUNC_MARKER = "…[truncado, ver get_log/get_diff]"
_BINARY_MEDIA_EXCLUDE_SPECS: tuple[str, ...] = tuple(
    f":(exclude,icase,glob)**/*{ext}" for ext in sorted(BINARY_MEDIA_EXTENSIONS)
)
_DIFF_ACTIONS: dict[str, str] = {"A": "añadido", "D": "eliminado"}
_FALLBACK_IDENTITY = ["-c", "user.name=claude-gemini-mcp", "-c", "user.email=noreply@localhost"]
_EXCLUDE_LOCK = threading.Lock()
_BLOCK_START_PREFIX = b"# >>> claude-gemini-mcp "
_ADDED_NL_MARKER = b"# cgm:added-leading-nl\n"
_CONFLICT_MARKER_RE = re.compile(rb"^(?:<{7}|>{7})(?:[ \t]|\r?$)", re.MULTILINE)
# Non-interactive git for rebase steps: never open an editor (commit message of --continue).
NO_EDITOR_ENV = {"GIT_EDITOR": "true", "GIT_SEQUENCE_EDITOR": "true", "GIT_TERMINAL_PROMPT": "0"}


class GitError(RuntimeError):
    pass


@dataclass(frozen=True)
class FileStat:
    path: str
    added: int
    deleted: int


def _run(args: list[str], cwd: Path, check: bool = True,
         env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, stdin=subprocess.DEVNULL,
        encoding="utf-8", errors="replace", env={**os.environ, **env} if env else None,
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


def merge_head(worktree: Path) -> str | None:
    proc = _run(["rev-parse", "-q", "--verify", "MERGE_HEAD"], worktree, check=False)
    return proc.stdout.strip() or None if proc.returncode == 0 else None


def merge_base(worktree: Path, ref_a: str, ref_b: str) -> str | None:
    proc = _run(["merge-base", ref_a, ref_b], worktree, check=False)
    return proc.stdout.strip() or None if proc.returncode == 0 else None


def _merging(worktree: Path) -> bool:
    return merge_head(worktree) is not None


def _is_ignored(worktree: Path, rel_path: str) -> bool:
    return _run(["check-ignore", "-q", "--", rel_path], worktree, check=False).returncode == 0


def commit_all(worktree: Path, message: str, exclude: list[str] | None = None) -> str | None:
    specs: list[str] = []
    seen: set[str] = set()
    for raw in [".cgm", *(exclude or [])]:
        rel = raw.rstrip("/")
        if not rel or rel in seen:
            continue
        seen.add(rel)
        if not _is_ignored(worktree, rel):
            specs.append(f":(exclude,literal){rel}")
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


def net_base(worktree: Path, work_base: str, base_branch: str) -> str:
    """Return effective base ref for a task's net diff, excluding integrated base_branch commits."""
    if not base_branch:
        return work_base
    try:
        mb = run_git(["merge-base", "HEAD", base_branch], worktree)
        if not mb:
            return work_base
        proc = _run(["merge-base", "--is-ancestor", mb, work_base], worktree, check=False)
        if proc.returncode == 0:
            return work_base
        if proc.returncode == 1:
            return mb
        return work_base
    except (GitError, OSError):
        return work_base


def diff_stats(worktree: Path, base_commit: str, to_ref: str = "HEAD") -> list[FileStat]:
    out = run_git(["diff", "--numstat", "--no-renames", base_commit, to_ref], worktree)
    stats = []
    for line in out.splitlines():
        if not line:
            continue
        added, deleted, path = line.split("\t", 2)
        stats.append(FileStat(path, int(added) if added != "-" else 0, int(deleted) if deleted != "-" else 0))
    return stats


def _normalize_diff_path(path: str | None) -> str | None:
    if not path:
        return None
    norm = path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.rstrip("/")
    if not norm or norm == ".":
        return None
    return norm


def _is_zero_oid(oid: str) -> bool:
    return not oid or set(oid) == {"0"}


def _diff_raw_entries(
    worktree: Path, base_commit: str, to_ref: str, pathspec: str | None,
) -> tuple[list[tuple[str, str, str, str]], bool]:
    cmd = ["git", "diff", "--raw", "--full-index", "-z", "--no-renames", base_commit, to_ref]
    if pathspec:
        cmd += ["--", pathspec]
    proc = subprocess.run(cmd, cwd=str(worktree), capture_output=True, stdin=subprocess.DEVNULL)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
        raise GitError(f"git diff --raw {base_commit} {to_ref}: {err}")
    parts = proc.stdout.split(b"\x00")
    media_entries: list[tuple[str, str, str, str]] = []
    has_other = False
    i = 0
    while i + 1 < len(parts):
        raw_meta = parts[i]
        if not raw_meta:
            i += 1
            continue
        meta = raw_meta.decode("utf-8", errors="replace").lstrip(":").split()
        rel = parts[i + 1].decode("utf-8", errors="replace").replace("\\", "/")
        i += 2
        if len(meta) < 5:
            continue
        src_oid, dst_oid, status = meta[2], meta[3], meta[4][:1]
        if is_binary_media_path(rel):
            media_entries.append((rel, status, src_oid, dst_oid))
        else:
            has_other = True
    return media_entries, has_other


def _blob_sizes(worktree: Path, oids: list[str]) -> dict[str, int]:
    unique = list(dict.fromkeys(oid for oid in oids if not _is_zero_oid(oid)))
    if not unique:
        return {}
    proc = subprocess.run(
        ["git", "cat-file", "--batch-check=%(objectsize)"],
        cwd=str(worktree),
        input=("\n".join(unique) + "\n").encode("ascii"),
        capture_output=True,
    )
    sizes: dict[str, int] = {}
    if proc.returncode == 0:
        lines = proc.stdout.decode("utf-8", errors="replace").splitlines()
        if len(lines) == len(unique):
            for oid, line in zip(unique, lines):
                s = line.strip()
                sizes[oid] = int(s) if s.isdigit() else 0
            return sizes
    for oid in unique:
        p = _run(["cat-file", "-s", oid], worktree, check=False)
        s = p.stdout.strip()
        sizes[oid] = int(s) if p.returncode == 0 and s.isdigit() else 0
    return sizes


def _format_binary_media_summaries(
    worktree: Path, media_entries: list[tuple[str, str, str, str]],
) -> list[str]:
    oids = [oid for _, _, src, dst in media_entries for oid in (src, dst)]
    sizes = _blob_sizes(worktree, oids)
    lines: list[str] = []
    for rel, status, src_oid, dst_oid in sorted(media_entries, key=lambda item: item[0]):
        action = _DIFF_ACTIONS.get(status, "modificado")
        old_size = 0 if _is_zero_oid(src_oid) else sizes.get(src_oid, 0)
        new_size = 0 if _is_zero_oid(dst_oid) else sizes.get(dst_oid, 0)
        lines.append(
            f"[binario multimedia] {rel} ({action}, {format_size(old_size)} → {format_size(new_size)})"
        )
    return lines


def full_diff(worktree: Path, base_commit: str, to_ref: str = "HEAD") -> str:
    media_entries, has_other = _diff_raw_entries(worktree, base_commit, to_ref, None)
    if not media_entries:
        proc = subprocess.run(
            ["git", "diff", "--no-color", base_commit, to_ref],
            cwd=str(worktree), capture_output=True, stdin=subprocess.DEVNULL,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
            raise GitError(f"git diff --no-color {base_commit} {to_ref}: {err}")
        return proc.stdout.decode("utf-8", errors="replace")

    summaries = _format_binary_media_summaries(worktree, media_entries)
    summary_block = "\n".join(summaries) + "\n"
    if not has_other:
        return summary_block
    proc = subprocess.run(
        ["git", "diff", "--no-color", base_commit, to_ref, "--", *_BINARY_MEDIA_EXCLUDE_SPECS],
        cwd=str(worktree), capture_output=True, stdin=subprocess.DEVNULL,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
        raise GitError(f"git diff --no-color {base_commit} {to_ref}: {err}")
    text_diff = proc.stdout.decode("utf-8", errors="replace")
    if not text_diff:
        return summary_block
    if not text_diff.endswith("\n"):
        text_diff += "\n"
    return text_diff + summary_block


def diff(worktree: Path, base_commit: str, path: str | None, max_lines: int) -> str:
    norm_path = _normalize_diff_path(path)
    pathspec = f":(literal){norm_path}" if norm_path else None
    media_entries, has_other = _diff_raw_entries(worktree, base_commit, "HEAD", pathspec)
    if norm_path and not media_entries and not has_other:
        pathspec = norm_path
        media_entries, has_other = _diff_raw_entries(worktree, base_commit, "HEAD", pathspec)
    lines: list[str] = []
    if has_other:
        args = ["diff", "--no-color", base_commit, "HEAD"]
        pathspecs: list[str] = []
        if pathspec:
            pathspecs.append(pathspec)
        if media_entries:
            pathspecs.extend(_BINARY_MEDIA_EXCLUDE_SPECS)
        if pathspecs:
            args += ["--", *pathspecs]
        lines.extend(_run(args, worktree).stdout.splitlines())
    if media_entries:
        lines.extend(_format_binary_media_summaries(worktree, media_entries))
    if len(lines) > max_lines:
        return "\n".join(lines[:max_lines] + [f"{TRUNC_MARKER} ({len(lines) - max_lines} líneas más)"])
    return "\n".join(lines)


def untracked_paths(worktree: Path) -> list[str]:
    # -z: without it git quotes and escapes names with spaces, accents or quotes.
    out = _run(["status", "--porcelain", "-z", "--no-renames", "--untracked-files=normal"], worktree).stdout
    return [entry[3:] for entry in out.split("\0") if entry.startswith("?? ")]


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


def rev_parse(repo: Path, ref: str) -> str:
    return run_git(["rev-parse", "--verify", "-q", f"{ref}^{{commit}}"], repo)


def is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    return _run(["merge-base", "--is-ancestor", ancestor, descendant], repo, check=False).returncode == 0


def rebase_in_progress(worktree: Path) -> bool:
    for name in ("rebase-merge", "rebase-apply"):
        raw = _run(["rev-parse", "--git-path", name], worktree, check=False).stdout.strip()
        if raw and (Path(worktree) / raw).exists():
            return True
    return False


def squash_onto(worktree: Path, parent: str, message: str) -> str:
    """Replace the branch history with one commit on `parent` holding the current HEAD tree.

    Index and working tree are untouched (same tree), so untracked/local-only files survive."""
    tree = run_git(["rev-parse", "HEAD^{tree}"], worktree)
    commit = run_git([*_identity(worktree), "commit-tree", tree, "-p", parent, "-m", message], worktree)
    run_git(["reset", "-q", "--soft", commit], worktree)
    return commit


def _rebase(worktree: Path, args: list[str]) -> tuple[bool, str]:
    proc = _run([*_identity(worktree), "-c", "core.editor=true", "rebase", *args], worktree,
                check=False, env=NO_EDITOR_ENV)
    return proc.returncode == 0, (proc.stdout + proc.stderr).strip()


def start_rebase(worktree: Path, onto: str) -> tuple[bool, str]:
    return _rebase(worktree, [onto])


def continue_rebase(worktree: Path) -> tuple[bool, str]:
    """`rebase --continue`; a step left empty by the resolution is skipped instead of failing."""
    ok, out = _rebase(worktree, ["--continue"])
    if ok or not rebase_in_progress(worktree) or conflicted_files(worktree):
        return ok, out
    if _run(["diff", "--cached", "--quiet"], worktree, check=False).returncode == 0:
        return _rebase(worktree, ["--skip"])
    return ok, out


def abort_rebase(worktree: Path) -> None:
    if rebase_in_progress(worktree):
        _run(["rebase", "--abort"], worktree, check=False)


def reset_hard(worktree: Path, ref: str) -> None:
    run_git(["reset", "-q", "--hard", ref], worktree)


def stage_paths(worktree: Path, paths: list[str]) -> None:
    if paths:
        run_git(["add", "-A", "--", *(f":(literal){p}" for p in paths)], worktree)


def tracked_files(worktree: Path) -> list[str]:
    out = run_git(["ls-files", "-z"], worktree)
    return list(dict.fromkeys(p for p in out.split("\0") if p))


def has_conflict_markers(path: Path) -> bool:
    try:
        return bool(_CONFLICT_MARKER_RE.search(Path(path).read_bytes()))
    except OSError:
        return False


def remove_path(path: Path) -> None:
    p = Path(path)
    if p.is_dir() and not p.is_symlink():
        shutil.rmtree(p, ignore_errors=True)
    elif p.exists() or p.is_symlink():
        p.unlink()


def squash_merge(repo: Path, branch: str, message: str) -> str:
    proc = _run(["merge", "--squash", branch], repo, check=False)
    if proc.returncode != 0:
        _run(["reset", "--merge"], repo, check=False)
        raise GitError(f"squash merge falló: {proc.stderr.strip() or proc.stdout.strip()}")
    run_git([*_identity(repo), "commit", "-q", "-m", message], repo)
    return head_commit(repo)


def has_tracked_files(repo: Path, rel_path: str) -> bool:
    """Return True if git tracks any file at or under rel_path (literal match, not glob)."""
    magic = ":(literal,icase)" if os.name == "nt" else ":(literal)"
    proc = _run(["ls-files", "--", f"{magic}{rel_path}"], repo)
    return proc.stdout != ""


def git_common_dir(repo: Path) -> Path:
    """Resolve the shared .git common directory for a repo or worktree."""
    raw = run_git(["rev-parse", "--git-common-dir"], repo)
    p = Path(raw)
    return p if p.is_absolute() else (Path(repo) / p).resolve()


def _escape_gitignore(rel: str) -> str:
    """Return an anchored gitignore pattern without trailing slash, escaping special chars."""
    clean = rel.strip("/")
    out = ["\\" + ch if ch in "\\*?[]" else ch for ch in clean]
    s = "".join(out)
    n_trail = len(s) - len(s.rstrip(" "))
    if n_trail:
        s = s[:-n_trail] + "\\ " * n_trail
    return "/" + s


def _find_line(data: bytes, needle: bytes, start: int = 0) -> int:
    pos = start
    while True:
        idx = data.find(needle, pos)
        if idx == -1:
            return -1
        if idx == 0 or data[idx - 1 : idx] == b"\n":
            return idx
        pos = idx + 1


def _strip_exclude_block(data: bytes, task_id: str) -> tuple[bytes, bool]:
    start_line = f"# >>> claude-gemini-mcp {task_id}\n".encode("utf-8")
    end_line = f"# <<< claude-gemini-mcp {task_id}\n".encode("utf-8")
    end_line_eof = f"# <<< claude-gemini-mcp {task_id}".encode("utf-8")

    start_idx = _find_line(data, start_line)
    if start_idx == -1:
        return data, False
    body_start = start_idx + len(start_line)
    end_idx = _find_line(data, end_line, body_start)
    if end_idx != -1:
        after_idx = end_idx + len(end_line)
    else:
        end_idx = _find_line(data, end_line_eof, body_start)
        if end_idx == -1 or end_idx + len(end_line_eof) != len(data):
            return data, False
        after_idx = len(data)

    before = data[:start_idx]
    body = data[body_start:end_idx]
    after = data[after_idx:]

    if body.startswith(_ADDED_NL_MARKER) and before.endswith(b"\n"):
        if after == b"":
            before = before[:-1]
        elif after.startswith(_BLOCK_START_PREFIX) and b"\n" in after:
            nl = after.index(b"\n") + 1
            if not after[nl:].startswith(_ADDED_NL_MARKER):
                after = after[:nl] + _ADDED_NL_MARKER + after[nl:]
    return before + after, True


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".cgm-exclude-", delete=False) as fh:
            tmp_path = fh.name
            fh.write(data)
            fh.flush()
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def add_exclude_block(repo: Path, task_id: str, rel_paths: list[str]) -> None:
    """Append a task-scoped exclude block to <git-common-dir>/info/exclude."""
    if not rel_paths:
        return
    exclude_path = git_common_dir(repo) / "info" / "exclude"
    with _EXCLUDE_LOCK:
        orig = exclude_path.read_bytes() if exclude_path.exists() else b""
        base, _ = _strip_exclude_block(orig, task_id)
        added_nl = bool(base) and not base.endswith(b"\n")
        prefix = b"\n" if added_nl else b""
        body_lines = [_ADDED_NL_MARKER] if added_nl else []
        body_lines += [(_escape_gitignore(p) + "\n").encode("utf-8") for p in rel_paths]
        block = (
            prefix
            + f"# >>> claude-gemini-mcp {task_id}\n".encode("utf-8")
            + b"".join(body_lines)
            + f"# <<< claude-gemini-mcp {task_id}\n".encode("utf-8")
        )
        _atomic_write_bytes(exclude_path, base + block)


def remove_exclude_block(repo: Path, task_id: str) -> None:
    """Remove only this task's exclude block from <git-common-dir>/info/exclude."""
    exclude_path = git_common_dir(repo) / "info" / "exclude"
    with _EXCLUDE_LOCK:
        if not exclude_path.exists():
            return
        orig = exclude_path.read_bytes()
        updated, changed = _strip_exclude_block(orig, task_id)
        if changed:
            _atomic_write_bytes(exclude_path, updated)


def _long_path(path: Path) -> str:
    raw = os.path.abspath(path)
    if sys.platform != "win32" or raw.startswith("\\\\?\\"):
        return raw
    if raw.startswith("\\\\"):
        return "\\\\?\\UNC\\" + raw[2:]
    return "\\\\?\\" + raw


def _strip_long_prefix(path: str) -> str:
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path


def _has_contents(path: Path) -> bool:
    try:
        with os.scandir(_long_path(path)) as it:
            return any(True for _ in it)
    except OSError:
        return False


def _first_remaining(path: Path) -> str:
    target = _long_path(path)
    first_dir: str | None = None
    for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
        if filenames:
            return _strip_long_prefix(os.path.join(dirpath, filenames[0]))
        if first_dir is None and dirnames:
            first_dir = _strip_long_prefix(os.path.join(dirpath, dirnames[0]))
    return first_dir or str(path)


def _rmtree_worktree(wt: Path) -> str | None:
    """Force-delete wt via \\\\?\\ on Windows without following links; return first undeleted path."""
    target = _long_path(wt)
    if not os.path.exists(target) or links.is_dir_link(Path(target)):
        return None
    root_clean = _strip_long_prefix(target)
    first_file: str | None = None
    first_any: str | None = None

    def _on_error(func, path: str, _exc) -> None:
        nonlocal first_file, first_any
        try:
            if not links.is_dir_link(Path(path)):
                if sys.platform == "win32":
                    os.chmod(path, stat.S_IWRITE)
                else:
                    mode = os.lstat(path).st_mode
                    os.chmod(path, mode | stat.S_IWUSR | (stat.S_IXUSR if stat.S_ISDIR(mode) else 0))
            func(path)
            return
        except OSError:
            pass
        clean = _strip_long_prefix(path)
        if clean != root_clean:
            if first_any is None:
                first_any = clean
            if first_file is None and func is not os.rmdir:
                first_file = clean

    if sys.version_info >= (3, 12):
        shutil.rmtree(target, onexc=_on_error)
    else:
        shutil.rmtree(target, onerror=_on_error)
    return first_file or first_any


def remove_worktree(
    repo: Path,
    worktree: Path,
    branch: str,
    delete_branch: bool,
    link_dirs: list[str] | None = None,
) -> None:
    wt = Path(worktree)
    if wt.exists() and link_dirs:
        for rel in link_dirs:
            target = wt / rel
            try:
                links.remove_dir_link(target)
            except OSError as exc:
                raise GitError(f"no se pudo quitar el enlace '{rel}' en {wt}: {exc}") from exc
            if links.is_dir_link(target):
                raise GitError(f"el enlace '{rel}' sigue activo en {wt}; se aborta la eliminación del worktree")
    first_failed: str | None = None
    if wt.exists():
        # On Windows `git worktree remove` follows junctions and deletes the files they point to, even outside
        # the worktree; it also stops at paths over MAX_PATH. Never call it there.
        if sys.platform != "win32":
            _run(["worktree", "remove", "--force", str(wt)], repo, check=False)
        if wt.exists():
            first_failed = _rmtree_worktree(wt)
    _run(["worktree", "prune"], repo, check=False)
    if delete_branch:
        _run(["branch", "-D", branch], repo, check=False)
    try:
        wt.parent.rmdir()  # per-repo folder: only succeeds when this was its last worktree
    except OSError:
        pass
    if not links.is_dir_link(wt) and _has_contents(wt):
        blocker = first_failed or _first_remaining(wt)
        raise GitError(f"no se pudo eliminar el worktree {wt}: sigue bloqueado {blocker}")
