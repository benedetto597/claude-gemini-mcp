"""Task lifecycle: create → run (background inner loop) → review → finish."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import ValidationError

from . import git_ops, links
from .artifacts import Artifact, collect_artifacts, format_artifact
from .checks import run_checks, run_command, tail
from .config import Settings
from .loop import run_inner_loop
from .models import AcceptanceCriterion, Feedback, Task, TaskStatus
from .proc import kill_tree, pid_alive
from .report import build_report
from .store import TaskStore
from .worker import AgentRunner, run_agent

SETUP_TIMEOUT_S = 900
DETAIL_MAX_CHARS = 12_000
REVIEWABLE = {TaskStatus.CHECKS_PASSED, TaskStatus.CHECKS_FAILED, TaskStatus.AGENT_ERROR, TaskStatus.CONFLICT}
RETRYABLE = {TaskStatus.AGENT_ERROR, TaskStatus.CHECKS_FAILED, TaskStatus.INTERRUPTED, TaskStatus.RUNNING}
FINAL = {TaskStatus.MERGED, TaskStatus.KEPT, TaskStatus.DISCARDED}
RETRY_NOTE = (
    "Reanudación: la rama ya contiene trabajo parcial de intentos anteriores; "
    "revísalo y continúa desde ahí sin empezar de cero."
)
_LOG_RE = re.compile(r"^r(\d+)-i(\d+)\.log$")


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


class ToolError(ValueError):
    """User-facing error: message is returned to Claude as-is."""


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


class Orchestrator:
    def __init__(self, settings: Settings, store: TaskStore, agent_runner: AgentRunner = run_agent):
        self.settings = settings
        self.store = store
        self.agent_runner = agent_runner
        self._threads: dict[str, threading.Thread] = {}
        self._stops: dict[str, threading.Event] = {}
        self._procs: dict[str, subprocess.Popen] = {}
        self._lock = threading.Lock()

    # ---------- helpers ----------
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

    def _alive(self, task_id: str) -> bool:
        th = self._threads.get(task_id)
        return th is not None and th.is_alive()

    def _foreign_owner(self, task: Task) -> int | None:
        """PID of another live process running this task, if any."""
        if task.status == TaskStatus.RUNNING and task.owner_pid not in (None, os.getpid())                 and pid_alive(task.owner_pid):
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

    # ---------- create ----------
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

        with self._lock:
            tid = self.store.next_id()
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
        task.work_base = git_ops.head_commit(wt)
        self.store.save(task)
        lines.append("status: created → llama run_task")
        return "\n".join(lines)

    # ---------- run / wait ----------
    def _start(self, task: Task, save: bool = True) -> None:
        if save:
            task.owner_pid = os.getpid()
            self.store.save(task)
        stop = threading.Event()

        def _target() -> None:
            try:
                run_inner_loop(
                    self.store.get(task.id), self.settings, self.store, self.agent_runner,
                    on_start=lambda p: self._procs.__setitem__(task.id, p),
                    should_stop=stop.is_set,
                )
            except Exception as exc:  # noqa: BLE001 - surface any internal failure to Claude
                t = self.store.get(task.id)
                t.status = TaskStatus.AGENT_ERROR
                t.last_error = f"error interno: {type(exc).__name__}: {exc}"
                self.store.save(t)
            finally:
                self._procs.pop(task.id, None)

        th = threading.Thread(target=_target, name=f"cgm-{task.id}", daemon=True)
        self._stops[task.id] = stop
        self._threads[task.id] = th
        th.start()

    def run_task(self, task_id: str, wait_seconds: float = 540) -> str:
        with self._lock:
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
        with self._lock:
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

    # ---------- review ----------
    def submit_review(
        self, task_id: str, verdict: Literal["approve", "revise", "reject"],
        ac_results: dict[str, Literal["pass", "fail"]] | None = None,
        feedback: list[dict] | None = None, extra_rounds: int = 0, wait_seconds: float = 540,
    ) -> str:
        with self._lock:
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

    # ---------- finish ----------
    def finish_task(self, task_id: str, action: Literal["merge", "keep", "discard"]) -> str:
        task = self._get(task_id)
        if task.status in FINAL:
            raise ToolError(f"{task_id} ya está cerrada ({task.status.value})")
        self._ensure_local(task)
        repo, wt = Path(task.repo_path), Path(task.worktree_path)
        if action == "discard":
            self._stop_task(task_id)
            task = self._get(task_id)
            self._save_final_diff(task)
            try:
                git_ops.remove_worktree(repo, wt, task.branch, delete_branch=True, link_dirs=task.link_dirs)
            except (git_ops.GitError, OSError) as exc:
                raise ToolError(
                    f"no se pudo eliminar el worktree de {task_id} (puedes reintentar finish_task): {exc}"
                ) from None
            try:
                git_ops.remove_exclude_block(repo, task.id)
            except (git_ops.GitError, OSError) as exc:
                raise ToolError(
                    f"no se pudo limpiar info/exclude de {task_id} (puedes reintentar finish_task): {exc}"
                ) from None
            task.status = TaskStatus.DISCARDED
            self.store.save(task)
            return f"{task_id}: discarded (worktree y rama {task.branch} eliminados)."
        if self._alive(task_id):
            raise ToolError(f"{task_id} está corriendo; espera o usa discard")
        if action == "keep":
            self._save_final_diff(task)
            try:
                git_ops.remove_worktree(repo, wt, task.branch, delete_branch=False, link_dirs=task.link_dirs)
            except (git_ops.GitError, OSError) as exc:
                raise ToolError(
                    f"no se pudo eliminar el worktree de {task_id} (puedes reintentar finish_task): {exc}"
                ) from None
            try:
                git_ops.remove_exclude_block(repo, task.id)
            except (git_ops.GitError, OSError) as exc:
                raise ToolError(
                    f"no se pudo limpiar info/exclude de {task_id} (puedes reintentar finish_task): {exc}"
                ) from None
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

        self._save_final_diff(task)
        before = git_ops.head_commit(wt)
        if not git_ops.merge_base_into(wt, task.base_branch, abort_on_conflict=False):
            task.conflict_files = git_ops.conflicted_files(wt)
            task.status = TaskStatus.CONFLICT
            self.store.save(task)
            return (f"{task_id}: conflict al integrar '{task.base_branch}' en {', '.join(task.conflict_files)}. "
                    "Usa submit_review(verdict='revise') para que Gemini lo resuelva.")
        if git_ops.head_commit(wt) != before:
            run_checks(task.acceptance_criteria, wt, self.settings.ac_shell, self.settings.bash_path)
            failed = [ac.id for ac in task.acceptance_criteria if ac.type == "command" and ac.status == "fail"]
            if failed:
                task.status = TaskStatus.CHECKS_FAILED
                self.store.save(task)
                return self._report(task, [f"Tras integrar '{task.base_branch}' fallan: {', '.join(failed)}. "
                                           "Usa submit_review(revise)."])
        body = "\n".join(f"- {ac.id} [{ac.type}] {ac.status}: {ac.description}" for ac in task.acceptance_criteria)
        try:
            sha = git_ops.squash_merge(repo, task.branch, f"{task.title} ({task.branch})\n\n{body}")
        except git_ops.GitError as exc:
            return f"{task_id}: merge_blocked ({exc}). No se creó commit."
        task.status = TaskStatus.MERGED
        self.store.save(task)
        try:
            git_ops.remove_worktree(repo, wt, task.branch, delete_branch=True, link_dirs=task.link_dirs)
        except (git_ops.GitError, OSError) as exc:
            return (
                f"{task_id}: merged en '{task.base_branch}' como {sha[:10]} (squash). "
                f"Aviso: el worktree ({wt}) y la rama {task.branch} quedaron sin eliminar: {exc}"
            )
        try:
            git_ops.remove_exclude_block(repo, task.id)
        except (git_ops.GitError, OSError) as exc:
            return (
                f"{task_id}: merged en '{task.base_branch}' como {sha[:10]} (squash). "
                f"Worktree y rama eliminados. Aviso: no se pudo limpiar info/exclude: {exc}"
            )
        return f"{task_id}: merged en '{task.base_branch}' como {sha[:10]} (squash). Worktree y rama eliminados."

    # ---------- inspection ----------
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

    # ---------- MCP resources ----------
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

    # ---------- shutdown ----------
    def _stop_task(self, task_id: str) -> None:
        stop = self._stops.get(task_id)
        if stop:
            stop.set()
        proc = self._procs.get(task_id)
        if proc and proc.poll() is None:
            kill_tree(proc.pid)
        th = self._threads.get(task_id)
        if th:
            th.join(timeout=15)

    def shutdown(self) -> None:
        for task_id in list(self._threads):
            if self._alive(task_id):
                self._stop_task(task_id)
        self.store.mark_interrupted(include_pid=os.getpid())
