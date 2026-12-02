"""Compact, size-capped reports returned to Claude."""
from __future__ import annotations

from dataclasses import dataclass

from .git_ops import TRUNC_MARKER, FileStat
from .models import Task

_LEVELS = [
    # tail_lines, max_files, summary_len, text_len
    (15, 15, 800, 120),
    (5, 15, 800, 120),
    (0, 5, 800, 80),
    (0, 5, 200, 40),
    (0, 0, 120, 0),
]


@dataclass(frozen=True)
class _Level:
    tail_lines: int
    max_files: int
    summary_len: int
    text_len: int


def truncate_tail(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return f"{TRUNC_MARKER} {text[-limit:]}"


def _short(text: str, limit: int) -> str:
    text = " ".join(text.split())
    if limit <= 0:
        return ""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _render(task: Task, files: list[FileStat], notes: list[str], lv: _Level) -> str:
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


def build_report(task: Task, files: list[FileStat], max_chars: int, notes: list[str] | None = None) -> str:
    text = ""
    for params in _LEVELS:
        text = _render(task, files, notes or [], _Level(*params))
        if len(text) <= max_chars:
            return text
    return text[: max_chars - len(TRUNC_MARKER) - 1] + "\n" + TRUNC_MARKER
