"""Finish stage: merge, keep or discard a task and clean up its worktree."""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Literal

from .. import git_ops
from ..models import Task, TaskStatus
from ..proc import ProcessGroup
from .core import FINAL, ToolError
from .integrate import IntegrateStage, _MergeCtx
from .run import RunStage


class FinishStage(IntegrateStage, RunStage):
    def _remove_worktree(self, task: Task, delete_branch: bool) -> None:
        repo, wt = Path(task.repo_path), Path(task.worktree_path)
        with self._repo_lock(repo):
            try:
                git_ops.remove_worktree(repo, wt, task.branch, delete_branch=delete_branch,
                                        link_dirs=task.link_dirs)
            except (git_ops.GitError, OSError) as exc:
                raise ToolError(
                    f"no se pudo eliminar el worktree de {task.id} (puedes reintentar finish_task): {exc}"
                ) from None
            try:
                git_ops.remove_exclude_block(repo, task.id)
            except (git_ops.GitError, OSError) as exc:
                raise ToolError(
                    f"no se pudo limpiar info/exclude de {task.id} (puedes reintentar finish_task): {exc}"
                ) from None

    def finish_task(
        self, task_id: str, action: Literal["merge", "keep", "discard"], auto_resolve_conflicts: bool = True,
    ) -> str:
        task = self._get(task_id)
        if task.status in FINAL:
            raise ToolError(f"{task_id} ya está cerrada ({task.status.value})")
        if task_id in self._merges:
            raise ToolError(f"{task_id}: hay un merge en curso (rebase/resolución de conflictos); espera a que termine")
        self._ensure_local(task)
        repo, wt = Path(task.repo_path), Path(task.worktree_path)
        if action == "discard":
            self._stop_task(task_id)
            task = self._get(task_id)
            self._save_final_diff(task)
            self._remove_worktree(task, delete_branch=True)
            task.status = TaskStatus.DISCARDED
            self.store.save(task)
            return f"{task_id}: discarded (worktree y rama {task.branch} eliminados)."
        if self._alive(task_id):
            raise ToolError(f"{task_id} está corriendo; espera o usa discard")
        if action == "keep":
            self._save_final_diff(task)
            self._remove_worktree(task, delete_branch=False)
            task.status = TaskStatus.KEPT
            self.store.save(task)
            return f"{task_id}: kept. La rama {task.branch} queda en tu repo; worktree eliminado."
        if action != "merge":
            raise ToolError(f"acción inválida: {action}")
        if task.status != TaskStatus.APPROVED:
            raise ToolError(f"merge requiere estado approved (actual: {task.status.value})")
        if git_ops.current_branch(repo) != task.base_branch or not git_ops.is_clean(repo):
            return (f"{task_id}: merge_blocked. Tu repo debe estar limpio y en la rama '{task.base_branch}' "
                    f"(actual: '{git_ops.current_branch(repo)}', limpio: {git_ops.is_clean(repo)}). No se tocó nada.")
        with self._state_lock:
            if task_id in self._merges:
                raise ToolError(f"{task_id}: ya hay un merge en curso")
            stop, group = threading.Event(), ProcessGroup()
            self._merges[task_id] = (stop, group)
        try:
            return self._merge(task, repo, wt, auto_resolve_conflicts, stop, group)
        finally:
            with self._state_lock:
                self._merges.pop(task_id, None)
            group.close()

    def _merge(self, task: Task, repo: Path, wt: Path, auto_resolve: bool,
               stop: threading.Event, group: ProcessGroup) -> str:
        task_id = task.id
        self._save_final_diff(task)
        try:
            onto = git_ops.rev_parse(repo, task.base_branch)
        except git_ops.GitError as exc:
            return f"{task_id}: merge_blocked (no se pudo resolver '{task.base_branch}': {exc}). No se tocó nada."
        git_ops.abort_rebase(wt)  # leftover of an interrupted merge
        notes: list[str] = []
        if not git_ops.is_ancestor(wt, onto, "HEAD"):
            ctx = _MergeCtx(task, wt, onto, stop, group)
            early = self._integrate_base(ctx, auto_resolve)
            if early is not None:
                return early
            notes = ctx.notes
        body = "\n".join(f"- {ac.id} [{ac.type}] {ac.status}: {ac.description}" for ac in task.acceptance_criteria)
        prefix = "".join(f"{n}\n" for n in notes)
        with self._repo_lock(repo):
            if git_ops.current_branch(repo) != task.base_branch or not git_ops.is_clean(repo):
                return f"{prefix}{task_id}: merge_blocked. Tu repo cambió durante la integración. No se creó commit."
            if git_ops.rev_parse(repo, task.base_branch) != onto:
                return (f"{prefix}{task_id}: merge_blocked. '{task.base_branch}' avanzó durante la integración; "
                        "vuelve a llamar finish_task(merge). No se creó commit.")
            if git_ops.head_commit(wt) == onto:
                sha = None  # the base branch already contains every change of the task
            else:
                try:
                    sha = git_ops.squash_merge(repo, task.branch, f"{task.title} ({task.branch})\n\n{body}")
                except git_ops.GitError as exc:
                    return f"{prefix}{task_id}: merge_blocked ({exc}). No se creó commit."
        task.status = TaskStatus.MERGED
        self.store.save(task)
        head = (f"{prefix}{task_id}: merged en '{task.base_branch}' como {sha[:10]} (squash)." if sha else
                f"{prefix}{task_id}: merged sin commit: '{task.base_branch}' ya contenía todos los cambios.")
        try:
            with self._repo_lock(repo):
                git_ops.remove_worktree(repo, wt, task.branch, delete_branch=True, link_dirs=task.link_dirs)
        except (git_ops.GitError, OSError) as exc:
            return f"{head} Aviso: el worktree ({wt}) y la rama {task.branch} quedaron sin eliminar: {exc}"
        try:
            with self._repo_lock(repo):
                git_ops.remove_exclude_block(repo, task.id)
        except (git_ops.GitError, OSError) as exc:
            return f"{head} Worktree y rama eliminados. Aviso: no se pudo limpiar info/exclude: {exc}"
        return f"{head} Worktree y rama eliminados."
