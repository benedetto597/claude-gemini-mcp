"""Shared state and helpers of every stage of the task lifecycle."""
from __future__ import annotations

import os
import subprocess
import threading
from pathlib import Path

from .. import git_ops
from ..artifacts import Artifact, collect_artifacts
from ..config import Settings
from ..models import Task, TaskStatus
from ..proc import ProcessGroup, pid_alive
from ..report import build_report
from ..store import TaskStore
from ..worker import AgentRunner, run_agent

REVIEWABLE = {TaskStatus.CHECKS_PASSED, TaskStatus.CHECKS_FAILED, TaskStatus.AGENT_ERROR, TaskStatus.CONFLICT}
FINAL = {TaskStatus.MERGED, TaskStatus.KEPT, TaskStatus.DISCARDED}


class ToolError(ValueError):
    """User-facing error: message is returned to Claude as-is."""


def _short_metrics(task: Task) -> str:
    m = task.metrics
    if m.iterations_used > 0:
        return (
            f"{m.iterations_used}iter {m.duration_s:.1f}s "
            f"{m.files_changed_count}arch (+{m.lines_added} −{m.lines_deleted})"
        )
    if task.history:
        return f"{len(task.history)}iter"
    return "0iter"


class OrchestratorCore:
    """State, locks and lookups shared by the stages; each stage subclasses the ones it calls."""

    def __init__(self, settings: Settings, store: TaskStore, agent_runner: AgentRunner = run_agent):
        self.settings = settings
        self.store = store
        self.agent_runner = agent_runner
        self._threads: dict[str, threading.Thread] = {}
        self._stops: dict[str, threading.Event] = {}
        self._procs: dict[str, subprocess.Popen] = {}
        self._groups: dict[str, ProcessGroup] = {}
        # Guards only short check-and-set transitions of task state (store + thread registry).
        # Never held while agy, checks or setup commands run.
        self._state_lock = threading.Lock()
        # Serializes git metadata writes on the *user's* repo (worktree add/remove, info/exclude,
        # squash merge) between parallel tasks of the same repo.
        self._repo_locks: dict[str, threading.Lock] = {}
        self._repo_locks_guard = threading.Lock()
        # Notified whenever a local task thread finishes (wait_task / wait_any / wait_all).
        self._changed = threading.Condition()
        self._active: set[str] = set()
        # finish_task(merge) integrations in progress: task id → (stop event, kill domain of agy/checks).
        self._merges: dict[str, tuple[threading.Event, ProcessGroup]] = {}

    def _get(self, task_id: str) -> Task:
        try:
            return self.store.get(task_id)
        except KeyError:
            raise ToolError(f"tarea no encontrada: {task_id}") from None

    def _validate_task_id(self, task_id: str) -> Task:
        if not task_id or "/" in task_id or "\\" in task_id or ".." in task_id:
            raise ToolError(f"task_id inválido: {task_id}")
        return self._get(task_id)

    def _active_config_path(self) -> Path:
        if self.settings.config_path is not None:
            return self.settings.config_path
        env = os.environ.get("CGM_CONFIG")
        return Path(env) if env else self.settings.data_dir / "config.toml"

    def _save_final_diff(self, task: Task) -> None:
        wt = Path(task.worktree_path)
        if not wt.exists():
            return
        try:
            base_ref = git_ops.net_base(wt, task.work_base or task.base_commit, task.base_branch)
            content = git_ops.full_diff(wt, base_ref)
            snapshot = self.settings.runs_dir / task.id / "final.diff"
            snapshot.parent.mkdir(parents=True, exist_ok=True)
            with snapshot.open("w", encoding="utf-8", newline="") as fh:
                fh.write(content)
        except (git_ops.GitError, OSError):
            pass

    def _repo_lock(self, repo: Path | str) -> threading.Lock:
        key = os.path.normcase(str(repo))
        with self._repo_locks_guard:
            return self._repo_locks.setdefault(key, threading.Lock())

    def _alive(self, task_id: str) -> bool:
        th = self._threads.get(task_id)
        return th is not None and th.is_alive()

    def _foreign_owner(self, task: Task) -> int | None:
        """PID of another live process running this task, if any."""
        if task.status == TaskStatus.RUNNING and task.owner_pid not in (None, os.getpid()) \
                and pid_alive(task.owner_pid):
            return task.owner_pid
        return None

    def _ensure_local(self, task: Task) -> None:
        pid = self._foreign_owner(task)
        if pid:
            raise ToolError(f"{task.id} está corriendo en otra sesión de Claude Code (pid {pid}); "
                            "gestiónala desde esa sesión o espera a que termine")

    def _report(self, task: Task, notes: list[str] | None = None) -> str:
        wt = Path(task.worktree_path)
        base_ref = task.work_base or task.base_commit
        files = git_ops.diff_stats(wt, base_ref) if wt.exists() else []
        artifacts: list[Artifact] = []
        if wt.exists():
            try:
                artifacts = collect_artifacts(wt, base_ref)
            except Exception:
                artifacts = []
        return build_report(task, files, self.settings.report_max_chars, notes, artifacts)
