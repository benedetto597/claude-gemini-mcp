"""Integrate stage: rebase an approved task onto an advanced base branch, resolving conflicts with agy."""
from __future__ import annotations

import dataclasses
import subprocess
import threading
from pathlib import Path

from .. import git_ops
from ..checks import run_checks, tail
from ..loop import _failures, matches_protected
from ..models import Task, TaskStatus
from ..proc import ProcessGroup
from ..worker import render_resolve_prompt
from .core import OrchestratorCore

MERGE_RESOLVE_ATTEMPTS = 2  # agy rounds allowed to resolve rebase conflicts in finish_task(merge)


class _MergeCtx:
    """State of one finish_task(merge) integration: what to restore if it has to be aborted."""

    def __init__(self, task: Task, wt: Path, onto: str, stop: threading.Event, group: ProcessGroup):
        self.task, self.wt, self.onto, self.stop, self.group = task, wt, onto, stop, group
        self.pre_head = git_ops.head_commit(wt)
        self.untracked_before = set(git_ops.untracked_paths(wt))
        self.acs_before = [ac.model_copy(deep=True) for ac in task.acceptance_criteria]
        self.base_before = (task.base_commit, task.work_base)
        self.notes: list[str] = []

    def on_start(self, p: subprocess.Popen) -> None:
        self.group.add(p)
        if self.stop.is_set():
            self.group.terminate()


class IntegrateStage(OrchestratorCore):
    def _merge_checks(self, ctx: _MergeCtx) -> list[str]:
        task = ctx.task
        run_checks(task.acceptance_criteria, ctx.wt, self.settings.ac_shell, self.settings.bash_path, ctx.on_start)
        return [ac.id for ac in task.acceptance_criteria if ac.type == "command" and ac.status == "fail"]

    def _integrate_base(self, ctx: _MergeCtx, auto_resolve: bool) -> str | None:
        """Squash the branch onto its merge-base, rebase it onto ctx.onto and re-run the command ACs.

        Conflicts go to a special agy round (up to MERGE_RESOLVE_ATTEMPTS). Returns None when the worktree
        is ready for the squash merge (ctx.notes explains how), else the finish_task message."""
        task, wt, onto = ctx.task, ctx.wt, ctx.onto
        base = task.base_branch
        mb = git_ops.merge_base(wt, "HEAD", onto)
        if mb is None:
            return f"{task.id}: merge_blocked ({task.branch} no comparte historia con '{base}'). No se tocó nada."
        try:
            git_ops.squash_onto(wt, mb, f"{task.title} ({task.branch})")
            ok, out = git_ops.start_rebase(wt, onto)
        except git_ops.GitError as exc:
            ok, out = False, str(exc)
        if ok:
            task.base_commit = task.work_base = onto
            failed = self._merge_checks(ctx)
            if failed:
                task.status = TaskStatus.CHECKS_FAILED
                self.store.save(task)
                return self._report(task, [
                    f"Tras integrar '{base}' (rebase limpio sobre {onto[:10]}) fallan: {', '.join(failed)}. "
                    "La rama quedó rebasada; usa submit_review(revise) para que Gemini lo arregle."])
            self.store.save(task)
            ctx.notes.append(f"Rebase limpio sobre '{base}' ({onto[:10]}); ACs command re-ejecutados: pass.")
            return None

        conflicts = git_ops.conflicted_files(wt)
        if not conflicts:
            self._restore_pre_merge(ctx)
            return (f"{task.id}: merge_blocked (git rebase {base} falló: {tail(out, 5)}). "
                    "Worktree restaurado; no se creó commit.")
        protected = [p for p in conflicts if matches_protected(p, task.protected_paths)]
        if protected:
            return self._abort_integration(ctx, conflicts, (
                f"hay conflictos en rutas protegidas ({', '.join(protected)}); no se delegan a Gemini"))
        if not auto_resolve:
            return self._abort_integration(ctx, conflicts, "auto_resolve_conflicts=False")

        snapshot = self._protected_snapshot(task, wt)
        failures: dict[str, str] = {}
        problem = ""
        violations: list[str] = []
        logs: list[str] = []
        for attempt in range(1, MERGE_RESOLVE_ATTEMPTS + 1):
            if not git_ops.rebase_in_progress(wt) and not git_ops.is_ancestor(wt, onto, "HEAD"):
                git_ops.start_rebase(wt, onto)  # the previous attempt dropped the rebase: start over
            pending = git_ops.conflicted_files(wt) or conflicts
            prompt = render_resolve_prompt(task, onto, pending, failures, problem, attempt, MERGE_RESOLVE_ATTEMPTS)
            log = self.settings.runs_dir / task.id / f"merge-r{max(task.outer_round, 1)}-a{attempt}.log"
            logs.append(str(log))
            res = self._run_resolver(ctx, prompt, log, attempt)
            if ctx.stop.is_set():
                return self._abort_integration(ctx, conflicts, "merge interrumpido (cierre del servidor)")
            violations += [v for v in self._enforce_snapshot(task, wt, snapshot) if v not in violations]
            problem = self._finish_rebase_step(wt, onto, conflicts)
            failures = {}
            if not problem:
                git_ops.commit_all(wt, f"gemini: resolución de conflictos con {base} (intento {attempt})",
                                   task.local_only_paths)
                failed = self._merge_checks(ctx)
                if not failed:
                    task.base_commit = task.work_base = onto
                    self.store.save(task)
                    ctx.notes.append(
                        f"Rebase sobre '{base}' ({onto[:10]}) con conflictos en {', '.join(conflicts)}: resueltos "
                        f"por Gemini en {attempt} intento(s); ACs command re-ejecutados: pass. Log: {log}")
                    if violations:
                        ctx.notes.append("Se revirtieron cambios de Gemini en rutas protegidas: "
                                         + ", ".join(violations))
                    return None
                failures = _failures(task)
                problem = f"fallan los ACs {', '.join(failed)} tras resolver"
            if not res.ok:
                problem += f" (agy: {res.error})"
        reason = f"tras {MERGE_RESOLVE_ATTEMPTS} intentos de Gemini: {problem}"
        if violations:
            reason += f"; además intentó modificar rutas protegidas: {', '.join(violations)}"
        return self._abort_integration(ctx, conflicts, f"{reason}. Logs: {', '.join(logs)}")

    def _run_resolver(self, ctx: _MergeCtx, prompt: str, log: Path, attempt: int):
        task = ctx.task
        normal = task.model or self.settings.model or None
        model = (task.fallback_model or normal) if attempt > 1 else normal
        settings = dataclasses.replace(self.settings, model=model,
                                       agent_env={**self.settings.agent_env, **git_ops.NO_EDITOR_ENV})
        return self.agent_runner(task, prompt, settings, log, ctx.on_start)

    @staticmethod
    def _finish_rebase_step(wt: Path, onto: str, conflicts: list[str]) -> str:
        """Complete the rebase step Gemini left (stage + continue). Returns '' or what is still wrong."""
        if git_ops.rebase_in_progress(wt):
            unmerged = git_ops.conflicted_files(wt)
            marked = [p for p in dict.fromkeys([*conflicts, *unmerged]) if git_ops.has_conflict_markers(wt / p)]
            if marked:
                return f"quedan marcadores de conflicto en: {', '.join(marked)}"
            git_ops.stage_paths(wt, unmerged)
            ok, out = git_ops.continue_rebase(wt)
            if not ok:
                still = git_ops.conflicted_files(wt)
                if still:
                    return f"git rebase --continue dejó conflictos en: {', '.join(still)}"
                return f"git rebase --continue falló: {tail(out, 5)}"
        if not git_ops.is_ancestor(wt, onto, "HEAD"):
            return f"el rebase se abortó o la rama no contiene {onto[:10]}"
        marked = [p for p in conflicts if git_ops.has_conflict_markers(wt / p)]
        if marked:
            return f"quedan marcadores de conflicto en: {', '.join(marked)}"
        return ""

    @staticmethod
    def _protected_files(task: Task, wt: Path) -> list[str]:
        local = task.local_only_paths
        paths = [*git_ops.tracked_files(wt), *(u.rstrip("/") for u in git_ops.untracked_paths(wt))]
        return [p for p in dict.fromkeys(paths)
                if matches_protected(p, task.protected_paths) and not matches_protected(p, local)]

    def _protected_snapshot(self, task: Task, wt: Path) -> dict[str, bytes]:
        """Protected files as git left them when the rebase stopped (none of them is conflicted)."""
        if not task.protected_paths:
            return {}
        snap: dict[str, bytes] = {}
        for rel in self._protected_files(task, wt):
            f = wt / rel
            if f.is_file():
                snap[rel] = f.read_bytes()
        return snap

    def _enforce_snapshot(self, task: Task, wt: Path, snap: dict[str, bytes]) -> list[str]:
        """Undo any change the resolver made to protected paths; returns the paths it touched."""
        if not task.protected_paths:
            return []
        changed: list[str] = []
        for rel in dict.fromkeys([*snap, *self._protected_files(task, wt)]):
            f = wt / rel
            if rel in snap:
                if f.is_file() and f.read_bytes() == snap[rel]:
                    continue
                if f.is_dir():
                    git_ops.remove_path(f)
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(snap[rel])
            elif f.exists():
                git_ops.remove_path(f)
            else:
                continue
            changed.append(rel)
        if changed and git_ops.rebase_in_progress(wt):
            unmerged = set(git_ops.conflicted_files(wt))
            git_ops.stage_paths(wt, [c for c in changed if c not in unmerged])
        return changed

    def _restore_pre_merge(self, ctx: _MergeCtx) -> None:
        """Back to the exact pre-merge state: history, tracked files, AC results; drop new untracked files."""
        wt = ctx.wt
        git_ops.abort_rebase(wt)
        git_ops.reset_hard(wt, ctx.pre_head)
        for rel in git_ops.untracked_paths(wt):
            if rel not in ctx.untracked_before and not matches_protected(rel.rstrip("/"), ctx.task.local_only_paths):
                git_ops.remove_path(wt / rel.rstrip("/"))
        ctx.task.acceptance_criteria = ctx.acs_before
        ctx.task.base_commit, ctx.task.work_base = ctx.base_before

    def _abort_integration(self, ctx: _MergeCtx, conflicts: list[str], reason: str) -> str:
        task = ctx.task
        self._restore_pre_merge(ctx)
        task.conflict_files = list(conflicts)
        task.status = TaskStatus.CONFLICT
        self.store.save(task)
        return (
            f"{task.id}: conflict al hacer rebase sobre '{task.base_branch}' ({ctx.onto[:10]}).\n"
            f"Archivos en conflicto: {', '.join(conflicts)}\n"
            f"Motivo: {reason}.\n"
            f"Se ejecutó git rebase --abort: el worktree quedó limpio en su estado previo al merge "
            f"({ctx.pre_head[:10]}); tu rama '{task.base_branch}' no se tocó.\n"
            "Decide: submit_review(verdict='revise', feedback=...) para que Gemini integre la rama base con tus "
            "indicaciones, finish_task('keep') para resolverlo tú en la rama, o finish_task('discard')."
        )
