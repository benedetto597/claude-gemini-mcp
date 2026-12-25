"""Create stage: validate the request, prepare worktree, seeds, links and copies."""
from __future__ import annotations

import os
import shutil
from pathlib import Path, PurePosixPath

from pydantic import ValidationError

from .. import git_ops, links
from ..checks import run_command, tail
from ..models import AcceptanceCriterion, Task, TaskStatus
from .core import OrchestratorCore, ToolError

SETUP_TIMEOUT_S = 900


def _safe_rel(path: str) -> str:
    p = PurePosixPath(path.replace("\\", "/"))
    if p.is_absolute() or ".." in p.parts or not p.parts or ":" in p.parts[0]:
        raise ToolError(f"ruta no permitida (debe ser relativa y dentro del repo): {path}")
    return str(p)


def _norm_key(rel: str) -> tuple[str, ...]:
    parts = PurePosixPath(rel).parts
    if os.name == "nt":
        return tuple(p.casefold() for p in parts)
    return parts


def _paths_overlap(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    n = min(len(a), len(b))
    return n > 0 and a[:n] == b[:n]


def _validate_link_dirs(
    repo: Path,
    raw_links: list[str],
    explicit: bool,
    seeds: dict[str, str],
    copies: list[str],
) -> tuple[list[str], list[str]]:
    """Validate and filter link_dirs before creating worktree/branch/store record."""
    deduped: list[tuple[str, tuple[str, ...]]] = []
    seen: set[tuple[str, ...]] = set()
    for raw in raw_links:
        if not isinstance(raw, str):
            raise ToolError(f"link_dirs debe contener strings; recibido: {raw!r}")
        rel = _safe_rel(raw)
        if any(part.lower() == ".git" for part in PurePosixPath(rel).parts):
            raise ToolError(f"ruta no permitida en link_dirs (contiene .git): {raw}")
        key = _norm_key(rel)
        if key in seen:
            continue
        seen.add(key)
        deduped.append((rel, key))

    for i, (rel_a, key_a) in enumerate(deduped):
        for rel_b, key_b in deduped[i + 1 :]:
            if _paths_overlap(key_a, key_b):
                raise ToolError(f"rutas anidadas no permitidas en link_dirs: '{rel_a}' y '{rel_b}'")

    other_paths = [(p, _norm_key(p)) for p in (*seeds.keys(), *copies)]
    for rel, key in deduped:
        for other, other_key in other_paths:
            if _paths_overlap(key, other_key):
                raise ToolError(f"link_dirs '{rel}' se solapa con seed_files/copy_untracked ('{other}')")

    validated: list[str] = []
    warnings: list[str] = []
    for rel, _ in deduped:
        src = repo / rel
        resolved = src.resolve()
        if not resolved.is_relative_to(repo) or resolved == repo:
            raise ToolError(f"link_dirs '{rel}' apunta fuera del repositorio: {resolved}")
        if not src.exists() or not src.is_dir():
            if explicit:
                raise ToolError(f"link_dirs: no existe o no es un directorio: {rel}")
            continue
        resolved_rel = resolved.relative_to(repo).as_posix()
        tracked = git_ops.has_tracked_files(repo, rel) or (
            _norm_key(resolved_rel) != _norm_key(rel) and git_ops.has_tracked_files(repo, resolved_rel)
        )
        if tracked:
            if explicit:
                raise ToolError(f"link_dirs '{rel}' contiene archivos trackeados por git")
            warnings.append(f"Aviso: link_dirs global '{rel}' omitido (contiene archivos trackeados por git).")
            continue
        validated.append(rel)

    return validated, warnings


class CreateStage(OrchestratorCore):
    def create_task(
        self, repo_path: str, title: str, spec: str, acceptance_criteria: list[dict],
        context_files: list[str] | None = None, protected_paths: list[str] | None = None,
        seed_files: dict[str, str] | None = None, copy_untracked: list[str] | None = None,
        setup_command: str | None = None, max_inner_iterations: int = 3, max_outer_rounds: int = 3,
        model: str | None = None, fallback_model: str | None = None,
        link_dirs: list[str] | None = None,
    ) -> str:
        repo = Path(repo_path).expanduser().resolve()
        if not git_ops.is_git_repo(repo):
            raise ToolError(f"no es un repo git (raíz): {repo}")
        branch_name = git_ops.current_branch(repo)
        if branch_name == "HEAD":
            raise ToolError("el repo está en detached HEAD; cambia a una rama antes de crear la tarea")
        seeds = {_safe_rel(k): v for k, v in (seed_files or {}).items()}
        copies = [_safe_rel(c) for c in (copy_untracked or [])]
        explicit_links = link_dirs is not None
        raw_links = link_dirs if explicit_links else self.settings.link_dirs
        validated_links, link_warnings = _validate_link_dirs(repo, raw_links, explicit_links, seeds, copies)
        try:
            acs = [AcceptanceCriterion.model_validate(a) for a in acceptance_criteria]
        except ValidationError as exc:
            raise ToolError(f"criterios de aceptación inválidos: {exc.errors()[0].get('msg')}") from None

        with self._repo_lock(repo):
            tid = self.store.next_id()  # atomic in SQLite
            base = git_ops.head_commit(repo)
            wt = self.settings.worktrees_dir / repo.name.replace(" ", "_") / tid
            try:
                task = Task(
                    id=tid, repo_path=str(repo), base_branch=branch_name, base_commit=base,
                    branch=f"gemini/{tid}", worktree_path=str(wt), title=title, spec=spec,
                    acceptance_criteria=acs, context_files=context_files or [],
                    protected_paths=list(protected_paths or []) + list(seeds),
                    local_only_paths=sorted(set(copies) | set(validated_links)),
                    link_dirs=validated_links,
                    max_inner_iterations=max_inner_iterations, max_outer_rounds=max_outer_rounds,
                    model=model, fallback_model=fallback_model,
                )
            except ValidationError as exc:
                raise ToolError(f"tarea inválida: {exc.errors()[0].get('msg')}") from None
            try:
                git_ops.create_worktree(repo, wt, task.branch, base)
            except git_ops.GitError as exc:
                raise ToolError(f"no se pudo crear el worktree/rama {task.branch}: {exc}") from None
            self.store.save(task)

        lines = [f"{tid} creada · rama {task.branch} · worktree {wt}"]
        lines.extend(link_warnings)
        if not git_ops.is_clean(repo):
            lines.append("Aviso: hay cambios sin commit en tu repo; no se incluyen en la tarea.")
        if task.fallback_model and task.max_inner_iterations < 3:
            lines.append(
                f"Aviso: fallback_model ('{task.fallback_model}') nunca se usará porque "
                f"max_inner_iterations={task.max_inner_iterations} < 3."
            )
        if seeds:
            for rel, content in seeds.items():
                target = wt / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            git_ops.commit_all(wt, "architect: acceptance tests", task.local_only_paths)
            lines.append(f"Seeds protegidos: {', '.join(seeds)}")
        if validated_links:
            created_links: list[str] = []
            try:
                with self._repo_lock(repo):
                    git_ops.add_exclude_block(repo, task.id, validated_links)
                for rel in validated_links:
                    dst = wt / rel
                    if os.path.lexists(dst):
                        raise OSError(f"el destino ya existe en el worktree: {rel}")
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    links.create_dir_link(repo / rel, dst)
                    created_links.append(rel)
            except Exception as exc:
                cleanup_note = ""
                try:
                    with self._repo_lock(repo):
                        git_ops.remove_worktree(repo, wt, task.branch, delete_branch=True, link_dirs=created_links)
                        git_ops.remove_exclude_block(repo, task.id)
                except Exception as ce:
                    cleanup_note = f" (error al limpiar: {ce})"
                task.status = TaskStatus.DISCARDED
                task.last_error = f"error creando link_dirs: {exc}{cleanup_note}"
                self.store.save(task)
                raise ToolError(f"no se pudieron crear los enlaces de link_dirs: {exc}{cleanup_note}") from None
            lines.append(f"Directorios enlazados: {', '.join(validated_links)}")
        missing = []
        for rel in copies:
            src, dst = repo / rel, wt / rel
            if src.is_dir():
                shutil.copytree(src, dst, dirs_exist_ok=True)
            elif src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
            else:
                missing.append(rel)
        if missing:
            lines.append(f"Aviso: no existen para copiar: {', '.join(missing)}")

        if setup_command:
            res = run_command(setup_command, wt, self.settings.ac_shell, self.settings.bash_path, SETUP_TIMEOUT_S)
            if not res.ok:
                task.status = TaskStatus.SETUP_ERROR
                task.last_error = f"setup_command falló: {tail(res.output)}"
                self.store.save(task)
                lines.append(f"status: setup_error\n{tail(res.output)}")
                return "\n".join(lines)
            lines.append("setup_command: ok")
        task.local_only_paths = sorted(set(copies) | set(validated_links) | set(git_ops.untracked_paths(wt)))
        if setup_command:
            # Left uncommitted, these changes would go into Gemini's first iteration as its own work.
            sha = git_ops.commit_all(wt, "architect: setup_command changes", task.local_only_paths)
            if sha:
                files = git_ops.files_in_commit(wt, sha)
                extra = f" (+{len(files) - 10} más)" if len(files) > 10 else ""
                lines.append("Aviso: setup_command cambió archivos versionados (commit propio: entran en el merge, "
                             f"pero no en get_diff): {', '.join(files[:10])}{extra}")
        task.work_base = git_ops.head_commit(wt)
        self.store.save(task)
        lines.append("status: created → llama run_task")
        return "\n".join(lines)
