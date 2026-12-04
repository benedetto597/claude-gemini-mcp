"""Gemini worker: prompt rendering, agy invocation and output parsing."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from string import Template
from typing import Callable

from .config import Settings
from .models import Task
from .proc import run_process

SUMMARY_MAX = 800
NONE = "(ninguno)"
_JSON_BLOCK = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL)


@dataclass
class AgentResult:
    ok: bool
    exit_code: int | None
    timed_out: bool
    summary: str
    self_report: dict[str, str] = field(default_factory=dict)
    open_questions: list[str] = field(default_factory=list)
    error: str = ""


AgentRunner = Callable[[Task, str, Settings, Path, "Callable[[subprocess.Popen], None] | None"], AgentResult]


def _load_template(template_path: Path | None) -> str:
    if template_path is not None:
        return Path(template_path).read_text(encoding="utf-8")
    return resources.files("claude_gemini_mcp").joinpath("prompts/worker.md").read_text(encoding="utf-8")


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- {i}" for i in items) if items else NONE


def render_prompt(task: Task, check_failures: dict[str, str], template_path: Path | None = None) -> str:
    feedback = [f"[{f.ac_id or 'general'}] {f.comment}" for f in task.feedback]
    failures = (
        "\n\n".join(f"### {ac_id}\n```\n{out}\n```" for ac_id, out in check_failures.items())
        if check_failures else NONE
    )
    return Template(_load_template(template_path)).safe_substitute(
        title=task.title,
        spec=task.spec,
        criteria=_criteria_lines(task),
        context_files=_bullets(task.context_files),
        protected_paths=_bullets(task.protected_paths),
        feedback=_bullets(feedback),
        check_failures=failures,
    )


def _criteria_lines(task: Task) -> str:
    lines = []
    for ac in task.acceptance_criteria:
        line = f"- **{ac.id}** [{ac.type}] {ac.description}"
        if ac.command:
            line += f"\n  - Comando de verificación: `{ac.command}`"
        lines.append(line)
    return "\n".join(lines)


def render_resolve_prompt(
    task: Task, onto: str, conflict_files: list[str], check_failures: dict[str, str],
    problem: str, attempt: int, max_attempts: int,
) -> str:
    """Prompt for the special agy round that resolves rebase conflicts in finish_task(merge)."""
    template = resources.files("claude_gemini_mcp").joinpath("prompts/resolve.md").read_text(encoding="utf-8")
    failures = (
        "\n\n".join(f"### {ac_id}\n```\n{out}\n```" for ac_id, out in check_failures.items())
        if check_failures else NONE
    )
    return Template(template).safe_substitute(
        title=task.title,
        spec=task.spec,
        base_branch=task.base_branch,
        onto=onto[:10],
        attempt=attempt,
        max_attempts=max_attempts,
        conflict_files=_bullets(conflict_files),
        criteria=_criteria_lines(task),
        protected_paths=_bullets(task.protected_paths),
        problem=problem or NONE,
        check_failures=failures,
    )


def _as_result(obj: dict) -> tuple[str, dict[str, str], list[str]]:
    summary = str(obj.get("summary", ""))[:SUMMARY_MAX]
    report = obj.get("ac_self_report") or {}
    questions = obj.get("open_questions") or []
    return (
        summary,
        {str(k): str(v) for k, v in report.items()} if isinstance(report, dict) else {},
        [str(q) for q in questions] if isinstance(questions, list) else [],
    )


def parse_agent_output(output: str) -> tuple[str, dict[str, str], list[str]]:
    for block in reversed(_JSON_BLOCK.findall(output)):
        try:
            obj = json.loads(block)
            if isinstance(obj, dict):
                return _as_result(obj)
        except json.JSONDecodeError:
            continue
    window = output[-20_000:]
    decoder = json.JSONDecoder()
    pos = window.rfind("{")
    while pos != -1:
        try:
            obj, _ = decoder.raw_decode(window[pos:])
            if isinstance(obj, dict) and "summary" in obj:
                return _as_result(obj)
        except json.JSONDecodeError:
            pass
        pos = window.rfind("{", 0, pos)
    return output.strip()[-SUMMARY_MAX:], {}, []


def build_agy_argv(settings: Settings, prompt_file: Path) -> list[str]:
    model = settings.model or ""
    args = [a.replace("{prompt_file}", str(prompt_file)).replace("{model}", model) for a in settings.agy_args]
    if settings.model and not any("{model}" in a for a in settings.agy_args):
        args = ["--model", settings.model, *args]
    return [settings.agy_path, *args]


def run_agent(
    task: Task,
    prompt: str,
    settings: Settings,
    log_path: Path,
    on_start: Callable[[subprocess.Popen], None] | None = None,
) -> AgentResult:
    worktree = Path(task.worktree_path)
    prompt_file = worktree / ".cgm" / "prompt.md"
    prompt_file.parent.mkdir(parents=True, exist_ok=True)
    # Self-ignoring dir: keeps .cgm/ out of `git status` without touching repo config.
    (prompt_file.parent / ".gitignore").write_text("*\n", encoding="utf-8")
    prompt_file.write_text(prompt, encoding="utf-8")
    argv = build_agy_argv(settings, prompt_file)
    argv[0] = shutil.which(argv[0]) or argv[0]  # honours PATHEXT (.cmd/.bat shims) on Windows
    try:
        res = run_process(argv, worktree, settings.agy_timeout_s, log_path=log_path, on_start=on_start,
                          env=settings.agent_env or None)
    except FileNotFoundError:
        return AgentResult(
            ok=False, exit_code=None, timed_out=False, summary="",
            error=(f"agy no encontrado en '{settings.agy_path}'. Instálalo e inicia sesión (agy) "
                   "o ajusta agy_path en config.toml."),
        )
    except OSError as exc:
        return AgentResult(ok=False, exit_code=None, timed_out=False, summary="",
                           error=f"no se pudo ejecutar agy ('{settings.agy_path}'): {exc}")
    summary, report, questions = parse_agent_output(res.output)
    if res.timed_out:
        return AgentResult(False, None, True, summary, report, questions,
                           error=f"agy excedió el timeout de {settings.agy_timeout_s}s")
    if res.exit_code != 0:
        last = "\n".join(res.output.rstrip().splitlines()[-5:])
        return AgentResult(False, res.exit_code, False, summary, report, questions,
                           error=f"agy terminó con código {res.exit_code}: {last}")
    return AgentResult(True, 0, False, summary, report, questions)
