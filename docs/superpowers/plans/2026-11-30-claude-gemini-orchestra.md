# claude-gemini-mcp Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Local MCP server that lets Claude Code (architect) delegate implementation to Gemini via Antigravity CLI (`agy`, worker) inside an isolated git worktree, with an automatic inner loop against command checks and an outer review loop driven by Claude.

**Architecture:** Python package `claude_gemini_mcp`. Pure modules (config, models, store, git_ops, proc/checks, worker, report) are composed by `loop.py` (inner loop) and `orchestrator.py` (task lifecycle + background thread); `server.py` exposes them as FastMCP tools over stdio. A fake `agy` script drives all tests so no Gemini quota is spent.

**Tech Stack:** Python ≥3.11 (dev on 3.13), `mcp` (FastMCP), Pydantic v2, sqlite3, pytest. Git ≥2.30. Windows 11 first-class; must not break on Linux/macOS.

**Spec:** `docs/superpowers/specs/2026-11-30-claude-gemini-orchestra-design.md`

## Global Constraints

- Data dir default `~/.claude-gemini-mcp/` (override env `CGM_DATA_DIR`); contains `state.db`, `runs/<task_id>/`, `worktrees/<repo_name>/<task_id>/`, `config.toml`.
- Branch name `gemini/<task_id>`; task ids `T-0001`, `T-0002`, … (sequential per data dir).
- Defaults: `max_inner_iterations=3`, `max_outer_rounds=3`, AC `timeout_s=300`, agy timeout `1200`s, `wait_seconds=540`, report cap `3000` chars, `get_diff max_lines=200`, `get_log tail_lines=80`, Gemini summary cap `800` chars, failing-check tail `15` lines in report.
- Commit messages: seeds `architect: acceptance tests`, iterations `gemini: r<round> i<iter>`, merge `<title> (gemini/<task_id>)` + AC list body.
- Never return raw agy transcripts except via `get_log`. Every tool response ≤ `report_max_chars` (diff/log tools: line caps). Truncation marker: `…[truncado, ver get_log/get_diff]`.
- Never put credentials in code/logs/commits. agy auth is agy's own.
- AC/setup commands run via configured shell; never execute text produced by Gemini.
- Kill whole process trees on timeout/shutdown (Windows: `taskkill /T /F /PID`).
- Worker prompt is written to `<worktree>/.cgm/prompt.md`; `.cgm/` is never committed (pathspec exclude).
- Code, identifiers, tool descriptions in English; README and skill in Spanish.

## Review Focus

1. `agy` missing from PATH or not logged in → task ends `agent_error` with a one-line actionable message (no stack trace to Claude, no crash of the server). Test in Task 7.
2. Gemini edits/deletes a protected or seeded file to make a check pass → file restored from the previous commit, violation listed in report, check re-run against restored file. Test in Task 7.
3. Gemini output without a JSON block, or megabytes long → summary falls back to tail, report still ≤ cap. Tests in Tasks 5 and 6.
4. Repo path with spaces / backslashes, and a dirty user working tree at `create_task` → worktree created from HEAD, response warns that uncommitted changes are not included. Test in Task 8.
5. Gemini produces no changes in an iteration → no commit (`commit=None`), checks still run, loop continues. Test in Task 7.

---

### Task 1: Scaffold, config and models

**Files:**
- Create: `pyproject.toml`, `.gitignore`, `src/claude_gemini_mcp/__init__.py`, `src/claude_gemini_mcp/config.py`, `src/claude_gemini_mcp/models.py`, `tests/conftest.py`, `tests/test_config.py`, `tests/test_models.py`, `config.example.toml`

**Interfaces:**
- Produces:
  - `Settings` (frozen dataclass): `data_dir: Path`, `agy_path: str = "agy"`, `agy_args: list[str] = ["-p", "Lee y ejecuta las instrucciones de .cgm/prompt.md. Trabaja solo en este directorio."]`, `model: str | None = None`, `agy_timeout_s: int = 1200`, `ac_shell: ShellName = "bash"`, `bash_path: str | None = None`, `report_max_chars: int = 3000`, `prompt_template: Path | None = None`. `agy_args` supports placeholders `{prompt_file}` and `{model}`; when `model` is set and no arg contains `{model}`, `["--model", model]` is prepended.
  - `load_settings(config_path: Path | None = None) -> Settings` — reads `CGM_DATA_DIR` (default `~/.claude-gemini-mcp`), then TOML at `config_path` or `<data_dir>/config.toml` if present (`tomllib`); unknown keys raise `ValueError`.
  - `models.py`: `ShellName = Literal["bash","powershell","cmd"]`; `AcceptanceCriterion(id, description, type: Literal["command","review"], command: str|None=None, shell: ShellName|None=None, timeout_s: int=300, status: Literal["pending","pass","fail"]="pending", last_output: str="")` with id pattern `^AC-\d+$` and validator "command required iff type=='command'"; `TaskStatus(StrEnum)`: `created, setup_error, running, checks_passed, checks_failed, agent_error, interrupted, conflict, approved, rejected, merged, kept, discarded`; `Feedback(ac_id: str|None=None, comment: str)`; `IterationRecord(round: int, iteration: int, commit: str|None, agent_ok: bool, summary: str, failed_acs: list[str], protected_violations: list[str])`; `Task(id, repo_path, base_branch, base_commit, branch, worktree_path, title, spec, acceptance_criteria, context_files=[], protected_paths=[], max_inner_iterations=3, max_outer_rounds=3, outer_round=0, status=created, feedback=[], history=[], last_error="", created_at, updated_at)`; `Task` also rejects duplicate AC ids.

- [ ] **Step 1:** `git init`, create `.gitignore` (`.venv/`, `__pycache__/`, `.pytest_cache/`, `*.egg-info/`, `.cgm/`), `pyproject.toml` (name `claude-gemini-mcp`, src layout, deps `mcp>=1.2`, `pydantic>=2.6`; extra `dev = ["pytest>=8"]`; script `claude-gemini-mcp = "claude_gemini_mcp.server:main"`). Create venv `.venv`, `pip install -e .[dev]`. Verify: `python -c "from mcp.server.fastmcp import FastMCP"` exits 0.
- [ ] **Step 2: Write failing tests**
  - `test_load_settings_defaults(tmp_path, monkeypatch)`: `CGM_DATA_DIR=tmp_path` → `data_dir == tmp_path`, `agy_path == "agy"`, `report_max_chars == 3000`.
  - `test_load_settings_reads_toml`: `config.toml` with `agy_timeout_s = 60` and `ac_shell = "powershell"` → reflected.
  - `test_load_settings_unknown_key_raises`.
  - `test_command_ac_requires_command`, `test_review_ac_rejects_command`, `test_ac_id_pattern` (`"X-1"` invalid), `test_task_rejects_duplicate_ac_ids`.
- [ ] **Step 3:** Run `pytest tests/test_config.py tests/test_models.py -v` → FAIL (import errors).
- [ ] **Step 4:** Implement `config.py`, `models.py`; `config.example.toml` documenting every key with defaults. `tests/conftest.py` provides fixture `settings(tmp_path)` with `data_dir=tmp_path/"data"`.
- [ ] **Step 5:** Run → PASS.
- [ ] **Step 6:** Commit `feat: scaffold, settings and models`.

### Task 2: SQLite task store

**Files:** Create `src/claude_gemini_mcp/store.py`, `tests/test_store.py`

**Interfaces:**
- Consumes: `Task`, `TaskStatus`.
- Produces: `class TaskStore(db_path: Path)` with `next_id() -> str`, `save(task: Task) -> None` (upsert; table `tasks(id TEXT PK, repo_path TEXT, status TEXT, data TEXT JSON, updated_at TEXT)`; sets `updated_at`), `get(task_id: str) -> Task` (raises `KeyError`), `list(repo_path: str | None = None) -> list[Task]` (newest first), `mark_interrupted() -> list[str]` (every `running` → `interrupted`, returns ids). Thread-safe: one connection per call (`check_same_thread` irrelevant), `PRAGMA journal_mode=WAL`.

- [ ] **Step 1: Failing tests:** `test_next_id_sequential` (`T-0001`, then after save `T-0002`), `test_save_get_roundtrip` (AC list and history survive), `test_get_missing_raises_keyerror`, `test_list_filters_by_repo`, `test_mark_interrupted_only_running`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run → PASS.
- [ ] **Step 5:** Commit `feat: sqlite task store`.

### Task 3: Git operations

**Files:** Create `src/claude_gemini_mcp/git_ops.py`, `tests/test_git_ops.py`; add fixture `git_repo(tmp_path)` to `tests/conftest.py` (repo in a path **containing a space**, local `user.name/email`, one commit on branch `main` with `src/app.py` and `tests/test_app.py`).

**Interfaces:**
- Produces: `GitError(RuntimeError)`; `FileStat(path: str, added: int, deleted: int)` dataclass; functions:
  - `run_git(args: list[str], cwd: Path) -> str` (raises `GitError` with stderr)
  - `is_git_repo(path) -> bool`, `current_branch(repo) -> str`, `head_commit(repo) -> str`, `is_clean(repo) -> bool`
  - `create_worktree(repo, worktree: Path, branch: str, base_commit: str) -> None`
  - `commit_all(worktree, message) -> str | None` — `git add -A -- . ":(exclude).cgm"`; returns sha or `None` if nothing staged; if repo has no identity uses `-c user.name=claude-gemini-mcp -c user.email=noreply@localhost`.
  - `files_in_commit(worktree, commit) -> list[str]`
  - `restore_paths(worktree, paths: list[str], ref: str) -> None` — files existing at `ref` are checked out from it; files absent at `ref` are deleted.
  - `diff_stats(worktree, base_commit) -> list[FileStat]` (`--numstat`, binary → 0/0)
  - `diff(worktree, base_commit, path: str | None, max_lines: int) -> str` (truncated with marker)
  - `merge_base_into(worktree, base_branch) -> bool` (False + `merge --abort` on conflict)
  - `squash_merge(repo, branch, message) -> str` (sha)
  - `remove_worktree(repo, worktree, branch, delete_branch: bool) -> None` (`worktree remove --force`, `branch -D`)

- [ ] **Step 1: Failing tests** (all on `git_repo`): `test_create_worktree_branch_from_head`, `test_commit_all_excludes_cgm_dir` (`.cgm/prompt.md` never in commit), `test_commit_all_nothing_returns_none`, `test_restore_paths_reverts_modified_and_deletes_new`, `test_diff_stats_counts`, `test_diff_truncates_at_max_lines`, `test_merge_base_into_conflict_returns_false_and_clean`, `test_squash_merge_creates_single_commit`, `test_remove_worktree_deletes_branch`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement with `subprocess.run([...], cwd=..., capture_output=True, text=True, encoding="utf-8", errors="replace")`.
- [ ] **Step 4:** Run → PASS.
- [ ] **Step 5:** Commit `feat: git worktree operations`.

### Task 4: Process runner and AC checks

**Files:** Create `src/claude_gemini_mcp/proc.py`, `src/claude_gemini_mcp/checks.py`, `tests/test_checks.py`

**Interfaces:**
- Produces:
  - `proc.py`: `ProcResult(exit_code: int | None, output: str, timed_out: bool)` with property `ok` (`exit_code == 0 and not timed_out`); `run_process(argv: list[str], cwd: Path, timeout_s: float, stdin_text: str | None = None, log_path: Path | None = None, on_start: Callable[[subprocess.Popen], None] | None = None) -> ProcResult` — merges stderr into stdout, streams to `log_path` if given, kills tree on timeout; `kill_tree(pid: int) -> None`. `FileNotFoundError` for missing executable propagates.
  - `checks.py`: `detect_bash() -> str` (prefers `C:\Program Files\Git\bin\bash.exe`, then `shutil.which("bash")` **excluding** `System32\bash.exe` (WSL)); `shell_argv(shell: ShellName, command: str, bash_path: str | None) -> list[str]` (`[bash, "-lc", cmd]`, `["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd]`, `["cmd", "/d", "/c", cmd]`); `run_command(command, cwd, shell, bash_path, timeout_s) -> ProcResult`; `run_checks(criteria: list[AcceptanceCriterion], cwd, default_shell, bash_path) -> dict[str, ProcResult]` (only `type=="command"`; mutates each AC's `status` and `last_output` = last 15 lines).

- [ ] **Step 1: Failing tests:** `test_run_command_bash_ok` (`echo hola` → ok, output contains `hola`), `test_run_command_nonzero_fails`, `test_run_command_timeout_kills` (`sleep 5`, timeout 1 → `timed_out`, returns in < 4s), `test_run_command_powershell` (skip if not Windows), `test_run_checks_sets_status_and_tail` (20-line output → `last_output` has 15 lines), `test_run_checks_skips_review_acs`, `test_detect_bash_not_wsl` (Windows only).
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement (`subprocess.Popen`, `creationflags=CREATE_NEW_PROCESS_GROUP` on Windows).
- [ ] **Step 4:** Run → PASS.
- [ ] **Step 5:** Commit `feat: process runner and acceptance checks`.

### Task 5: Worker (agy invocation, prompt, parsing) + fake agy

**Files:** Create `src/claude_gemini_mcp/worker.py`, `prompts/worker.md` (packaged as `src/claude_gemini_mcp/prompts/worker.md`), `tests/fake_agy.py`, `tests/test_worker.py`

**Interfaces:**
- Consumes: `Settings`, `Task`, `run_process`.
- Produces:
  - `AgentResult(ok: bool, exit_code: int | None, timed_out: bool, summary: str, self_report: dict[str, str], open_questions: list[str], error: str = "")`
  - `render_prompt(task: Task, check_failures: dict[str, str], template_path: Path | None = None) -> str` — `string.Template.safe_substitute` with `$title $spec $criteria $context_files $protected_paths $feedback $check_failures` (empty sections render as `(ninguno)`).
  - `parse_agent_output(output: str) -> tuple[str, dict[str, str], list[str]]` — last fenced ```json block, else last balanced `{...}` containing `"summary"`; fallback: last 800 chars as summary. Summary capped at 800 chars.
  - `build_agy_argv(settings: Settings, prompt_file: Path) -> list[str]`
  - `run_agent(task: Task, prompt: str, settings: Settings, log_path: Path, on_start=None) -> AgentResult` — writes `<worktree>/.cgm/prompt.md`, runs argv with `cwd=worktree`; missing executable → `ok=False, error="agy no encontrado en '<path>'. Instálalo e inicia sesión (agy) o ajusta agy_path en config.toml."`; non-zero exit → `error` = last 5 log lines.
  - `AgentRunner = Callable[[Task, str, Settings, Path, Callable | None], AgentResult]` type alias (used for injection).
- `tests/fake_agy.py`: reads env `FAKE_AGY_SCENARIO` (JSON file path) describing per-call actions: `writes: {path: content}`, `deletes: [path]`, `stdout: str`, `exit_code: int`, `sleep_s: float`; call counter stored next to the scenario file. Settings for tests: `agy_path = sys.executable`, `agy_args = [str(fake_agy.py), "{prompt_file}"]`.

- [ ] **Step 1: Failing tests:** `test_render_prompt_contains_acs_feedback_and_failures`, `test_render_prompt_empty_sections`, `test_parse_json_block`, `test_parse_no_json_falls_back_to_tail` (10k chars → summary ≤ 800), `test_build_argv_model_prepended`, `test_run_agent_with_fake_writes_file` (file appears in worktree, `.cgm/prompt.md` exists, log written), `test_run_agent_missing_binary_message`, `test_run_agent_timeout` (`sleep_s=5`, `agy_timeout_s=1`).
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement; write `worker.md` per spec §6.8 (role, spec, ACs, context files, protected paths, feedback, check failures, rules: no commits/branch changes, stay in cwd, run AC commands before finishing, end with the JSON block).
- [ ] **Step 4:** Run → PASS.
- [ ] **Step 5:** Commit `feat: agy worker and prompt template`.

### Task 6: Compact report

**Files:** Create `src/claude_gemini_mcp/report.py`, `tests/test_report.py`

**Interfaces:**
- Consumes: `Task`, `FileStat`.
- Produces: `truncate_tail(text: str, limit: int) -> str` (keeps tail, prefixes marker when cut); `build_report(task: Task, files: list[FileStat], max_chars: int, notes: list[str] | None = None) -> str` — layout of spec §6.7: header `task <id> · ronda r/R · iter i/I · status: <status>`, `Archivos:` (≤15 files, then `+N más`), one line per AC (`[type] PASS|FAIL|PENDING`, command or description, failing tail indented), `Resumen de Gemini:` (latest history summary), `Preguntas abiertas:`, `Avisos:` (protected violations, notes, last_error). If over `max_chars`, shrink in this order: AC tails → file list → summary; final hard cut with marker.

- [ ] **Step 1: Failing tests:** `test_report_has_header_files_and_ac_lines`, `test_report_respects_cap_with_huge_inputs` (50 ACs × 2k output, 500 files → `len <= 3000` and every AC id still present), `test_report_lists_protected_violations`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run → PASS.
- [ ] **Step 5:** Commit `feat: compact report builder`.

### Task 7: Inner loop

**Files:** Create `src/claude_gemini_mcp/loop.py`, `tests/test_loop.py`

**Interfaces:**
- Consumes: Tasks 2–6.
- Produces: `run_inner_loop(task: Task, settings: Settings, store: TaskStore, agent_runner: AgentRunner = run_agent, on_start: Callable | None = None, should_stop: Callable[[], bool] = lambda: False) -> Task`. Algorithm per spec §6.5; for each iteration `i`: render prompt (failures from previous iteration's failing ACs `last_output`), run agent (log `runs/<id>/r<round>-i<i>.log`), on `ok=False` → status `agent_error`, `last_error=error`, save, return. Then `commit_all` (`gemini: r<round> i<i>`); compute violations = files in that commit matching `protected_paths` (`fnmatch`, forward slashes); if any → `restore_paths(..., ref=<commit>^)` and commit `revert protected paths`. Run checks; append `IterationRecord`; save after every iteration. All command ACs pass → `checks_passed`; budget spent → `checks_failed`. Task with zero command ACs → `checks_passed` after one iteration. `should_stop()` true between steps → `interrupted`.
- `matches_protected(path: str, patterns: list[str]) -> bool` exported.

- [ ] **Step 1: Failing tests** (fake agy + `git_repo` + real worktree):
  - `test_passes_first_iteration` (fake writes file making `test -f out.txt` pass → `checks_passed`, 1 history record).
  - `test_fixes_on_second_iteration` (call 1 writes wrong content, call 2 right; AC `grep -q ok out.txt` → `checks_passed`, 2 records, iteration-2 prompt contains iteration-1 failure tail).
  - `test_budget_exhausted_checks_failed` (always wrong, max 3 → 3 records, `checks_failed`).
  - `test_protected_violation_restored` (fake overwrites `tests/test_app.py` → content restored, violation recorded, check uses restored file).
  - `test_no_changes_iteration_commit_none`.
  - `test_agent_missing_binary_agent_error` (Review Focus 1).
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run → PASS.
- [ ] **Step 5:** Commit `feat: inner worker/check loop`.

### Task 8: Orchestrator (task lifecycle)

**Files:** Create `src/claude_gemini_mcp/orchestrator.py`, `tests/test_orchestrator.py`

**Interfaces:**
- Consumes: everything above.
- Produces `class Orchestrator(settings: Settings, store: TaskStore, agent_runner: AgentRunner = run_agent)`, every public method returns `str` (already compact) and raises `ToolError(ValueError)` for user errors:
  - `create_task(repo_path, title, spec, acceptance_criteria: list[dict], context_files=None, protected_paths=None, seed_files: dict[str, str] | None = None, copy_untracked: list[str] | None = None, setup_command: str | None = None, max_inner_iterations=3, max_outer_rounds=3) -> str` — validates git repo (else `ToolError("no es un repo git: …")`), resolves path, worktree at `<data>/worktrees/<repo_name>/<id>`, seeds (written, committed `architect: acceptance tests`, added to `protected_paths`), copies untracked, runs `setup_command` (shell `ac_shell`, timeout 900 s; failure → `setup_error` + tail). Response: id, branch, worktree path, setup result, warning `"Hay cambios sin commit en tu repo; no se incluyen en la tarea."` when `not is_clean`.
  - `run_task(task_id, wait_seconds=540) -> str` — allowed from `created` (round 1), `interrupted` (same round), `conflict` (same round); else `ToolError`. Starts daemon thread running `run_inner_loop`, then `wait`.
  - `wait_task(task_id, wait_seconds=540) -> str` — joins thread up to timeout; if still running → `"task <id>: running (ronda r, iter i). Llama wait_task de nuevo."`; else `build_report`.
  - `submit_review(task_id, verdict: Literal["approve","revise","reject"], ac_results: dict[str, Literal["pass","fail"]] | None = None, feedback: list[dict] | None = None, extra_rounds: int = 0, wait_seconds=540) -> str` — only from `checks_passed|checks_failed|agent_error|conflict`. Applies `ac_results` to review ACs. `approve` requires all ACs `pass` else `ToolError` listing offenders → `approved`. `reject` → `rejected` (worktree kept until `finish_task`). `revise` → store feedback, `max_outer_rounds += extra_rounds`; if `outer_round >= max_outer_rounds` → return `budget_exhausted` text (status unchanged); else `outer_round += 1`, reset review ACs to `pending`, run like `run_task`.
  - `finish_task(task_id, action: Literal["merge","keep","discard"]) -> str` — `merge` only from `approved`, per spec §6.4 "Merge seguro" (`merge_blocked` text if user tree not clean or not on `base_branch`; conflict → status `conflict`, text tells Claude to `submit_review(revise)`); `keep` → status `kept`, remove worktree but keep branch; `discard` → kill running agent if any, remove worktree + branch, `discarded`.
  - `get_diff(task_id, path=None, max_lines=200) -> str`, `get_log(task_id, round: int, iteration: int, tail_lines=80) -> str`, `list_tasks(repo_path=None) -> str` (one line per task: id, status, title, ronda).
  - `shutdown() -> None` — signals `should_stop`, kills active agy process trees (captured via `on_start`), marks running tasks `interrupted`.

- [ ] **Step 1: Failing tests** (fake agy):
  - `test_create_task_seeds_protected_and_dirty_warning` (dirty repo path with space → warning text; seed file committed and in `protected_paths`).
  - `test_create_task_not_git_raises`.
  - `test_setup_command_failure_sets_setup_error`.
  - `test_full_cycle_revise_then_approve_merge` (run → checks_passed with review AC pending → `approve` fails → `revise` with feedback → feedback text appears in round-2 prompt → `approve` with `ac_results={"AC-2":"pass"}` → `merge` → single squash commit on `main`, worktree gone).
  - `test_wait_returns_running_when_slow` (`sleep_s=3`, `wait_seconds=0.5`).
  - `test_outer_budget_exhausted`.
  - `test_merge_blocked_when_user_tree_dirty`.
  - `test_discard_removes_branch`.
  - `test_shutdown_marks_interrupted_and_resume`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement (one `threading.Lock` per task id; thread registry dict). **Step 4:** Run → PASS.
- [ ] **Step 5:** Commit `feat: orchestrator task lifecycle`.

### Task 9: MCP server

**Files:** Create `src/claude_gemini_mcp/server.py`, `src/claude_gemini_mcp/__main__.py`, `tests/test_server.py`

**Interfaces:**
- Consumes: `Orchestrator`, `load_settings`, `TaskStore`.
- Produces: `build_server(orchestrator: Orchestrator) -> FastMCP` (name `gemini-worker`) registering 8 **async** tools named exactly as spec §6.4 (`create_task, run_task, wait_task, get_diff, get_log, submit_review, finish_task, list_tasks`), each delegating via `anyio.to_thread.run_sync` so long waits never block the event loop; `ToolError` → returned as error text. Docstrings = concise tool descriptions (English) incl. AC JSON shape. `main() -> None`: `load_settings()`, create dirs, `store.mark_interrupted()`, register `atexit(orchestrator.shutdown)`, `mcp.run()` (stdio). `__main__.py` calls `main()`.

- [ ] **Step 1: Failing test:** `test_server_lists_eight_tools` (in-memory client from `mcp.shared.memory.create_connected_server_and_client_session`, `list_tools` names equal the set) and `test_list_tasks_tool_roundtrip`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run → PASS; also run whole suite `pytest -q` → all PASS.
- [ ] **Step 5:** Commit `feat: FastMCP server`.

### Task 10: Claude skill, README, installer

**Files:** Create `skills/gemini-architect/SKILL.md`, `README.md`, `scripts/install.ps1`

**Interfaces:** Consumes tool names/params from Task 9.

- [ ] **Step 1:** `SKILL.md` (Spanish; frontmatter `name: gemini-architect`, description triggering on "delegar a Gemini", "usa gemini como obrero", implementation tasks with verifiable criteria). Content per spec §6.10: when to delegate vs not, how to write spec + ACs (prefer `command`, Git Bash syntax by default), seed tests via `seed_files`, flow `create_task → run_task/wait_task → report → get_diff selectivo → submit_review → finish_task` (ask the user before `merge`), never read full logs unless `agent_error`, how to read the report.
- [ ] **Step 2:** `scripts/install.ps1`: creates `.venv`, `pip install -e .`, copies skill to `$HOME\.claude\skills\gemini-architect\`, copies `config.example.toml` to data dir if absent, prints (does not run) the `claude mcp add gemini-worker -s user -- "<repo>\.venv\Scripts\python.exe" -m claude_gemini_mcp` command and the `agy` login reminder.
- [ ] **Step 3:** `README.md` (Spanish): what it is, research credits (antigravity-for-claude-code, Galley), requirements (`agy` installed + logged in with AI Pro, git, Python ≥3.11), install, config keys, `MCP_TOOL_TIMEOUT` note, security warning (agy runs commands on the machine; worktree isolates code, not the system), manual smoke test.
- [ ] **Step 4:** Verify: run `scripts/install.ps1` → exits 0, skill file present at destination.
- [ ] **Step 5:** Commit `docs: skill, README and installer`.

### Task 11: Real smoke test with agy (needs user)

- [ ] **Step 1:** User installs `agy` and logs in with AI Pro (interactive; Claude cannot do it). Run `agy --help`; adjust `agy_args`/permission mode defaults in `config.example.toml` and `Settings` if flags differ from assumptions (prompt via file path arg, `--mode`).
- [ ] **Step 2:** Register server (`claude mcp add …`), restart Claude Code, create toy repo with one failing pytest, run full cycle through the tools.
- [ ] **Step 3:** Expected: `checks_passed`, report ≤3000 chars, merge squash commit present. Record outcome in README "Estado verificado".
- [ ] **Step 4:** Commit `docs: verified smoke test`.
