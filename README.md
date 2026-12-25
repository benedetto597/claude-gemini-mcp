# claude-gemini-mcp

![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![MCP](https://img.shields.io/badge/MCP-stdio%20JSON--RPC-informational)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

A local MCP server where **Claude Code acts as the architect** (designs, defines acceptance criteria, reviews, approves) and **Gemini acts as the worker** (implements) via **Antigravity CLI (`agy`)** on a Google AI Pro license. Every task runs inside an isolated Git worktree with an autonomous implement-commit-verify loop that saves Claude quota without giving up quality control.

## Overview

Delegating implementation to a second model only pays off if the architect does not have to read raw transcripts or baby-sit retries. Existing open-source tools surveyed in November 2026 did not combine Claude-as-architect, Gemini-as-worker, and a deterministic acceptance-criteria (AC) loop:

- [VKirill/antigravity-for-claude-code](https://github.com/VKirill/antigravity-for-claude-code) established the right role split, but was archived in June 2026 and depended on `tmux`.
- [shinpr/Galley](https://dev.to/shinpr/a-second-pair-of-eyes-for-claude-code-building-galley-a-local-runner-that-checks-the-work-before-9ie) introduced ID-addressed acceptance criteria and structured verdicts, without Gemini.

`claude-gemini-mcp` combines the architect/worker split of the former with the acceptance-criteria verification loop of the latter. See the full design document in [docs/superpowers/specs/2026-11-30-claude-gemini-orchestra-design.md](docs/superpowers/specs/2026-11-30-claude-gemini-orchestra-design.md).

### Real-world usage snapshot

Generated on 2026-12-07 with `python scripts/usage_stats.py --markdown`:

| Metric | Value |
| --- | --- |
| Finished tasks | 48 (2026-12-01 to 2026-12-07) |
| Final outcomes | 37 merged (77.1%), 11 discarded (22.9%) |
| Approved on round 1 | 24/37 (64.9%) |
| Outer rounds (approved) | 1.0 median / 1.43 mean |
| Inner iterations per task | 1.0 median |
| Time per task | 9m 36s median (34 tasks with timing metrics) |
| Acceptance criteria evaluated | 154 (85.7% `command`, 14.3% `review`) |
| Distinct repositories | 10 |

## Features

- **Isolated Git worktrees and branches**: each task runs on `gemini/T-000N` in its own worktree; the base branch and working tree are untouched until `finish_task(merge)`.
- **Autonomous inner loop**: runs `agy`, commits changes, enforces protected paths, executes shell acceptance checks, and retries within budget without spending Claude tokens.
- **Deterministic + review acceptance criteria**: `command` ACs pass strictly on exit code `0` (`bash`, `powershell`, or `cmd`); `review` ACs are judged by Claude.
- **Protected paths and seeded tests**: `seed_files` are committed before the worker starts and automatically added to `protected_paths`; any worker edit to protected paths is reverted and flagged.
- **Parallel task execution**: run independent tasks concurrently (`wait_seconds=0`) and coordinate with `wait_any` or `wait_all`, backed by per-repo Git locks and nested Windows Job Objects (or POSIX process groups).
- **Smart rebase and conflict resolution on merge**: if the base branch advances, `finish_task(merge)` squashes onto the merge-base, rebases, re-runs `command` ACs, and gives Gemini up to 2 attempts to resolve non-protected conflicts before rolling back cleanly.
- **Resumable execution (`retry_task`)**: continues timed-out, interrupted, or failed tasks in their existing worktree with PID-based cross-session locking and atomic SQLite claiming.
- **Dynamic model routing**: configure a default model in `config.toml`, override per task with `model`, and automatically escalate to `fallback_model` on iteration 3+ after two consecutive `command` AC failures.
- **Multimedia artifact tracking**: detects added or modified images, video, and audio, parses image dimensions from headers using the stdlib (optional Pillow fallback), and keeps binary payloads out of diffs.
- **Zero-copy directory linking (`link_dirs`)**: attaches heavy untracked directories (e.g. `node_modules`) via NTFS junctions on Windows or symlinks on POSIX without copying.
- **Compact reports and untruncated MCP resources**: tool responses stay under `report_max_chars` (default 3,000 chars), while `cgm://` resources expose full logs, diffs, artifacts, and active configuration on demand.

## Architecture

### End-to-end execution flow

```mermaid
sequenceDiagram
    actor C as Claude Code (Architect)
    participant S as MCP Server (Orchestrator)
    participant W as Git Worktree (gemini/T-000N)
    participant G as Antigravity CLI (agy)
    participant K as AC Checks (Shell)

    C->>S: create_task(spec, ACs, seed_files, setup_command)
    S->>W: git worktree add + commit seed_files + setup_command
    S-->>C: task created (T-000N)

    C->>S: run_task(T-000N)
    loop Inner loop (up to max_inner_iterations, no Claude tokens)
        S->>W: write .cgm/prompt.md
        S->>G: invoke agy in worktree (with model or fallback_model)
        G-->>W: edit files and run local commands
        S->>W: commit changes and revert protected_paths
        S->>K: run command ACs
        K-->>S: pass / fail + output tail
    end
    S-->>C: compact report (capped at report_max_chars)

    opt Selective inspection
        C->>S: get_diff(path) / list_artifacts / get_log
        S-->>C: bounded diff, media metadata, or log tail
    end

    alt Changes needed
        C->>S: submit_review(revise, feedback)
        S->>G: start next outer round with per-AC feedback
    else All ACs pass
        C->>S: submit_review(approve, ac_results)
        S-->>C: status approved
        C->>S: finish_task(merge)
        S->>W: rebase if base advanced + re-run checks (auto-resolve conflicts)
        S->>W: squash merge into base branch and remove worktree
        S-->>C: merged commit SHA
    end
```

### Task status state machine

Every status below corresponds directly to `TaskStatus` in `src/claude_gemini_mcp/models.py`:

```mermaid
stateDiagram-v2
    [*] --> created: create_task
    [*] --> setup_error: setup_command fails

    state "Non-final states" as active {
        created --> running: run_task
        running --> checks_passed: all command ACs pass
        running --> checks_failed: inner budget exhausted
        running --> agent_error: agy error or timeout
        running --> interrupted: shutdown or dead owner PID

        interrupted --> running: run_task / retry_task
        agent_error --> running: retry_task / revise
        checks_failed --> running: retry_task / revise
        checks_passed --> running: submit_review(revise)
        conflict --> running: submit_review(revise)

        checks_passed --> approved: submit_review(approve)
        checks_passed --> rejected: submit_review(reject)
        checks_failed --> rejected: submit_review(reject)
        agent_error --> rejected: submit_review(reject)
        conflict --> rejected: submit_review(reject)

        approved --> checks_failed: merge rebase breaks ACs
        approved --> conflict: rebase conflict unresolved
        setup_error
    }

    approved --> merged: finish_task(merge)
    active --> kept: finish_task(keep) when idle
    active --> discarded: finish_task(discard)

    merged --> [*]
    kept --> [*]
    discarded --> [*]
```

### Core components

| Module | Responsibility |
| --- | --- |
| `server.py` | Standard-library stdio JSON-RPC server with lazy backend loading, serving `manifest.json` and dispatching tool/resource calls on daemon threads |
| `api.py` | Pydantic argument schemas, tool/resource registry, input validation, and `manifest.json` generator |
| `orchestrator.py` | `Orchestrator`: composes the stages below and shuts them down |
| `stages/` | One module per stage of the task lifecycle: `create`, `wait`, `run` (and `retry`), `review`, `integrate` (rebase/conflicts), `finish`, `inspection` (diffs, logs, resources); `core` holds the shared state and locks |
| `loop.py` | Inner worker/check loop, model escalation (`resolve_model`), protected-path reversion, and task/iteration metric updates |
| `worker.py` | Prompt rendering (`prompts/worker.md`, `prompts/resolve.md`), `agy` argv construction, execution, and JSON self-report parsing |
| `checks.py` | Shell command runner (`bash`, `powershell`, `cmd`) and `command` AC verification |
| `git_ops.py` | Worktree lifecycle, `info/exclude` blocks, binary-safe diffs, rebase helpers, and squash merge |
| `store.py` | SQLite WAL persistence, atomic task ID reservation, cross-session `claim`, and stale-PID interruption |
| `proc.py` | Subprocess runner with streaming logs, timeouts, nested Windows Job Objects (`ctypes`), and POSIX `killpg` |
| `report.py` | Progressive-degradation report builder that fits within `report_max_chars` while preserving metrics |
| `artifacts.py` | Multimedia discovery and header-only image dimension parsing (PNG, GIF, WebP, JPEG, SVG) |
| `links.py` | Cross-platform directory links (`_winapi.CreateJunction` on Windows, `os.symlink` on POSIX) |
| `models.py` / `config.py` | Pydantic v2 domain models (`Task`, `TaskStatus`, `AcceptanceCriterion`, `TaskMetrics`) and TOML/env settings |

## Tech stack

| Layer | Technology |
| --- | --- |
| Language | Python >= 3.11 |
| MCP server | Standard library (newline-delimited JSON-RPC 2.0 over stdio + `manifest.json`) |
| Validation & models | Pydantic v2 |
| Worker agent | Antigravity CLI (`agy`) |
| Isolation & VCS | Git worktrees, branches, rebase, squash merge |
| Persistence | SQLite (WAL mode) |
| Process management | Windows nested Job Objects (`ctypes`) / POSIX process groups (`setsid` + `killpg`) |
| Directory linking | NTFS junctions (`_winapi.CreateJunction`) / POSIX symlinks |
| Testing | `pytest`, simulated `agy` harness |

## Getting started

### Prerequisites

- **OS**: Windows 11 (also works on Linux and macOS)
- **Python**: >= 3.11
- **Git**: >= 2.30 (plus **Git Bash** on Windows for default `bash` AC commands)
- **Antigravity CLI (`agy`)**: installed and signed in with a Google AI Pro account. As of 2026-06-18, Gemini CLI stopped serving personal/AI Pro accounts; `agy` is the official replacement. Verify with `agy --help`.

### Install

**Windows (PowerShell):**

```powershell
git clone https://github.com/benedetto597/claude-gemini-mcp.git
cd claude-gemini-mcp
.\scripts\install.ps1
```

[scripts/install.ps1](scripts/install.ps1) creates `.venv`, installs the package in editable mode, copies the `gemini-architect` skill to `~/.claude/skills/gemini-architect`, and copies [config.example.toml](config.example.toml) to `~/.claude-gemini-mcp/config.toml` if one does not exist.

**Linux / macOS (bash):**

```bash
git clone https://github.com/benedetto597/claude-gemini-mcp.git
cd claude-gemini-mcp
python3 -m venv .venv
.venv/bin/pip install -e .
mkdir -p ~/.claude/skills/gemini-architect ~/.claude-gemini-mcp
cp -r skills/gemini-architect/* ~/.claude/skills/gemini-architect/
cp -n config.example.toml ~/.claude-gemini-mcp/config.toml
```

### Register in Claude Code

Register the MCP server using the exact path to the virtual environment's Python executable (`install.ps1` prints the exact Windows command):

```powershell
# Windows (PowerShell)
claude mcp add gemini-worker -s user -- "C:\path\to\claude-gemini-mcp\.venv\Scripts\python.exe" -m claude_gemini_mcp
```

```bash
# Linux / macOS
claude mcp add gemini-worker -s user -- "/path/to/claude-gemini-mcp/.venv/bin/python" -m claude_gemini_mcp
```

Restart Claude Code and ask, for example: *"delegate to Gemini: add pagination to the `/users` endpoint with tests"*.

## Usage

### MCP tools

| Tool | Purpose |
| --- | --- |
| `create_task` | Creates a task in an isolated worktree (`gemini/T-000N`): `spec`, `acceptance_criteria` (`command`/`review`), `seed_files` (protected tests), `copy_untracked`, `setup_command`, `model`, `fallback_model`, and `link_dirs` |
| `run_task` | Starts the inner loop and waits up to `wait_seconds` (default `540`); returns `running` on timeout, or launches immediately in the background with `wait_seconds=0` |
| `wait_task` | Continues waiting for a running task and returns its compact report once stopped |
| `wait_any` | Waits for parallel tasks and returns compact reports for all settled tasks plus one status line per task still running |
| `wait_all` | Waits until all listed tasks finish, returning one status line per task plus every compact report |
| `retry_task` | Resumes an interrupted, timed-out, or failed task in its existing worktree without losing prior commits (`extra_instructions`, `reset_budget`) |
| `get_diff` | On-demand bounded diff (full task or single file/directory; binary media summarized in 1 line) |
| `get_log` | Tail of Gemini's raw transcript for a specific `(round, iteration)` to diagnose `agent_error` |
| `list_artifacts` | Full list of added or modified multimedia artifacts with size, dimensions (`WxH`), and absolute worktree path |
| `submit_review` | Architect verdict: `approve` (marks `review` ACs, requires all ACs to pass), `revise` (per-AC feedback -> new round), or `reject` |
| `finish_task` | Closes the task: `merge` (squash onto base branch with optional rebase and conflict resolution via `auto_resolve_conflicts`), `keep` (preserve branch, delete worktree), or `discard` (stop processes and delete worktree and branch) |
| `list_tasks` | Lists tasks with status, round progress, configured/used models, and condensed metrics |

### MCP resources

Beyond the size-capped tools, the server exposes untruncated read-only resources:

| URI | MIME type | Content |
| --- | --- | --- |
| `cgm://config` | `application/toml` | Literal text of the active `config.toml` read from disk on each request (returns a TOML comment if missing). **Security notice:** do not store secrets, tokens, or credentials in `config.toml`. |
| `cgm://tasks/{task_id}/log` | `text/plain` | All `r<R>-i<I>.log` transcripts in numeric order, untruncated, separated by round/iteration headers (works on closed tasks too). |
| `cgm://tasks/{task_id}/diff` | `text/plain` | Full untruncated net diff from `work_base`/`base_commit` (or `merge-base` with the base branch) to `HEAD`. Binary media files (except `.svg`) are summarized without dumping bytes. On `finish_task`, a `runs/<task_id>/final.diff` snapshot is saved (before rebase on `merge`) and served after worktree removal. |
| `cgm://tasks/{task_id}/artifacts` | `text/plain` | Full untruncated list of added/modified multimedia artifacts while the worktree exists (git-ignored files are omitted). |

### End-to-end example

Walkthrough for a sample task (*"add CSV export with tests"*):

1. **Spec and ACs**: Claude writes a concise spec (`export_csv(rows)` in `src/export.py` with UTF-8 headers and escaping), deterministic `command` ACs (`AC-1`: `pytest tests/test_export.py -q`, `AC-2`: `ruff check src/export.py`), and a `review` AC (`AC-3`: edge cases and clean API).
2. **`create_task`**: creates an isolated Git worktree and branch `gemini/T-0001` from `HEAD`, optionally committing protected acceptance tests via `seed_files`.
3. **`run_task`**: runs Gemini inside the worktree. Without calling Claude, Gemini implements `src/export.py` and `tests/test_export.py`, commits, and the server automatically runs `AC-1` and `AC-2`, retrying with failure output if either fails.
4. **Compact report**: once checks pass (`checks_passed`), the server returns a report capped at 3,000 characters containing AC statuses, changed files, Gemini's summary, and execution metrics.
5. **`get_diff`**: Claude inspects only the files needed for `AC-3` (e.g., `get_diff("T-0001", path="src/export.py")`) without loading raw transcripts.
6. **`submit_review(approve)`**: marks `AC-3` as `pass` and moves the task to `approved` (or sends `revise` with per-AC feedback for another round).
7. **`finish_task(merge)`**: squash-merges `gemini/T-0001` onto the base branch (rebasing and re-checking ACs first if the base branch moved) and deletes the temporary worktree and branch.

### Parallel execution (`wait_any` / `wait_all`)

Each task owns its own worktree, branch, thread, and process tree, so independent tasks can run concurrently:

```text
create_task x 3                     -> T-0001, T-0002, T-0003
run_task(T-000N, wait_seconds=0)    -> returns "running" immediately (x3)
wait_any([T-0001, T-0002, T-0003])  -> report for settled task(s) + 1 status line per running task
  ... review settled task (submit_review / finish_task) ...
wait_any([remaining IDs])           -> next settled task
wait_all([...])                     -> waits for all; returns status lines + every report when done
```

- **Settled states**: any task no longer running (`checks_passed`, `checks_failed`, `agent_error` — timeouts appear as `agent_error (timeout)` — `interrupted`, `conflict`, etc.). A never-started `created` task counts as settled so waits do not hang.
- **Limits & cross-session polling**: up to 32 unique IDs per call (duplicates deduplicated). Tasks owned by another Claude Code session are polled in SQLite every 2 seconds.
- **Concurrency & isolation**: the orchestrator lock only guards short state transitions (never held while `agy`, checks, or `setup_command` execute); per-repo locks serialize Git metadata writes (`worktree`, `info/exclude`, squash merge). On Windows, nested Job Objects (`server` with `KILL_ON_JOB_CLOSE` -> `task` -> `process`, created suspended before assignment) ensure cancelling one task kills its entire tree including orphans without affecting sibling tasks. On POSIX, each subprocess runs in its own session/process group (`killpg`).
- Only parallelize **independent** tasks (disjoint files); if two tasks modify the same files, the second merge triggers rebase and conflict resolution.

### Base-branch integration (`finish_task(merge)`)

`finish_task(task_id, "merge", auto_resolve_conflicts=True)` requires status `approved` plus a clean repository checked out on the task's base branch:

1. **Base branch unchanged** since task creation -> direct squash merge.
2. **Base branch advanced** -> squashes task history onto its `merge-base` and runs `git rebase <base_branch>` inside the worktree:
   - **Clean rebase**: re-runs all `command` ACs on the rebased result. If they pass, proceeds to squash merge; if any fail, transitions to `checks_failed` on the rebased branch (call `submit_review(revise)`) without touching the base branch.
   - **Conflicts**: launches a dedicated `agy` resolution round ([src/claude_gemini_mcp/prompts/resolve.md](src/claude_gemini_mcp/prompts/resolve.md)) with `GIT_EDITOR=true` to clear conflict markers, continue the rebase, and re-pass `command` ACs (up to **2 attempts**; attempt 2 receives attempt 1's failure details and uses `fallback_model` if configured; logs saved to `runs/<task_id>/merge-r<round>-a<attempt>.log`).
   - **Unresolved after 2 attempts** (or `auto_resolve_conflicts=False`, or conflict on a protected path): runs `git rebase --abort`, restores the worktree to its exact pre-merge `HEAD`, files, and AC state, sets status to `conflict`, and lists the conflicted files so the architect can choose `submit_review(revise)`, `finish_task(keep)`, or `finish_task(discard)`.
3. **Protected paths and `seed_files`**: conflicts on protected paths abort immediately without calling Gemini; during resolution, protected files are snapshotted and any edit, deletion, or creation by Gemini is reverted before continuing.
4. If the base branch moves again while Gemini is resolving, `finish_task` returns `merge_blocked` without modifying the base branch.

### Resuming tasks (`retry_task`)

`retry_task(task_id, extra_instructions?, reset_budget?, wait_seconds?)` resumes an existing task inside its worktree and `gemini/T-000N` branch, preserving prior commits, `outer_round`, history, and iteration logs:

- **Use `retry_task`** after an `agy` timeout (`agent_error`), transient network/quota failure, closed session (`interrupted` or `running` with a dead owner PID), or `checks_failed` when partial work is worth keeping.
- **Do not use `retry_task`** when the spec needs to change (use `create_task`), when giving review feedback (use `submit_review(verdict="revise")`), after `setup_error` (fix `setup_command` and recreate), or when `agy` is missing/logged out.
- **`extra_instructions`** appends guidance to existing feedback along with a one-time resume note telling Gemini to build on existing work rather than starting over.
- **`reset_budget=True`** grants a fresh `max_inner_iterations` budget in the same outer round without consuming `max_outer_rounds` and resets the `fallback_model` escalation window relative to the new offset.
- **Cross-session safety**: verifies no live owner PID is running the task and performs an atomic conditional `UPDATE` (`store.claim`) in SQLite to prevent concurrent relaunches.

### Model routing

On each inner iteration, the worker model resolves in this priority order:

1. Task `fallback_model` (when triggered in the current round)
2. Task `model`
3. `model` in `config.toml`
4. `agy` default model

`fallback_model` activates from iteration 3 onward within a round (or `iteration_offset + 3` after `reset_budget=True`) if the first two iterations both completed cleanly in `agy` (`agent_ok=True`) but failed `command` ACs. Interrupted or `agent_error` iterations do not count, and every new outer round after `revise` returns to the normal model. Requires `max_inner_iterations >= 3` (`create_task` warns otherwise). Check available IDs with `agy models`.

### Multimedia workflow

For tasks producing or editing images, video, or audio (`.png`, `.jpg`, `.jpeg`, `.webp`, `.gif`, `.svg`, `.mp4`, `.webm`, `.mp3`, `.wav`, `.ogg`):

1. Configure `setup_command` (e.g., a `.venv` with `Pillow`) and `command` ACs validating format, dimensions, or duration (`Pillow`/`ffprobe`), plus a `review` AC for visual checks.
2. Inspect the compact report's multimedia artifacts section (or call `list_artifacts` for the full list with sizes, `WxH` dimensions, and absolute paths). `get_diff` never dumps binary media bytes (`.svg` remains text-diffed).
3. Open images directly with Claude's file reader via their absolute worktree paths (or PNG contact sheets / spectrograms for video and audio), then approve and merge.

### Metrics

Every iteration (`IterationRecord`) and task (`Task.metrics`) stores execution telemetry in SQLite:

- **Per iteration**: UTC ISO-8601 `started_at` / `finished_at`, monotonic `duration_s`, and `files_changed_count`, `lines_added`, `lines_deleted` relative to the previous commit (after reverting protected paths; binaries count as 1 file with `+0 -0`; failed iterations also record duration and incomplete-commit stats).
- **Per task**: `started_at` (first iteration), `finished_at` (last iteration), `duration_s` (**effective working time** summed across iterations, excluding human/architect review wait), `iterations_used`, `rounds_used`, and net cumulative `files_changed_count`, `lines_added`, `lines_deleted` from the task's net base to `HEAD`.

Compact reports always retain the final metrics summary line within `report_max_chars`, and `list_tasks` prints a condensed version per task.

## Configuration

Copy [config.example.toml](config.example.toml) to `~/.claude-gemini-mcp/config.toml` (all keys optional):

| Key | Default | Description |
| --- | --- | --- |
| `agy_path` | `"agy"` | Path to the Antigravity CLI executable |
| `agy_args` | `["-p", "Lee y ejecuta las instrucciones de .cgm/prompt.md. Trabaja solo en este directorio."]` | Arguments passed to `agy`; supports `{prompt_file}` and `{model}` placeholders |
| `model` | `None` (`agy` default) | Default model ID (prepends `--model <model>` unless `{model}` appears in `agy_args`) |
| `agy_timeout_s` | `1200` | Per-invocation timeout for `agy` in seconds |
| `ac_shell` | `"bash"` | Default shell for `command` ACs and `setup_command` (`bash`, `powershell`, or `cmd`) |
| `bash_path` | auto-detected | Explicit path to `bash.exe` (Git Bash on Windows) or `/bin/bash` |
| `report_max_chars` | `3000` | Character cap for compact reports returned to Claude |
| `prompt_template` | bundled template | Custom `string.Template` file overriding [src/claude_gemini_mcp/prompts/worker.md](src/claude_gemini_mcp/prompts/worker.md) |
| `link_dirs` | `[]` | Global untracked base-repo directories to link into every worktree (overridable per task; `[]` disables) |

### Environment variables

| Variable | Default | Description |
| --- | --- | --- |
| `CGM_DATA_DIR` | `~/.claude-gemini-mcp` | Root directory for `state.db`, `runs/`, `worktrees/`, and default `config.toml` |
| `CGM_CONFIG` | `<CGM_DATA_DIR>/config.toml` | Override path to the TOML configuration file |

- **Prompt file**: full worker prompts are written to `<worktree>/.cgm/prompt.md` (with a self-ignoring `.cgm/.gitignore`) so `agy` only receives a short pointer instruction, avoiding Windows command-line length limits.
- **Claude Code timeouts**: `run_task` waits up to `540` s by default. If your Claude Code client times out MCP tool calls sooner, pass a lower `wait_seconds` or raise `MCP_TOOL_TIMEOUT`.

## Guarantees and security

### Guarantees

- The base branch and working tree are untouched until `finish_task(merge)`, which requires a clean checkout on the base branch; rebase and conflict resolution happen strictly inside the worktree and roll back on failure.
- Only deterministic exit-code-0 checks mark `command` ACs as `pass`; only Claude can approve a task.
- Protected paths and `seed_files` modified by Gemini are automatically reverted and reported.
- Files from `copy_untracked` (e.g. `.env`), `link_dirs`, and untracked outputs of `setup_command` are never committed. Changes it makes to tracked files (e.g. a lockfile) go in their own commit before Gemini starts: they are part of the merge but not of `get_diff`, and `create_task` lists them.
- Default budgets are bounded at 3 inner iterations x 3 outer rounds.
- Multiple Claude Code sessions safely share `state.db`: task IDs are reserved atomically, active runs record their owner PID, and other sessions will not interrupt or relaunch them.

### Security

- `agy` executes commands on your machine with your user privileges; the Git worktree isolates **code**, not the **OS**. Configure the most restrictive `agy` permission flags that fit your workflow (for example `--sandbox` or `--mode auto` via `agy_args`). Raw transcripts stay local under `~/.claude-gemini-mcp/runs/`.
- **`link_dirs` caveat**: linked directories point directly to the base repository. Closing a task removes only the junction/symlink, never the target, but any write performed by Gemini or `setup_command` inside a linked directory **mutates the base repository**. Avoid mutable caches, do not combine `link_dirs` with `npm install` or `pip install` in `setup_command`, and avoid linking an editable `.venv` (`pip install -e .`), which would import the base repo instead of the worktree.

## Testing

Install dev dependencies and run the test suite with `pytest`:

```bash
# Linux / macOS
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest -q
```

```powershell
# Windows (PowerShell)
.\.venv\Scripts\python -m pip install -e ".[dev]"
.\.venv\Scripts\python -m pytest -q
```

The test suite uses a simulated `agy` runner ([tests/fake_agy.py](tests/fake_agy.py)) so it consumes zero quota. It covers models, configuration, SQLite persistence, Git worktrees, process management, acceptance checks, inner loop, protected paths, model routing, `link_dirs`, `retry_task`, parallel waits, rebase/conflict merging, multimedia artifacts, metrics, MCP resources, and an end-to-end test over the real stdio transport ([tests/test_stdio.py](tests/test_stdio.py)).

GitHub Actions runs `pytest -m "not slow"` on Windows with Python 3.11 and 3.13. Tests marked `slow` chain many Git and shell processes; run the whole suite locally before merging. Test files are independent, so several `pytest` processes can each take some of them at the same time.

**Verified real run** (2026-11-30, Windows 11, `agy` 1.5.20, Google AI Pro account, default `-p` flags): a *fizzbuzz* task with a seeded acceptance test and a `review` AC was implemented by Gemini in 1 iteration (~110 s), passed `AC-1`, returned a 460-character report, and squash-merged cleanly into `main` with worktree and branch cleanup. With `agy` 1.5.20, the default `-p` argument runs edits and commands non-interactively; add `"--sandbox"` to `agy_args` for stricter isolation.

## Project structure

```text
claude-gemini-mcp/
├── src/claude_gemini_mcp/
│   ├── __main__.py        module entry point (`python -m claude_gemini_mcp`)
│   ├── server.py          stdlib stdio JSON-RPC server with lazy backend loading
│   ├── api.py             Pydantic tool schemas, dispatch registry, and manifest builder
│   ├── manifest.json      pre-generated MCP tool and resource manifest
│   ├── orchestrator.py    composes the lifecycle stages
│   ├── stages/            core, create, wait, run, review, integrate, finish, inspection
│   ├── loop.py            inner worker/check loop, model escalation, protected-path revert
│   ├── worker.py          prompt rendering, agy invocation, JSON self-report parser
│   ├── checks.py          shell runner and command AC evaluation
│   ├── git_ops.py         worktree, diff, rebase, squash merge, and exclude helpers
│   ├── store.py           SQLite WAL persistence and atomic cross-session claiming
│   ├── proc.py            timeouts, nested Windows Job Objects, POSIX process groups
│   ├── report.py          size-capped compact report builder
│   ├── artifacts.py       multimedia detection and stdlib header dimension parsing
│   ├── links.py           NTFS junction and POSIX symlink helpers
│   ├── config.py          TOML and environment settings loader
│   ├── models.py          Pydantic v2 task, AC, status, and metric schemas
│   └── prompts/           editable worker.md and conflict-resolution resolve.md templates
├── skills/gemini-architect/
│   └── SKILL.md           Claude Code architect workflow skill
├── scripts/
│   ├── install.ps1        Windows setup script (venv, package, skill, config)
│   └── usage_stats.py     read-only SQLite aggregate usage report script
├── tests/                 pytest suite with fake_agy.py harness and stdio transport test
├── docs/                  architecture design spec and implementation plan
├── config.example.toml    documented default configuration template
└── pyproject.toml         package metadata and pytest configuration
```

## License

[MIT](LICENSE) © 2026 Edgar Benedetto
