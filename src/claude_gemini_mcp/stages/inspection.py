"""Read-only queries: diffs, logs, artifacts, task list and the cgm:// resources."""
from __future__ import annotations

import re
from pathlib import Path

from .. import git_ops
from ..artifacts import collect_artifacts, format_artifact
from ..checks import tail
from .core import FINAL, OrchestratorCore, ToolError, _short_metrics

DETAIL_MAX_CHARS = 12_000
_LOG_RE = re.compile(r"^r(\d+)-i(\d+)\.log$")


class InspectStage(OrchestratorCore):
    def list_artifacts(self, task_id: str) -> str:
        task = self._validate_task_id(task_id)
        wt = Path(task.worktree_path)
        if not wt.exists():
            raise ToolError(f"el worktree de {task_id} ya no existe (estado {task.status.value})")
        try:
            items = collect_artifacts(wt, task.work_base or task.base_commit)
        except (git_ops.GitError, OSError) as exc:
            raise ToolError(f"no se pudieron listar los artefactos de {task_id}: {exc}") from None
        if not items:
            return "(sin artefactos multimedia)"
        return "\n".join(format_artifact(a) for a in items)

    def get_diff(self, task_id: str, path: str | None = None, max_lines: int = 200) -> str:
        task = self._get(task_id)
        wt = Path(task.worktree_path)
        if not wt.exists():
            raise ToolError(f"el worktree de {task_id} ya no existe (estado {task.status.value})")
        out = git_ops.diff(wt, task.work_base or task.base_commit, path, max_lines)
        if len(out) > DETAIL_MAX_CHARS:
            out = out[:DETAIL_MAX_CHARS] + "\n" + git_ops.TRUNC_MARKER
        return out or "(sin cambios)"

    def get_log(self, task_id: str, round: int, iteration: int, tail_lines: int = 80) -> str:
        self._get(task_id)
        log = self.settings.runs_dir / task_id / f"r{round}-i{iteration}.log"
        if not log.is_file():
            raise ToolError(f"no hay log para {task_id} ronda {round} iter {iteration}")
        out = tail(log.read_text(encoding="utf-8", errors="replace"), tail_lines)
        if len(out) > DETAIL_MAX_CHARS:
            out = f"{git_ops.TRUNC_MARKER} " + out[-DETAIL_MAX_CHARS:]
        return out or "(log vacío)"

    def list_tasks(self, repo_path: str | None = None) -> str:
        repo = str(Path(repo_path).expanduser().resolve()) if repo_path else None
        tasks = self.store.list(repo)
        if not tasks:
            return "(sin tareas)"
        return "\n".join(
            f"{t.id}  {t.status.value:<14} ronda {t.outer_round}/{t.max_outer_rounds}  "
            f"modelo={t.model or 'predeterminado'} fallback={t.fallback_model or '-'} "
            f"usado={t.model_used or 'predeterminado'}  {_short_metrics(t)}  {t.title[:60]}"
            for t in tasks[:50]
        )

    def read_config(self) -> str:
        path = self._active_config_path()
        if not path.is_file():
            return f"# No existe archivo de configuración en {path}; se usan valores por defecto.\n"
        with path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            return fh.read()

    def read_task_log(self, task_id: str) -> str:
        task = self._validate_task_id(task_id)
        run_dir = self.settings.runs_dir / task.id
        entries: list[tuple[int, int, Path]] = []
        if run_dir.is_dir():
            for p in run_dir.iterdir():
                if not p.is_file():
                    continue
                m = _LOG_RE.match(p.name)
                if m:
                    entries.append((int(m.group(1)), int(m.group(2)), p))
        entries.sort(key=lambda item: (item[0], item[1]))
        if not entries:
            return "(sin logs)"
        chunks = []
        for rnd, it, p in entries:
            with p.open("r", encoding="utf-8", errors="replace", newline="") as fh:
                body = fh.read()
            chunks.append(f"===== ronda {rnd} · iter {it} =====\n{body}")
        return "\n".join(chunks)

    def read_task_diff(self, task_id: str) -> str:
        task = self._validate_task_id(task_id)
        wt = Path(task.worktree_path)
        snapshot = self.settings.runs_dir / task.id / "final.diff"
        if wt.exists() and task.status not in FINAL:
            try:
                base_ref = git_ops.net_base(wt, task.work_base or task.base_commit, task.base_branch)
                return git_ops.full_diff(wt, base_ref)
            except git_ops.GitError as exc:
                raise ToolError(f"no se pudo obtener el diff de {task_id}: {exc}") from None
        if snapshot.is_file():
            with snapshot.open("r", encoding="utf-8", errors="replace", newline="") as fh:
                return fh.read()
        if wt.exists():
            try:
                base_ref = git_ops.net_base(wt, task.work_base or task.base_commit, task.base_branch)
                return git_ops.full_diff(wt, base_ref)
            except git_ops.GitError as exc:
                raise ToolError(f"no se pudo obtener el diff de {task_id}: {exc}") from None
        raise ToolError(
            f"no hay worktree ni instantánea final.diff para {task_id} (estado {task.status.value})"
        )
