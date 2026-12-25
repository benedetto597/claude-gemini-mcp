"""Review stage: the architect approves, rejects or sends the task back for another round."""
from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from .. import git_ops
from ..models import Feedback, TaskStatus
from .core import REVIEWABLE, ToolError
from .run import RunStage


class ReviewStage(RunStage):
    def submit_review(
        self, task_id: str, verdict: Literal["approve", "revise", "reject"],
        ac_results: dict[str, Literal["pass", "fail"]] | None = None,
        feedback: list[dict] | None = None, extra_rounds: int = 0, wait_seconds: float = 540,
    ) -> str:
        with self._state_lock:
            task = self._get(task_id)
            if self._alive(task_id) or task.status not in REVIEWABLE:
                raise ToolError(f"submit_review no aplica en estado {task.status.value}")
            for ac_id, result in (ac_results or {}).items():
                try:
                    ac = task.ac(ac_id)
                except KeyError:
                    raise ToolError(f"AC desconocido: {ac_id}") from None
                if ac.type != "review":
                    raise ToolError(f"{ac_id} es tipo command: solo los checks lo marcan")
                ac.status = result

            if verdict == "approve":
                pending = [ac.id for ac in task.acceptance_criteria if ac.status != "pass"]
                if pending or task.status == TaskStatus.CONFLICT:
                    self.store.save(task)
                    raise ToolError("no se puede aprobar; ACs sin pass: " + (", ".join(pending) or "conflicto pendiente"))
                task.status = TaskStatus.APPROVED
                self.store.save(task)
                return f"{task_id}: approved. Llama finish_task (merge|keep|discard)."
            if verdict == "reject":
                task.status = TaskStatus.REJECTED
                self.store.save(task)
                return f"{task_id}: rejected. Llama finish_task (keep|discard) para limpiar el worktree."
            if verdict != "revise":
                raise ToolError(f"verdict inválido: {verdict}")

            task.max_outer_rounds += max(0, extra_rounds)
            if task.outer_round >= task.max_outer_rounds:
                self.store.save(task)
                return (f"{task_id}: budget_exhausted ({task.outer_round}/{task.max_outer_rounds} rondas). "
                        "Decide reject, o revise con extra_rounds>0.")
            try:
                fb = [Feedback.model_validate(f) for f in (feedback or [])]
            except ValidationError as exc:
                raise ToolError(f"feedback inválido: {exc.errors()[0].get('msg')}") from None
            if task.conflict_files:
                wt = Path(task.worktree_path)
                if git_ops.merge_head(wt) is None and git_ops.merge_base_into(
                        wt, task.base_branch, abort_on_conflict=False):
                    task.conflict_files = []  # the base branch merged cleanly this time
            if task.conflict_files:
                task.conflict_files = git_ops.conflicted_files(Path(task.worktree_path)) or task.conflict_files
                fb.insert(0, Feedback(comment=(
                    f"Hay un merge en curso con '{task.base_branch}' con conflictos en: "
                    f"{', '.join(task.conflict_files)}. Resuelve el conflicto en esos archivos eliminando "
                    "los marcadores <<<<<<< ======= >>>>>>> y conservando ambas intenciones.")))
                task.conflict_files = []
            task.feedback = fb
            task.outer_round += 1
            task.iteration_offset = 0
            for ac in task.acceptance_criteria:
                if ac.type == "review":
                    ac.status = "pending"
            task.status = TaskStatus.RUNNING
            self.store.save(task)
            self._start(task)
        return self.wait_task(task_id, wait_seconds)
