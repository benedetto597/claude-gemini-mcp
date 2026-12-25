"""Wait stage: block until tasks (local or of another session) stop running."""
from __future__ import annotations

import os
import time

from ..models import Task, TaskStatus
from .core import OrchestratorCore, ToolError, _short_metrics

MAX_WAIT_IDS = 32
FOREIGN_POLL_S = 2.0  # tasks owned by another session cannot notify us: poll the store


class WaitStage(OrchestratorCore):
    def wait_task(self, task_id: str, wait_seconds: float = 540) -> str:
        task = self._get(task_id)
        th = self._threads.get(task_id)
        if th is not None:
            th.join(timeout=max(0.0, wait_seconds))
            if th.is_alive():
                task = self._get(task_id)
                it = sum(1 for h in task.history if h.round == task.outer_round) + 1
                return (f"task {task_id}: running (ronda {task.outer_round}, iter {it}). "
                        "Llama wait_task de nuevo.")
        task = self._get(task_id)
        pid = self._foreign_owner(task)
        if pid:
            return f"task {task_id}: running en otra sesión de Claude Code (pid {pid})."
        return self._report(task)

    def _wait_ids(self, task_ids: list[str]) -> list[str]:
        ids = list(dict.fromkeys(task_ids or []))
        if not ids:
            raise ToolError("task_ids no puede estar vacío")
        if len(ids) > MAX_WAIT_IDS:
            raise ToolError(f"máximo {MAX_WAIT_IDS} tareas por espera (recibidas {len(ids)})")
        for tid in ids:
            self._validate_task_id(tid)
        return ids

    def _settled(self, task: Task) -> bool:
        """True when the task is not running here nor in another live session."""
        if task.id in self._active or self._foreign_owner(task) is not None:
            return False
        # running + owned by us but not yet registered: run_task/retry_task is starting it right now
        return not (task.status == TaskStatus.RUNNING and task.owner_pid == os.getpid())

    def _status_line(self, task: Task) -> str:
        if task.id in self._active:
            it = sum(1 for h in task.history if h.round == task.outer_round) + 1
            state = f"running (ronda {task.outer_round}, iter {it})"
        elif (pid := self._foreign_owner(task)) is not None:
            state = f"running en otra sesión (pid {pid})"
        else:
            state = task.status.value
            if task.status == TaskStatus.AGENT_ERROR and "timeout" in task.last_error:
                state += " (timeout)"
        return f"{task.id}  {state:<28} {_short_metrics(task)}  {task.title[:60]}"

    def _wait_until(self, ids: list[str], done, wait_seconds: float) -> dict[str, Task]:
        deadline = time.monotonic() + max(0.0, wait_seconds)
        with self._changed:
            while True:
                tasks = {tid: self._get(tid) for tid in ids}
                settled = [tid for tid, t in tasks.items() if self._settled(t)]
                remaining = deadline - time.monotonic()
                if done(settled) or remaining <= 0:
                    return tasks
                foreign = any(self._foreign_owner(t) for t in tasks.values())
                self._changed.wait(timeout=min(remaining, FOREIGN_POLL_S) if foreign else remaining)

    def wait_any(self, task_ids: list[str], wait_seconds: float = 540) -> str:
        ids = self._wait_ids(task_ids)
        tasks = self._wait_until(ids, lambda settled: bool(settled), wait_seconds)
        settled = [tid for tid in ids if self._settled(tasks[tid])]
        running = [tid for tid in ids if tid not in settled]
        if not settled:
            lines = [f"wait_any: ninguna de {len(ids)} terminó en {wait_seconds:g}s. Llama wait_any de nuevo."]
            lines += [self._status_line(tasks[tid]) for tid in ids]
            return "\n".join(lines)
        lines = [f"wait_any: {len(settled)} lista(s) para revisar · {len(running)} corriendo"]
        for tid in settled:
            lines.append(f"\n=== {tid} · {tasks[tid].status.value} ===")
            lines.append(self._report(tasks[tid]))
        if running:
            lines.append("\n--- resto ---")
            lines += [self._status_line(tasks[tid]) for tid in running]
            lines.append(f"Siguiente: wait_any({running}) tras revisar las listas.")
        return "\n".join(lines)

    def wait_all(self, task_ids: list[str], wait_seconds: float = 540) -> str:
        ids = self._wait_ids(task_ids)
        tasks = self._wait_until(ids, lambda settled: len(settled) == len(ids), wait_seconds)
        settled = [tid for tid in ids if self._settled(tasks[tid])]
        lines = [self._status_line(tasks[tid]) for tid in ids]
        if len(settled) < len(ids):
            pending = [tid for tid in ids if tid not in settled]
            return "\n".join([
                f"wait_all: {len(settled)}/{len(ids)} terminadas tras {wait_seconds:g}s; "
                f"corriendo: {', '.join(pending)}. Llama wait_all de nuevo (o wait_any para revisar ya).",
                *lines,
            ])
        out = [f"wait_all: {len(ids)}/{len(ids)} terminadas", *lines]
        for tid in ids:
            out.append(f"\n=== {tid} · {tasks[tid].status.value} ===")
            out.append(self._report(tasks[tid]))
        return "\n".join(out)
