"""Pydantic tool schemas, MCP dispatch registry, and manifest generator."""
from __future__ import annotations

import json
import re
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import BaseModel, Field, ValidationError

from .orchestrator import Orchestrator, ToolError
from .server import UnknownToolError

INSTRUCTIONS = (
    "Delegate implementation to Gemini (Antigravity CLI) as a worker. You are the architect: "
    "write a precise spec + acceptance criteria (prefer type 'command'), then create_task → run_task "
    "(wait_task while running; retry_task to resume after timeout/error/interruption without losing the worktree) → "
    "for independent tasks in parallel: run_task(id, wait_seconds=0) for each, then wait_any (review each as it "
    "finishes) or wait_all → read the compact report → get_diff / list_artifacts only for files or multimedia you "
    "need → submit_review (approve|revise|reject) → finish_task (ask the user before 'merge')."
)

_TASK_RESOURCE_RE = re.compile(r"^cgm://tasks/([^/]+)/(log|diff|artifacts)$")


class ACSpec(BaseModel):
    id: str = Field(description="AC-<n>, e.g. AC-1")
    description: str
    type: Literal["command", "review"] = Field(
        description="command: verified by exit code 0; review: judged by you",
    )
    command: str | None = Field(
        default=None,
        description="Shell command for type=command (Git Bash syntax by default)",
    )
    shell: Literal["bash", "powershell", "cmd"] | None = None
    timeout_s: int = 300


class FeedbackItem(BaseModel):
    ac_id: str | None = Field(default=None, description="AC this comment refers to (optional)")
    comment: str


class create_taskArguments(BaseModel):
    repo_path: str
    title: str
    spec: str
    acceptance_criteria: list[ACSpec]
    context_files: list[str] | None = None
    protected_paths: list[str] | None = None
    seed_files: dict[str, str] | None = None
    copy_untracked: list[str] | None = None
    setup_command: str | None = None
    max_inner_iterations: int = 3
    max_outer_rounds: int = 3
    model: str | None = None
    fallback_model: str | None = None
    link_dirs: list[str] | None = None


class run_taskArguments(BaseModel):
    task_id: str
    wait_seconds: float = 540


class retry_taskArguments(BaseModel):
    task_id: str
    extra_instructions: str | None = None
    reset_budget: bool = False
    wait_seconds: float = 540


class wait_taskArguments(BaseModel):
    task_id: str
    wait_seconds: float = 540


class wait_anyArguments(BaseModel):
    task_ids: list[str]
    wait_seconds: float = 540


class wait_allArguments(BaseModel):
    task_ids: list[str]
    wait_seconds: float = 540


class get_diffArguments(BaseModel):
    task_id: str
    path: str | None = None
    max_lines: int = 200


class get_logArguments(BaseModel):
    task_id: str
    round: int
    iteration: int
    tail_lines: int = 80


class submit_reviewArguments(BaseModel):
    task_id: str
    verdict: Literal["approve", "revise", "reject"]
    ac_results: dict[str, Literal["pass", "fail"]] | None = None
    feedback: list[FeedbackItem] | None = None
    extra_rounds: int = 0
    wait_seconds: float = 540


class finish_taskArguments(BaseModel):
    task_id: str
    action: Literal["merge", "keep", "discard"]
    auto_resolve_conflicts: bool = True


class list_artifactsArguments(BaseModel):
    task_id: str


class list_tasksArguments(BaseModel):
    repo_path: str | None = None


ToolHandler = Callable[[Orchestrator, Any], str]

TOOLS: dict[str, tuple[str, type[BaseModel], ToolHandler]] = {
    "create_task": (
        "Create a Gemini task in an isolated git worktree/branch (gemini/<id>) from the repo's HEAD.\n"
        "seed_files {path: content} are your acceptance tests: committed first and protected from Gemini.\n"
        "copy_untracked (e.g. ['.env']) are copied but never committed. setup_command runs once (e.g. venv + deps).\n"
        "model overrides config.toml's default for this task; fallback_model is used from iteration 3 onward\n"
        "in a round if iterations 1 and 2 both failed command ACs (requires max_inner_iterations >= 3).\n"
        "link_dirs links untracked base-repo directories (e.g. ['node_modules']) into the worktree via\n"
        "junction/symlink without copying: None uses config.toml's link_dirs; a list (including []) overrides it.\n"
        "Writes inside a linked dir modify the base repo (avoid mutable caches, npm/pip install in setup_command,\n"
        "or editable .venv installs that point back to the base repo).",
        create_taskArguments,
        lambda orch, a: orch.create_task(
            a.repo_path,
            a.title,
            a.spec,
            [c.model_dump() for c in a.acceptance_criteria],
            a.context_files,
            a.protected_paths,
            a.seed_files,
            a.copy_untracked,
            a.setup_command,
            a.max_inner_iterations,
            a.max_outer_rounds,
            a.model,
            a.fallback_model,
            a.link_dirs,
        ),
    ),
    "run_task": (
        "Start the automatic inner loop (Gemini works → command checks → retry) and wait up to wait_seconds.\n"
        "Returns the compact report, or 'running' (then call wait_task). wait_seconds=0 launches it in the\n"
        "background and returns at once: use it to run several tasks in parallel, then wait_any / wait_all.",
        run_taskArguments,
        lambda orch, a: orch.run_task(a.task_id, a.wait_seconds),
    ),
    "retry_task": (
        "Resume an interrupted, failed, or timed-out task in its existing worktree and branch\n"
        "without losing previous commits or partial work. extra_instructions appends additional guidance\n"
        "to feedback; reset_budget=True grants a fresh inner-iteration budget within the current round.\n"
        "Refuses to run if the task is still active in this or another session.",
        retry_taskArguments,
        lambda orch, a: orch.retry_task(
            a.task_id, a.extra_instructions, a.reset_budget, a.wait_seconds,
        ),
    ),
    "wait_task": (
        "Keep waiting for a running task; returns the compact report when it stops.",
        wait_taskArguments,
        lambda orch, a: orch.wait_task(a.task_id, a.wait_seconds),
    ),
    "wait_any": (
        "Block until at least one of task_ids stops running (checks_passed, checks_failed, agent_error\n"
        "— includes timeouts —, interrupted, ...) or wait_seconds elapse. Returns the compact report of every\n"
        "task already stopped plus one status line per task still running. Pass only tasks you have not\n"
        "reviewed yet.",
        wait_anyArguments,
        lambda orch, a: orch.wait_any(a.task_ids, a.wait_seconds),
    ),
    "wait_all": (
        "Block until every task in task_ids stops running or wait_seconds elapse. Returns one status line\n"
        "per task; when all stopped, also each compact report (consolidated summary).",
        wait_allArguments,
        lambda orch, a: orch.wait_all(a.task_ids, a.wait_seconds),
    ),
    "get_diff": (
        "Diff of Gemini's changes (optionally one file). Request only what you need to review.",
        get_diffArguments,
        lambda orch, a: orch.get_diff(a.task_id, a.path, a.max_lines),
    ),
    "get_log": (
        "Tail of Gemini's raw transcript for one iteration. Use only to diagnose agent_error.",
        get_logArguments,
        lambda orch, a: orch.get_log(a.task_id, a.round, a.iteration, a.tail_lines),
    ),
    "submit_review": (
        "Your verdict. ac_results marks type=review ACs. approve requires every AC = pass.\n"
        "revise sends feedback to Gemini and runs a new round (returns its report). reject closes the task.",
        submit_reviewArguments,
        lambda orch, a: orch.submit_review(
            a.task_id,
            a.verdict,
            a.ac_results,
            [f.model_dump() for f in a.feedback] if a.feedback else None,
            a.extra_rounds,
            a.wait_seconds,
        ),
    ),
    "finish_task": (
        "merge: squash into the base branch (approved only; user's tree must be clean). If the base branch\n"
        "advanced, the task is first rebased onto it and its command ACs re-run; on rebase conflicts Gemini gets\n"
        "up to 2 special rounds to resolve them (protected/seed files are never touched), else the rebase is\n"
        "aborted, the worktree restored and the conflicted files reported (status conflict) for your decision.\n"
        "auto_resolve_conflicts=False skips Gemini and reports the conflict at once.\n"
        "keep: leave the branch. discard: delete worktree and branch. Ask the user before merge.",
        finish_taskArguments,
        lambda orch, a: orch.finish_task(a.task_id, a.action, a.auto_resolve_conflicts),
    ),
    "list_artifacts": (
        "Full list of multimedia artifacts (image/video/audio) added or modified by Gemini,\n"
        "with relative path, size, dimensions (when known), and absolute path in the worktree.",
        list_artifactsArguments,
        lambda orch, a: orch.list_artifacts(a.task_id),
    ),
    "list_tasks": (
        "List tasks (id, status, round, model, fallback, model_used, metrics, title).",
        list_tasksArguments,
        lambda orch, a: orch.list_tasks(a.repo_path),
    ),
}

RESOURCES: list[dict[str, str]] = [
    {
        "uri": "cgm://config",
        "name": "config_resource",
        "description": "Literal text of the active config.toml file, read from disk on each access.",
        "mimeType": "application/toml",
    },
]

RESOURCE_TEMPLATES: list[dict[str, str]] = [
    {
        "uriTemplate": "cgm://tasks/{task_id}/log",
        "name": "task_log_resource",
        "description": "Full untruncated logs for all rounds and iterations of a task.",
        "mimeType": "text/plain",
    },
    {
        "uriTemplate": "cgm://tasks/{task_id}/diff",
        "name": "task_diff_resource",
        "description": "Full untruncated diff of a task (or final.diff snapshot once closed).",
        "mimeType": "text/plain",
    },
    {
        "uriTemplate": "cgm://tasks/{task_id}/artifacts",
        "name": "task_artifacts_resource",
        "description": "Full untruncated list of multimedia artifacts for a task while its worktree exists.",
        "mimeType": "text/plain",
    },
]


def build_manifest() -> dict[str, Any]:
    """Build the static MCP manifest matching the tool and resource definitions."""
    tools = [
        {
            "name": name,
            "description": description,
            "inputSchema": model.model_json_schema(),
        }
        for name, (description, model, _) in TOOLS.items()
    ]
    return {
        "instructions": INSTRUCTIONS,
        "tools": tools,
        "resources": list(RESOURCES),
        "resourceTemplates": list(RESOURCE_TEMPLATES),
    }


def _pre_parse_json(model: type[BaseModel], arguments: dict[str, Any]) -> dict[str, Any]:
    """Decode JSON-encoded strings for non-str fields, mirroring FastMCP coercion."""
    parsed: dict[str, Any] = {}
    for key, value in arguments.items():
        field = model.model_fields.get(key)
        if field is None:
            continue
        if isinstance(value, str) and field.annotation is not str:
            try:
                decoded = json.loads(value)
            except json.JSONDecodeError:
                parsed[key] = value
            else:
                # Keep strings/numbers (and bool, subclass of int) untouched so optional str fields stay strings.
                parsed[key] = value if isinstance(decoded, (str, int, float)) else decoded
        else:
            parsed[key] = value
    return parsed


def _format_validation_error(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors():
        loc = ".".join(str(part) for part in err["loc"]) or "arguments"
        parts.append(f"{loc}: {err['msg']}")
    return "; ".join(parts)


def call_tool(orch: Orchestrator, name: str, arguments: dict[str, Any]) -> str:
    """Validate tool arguments and dispatch the call to the orchestrator."""
    entry = TOOLS.get(name)
    if entry is None:
        raise UnknownToolError(f"Unknown tool: {name}")
    _, model, handler = entry
    try:
        validated = model.model_validate(_pre_parse_json(model, arguments))
    except ValidationError as exc:
        raise ValueError(_format_validation_error(exc)) from None
    return handler(orch, validated)


def read_resource(orch: Orchestrator, uri: str) -> tuple[str, str]:
    """Resolve a cgm:// resource URI and return (mime_type, text)."""
    if uri == "cgm://config":
        return ("application/toml", orch.read_config())
    match = _TASK_RESOURCE_RE.match(uri)
    if match is None:
        raise ToolError(f"Unknown resource: {uri}")
    task_id = urllib.parse.unquote(match.group(1))
    kind = match.group(2)
    if kind == "log":
        return ("text/plain", orch.read_task_log(task_id))
    if kind == "diff":
        return ("text/plain", orch.read_task_diff(task_id))
    return ("text/plain", orch.list_artifacts(task_id))


if __name__ == "__main__":
    manifest_path = Path(__file__).with_name("manifest.json")
    rendered = json.dumps(build_manifest(), indent=1, sort_keys=True, ensure_ascii=False) + "\n"
    manifest_path.write_text(rendered, encoding="utf-8", newline="\n")
