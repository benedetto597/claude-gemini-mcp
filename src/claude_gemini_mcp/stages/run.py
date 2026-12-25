"""Run stage: start, resume and stop the background inner loop of a task."""
from __future__ import annotations

import os
import subprocess
import threading
from pathlib import Path

from .. import git_ops
from ..loop import run_inner_loop
from ..models import Feedback, Task, TaskStatus
from ..proc import ProcessGroup, kill_tree
from .core import REVIEWABLE, ToolError
from .wait import WaitStage

RETRYABLE = {TaskStatus.AGENT_ERROR, TaskStatus.CHECKS_FAILED, TaskStatus.INTERRUPTED, TaskStatus.RUNNING}
RETRY_NOTE = (
    "Reanudación: la rama ya contiene trabajo parcial de intentos anteriores; "
    "revísalo y continúa desde ahí sin empezar de cero."
)


class RunStage(WaitStage):
    def _start(self, task: Task, save: bool = True) -> None:
        if save:
            task.owner_pid = os.getpid()
            self.store.save(task)
        stop = threading.Event()
        group = ProcessGroup()

        def _on_start(p: subprocess.Popen) -> None:
            # The process is still suspended here (see proc.run_process): join the task's kill
            # domain before it can spawn anything.
            self._procs[task.id] = p
            group.add(p)
            if stop.is_set():  # cancelled between CreateProcess and here
                group.terminate()

        def _target() -> None:
            try:
                run_inner_loop(
                    self.store.get(task.id), self.settings, self.store, self.agent_runner,
                    on_start=_on_start, should_stop=stop.is_set,
                )
            except Exception as exc:  # noqa: BLE001 - surface any internal failure to Claude
                t = self.store.get(task.id)
                t.status = TaskStatus.AGENT_ERROR
                t.last_error = f"error interno: {type(exc).__name__}: {exc}"
                self.store.save(t)
            finally:
                self._procs.pop(task.id, None)
                group.close()
                with self._changed:
                    self._active.discard(task.id)
                    self._changed.notify_all()

        th = threading.Thread(target=_target, name=f"cgm-{task.id}", daemon=True)
        self._stops[task.id] = stop
        self._groups[task.id] = group
        self._threads[task.id] = th
        with self._changed:
            self._active.add(task.id)
        th.start()

    def run_task(self, task_id: str, wait_seconds: float = 540) -> str:
        with self._state_lock:
            task = self._get(task_id)
            if self._alive(task_id):
                raise ToolError(f"{task_id} ya está corriendo; usa wait_task")
            self._ensure_local(task)
            if task.status == TaskStatus.CREATED:
                task.outer_round = max(task.outer_round, 1)
            elif task.status not in (TaskStatus.INTERRUPTED, TaskStatus.RUNNING):
                hint = " (usa submit_review con verdict='revise')" if task.status in REVIEWABLE else ""
                raise ToolError(f"run_task no aplica en estado {task.status.value}{hint}")
            task.status = TaskStatus.RUNNING
            self.store.save(task)
            self._start(task)
        return self.wait_task(task_id, wait_seconds)

    def retry_task(
        self,
        task_id: str,
        extra_instructions: str | None = None,
        reset_budget: bool = False,
        wait_seconds: float = 540,
    ) -> str:
        with self._state_lock:
            task = self._get(task_id)
            if self._alive(task_id):
                raise ToolError(f"{task_id} ya está corriendo; usa wait_task")
            self._ensure_local(task)
            if task.status not in RETRYABLE:
                hint = " (usa run_task)" if task.status == TaskStatus.CREATED else ""
                raise ToolError(f"retry_task no aplica en estado {task.status.value}{hint}")
            wt = Path(task.worktree_path)
            if not wt.is_dir():
                raise ToolError(f"el worktree de {task_id} no existe: {wt}")
            try:
                branch = git_ops.current_branch(wt)
            except (git_ops.GitError, OSError) as exc:
                raise ToolError(f"no se pudo comprobar la rama del worktree de {task_id}: {exc}") from None
            if branch != task.branch:
                raise ToolError(
                    f"el worktree de {task_id} está en la rama '{branch}', se esperaba '{task.branch}'"
                )
            effective_round = max(task.outer_round, 1)
            done_in_round = sum(1 for h in task.history if h.round == effective_round)
            limit = task.iteration_offset + task.max_inner_iterations
            if done_in_round >= limit and not reset_budget:
                raise ToolError(
                    f"{task_id} no tiene iteraciones restantes en la ronda {effective_round} "
                    f"({done_in_round}/{limit}); usa retry_task con reset_budget=True o submit_review(revise)"
                )

            expected_status = task.status
            expected_pid = task.owner_pid
            expected_updated_at = task.updated_at

            task.outer_round = effective_round
            if reset_budget:
                task.iteration_offset = done_in_round
            if not any(f.ac_id is None and f.comment == RETRY_NOTE for f in task.feedback):
                task.feedback.append(Feedback(ac_id=None, comment=RETRY_NOTE))
            hint_text = (extra_instructions or "").strip()
            if hint_text:
                task.feedback.append(Feedback(ac_id=None, comment=hint_text))
            for ac in task.acceptance_criteria:
                if ac.type == "review":
                    ac.status = "pending"
            task.status = TaskStatus.RUNNING
            task.owner_pid = os.getpid()
            if not self.store.claim(task, expected_status, expected_pid, expected_updated_at):
                raise ToolError(f"{task_id} ya fue reclamada por otra sesión o cambió de estado")
            self._start(task, save=False)
        return self.wait_task(task_id, wait_seconds)

    def _stop_task(self, task_id: str) -> None:
        stop = self._stops.get(task_id)
        if stop:
            stop.set()
        group = self._groups.get(task_id)
        killed = group is not None and group.strict and group.terminate()
        proc = self._procs.get(task_id)
        if not killed and proc and proc.poll() is None:
            kill_tree(proc.pid)  # fallback: tree by PID (cannot reach orphans)
        th = self._threads.get(task_id)
        if th:
            th.join(timeout=15)
