"""Compact, size-capped reports returned to Claude."""
from __future__ import annotations

from dataclasses import dataclass

from .artifacts import Artifact, format_artifact
from .git_ops import TRUNC_MARKER, FileStat
from .models import Task

_LEVELS = [
    # tail_lines, max_files, summary_len, text_len, max_artifacts
    (15, 15, 800, 120, 10),
    (5, 15, 800, 120, 5),
    (0, 5, 800, 80, 3),
    (0, 5, 200, 40, 1),
    (0, 0, 120, 0, 0),
]


@dataclass(frozen=True)
class _Level:
    tail_lines: int
    max_files: int
    summary_len: int
    text_len: int
    max_artifacts: int


def truncate_tail(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return f"{TRUNC_MARKER} {text[-limit:]}"


def _short(text: str, limit: int) -> str:
    text = " ".join(text.split())
    if limit <= 0:
        return ""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _render(
    task: Task,
    files: list[FileStat],
    notes: list[str],
    lv: _Level,
    artifacts: list[Artifact] | None = None,
) -> str:
    last = task.history[-1] if task.history else None
    iteration = last.iteration if last and last.round == task.outer_round else 0
    out = [
        f"task {task.id} · ronda {task.outer_round}/{task.max_outer_rounds} · "
        f"iter {iteration}/{task.max_inner_iterations} · status: {task.status.value}",
        f"Modelo: {task.model or 'predeterminado'} · fallback: {task.fallback_model or '-'} · "
        f"usado: {task.model_used or 'predeterminado'}",
    ]
    if lv.max_files and files:
        shown = ", ".join(f"{f.path} (+{f.added} −{f.deleted})" for f in files[: lv.max_files])
        extra = f", +{len(files) - lv.max_files} más" if len(files) > lv.max_files else ""
        out.append(f"Archivos: {shown}{extra}")
    else:
        out.append(f"Archivos: {len(files)} modificados")
    if artifacts:
        if lv.max_artifacts > 0:
            out.append("Artefactos multimedia:")
            for art in artifacts[: lv.max_artifacts]:
                out.append(f"  {format_artifact(art)}")
            if len(artifacts) > lv.max_artifacts:
                out.append(f"  +{len(artifacts) - lv.max_artifacts} más (usa list_artifacts)")
        else:
            out.append(f"Artefactos multimedia: {len(artifacts)} (usa list_artifacts)")
    out.append("ACs:")
    for ac in task.acceptance_criteria:
        text = _short(ac.command or ac.description, lv.text_len)
        out.append(f"  {ac.id} [{ac.type}] {ac.status.upper()}" + (f"  {text}" if text else ""))
        if ac.status == "fail" and lv.tail_lines and ac.last_output:
            for line in ac.last_output.splitlines()[-lv.tail_lines:]:
                out.append(f"      {line[:200]}")
    if last and last.summary:
        out.append(f"Resumen de Gemini: {truncate_tail(last.summary, lv.summary_len)}")
    if last and last.open_questions:
        out.append("Preguntas abiertas: " + " | ".join(_short(q, 150) for q in last.open_questions[:5]))
    warnings = []
    if last and last.protected_violations:
        warnings.append("tocó archivos protegidos (revertidos): " + ", ".join(last.protected_violations[:10]))
    if task.last_error:
        warnings.append(_short(task.last_error, 400))
    warnings += [_short(n, 300) for n in notes]
    if warnings:
        out.append("Avisos: " + " | ".join(warnings))
    return "\n".join(out)


def _format_metrics(task: Task, files: list[FileStat]) -> str:
    m = task.metrics
    if m.iterations_used == 0 and not task.history:
        return "Métricas: sin iteraciones"
    if m.iterations_used > 0:
        iters = m.iterations_used
        rounds = m.rounds_used
        dur = m.duration_s
        n_files = m.files_changed_count
        added = m.lines_added
        deleted = m.lines_deleted
    else:
        iters = len(task.history)
        rounds = len({h.round for h in task.history})
        dur = round(sum(h.duration_s or 0.0 for h in task.history), 3)
        n_files = len(files)
        added = sum(f.added for f in files)
        deleted = sum(f.deleted for f in files)
    return (
        f"Métricas: {iters} iter · {rounds} rondas · {dur:.1f}s · "
        f"{n_files} archivos (+{added} −{deleted})"
    )


def build_report(
    task: Task,
    files: list[FileStat],
    max_chars: int,
    notes: list[str] | None = None,
    artifacts: list[Artifact] | None = None,
) -> str:
    metrics_line = _format_metrics(task, files)
    if max_chars <= 0:
        return ""
    if max_chars < len(metrics_line):
        return metrics_line[:max_chars]

    body = ""
    for params in _LEVELS:
        body = _render(task, files, notes or [], _Level(*params), artifacts)
        full = f"{body}\n{metrics_line}"
        if len(full) <= max_chars:
            return full

    suffix = f"\n{metrics_line}"
    if max_chars < len(suffix):
        return metrics_line
    avail = max_chars - len(suffix)
    if avail >= len(TRUNC_MARKER) + 1:
        keep = avail - len(TRUNC_MARKER) - 1
        if keep > 0:
            return f"{body[:keep]}\n{TRUNC_MARKER}{suffix}"
        return f"{TRUNC_MARKER}{suffix}"
    if avail >= len(TRUNC_MARKER):
        return f"{TRUNC_MARKER}{suffix}"
    return metrics_line
