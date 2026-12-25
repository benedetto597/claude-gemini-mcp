"""Tests for persistent task/iteration metrics, report cap, and list_tasks summary."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest

from claude_gemini_mcp import git_ops as g
from claude_gemini_mcp.loop import run_inner_loop
from claude_gemini_mcp.models import AcceptanceCriterion, IterationRecord, Task, TaskMetrics, TaskStatus
from claude_gemini_mcp.orchestrator import Orchestrator
from claude_gemini_mcp.report import build_report
from claude_gemini_mcp.store import TaskStore


@pytest.fixture
def orch(fake_agy):
    settings, set_calls, prompt = fake_agy
    o = Orchestrator(settings, TaskStore(settings.db_path))
    yield o, set_calls, prompt
    o.shutdown()


def ac_cmd(i: int, command: str) -> dict:
    return {"id": f"AC-{i}", "description": command, "type": "command", "command": command}


def ac_rev(i: int, desc: str = "revisión") -> dict:
    return {"id": f"AC-{i}", "description": desc, "type": "review"}


def create(o: Orchestrator, repo: Path, acs: list[dict], **kw) -> str:
    return o.create_task(str(repo), "Métricas", "Spec", acs, **kw).split()[0]


def test_exact_file_and_line_counts_per_iteration_and_net_across_rounds(orch, git_repo):
    o, set_calls, _ = orch
    set_calls([
        # Round 1, iter 1: adds new.txt (3 lines) -> AC-1 fails (needs v2)
        {"writes": {"new.txt": "a\nb\nc\n"}},
        # Round 1, iter 2: edits new.txt (+1 -2) and adds extra.txt (+2 -0) -> AC-1 passes
        {"writes": {"new.txt": "a\nv2\n", "extra.txt": "e1\ne2\n"}},
        # Round 2, iter 1: modifies src/app.py (+1 -0) and deletes extra.txt (-2)
        {"writes": {"src/app.py": "def add(a, b):\n    return a + b\nX = 1\n"}, "deletes": ["extra.txt"]},
    ])
    tid = create(o, git_repo, [ac_cmd(1, "grep -q v2 new.txt"), ac_rev(2)])

    rep1 = o.run_task(tid, wait_seconds=300)
    t1 = o.store.get(tid)
    assert t1.status == TaskStatus.CHECKS_PASSED
    assert len(t1.history) == 2

    h1, h2 = t1.history
    assert (h1.files_changed_count, h1.lines_added, h1.lines_deleted) == (1, 3, 0)
    assert (h2.files_changed_count, h2.lines_added, h2.lines_deleted) == (2, 3, 2)

    # Net diff from work_base: new.txt (+2 -0) and extra.txt (+2 -0) => 2 files, +4 -0 (NOT sum 3 files, +6 -2)
    assert t1.metrics.iterations_used == 2
    assert t1.metrics.rounds_used == 1
    assert (t1.metrics.files_changed_count, t1.metrics.lines_added, t1.metrics.lines_deleted) == (2, 4, 0)
    assert t1.metrics.started_at == h1.started_at
    assert t1.metrics.finished_at == h2.finished_at
    assert rep1.splitlines()[-1].startswith("Métricas: 2 iter · 1 rondas · ")
    assert rep1.splitlines()[-1].endswith("· 2 archivos (+4 −0)")

    rep2 = o.submit_review(tid, "revise", feedback=[{"comment": "ajusta"}], wait_seconds=300)
    t2 = o.store.get(tid)
    assert len(t2.history) == 3
    h3 = t2.history[2]
    assert (h3.files_changed_count, h3.lines_added, h3.lines_deleted) == (2, 1, 2)

    # Net diff now: new.txt (+2 -0) and src/app.py (+1 -0); extra.txt created & deleted cancels out
    assert t2.metrics.iterations_used == 3
    assert t2.metrics.rounds_used == 2
    assert (t2.metrics.files_changed_count, t2.metrics.lines_added, t2.metrics.lines_deleted) == (2, 3, 0)
    assert t2.metrics.started_at == h1.started_at
    assert t2.metrics.finished_at == h3.finished_at
    assert rep2.splitlines()[-1].startswith("Métricas: 3 iter · 2 rondas · ")
    assert rep2.splitlines()[-1].endswith("· 2 archivos (+3 −0)")


def test_binary_file_counted_as_one_file_zero_lines(fake_agy, git_repo):
    settings, _, _ = fake_agy
    store = TaskStore(settings.db_path)
    tid = store.next_id()
    wt = settings.worktrees_dir / "repo" / tid
    base = g.head_commit(git_repo)
    g.create_worktree(git_repo, wt, f"gemini/{tid}", base)
    t = Task(
        id=tid, repo_path=str(git_repo), base_branch="main", base_commit=base, work_base=base,
        branch=f"gemini/{tid}", worktree_path=str(wt), title="bin", spec="s",
        acceptance_criteria=[AcceptanceCriterion(id="AC-1", description="ok", type="command", command="true")],
        outer_round=1,
    )
    store.save(t)

    from claude_gemini_mcp.worker import AgentResult

    def runner(task, prompt, iter_settings, log, on_start):
        (Path(task.worktree_path) / "blob.bin").write_bytes(b"\x00\x01\x02\x03\xff\xfe")
        return AgentResult(ok=True, exit_code=0, timed_out=False, summary="wrote bin")

    t = run_inner_loop(t, settings, store, agent_runner=runner)
    assert t.status == TaskStatus.CHECKS_PASSED
    assert (t.history[0].files_changed_count, t.history[0].lines_added, t.history[0].lines_deleted) == (1, 0, 0)
    assert (t.metrics.files_changed_count, t.metrics.lines_added, t.metrics.lines_deleted) == (1, 0, 0)


def test_reverted_protected_path_not_counted_in_metrics(orch, git_repo):
    o, set_calls, _ = orch
    set_calls([{"writes": {"tests/test_app.py": "HACKED\n", "ok.txt": "line1\n"}}])
    tid = create(o, git_repo, [ac_cmd(1, "test -f ok.txt")], protected_paths=["tests/*"])
    o.run_task(tid, wait_seconds=300)
    t = o.store.get(tid)
    assert t.history[0].protected_violations == ["tests/test_app.py"]
    assert (t.history[0].files_changed_count, t.history[0].lines_added, t.history[0].lines_deleted) == (1, 1, 0)
    assert (t.metrics.files_changed_count, t.metrics.lines_added, t.metrics.lines_deleted) == (1, 1, 0)


def test_duration_monotonic_sum_excludes_review_wait(orch, git_repo):
    o, set_calls, _ = orch
    set_calls([
        {"writes": {"a.txt": "1\n"}, "sleep_s": 0.25},
        {"writes": {"b.txt": "2\n"}, "sleep_s": 0.25},
    ])
    tid = create(o, git_repo, [ac_cmd(1, "true"), ac_rev(2)])
    o.run_task(tid, wait_seconds=300)
    t1 = o.store.get(tid)
    assert t1.history[0].duration_s is not None
    assert t1.history[0].duration_s >= 0.25
    assert t1.metrics.duration_s == round(t1.history[0].duration_s, 3)

    # Wait between rounds must NOT be added to task.metrics.duration_s
    time.sleep(0.5)
    o.submit_review(tid, "revise", feedback=[{"comment": "otra"}], wait_seconds=300)
    t2 = o.store.get(tid)
    assert len(t2.history) == 2
    assert t2.history[1].duration_s is not None and t2.history[1].duration_s >= 0.25
    expected_sum = round(sum(h.duration_s for h in t2.history), 3)
    assert t2.metrics.duration_s == expected_sum
    # Confirm duration_s is sum of iterations (work time), not wall-clock span
    assert t2.metrics.duration_s == pytest.approx(t2.history[0].duration_s + t2.history[1].duration_s, abs=1e-6)


def test_agent_error_iteration_records_duration_and_incomplete_changes(orch, git_repo):
    o, set_calls, _ = orch
    set_calls([
        {"writes": {"partial.txt": "p1\np2\n"}, "stdout": "crash\n", "exit_code": 2, "sleep_s": 0.2},
    ])
    tid = create(o, git_repo, [ac_cmd(1, "true")])
    rep = o.run_task(tid, wait_seconds=300)
    t = o.store.get(tid)
    assert t.status == TaskStatus.AGENT_ERROR
    assert len(t.history) == 1
    h = t.history[0]
    assert h.agent_ok is False
    assert h.started_at is not None and h.finished_at is not None
    assert h.duration_s is not None and h.duration_s >= 0.2
    assert (h.files_changed_count, h.lines_added, h.lines_deleted) == (1, 2, 0)
    assert t.metrics.iterations_used == 1
    assert t.metrics.rounds_used == 1
    assert t.metrics.duration_s == h.duration_s
    assert (t.metrics.files_changed_count, t.metrics.lines_added, t.metrics.lines_deleted) == (1, 2, 0)
    assert rep.splitlines()[-1].endswith("· 1 archivos (+2 −0)")


def test_git_error_during_metrics_does_not_fail_iteration(fake_agy, git_repo, monkeypatch):
    settings, set_calls, _ = fake_agy
    store = TaskStore(settings.db_path)
    o = Orchestrator(settings, store)
    try:
        set_calls([{"writes": {"ok.txt": "1\n"}}])
        tid = create(o, git_repo, [ac_cmd(1, "test -f ok.txt")])

        def boom(*args, **kwargs):
            raise g.GitError("simulated git failure")

        monkeypatch.setattr(g, "diff_stats", boom)
        t = run_inner_loop(store.get(tid), settings, store)
        assert t.status == TaskStatus.CHECKS_PASSED
        assert len(t.history) == 1
        assert (t.history[0].files_changed_count, t.history[0].lines_added, t.history[0].lines_deleted) == (0, 0, 0)
        assert t.history[0].started_at is not None and t.history[0].finished_at is not None
        assert t.history[0].duration_s is not None
        assert t.metrics.iterations_used == 1
        assert (t.metrics.files_changed_count, t.metrics.lines_added, t.metrics.lines_deleted) == (0, 0, 0)
    finally:
        o.shutdown()


def test_legacy_sqlite_blob_without_metrics_fields_loads_cleanly(tmp_path):
    store = TaskStore(tmp_path / "state.db")
    t = Task(
        id="T-0001", repo_path="r", base_branch="main", base_commit="abc",
        branch="gemini/T-0001", worktree_path="w", title="legacy", spec="s",
        acceptance_criteria=[AcceptanceCriterion(id="AC-1", description="d", type="command", command="true")],
        history=[IterationRecord(round=1, iteration=1, commit="c1", agent_ok=True)],
    )
    raw = json.loads(t.model_dump_json())
    raw.pop("metrics", None)
    for k in ("started_at", "finished_at", "duration_s", "files_changed_count", "lines_added", "lines_deleted"):
        raw["history"][0].pop(k, None)

    with sqlite3.connect(store.db_path) as c:
        c.execute(
            "INSERT INTO tasks(id, repo_path, status, data, updated_at) VALUES (?,?,?,?,?)",
            (t.id, t.repo_path, t.status.value, json.dumps(raw), t.updated_at),
        )
    loaded = store.get("T-0001")
    assert loaded.metrics == TaskMetrics()
    assert loaded.history[0].started_at is None
    assert loaded.history[0].duration_s is None
    assert loaded.history[0].files_changed_count == 0
    rep = build_report(loaded, [], 3000)
    assert rep.splitlines()[-1].startswith("Métricas: 1 iter · 1 rondas ·")


def test_report_no_iterations_and_list_tasks_format(orch, git_repo):
    o, set_calls, _ = orch
    tid1 = create(o, git_repo, [ac_cmd(1, "true")])
    t1 = o.store.get(tid1)
    rep_empty = build_report(t1, [], 3000)
    assert rep_empty.splitlines()[-1] == "Métricas: sin iteraciones"
    listing_before = o.list_tasks()
    assert tid1 in listing_before and "0iter" in listing_before and "Métricas" in listing_before

    set_calls([{"writes": {"f.txt": "line1\nline2\n"}}])
    rep_after = o.run_task(tid1, wait_seconds=300)
    assert rep_after.splitlines()[-1].startswith("Métricas: 1 iter · 1 rondas · ")
    assert rep_after.splitlines()[-1].endswith("· 1 archivos (+2 −0)")
    listing_after = o.list_tasks()
    assert tid1 in listing_after
    assert "1iter" in listing_after and "1arch (+2 −0)" in listing_after
    assert "modelo=predeterminado fallback=- usado=predeterminado" in listing_after


@pytest.mark.parametrize("limit", [0, 10, 50, 100, 300, 3000])
def test_report_max_chars_always_respected_with_metrics_line(limit):
    acs = [
        AcceptanceCriterion(
            id=f"AC-{i}", description=f"descripción larga del criterio número {i} " + "z" * 80,
            type="command", command=f"pytest -k test_very_long_name_{i}",
            status="fail", last_output="\n".join(f"fail line {j} " + "x" * 120 for j in range(25)),
        )
        for i in range(1, 35)
    ]
    files = [g.FileStat(f"src/module_{i}/file_{i}.py", i + 1, i) for i in range(120)]
    t = Task(
        id="T-0099", repo_path="r", base_branch="main", base_commit="abc",
        branch="gemini/T-0099", worktree_path="w", title="t", spec="s",
        acceptance_criteria=acs, status=TaskStatus.CHECKS_FAILED, outer_round=2,
        history=[IterationRecord(
            round=2, iteration=3, commit="c", agent_ok=True,
            summary="S" * 2000, open_questions=["¿Pregunta larga?" * 10] * 5,
            protected_violations=["tests/a.py", "tests/b.py"],
            duration_s=12.345, files_changed_count=120, lines_added=7260, lines_deleted=7140,
        )],
        metrics=TaskMetrics(
            started_at="2026-12-02T00:00:00+00:00", finished_at="2026-12-02T00:01:00+00:00",
            duration_s=45.6, iterations_used=5, rounds_used=2,
            files_changed_count=120, lines_added=7260, lines_deleted=7140,
        ),
        last_error="Error largo " + "E" * 500,
    )
    expected_metrics = "Métricas: 5 iter · 2 rondas · 45.6s · 120 archivos (+7260 −7140)"
    rep = build_report(t, files, limit, notes=["Nota larga " + "N" * 400])
    assert len(rep) <= limit
    if limit == 0:
        assert rep == ""
    elif limit < len(expected_metrics):
        assert rep == expected_metrics[:limit]
    else:
        assert rep.splitlines()[-1] == expected_metrics


def test_running_message_unchanged(orch, git_repo):
    o, set_calls, _ = orch
    set_calls([{"sleep_s": 2}])
    tid = create(o, git_repo, [ac_cmd(1, "true")])
    msg = o.run_task(tid, wait_seconds=0.3)
    assert msg == f"task {tid}: running (ronda 1, iter 1). Llama wait_task de nuevo."
    done = o.wait_task(tid, wait_seconds=30)
    assert done.splitlines()[-1].startswith("Métricas: 1 iter · 1 rondas · ")
