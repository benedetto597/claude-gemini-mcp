"""Inner loop: Gemini works, deterministic checks judge, repeat within budget."""
from __future__ import annotations

import dataclasses
import subprocess
import time
from fnmatch import fnmatch
from pathlib import Path
from typing import Callable

from . import git_ops
from .checks import run_checks
from .config import Settings
from .models import IterationRecord, Task, TaskMetrics, TaskStatus, _now
from .store import TaskStore
from .worker import AgentRunner, render_prompt, run_agent


def _safe_diff_counts(wt: Path, from_ref: str, to_ref: str = "HEAD") -> tuple[int, int, int]:
    try:
        stats = git_ops.diff_stats(wt, from_ref, to_ref)
    except (git_ops.GitError, OSError):
        return 0, 0, 0
    return len(stats), sum(s.added for s in stats), sum(s.deleted for s in stats)


def _update_task_metrics(task: Task, wt: Path) -> None:
    history = task.history
    if not history:
        task.metrics = TaskMetrics()
        return
    base_ref = git_ops.net_base(wt, task.work_base or task.base_commit, task.base_branch)
    files_count, added, deleted = _safe_diff_counts(wt, base_ref)
    started_at = next((h.started_at for h in history if h.started_at), None)
    finished_at = next((h.finished_at for h in reversed(history) if h.finished_at), None)
    total_duration = round(sum(h.duration_s or 0.0 for h in history), 3)
    task.metrics = TaskMetrics(
        started_at=started_at,
        finished_at=finished_at,
        duration_s=total_duration,
        iterations_used=len(history),
        rounds_used=len({h.round for h in history}),
        files_changed_count=files_count,
        lines_added=added,
        lines_deleted=deleted,
    )


def matches_protected(path: str, patterns: list[str]) -> bool:
    path = path.replace("\\", "/")
    for pat in patterns:
        pat = pat.replace("\\", "/")
        if path == pat or fnmatch(path, pat):
            return True
        if path.startswith(pat.rstrip("/") + "/"):
            return True
    return False


def _failures(task: Task) -> dict[str, str]:
    return {ac.id: ac.last_output for ac in task.acceptance_criteria
            if ac.type == "command" and ac.status == "fail"}


def resolve_model(task: Task, settings: Settings, iteration: int) -> str | None:
    normal = task.model or settings.model or None
    if not task.fallback_model or iteration < 3:
        return normal
    failed_iters = {
        h.iteration for h in task.history
        if h.round == task.outer_round and h.iteration in (1, 2) and h.agent_ok and h.failed_acs
    }
    if failed_iters == {1, 2}:
        return task.fallback_model
    return normal


def run_inner_loop(
    task: Task,
    settings: Settings,
    store: TaskStore,
    agent_runner: AgentRunner = run_agent,
    on_start: Callable[[subprocess.Popen], None] | None = None,
    should_stop: Callable[[], bool] = lambda: False,
) -> Task:
    wt = Path(task.worktree_path)
    rnd = task.outer_round
    task.status = TaskStatus.RUNNING
    task.last_error = ""
    store.save(task)
    done_in_round = sum(1 for h in task.history if h.round == rnd)

    for i in range(done_in_round + 1, task.max_inner_iterations + 1):
        if should_stop():
            task.status = TaskStatus.INTERRUPTED
            store.save(task)
            return task
        before = git_ops.head_commit(wt)
        prompt = render_prompt(task, _failures(task), settings.prompt_template)
        log = settings.runs_dir / task.id / f"r{rnd}-i{i}.log"
        model = resolve_model(task, settings, i)
        task.model_used = model
        store.save(task)
        iter_settings = dataclasses.replace(settings, model=model)
        iter_started_at = _now()
        t0 = time.monotonic()
        res = agent_runner(task, prompt, iter_settings, log, on_start)

        if should_stop() or not res.ok:
            iter_finished_at = _now()
            iter_duration_s = round(time.monotonic() - t0, 3)
            git_ops.commit_all(wt, f"gemini: r{rnd} i{i} (incompleto)", task.local_only_paths)
            f_count, l_add, l_del = _safe_diff_counts(wt, before)
            task.history.append(IterationRecord(
                round=rnd, iteration=i, commit=None, agent_ok=False,
                summary=res.summary or ("interrumpida" if should_stop() else ""),
                open_questions=res.open_questions,
                model_used=model,
                started_at=iter_started_at,
                finished_at=iter_finished_at,
                duration_s=iter_duration_s,
                files_changed_count=f_count,
                lines_added=l_add,
                lines_deleted=l_del,
            ))
            _update_task_metrics(task, wt)
            if should_stop():
                task.status = TaskStatus.INTERRUPTED
            else:
                task.status = TaskStatus.AGENT_ERROR
                task.last_error = res.error
            store.save(task)
            return task

        git_ops.commit_all(wt, f"gemini: r{rnd} i{i}", task.local_only_paths)
        violations = [p for p in git_ops.changed_files(wt, before)
                      if matches_protected(p, task.protected_paths)]
        if violations:
            git_ops.restore_paths(wt, violations, before)
            git_ops.commit_all(wt, f"revert protected paths (r{rnd} i{i})", task.local_only_paths)
        after = git_ops.head_commit(wt)

        run_checks(task.acceptance_criteria, wt, settings.ac_shell, settings.bash_path, on_start)
        if should_stop():
            task.status = TaskStatus.INTERRUPTED
            store.save(task)
            return task
        iter_finished_at = _now()
        iter_duration_s = round(time.monotonic() - t0, 3)
        f_count, l_add, l_del = _safe_diff_counts(wt, before, after)
        failed = [ac.id for ac in task.acceptance_criteria if ac.type == "command" and ac.status == "fail"]
        task.history.append(IterationRecord(
            round=rnd, iteration=i, commit=after if after != before else None, agent_ok=True,
            summary=res.summary, failed_acs=failed, protected_violations=violations,
            open_questions=res.open_questions,
            model_used=model,
            started_at=iter_started_at,
            finished_at=iter_finished_at,
            duration_s=iter_duration_s,
            files_changed_count=f_count,
            lines_added=l_add,
            lines_deleted=l_del,
        ))
        _update_task_metrics(task, wt)
        if not failed:
            task.status = TaskStatus.CHECKS_PASSED
            store.save(task)
            return task
        store.save(task)

    task.status = TaskStatus.CHECKS_FAILED
    store.save(task)
    return task
