"""Tests for per-task dynamic model routing (model / fallback_model / model_used)."""
from __future__ import annotations

import dataclasses
import json
import sqlite3
import time
from pathlib import Path

import anyio
import pytest
from pydantic import ValidationError

from claude_gemini_mcp.config import DEFAULT_AGY_ARGS
from claude_gemini_mcp.loop import resolve_model
from claude_gemini_mcp.models import AcceptanceCriterion, IterationRecord, Task, TaskStatus
from claude_gemini_mcp.orchestrator import Orchestrator, ToolError
from claude_gemini_mcp.report import build_report
from claude_gemini_mcp.store import TaskStore
from claude_gemini_mcp.worker import build_agy_argv
from conftest import FAKE_AGY, fake_argv
from mcp_client import connect


def ac_cmd(i: int, command: str) -> dict:
    return {"id": f"AC-{i}", "description": command, "type": "command", "command": command}


def _make_orch(fake_agy, *, default_model: str | None = None, with_model_arg: bool = True):
    settings, set_calls, prompt = fake_agy
    agy_args = [str(FAKE_AGY), "{prompt_file}", "--model", "{model}"] if with_model_arg else settings.agy_args
    s = dataclasses.replace(settings, agy_args=agy_args, model=default_model)
    orch = Orchestrator(s, TaskStore(s.db_path))
    return orch, set_calls, prompt


def _create(orch: Orchestrator, repo: Path, acs: list[dict], **kw) -> tuple[str, str]:
    out = orch.create_task(str(repo), "Título", "Especificación", acs, **kw)
    return out.split()[0], out


def _model_arg(argv: list[str]) -> str:
    idx = argv.index("--model")
    return argv[idx + 1]


def test_build_agy_argv_prepends_model_or_preserves_default(settings):
    p = Path("prompt.md")
    base = dataclasses.replace(settings, agy_path="agy", agy_args=list(DEFAULT_AGY_ARGS), model=None)
    assert build_agy_argv(base, p) == ["agy", *DEFAULT_AGY_ARGS]

    with_model = dataclasses.replace(base, model="fast-1")
    assert build_agy_argv(with_model, p) == ["agy", "--model", "fast-1", *DEFAULT_AGY_ARGS]


def test_task_model_validation_strip_empty_and_reject_flag():
    ac = [AcceptanceCriterion(id="AC-1", description="d", type="command", command="true")]
    base = dict(
        id="T-0001", repo_path="r", base_branch="main", base_commit="abc",
        branch="gemini/T-0001", worktree_path="w", title="t", spec="s",
        acceptance_criteria=ac,
    )
    t = Task(**base, model="  fast-1  ", fallback_model="  ")
    assert t.model == "fast-1"
    assert t.fallback_model is None
    assert t.model_used is None

    t_empty = Task(**base, model="", fallback_model="")
    assert t_empty.model is None and t_empty.fallback_model is None

    with pytest.raises(ValidationError):
        Task(**base, model="-x")
    with pytest.raises(ValidationError):
        Task(**base, fallback_model=" --evil")


def test_create_task_validation_and_warning_when_max_inner_lt_3(fake_agy, git_repo):
    orch, _, _ = _make_orch(fake_agy)
    try:
        with pytest.raises(ToolError, match="modelo"):
            orch.create_task(str(git_repo), "t", "s", [ac_cmd(1, "true")], model="-x")
        with pytest.raises(ToolError, match="modelo"):
            orch.create_task(str(git_repo), "t", "s", [ac_cmd(1, "true")], fallback_model="--flag")

        tid, out = _create(
            orch, git_repo, [ac_cmd(1, "true")],
            max_inner_iterations=2, model="  fast  ", fallback_model="strong",
        )
        assert "nunca se usará" in out
        saved = orch.store.get(tid)
        assert saved.model == "fast" and saved.fallback_model == "strong"

        _, out_empty_fb = _create(
            orch, git_repo, [ac_cmd(1, "true")],
            max_inner_iterations=2, model="", fallback_model="   ",
        )
        assert "nunca se usará" not in out_empty_fb
    finally:
        orch.shutdown()


def test_task_model_overrides_settings_model(fake_agy, git_repo, tmp_path):
    orch, set_calls, _ = _make_orch(fake_agy, default_model="cfg-model")
    try:
        set_calls([{"writes": {"ok.txt": "1"}}])
        tid, _ = _create(orch, git_repo, [ac_cmd(1, "test -f ok.txt")], model="task-model")
        report = orch.run_task(tid, wait_seconds=300)
        assert _model_arg(fake_argv(tmp_path, 1)) == "task-model"
        saved = orch.store.get(tid)
        assert saved.model == "task-model"
        assert saved.model_used == "task-model"
        assert saved.history[0].model_used == "task-model"
        assert "Modelo: task-model · fallback: - · usado: task-model" in report
    finally:
        orch.shutdown()


def test_without_task_model_uses_settings_model_without_copying(fake_agy, git_repo, tmp_path):
    orch, set_calls, _ = _make_orch(fake_agy, default_model="cfg-model")
    try:
        set_calls([{"writes": {"ok.txt": "1"}}])
        tid, _ = _create(orch, git_repo, [ac_cmd(1, "test -f ok.txt")])
        report = orch.run_task(tid, wait_seconds=300)
        assert _model_arg(fake_argv(tmp_path, 1)) == "cfg-model"
        saved = orch.store.get(tid)
        assert saved.model is None
        assert saved.model_used == "cfg-model"
        assert saved.history[0].model_used == "cfg-model"
        assert "Modelo: predeterminado · fallback: - · usado: cfg-model" in report
    finally:
        orch.shutdown()


def test_without_any_model_argv_is_identical_to_before(fake_agy, git_repo, tmp_path):
    orch, set_calls, _ = _make_orch(fake_agy, default_model=None, with_model_arg=False)
    try:
        set_calls([{"writes": {"ok.txt": "1"}}])
        tid, _ = _create(orch, git_repo, [ac_cmd(1, "test -f ok.txt")])
        report = orch.run_task(tid, wait_seconds=300)
        argv = fake_argv(tmp_path, 1)
        assert len(argv) == 1 and argv[0].endswith("prompt.md")
        assert "--model" not in argv
        saved = orch.store.get(tid)
        assert saved.model is None and saved.fallback_model is None and saved.model_used is None
        assert saved.history[0].model_used is None
        assert "Modelo: predeterminado · fallback: - · usado: predeterminado" in report
    finally:
        orch.shutdown()


@pytest.mark.slow
def test_two_failures_escalate_to_fallback_on_iter_3_and_4(fake_agy, git_repo, tmp_path):
    orch, set_calls, _ = _make_orch(fake_agy, default_model="cfg-model")
    try:
        set_calls([
            {"writes": {"f.txt": "bad1"}},
            {"writes": {"f.txt": "bad2"}},
            {"writes": {"f.txt": "bad3"}},
            {"writes": {"f.txt": "good"}},
        ])
        tid, _ = _create(
            orch, git_repo, [ac_cmd(1, "grep -q good f.txt")],
            max_inner_iterations=4, model="fast-m", fallback_model="strong-m",
        )
        report = orch.run_task(tid, wait_seconds=300)
        assert "checks_passed" in report
        assert [_model_arg(fake_argv(tmp_path, i)) for i in (1, 2, 3, 4)] == [
            "fast-m", "fast-m", "strong-m", "strong-m",
        ]
        saved = orch.store.get(tid)
        assert saved.model_used == "strong-m"
        assert [h.model_used for h in saved.history] == ["fast-m", "fast-m", "strong-m", "strong-m"]
        assert "Modelo: fast-m · fallback: strong-m · usado: strong-m" in report
        listing = orch.list_tasks()
        assert "modelo=fast-m fallback=strong-m usado=strong-m" in listing
    finally:
        orch.shutdown()


def test_without_fallback_iter_3_uses_normal_model(fake_agy, git_repo, tmp_path):
    orch, set_calls, _ = _make_orch(fake_agy, default_model="cfg-model")
    try:
        set_calls([{}, {}, {}])
        tid, _ = _create(orch, git_repo, [ac_cmd(1, "false")], max_inner_iterations=3, model="fast-m")
        report = orch.run_task(tid, wait_seconds=300)
        assert "checks_failed" in report
        assert [_model_arg(fake_argv(tmp_path, i)) for i in (1, 2, 3)] == ["fast-m", "fast-m", "fast-m"]
        assert orch.store.get(tid).model_used == "fast-m"
    finally:
        orch.shutdown()


def test_success_on_iter_2_does_not_escalate(fake_agy, git_repo, tmp_path):
    orch, set_calls, _ = _make_orch(fake_agy, default_model="cfg-model")
    try:
        set_calls([{"writes": {"f.txt": "bad"}}, {"writes": {"f.txt": "good"}}])
        tid, _ = _create(
            orch, git_repo, [ac_cmd(1, "grep -q good f.txt")],
            max_inner_iterations=3, model="fast-m", fallback_model="strong-m",
        )
        report = orch.run_task(tid, wait_seconds=300)
        assert "checks_passed" in report
        assert [_model_arg(fake_argv(tmp_path, i)) for i in (1, 2)] == ["fast-m", "fast-m"]
        assert not (tmp_path / "scenario.argv3.json").exists()
        assert orch.store.get(tid).model_used == "fast-m"
    finally:
        orch.shutdown()


@pytest.mark.slow
def test_new_round_returns_to_normal_model(fake_agy, git_repo, tmp_path):
    orch, set_calls, _ = _make_orch(fake_agy, default_model="cfg-model")
    try:
        set_calls([
            {"writes": {"f.txt": "bad1"}},
            {"writes": {"f.txt": "bad2"}},
            {"writes": {"f.txt": "bad3"}},
            {"writes": {"f.txt": "good"}},
        ])
        tid, _ = _create(
            orch, git_repo, [ac_cmd(1, "grep -q good f.txt")],
            max_inner_iterations=3, model="fast-m", fallback_model="strong-m",
        )
        r1 = orch.run_task(tid, wait_seconds=300)
        assert "checks_failed" in r1
        assert [_model_arg(fake_argv(tmp_path, i)) for i in (1, 2, 3)] == ["fast-m", "fast-m", "strong-m"]

        r2 = orch.submit_review(tid, "revise", feedback=[{"comment": "pon good"}], wait_seconds=300)
        assert "checks_passed" in r2
        assert _model_arg(fake_argv(tmp_path, 4)) == "fast-m"
        saved = orch.store.get(tid)
        assert saved.model_used == "fast-m"
        assert [h.model_used for h in saved.history] == ["fast-m", "fast-m", "strong-m", "fast-m"]
    finally:
        orch.shutdown()


def test_interrupted_iteration_does_not_count_as_ac_failure(fake_agy, git_repo, tmp_path):
    orch, set_calls, _ = _make_orch(fake_agy, default_model="cfg-model")
    try:
        # Call 1 (iter 1): sleeps so shutdown interrupts it -> agent_ok=False
        # Call 2 (iter 2 on resume): fails AC -> 1st real AC failure
        # Call 3 (iter 3 on resume): only 1 AC failure in round -> still normal model, NOT fallback
        set_calls([
            {"sleep_s": 20},
            {"writes": {"f.txt": "bad"}},
            {"writes": {"f.txt": "good"}},
        ])
        tid, _ = _create(
            orch, git_repo, [ac_cmd(1, "grep -q good f.txt")],
            max_inner_iterations=3, model="fast-m", fallback_model="strong-m",
        )
        orch.run_task(tid, wait_seconds=0)
        started = tmp_path / "scenario.run1.json"
        deadline = time.monotonic() + 60
        while not started.exists():  # call 1 must be consumed before interrupting
            assert time.monotonic() < deadline
            time.sleep(0.05)
        orch.shutdown()

        interrupted = orch.store.get(tid)
        assert interrupted.status == TaskStatus.INTERRUPTED
        assert interrupted.model_used == "fast-m"
        assert len(interrupted.history) == 1
        assert interrupted.history[0].agent_ok is False
        assert interrupted.history[0].model_used == "fast-m"

        orch2 = Orchestrator(orch.settings, orch.store)
        try:
            report = orch2.run_task(tid, wait_seconds=300)
            assert "checks_passed" in report
            assert [_model_arg(fake_argv(tmp_path, i)) for i in (1, 2, 3)] == ["fast-m", "fast-m", "fast-m"]
            saved = orch2.store.get(tid)
            assert [h.model_used for h in saved.history] == ["fast-m", "fast-m", "fast-m"]
        finally:
            orch2.shutdown()
    finally:
        orch.shutdown()


def test_agent_error_records_model_used_and_does_not_trigger_fallback(fake_agy, git_repo, tmp_path):
    orch, set_calls, _ = _make_orch(fake_agy, default_model="cfg-model")
    try:
        set_calls([{"stdout": "boom\n", "exit_code": 2}])
        tid, _ = _create(
            orch, git_repo, [ac_cmd(1, "true")],
            model="fast-m", fallback_model="strong-m",
        )
        report = orch.run_task(tid, wait_seconds=300)
        assert "agent_error" in report
        saved = orch.store.get(tid)
        assert saved.model_used == "fast-m"
        assert saved.history[0].agent_ok is False
        assert saved.history[0].model_used == "fast-m"

        # Unit check on resolve_model: agent_error record does not count as AC failure
        saved.history.append(IterationRecord(
            round=1, iteration=2, commit="c", agent_ok=True, failed_acs=["AC-1"], model_used="fast-m",
        ))
        assert resolve_model(saved, orch.settings, 3) == "fast-m"
    finally:
        orch.shutdown()


def test_resolve_model_requires_iterations_1_and_2_specifically(settings):
    task = Task(
        id="T-0001", repo_path="r", base_branch="main", base_commit="abc",
        branch="gemini/T-0001", worktree_path="w", title="t", spec="s",
        acceptance_criteria=[AcceptanceCriterion(id="AC-1", description="d", type="command", command="true")],
        outer_round=1, max_inner_iterations=4, model="fast-m", fallback_model="strong-m",
        history=[
            IterationRecord(round=1, iteration=1, commit=None, agent_ok=False, model_used="fast-m"),
            IterationRecord(round=1, iteration=2, commit="c2", agent_ok=True, failed_acs=["AC-1"], model_used="fast-m"),
            IterationRecord(round=1, iteration=3, commit="c3", agent_ok=True, failed_acs=["AC-1"], model_used="fast-m"),
        ],
    )
    assert resolve_model(task, settings, 4) == "fast-m"


def test_resolve_model_uses_fallback_after_i1_i2_failed_and_i3_interrupted(settings):
    task = Task(
        id="T-0001", repo_path="r", base_branch="main", base_commit="abc",
        branch="gemini/T-0001", worktree_path="w", title="t", spec="s",
        acceptance_criteria=[AcceptanceCriterion(id="AC-1", description="d", type="command", command="true")],
        outer_round=1, max_inner_iterations=4, model="fast-m", fallback_model="strong-m",
        history=[
            IterationRecord(round=1, iteration=1, commit="c1", agent_ok=True, failed_acs=["AC-1"], model_used="fast-m"),
            IterationRecord(round=1, iteration=2, commit="c2", agent_ok=True, failed_acs=["AC-1"], model_used="fast-m"),
            IterationRecord(round=1, iteration=3, commit=None, agent_ok=False, model_used="strong-m"),
        ],
    )
    assert resolve_model(task, settings, 4) == "strong-m"


def test_legacy_task_in_sqlite_without_model_fields_loads_cleanly(tmp_path):
    store = TaskStore(tmp_path / "state.db")
    t = Task(
        id="T-0001", repo_path="r", base_branch="main", base_commit="abc",
        branch="gemini/T-0001", worktree_path="w", title="legacy", spec="s",
        acceptance_criteria=[AcceptanceCriterion(id="AC-1", description="d", type="command", command="true")],
        history=[IterationRecord(round=1, iteration=1, commit="c1", agent_ok=True)],
    )
    raw = json.loads(t.model_dump_json())
    for k in ("model", "fallback_model", "model_used"):
        raw.pop(k, None)
    raw["history"][0].pop("model_used", None)

    with sqlite3.connect(store.db_path) as c:
        c.execute(
            "INSERT INTO tasks(id, repo_path, status, data, updated_at) VALUES (?,?,?,?,?)",
            (t.id, t.repo_path, t.status.value, json.dumps(raw), t.updated_at),
        )
    loaded = store.get("T-0001")
    assert loaded.model is None
    assert loaded.fallback_model is None
    assert loaded.model_used is None
    assert loaded.history[0].model_used is None

    rep = build_report(loaded, [], 3000)
    assert rep.startswith("task T-0001 · ronda 0/3 · iter 0/3 · status: created")
    assert "Modelo: predeterminado · fallback: - · usado: predeterminado" in rep


def test_mcp_create_task_accepts_model_and_fallback_model(fake_agy, git_repo, tmp_path):
    orch, set_calls, _ = _make_orch(fake_agy, default_model="cfg-model")
    set_calls([{"writes": {"out.txt": "ok"}}])

    async def run():
        async with connect(orch) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            props = tools["create_task"].inputSchema["properties"]
            assert "model" in props and "fallback_model" in props

            res = await client.call_tool("create_task", {
                "repo_path": str(git_repo), "title": "t", "spec": "s",
                "acceptance_criteria": [{"id": "AC-1", "description": "d", "type": "command", "command": "test -f out.txt"}],
                "model": "mcp-fast", "fallback_model": "mcp-strong",
            })
            assert not res.isError
            created = "".join(c.text for c in res.content if getattr(c, "type", "") == "text")
            tid = created.split()[0]

            rep_res = await client.call_tool("run_task", {"task_id": tid, "wait_seconds": 300})
            report = "".join(c.text for c in rep_res.content if getattr(c, "type", "") == "text")
            lst_res = await client.call_tool("list_tasks", {})
            listing = "".join(c.text for c in lst_res.content if getattr(c, "type", "") == "text")
            return tid, report, listing

    try:
        tid, report, listing = anyio.run(run)
        assert _model_arg(fake_argv(tmp_path, 1)) == "mcp-fast"
        saved = orch.store.get(tid)
        assert saved.model == "mcp-fast" and saved.fallback_model == "mcp-strong" and saved.model_used == "mcp-fast"
        assert "Modelo: mcp-fast · fallback: mcp-strong · usado: mcp-fast" in report
        assert "modelo=mcp-fast fallback=mcp-strong usado=mcp-fast" in listing
    finally:
        orch.shutdown()
