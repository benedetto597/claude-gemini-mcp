"""FastMCP stdio server exposing the orchestrator to Claude Code."""
from __future__ import annotations

import atexit
from functools import partial
from typing import Callable, Literal

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ResourceError as MCPResourceError
from mcp.server.fastmcp.exceptions import ToolError as MCPToolError
from pydantic import BaseModel, Field

from .config import load_settings
from .orchestrator import Orchestrator, ToolError
from .store import TaskStore

INSTRUCTIONS = (
    "Delegate implementation to Gemini (Antigravity CLI) as a worker. You are the architect: "
    "write a precise spec + acceptance criteria (prefer type 'command'), then create_task → run_task "
    "(wait_task while running; retry_task to resume after timeout/error/interruption without losing the worktree) → "
    "for independent tasks in parallel: run_task(id, wait_seconds=0) for each, then wait_any (review each as it "
    "finishes) or wait_all → read the compact report → get_diff / list_artifacts only for files or multimedia you need → "
    "submit_review (approve|revise|reject) → finish_task (ask the user before 'merge')."
)


class ACSpec(BaseModel):
    id: str = Field(description="AC-<n>, e.g. AC-1")
    description: str
    type: Literal["command", "review"] = Field(description="command: verified by exit code 0; review: judged by you")
    command: str | None = Field(default=None, description="Shell command for type=command (Git Bash syntax by default)")
    shell: Literal["bash", "powershell", "cmd"] | None = None
    timeout_s: int = 300


class FeedbackItem(BaseModel):
    ac_id: str | None = Field(default=None, description="AC this comment refers to (optional)")
    comment: str


def build_server(orch: Orchestrator) -> FastMCP:
    mcp = FastMCP("gemini-worker", instructions=INSTRUCTIONS)

    async def call(fn: Callable[[], str]) -> str:
        try:
            return await anyio.to_thread.run_sync(fn)
        except ToolError as exc:
            raise MCPToolError(str(exc)) from None

    async def call_resource(fn: Callable[[], str]) -> str:
        try:
            return await anyio.to_thread.run_sync(fn)
        except ToolError as exc:
            raise MCPResourceError(str(exc)) from None

    @mcp.tool()
    async def create_task(
        repo_path: str, title: str, spec: str, acceptance_criteria: list[ACSpec],
        context_files: list[str] | None = None, protected_paths: list[str] | None = None,
        seed_files: dict[str, str] | None = None, copy_untracked: list[str] | None = None,
        setup_command: str | None = None, max_inner_iterations: int = 3, max_outer_rounds: int = 3,
        model: str | None = None, fallback_model: str | None = None,
        link_dirs: list[str] | None = None,
    ) -> str:
        """Create a Gemini task in an isolated git worktree/branch (gemini/<id>) from the repo's HEAD.
        seed_files {path: content} are your acceptance tests: committed first and protected from Gemini.
        copy_untracked (e.g. ['.env']) are copied but never committed. setup_command runs once (e.g. venv + deps).
        model overrides config.toml's default for this task; fallback_model is used from iteration 3 onward
        in a round if iterations 1 and 2 both failed command ACs (requires max_inner_iterations >= 3).
        link_dirs links untracked base-repo directories (e.g. ['node_modules']) into the worktree via
        junction/symlink without copying: None uses config.toml's link_dirs; a list (including []) overrides it.
        Writes inside a linked dir modify the base repo (avoid mutable caches, npm/pip install in setup_command,
        or editable .venv installs that point back to the base repo)."""
        return await call(partial(
            orch.create_task, repo_path, title, spec, [a.model_dump() for a in acceptance_criteria],
            context_files, protected_paths, seed_files, copy_untracked, setup_command,
            max_inner_iterations, max_outer_rounds, model, fallback_model, link_dirs))

    @mcp.tool()
    async def run_task(task_id: str, wait_seconds: float = 540) -> str:
        """Start the automatic inner loop (Gemini works → command checks → retry) and wait up to wait_seconds.
        Returns the compact report, or 'running' (then call wait_task). wait_seconds=0 launches it in the
        background and returns at once: use it to run several tasks in parallel, then wait_any / wait_all."""
        return await call(partial(orch.run_task, task_id, wait_seconds))

    @mcp.tool()
    async def retry_task(
        task_id: str,
        extra_instructions: str | None = None,
        reset_budget: bool = False,
        wait_seconds: float = 540,
    ) -> str:
        """Resume an interrupted, failed, or timed-out task in its existing worktree and branch
        without losing previous commits or partial work. extra_instructions appends additional guidance
        to feedback; reset_budget=True grants a fresh inner-iteration budget within the current round.
        Refuses to run if the task is still active in this or another session."""
        return await call(partial(orch.retry_task, task_id, extra_instructions, reset_budget, wait_seconds))

    @mcp.tool()
    async def wait_task(task_id: str, wait_seconds: float = 540) -> str:
        """Keep waiting for a running task; returns the compact report when it stops."""
        return await call(partial(orch.wait_task, task_id, wait_seconds))

    @mcp.tool()
    async def wait_any(task_ids: list[str], wait_seconds: float = 540) -> str:
        """Block until at least one of task_ids stops running (checks_passed, checks_failed, agent_error
        — includes timeouts —, interrupted, ...) or wait_seconds elapse. Returns the compact report of every
        task already stopped plus one status line per task still running. Pass only tasks you have not
        reviewed yet."""
        return await call(partial(orch.wait_any, task_ids, wait_seconds))

    @mcp.tool()
    async def wait_all(task_ids: list[str], wait_seconds: float = 540) -> str:
        """Block until every task in task_ids stops running or wait_seconds elapse. Returns one status line
        per task; when all stopped, also each compact report (consolidated summary)."""
        return await call(partial(orch.wait_all, task_ids, wait_seconds))

    @mcp.tool()
    async def get_diff(task_id: str, path: str | None = None, max_lines: int = 200) -> str:
        """Diff of Gemini's changes (optionally one file). Request only what you need to review."""
        return await call(partial(orch.get_diff, task_id, path, max_lines))

    @mcp.tool()
    async def get_log(task_id: str, round: int, iteration: int, tail_lines: int = 80) -> str:
        """Tail of Gemini's raw transcript for one iteration. Use only to diagnose agent_error."""
        return await call(partial(orch.get_log, task_id, round, iteration, tail_lines))

    @mcp.tool()
    async def submit_review(
        task_id: str, verdict: Literal["approve", "revise", "reject"],
        ac_results: dict[str, Literal["pass", "fail"]] | None = None,
        feedback: list[FeedbackItem] | None = None, extra_rounds: int = 0, wait_seconds: float = 540,
    ) -> str:
        """Your verdict. ac_results marks type=review ACs. approve requires every AC = pass.
        revise sends feedback to Gemini and runs a new round (returns its report). reject closes the task."""
        return await call(partial(
            orch.submit_review, task_id, verdict, ac_results,
            [f.model_dump() for f in feedback] if feedback else None, extra_rounds, wait_seconds))

    @mcp.tool()
    async def finish_task(
        task_id: str, action: Literal["merge", "keep", "discard"], auto_resolve_conflicts: bool = True,
    ) -> str:
        """merge: squash into the base branch (approved only; user's tree must be clean). If the base branch
        advanced, the task is first rebased onto it and its command ACs re-run; on rebase conflicts Gemini gets
        up to 2 special rounds to resolve them (protected/seed files are never touched), else the rebase is
        aborted, the worktree restored and the conflicted files reported (status conflict) for your decision.
        auto_resolve_conflicts=False skips Gemini and reports the conflict at once.
        keep: leave the branch. discard: delete worktree and branch. Ask the user before merge."""
        return await call(partial(orch.finish_task, task_id, action, auto_resolve_conflicts))

    @mcp.tool()
    async def list_artifacts(task_id: str) -> str:
        """Full list of multimedia artifacts (image/video/audio) added or modified by Gemini,
        with relative path, size, dimensions (when known), and absolute path in the worktree."""
        return await call(partial(orch.list_artifacts, task_id))

    @mcp.tool()
    async def list_tasks(repo_path: str | None = None) -> str:
        """List tasks (id, status, round, model, fallback, model_used, metrics, title)."""
        return await call(partial(orch.list_tasks, repo_path))

    @mcp.resource("cgm://config", mime_type="application/toml")
    async def config_resource() -> str:
        """Literal text of the active config.toml file, read from disk on each access."""
        return await call_resource(orch.read_config)

    @mcp.resource("cgm://tasks/{task_id}/log", mime_type="text/plain")
    async def task_log_resource(task_id: str) -> str:
        """Full untruncated logs for all rounds and iterations of a task."""
        return await call_resource(partial(orch.read_task_log, task_id))

    @mcp.resource("cgm://tasks/{task_id}/diff", mime_type="text/plain")
    async def task_diff_resource(task_id: str) -> str:
        """Full untruncated diff of a task (or final.diff snapshot once closed)."""
        return await call_resource(partial(orch.read_task_diff, task_id))

    @mcp.resource("cgm://tasks/{task_id}/artifacts", mime_type="text/plain")
    async def task_artifacts_resource(task_id: str) -> str:
        """Full untruncated list of multimedia artifacts for a task while its worktree exists."""
        return await call_resource(partial(orch.list_artifacts, task_id))

    return mcp


def main() -> None:
    settings = load_settings()
    for d in (settings.data_dir, settings.runs_dir, settings.worktrees_dir):
        d.mkdir(parents=True, exist_ok=True)
    store = TaskStore(settings.db_path)
    store.mark_interrupted()
    orch = Orchestrator(settings, store)
    atexit.register(orch.shutdown)
    build_server(orch).run()
