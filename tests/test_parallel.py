"""Parallel execution: background run_task, wait_any / wait_all and per-task process isolation.

Uses fake_agy.py with a per-task scenario ({"by_task": {...}}) and different sleep times.
"""
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from claude_gemini_mcp.models import TaskStatus
from claude_gemini_mcp.orchestrator import Orchestrator, ToolError
from claude_gemini_mcp.proc import ProcessGroup, kill_tree, pid_alive, run_process
from claude_gemini_mcp.store import TaskStore


@pytest.fixture
def orch(fake_agy):
    settings, _, _ = fake_agy
    o = Orchestrator(settings, TaskStore(settings.db_path))
    yield o, settings.data_dir.parent
    o.shutdown()


def by_task(base: Path, scenarios: dict[str, list[dict]]) -> None:
    (base / "scenario.json").write_text(json.dumps({"by_task": scenarios}), encoding="utf-8")


def create(o, repo, marker: str) -> str:
    acs = [{"id": "AC-1", "description": f"existe {marker}", "type": "command", "command": f"test -f {marker}"}]
    return o.create_task(str(repo), f"Tarea {marker}", "spec", acs).split()[0]


def run_info(base: Path, tid: str, n: int = 1) -> dict:
    return json.loads((base / f"scenario.{tid}.run{n}.json").read_text(encoding="utf-8"))


def wait_for(pred, timeout: float = 15.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.1)
    return pred()


def read_pid(path: Path) -> int:
    return int(path.read_text())


def test_three_tasks_run_in_parallel_wait_any_then_wait_all(orch, git_repo):
    o, base = orch
    t1, t2, t3 = (create(o, git_repo, m) for m in ("a.txt", "b.txt", "c.txt"))
    assert (t1, t2, t3) == ("T-0001", "T-0002", "T-0003")
    by_task(base, {
        t1: [{"sleep_s": 1.0, "writes": {"a.txt": "a"}}],
        t2: [{"sleep_s": 4.0, "writes": {"b.txt": "b"}}],
        t3: [{"sleep_s": 7.0, "writes": {"c.txt": "c"}}],
    })

    t0 = time.monotonic()
    for tid in (t1, t2, t3):
        assert "running" in o.run_task(tid, wait_seconds=0)
    assert time.monotonic() - t0 < 5, "run_task(wait_seconds=0) must not block"

    out = o.wait_any([t1, t2, t3])
    assert "=== T-0001 · checks_passed ===" in out, out
    assert "T-0002" in out and "T-0003" in out
    assert "running (ronda 1" in out
    assert "=== T-0002" not in out and "=== T-0003" not in out
    assert o.store.get(t3).status == TaskStatus.RUNNING

    out = o.wait_any([t2, t3])
    assert "=== T-0002 · checks_passed ===" in out, out
    assert "=== T-0003" not in out

    out = o.wait_all([t1, t2, t3])
    assert out.startswith("wait_all: 3/3 terminadas"), out
    for tid in (t1, t2, t3):
        assert f"=== {tid} · checks_passed ===" in out
        assert o.store.get(tid).status == TaskStatus.CHECKS_PASSED

    runs = [run_info(base, tid) for tid in (t1, t2, t3)]
    assert len({r["pid"] for r in runs}) == 3
    # every agy run overlaps the others: real parallelism, no global lock around agy
    assert max(r["start"] for r in runs) < min(r["end"] for r in runs)
    assert time.monotonic() - t0 < 1.0 + 4.0 + 7.0, "sequential execution would take at least the sum"


def test_failure_of_one_task_does_not_affect_the_others(orch, git_repo):
    o, base = orch
    t1, t2, t3 = (create(o, git_repo, m) for m in ("a.txt", "b.txt", "c.txt"))
    by_task(base, {
        t1: [{"sleep_s": 3.0, "writes": {"a.txt": "a"}}],
        t2: [{"sleep_s": 0.5, "exit_code": 3, "stdout": "boom\n"}],
        t3: [{"sleep_s": 4.0, "writes": {"c.txt": "c"}}],
    })
    for tid in (t1, t2, t3):
        o.run_task(tid, wait_seconds=0)

    out = o.wait_any([t1, t2, t3])
    assert "=== T-0002 · agent_error ===" in out, out
    assert "código 3" in o.store.get(t2).last_error
    assert "=== T-0001" not in out and "=== T-0003" not in out

    out = o.wait_all([t1, t2, t3])
    assert "wait_all: 3/3 terminadas" in out
    assert o.store.get(t1).status == TaskStatus.CHECKS_PASSED
    assert o.store.get(t2).status == TaskStatus.AGENT_ERROR
    assert o.store.get(t3).status == TaskStatus.CHECKS_PASSED


def test_cancelling_one_task_kills_only_its_own_process_tree(orch, git_repo):
    o, base = orch
    t1, t2, t3 = (create(o, git_repo, m) for m in ("a.txt", "b.txt", "c.txt"))
    by_task(base, {
        t1: [{"sleep_s": 8.0, "writes": {"a.txt": "a"}}],
        t2: [{"spawn": {"child_s": 120, "orphan_s": 120}, "sleep_s": 120}],
        t3: [{"sleep_s": 9.0, "writes": {"c.txt": "c"}}],
    })
    for tid in (t1, t2, t3):
        o.run_task(tid, wait_seconds=0)

    child_f, orphan_f = base / f"scenario.{t2}.child1.pid", base / f"scenario.{t2}.orphan1.pid"
    pids: list[int] = []
    try:
        assert wait_for(lambda: orphan_f.exists() and orphan_f.read_text() and child_f.exists()
                        and all((base / f"scenario.{t}.run1.json").exists() for t in (t1, t3)))
        agy2, child, orphan = run_info(base, t2)["pid"], read_pid(child_f), read_pid(orphan_f)
        agy1, agy3 = run_info(base, t1)["pid"], run_info(base, t3)["pid"]
        pids = [agy2, child, orphan]
        assert all(pid_alive(p) for p in (agy1, agy2, agy3, child, orphan))

        out = o.finish_task(t2, "discard")
        assert "discarded" in out, out
        assert wait_for(lambda: not any(pid_alive(p) for p in (agy2, child, orphan)), 10), \
            "the cancelled task's agy, child and orphaned grandchild must die"
        assert pid_alive(agy1) and pid_alive(agy3), "other parallel tasks must keep running"

        out = o.wait_all([t1, t3])
        assert "wait_all: 2/2 terminadas" in out, out
        assert o.store.get(t1).status == TaskStatus.CHECKS_PASSED
        assert o.store.get(t3).status == TaskStatus.CHECKS_PASSED
        assert o.store.get(t2).status == TaskStatus.DISCARDED
    finally:
        for p in pids:
            if pid_alive(p):
                kill_tree(p)


def test_wait_timeouts_and_validation(orch, git_repo):
    o, base = orch
    t1, t2 = create(o, git_repo, "a.txt"), create(o, git_repo, "b.txt")
    by_task(base, {t1: [{"sleep_s": 3.0, "writes": {"a.txt": "a"}}]})

    with pytest.raises(ToolError, match="vacío"):
        o.wait_any([])
    with pytest.raises(ToolError, match="no encontrada"):
        o.wait_all(["T-9999"])
    with pytest.raises(ToolError, match="inválido"):
        o.wait_any(["../x"])

    # a task that is not running (created, never started) counts as stopped: no hang
    out = o.wait_any([t2], wait_seconds=30)
    assert f"=== {t2} · created ===" in out

    o.run_task(t1, wait_seconds=0)
    t0 = time.monotonic()
    out = o.wait_any([t1], wait_seconds=0.5)
    assert out.startswith("wait_any: ninguna de 1 terminó"), out
    out = o.wait_all([t1, t2], wait_seconds=0.5)
    assert out.startswith("wait_all: 1/2 terminadas"), out
    assert f"=== {t2}" not in out
    assert time.monotonic() - t0 < 3
    out = o.wait_all([t1, t1, t2])  # duplicates are ignored
    assert out.startswith("wait_all: 2/2 terminadas"), out


def test_concurrent_waiters_are_all_notified(orch, git_repo):
    o, base = orch
    t1, t2 = create(o, git_repo, "a.txt"), create(o, git_repo, "b.txt")
    by_task(base, {t1: [{"sleep_s": 1.5, "writes": {"a.txt": "a"}}],
                   t2: [{"sleep_s": 2.5, "writes": {"b.txt": "b"}}]})
    o.run_task(t1, wait_seconds=0)
    o.run_task(t2, wait_seconds=0)
    results: dict[str, str] = {}
    waiters = [
        threading.Thread(target=lambda: results.__setitem__("any", o.wait_any([t1, t2], 60))),
        threading.Thread(target=lambda: results.__setitem__("all", o.wait_all([t1, t2], 60))),
        threading.Thread(target=lambda: results.__setitem__("task", o.wait_task(t2, 60))),
    ]
    for w in waiters:
        w.start()
    for w in waiters:
        w.join(90)
    assert "=== T-0001 · checks_passed ===" in results["any"]
    assert "wait_all: 2/2 terminadas" in results["all"]
    assert "checks_passed" in results["task"]


# ---------- proc-level isolation ----------

_SPAWNER = """\
import subprocess, sys, time
q = subprocess.DEVNULL
pidfile, sleep_s = sys.argv[1], sys.argv[2]
if len(sys.argv) > 3:  # intermediate: start the grandchild and exit at once -> orphan
    p = subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({sleep_s})"], stdin=q, stdout=q, stderr=q)
    open(pidfile, "w").write(str(p.pid))
    sys.exit(0)
subprocess.run([sys.executable, __file__, pidfile, sleep_s, "intermediate"], stdin=q, stdout=q, stderr=q)
time.sleep(float(sleep_s))
"""


def _orphan_cmd(pidfile: Path, sleep_s: int = 120) -> list[str]:
    script = pidfile.with_suffix(".spawner.py")
    script.write_text(_SPAWNER, encoding="utf-8")
    return [sys.executable, str(script), str(pidfile), str(sleep_s)]


def test_run_process_timeout_kills_orphaned_grandchild(tmp_path):
    pidfile = tmp_path / "orphan.pid"
    res = run_process(_orphan_cmd(pidfile), tmp_path, timeout_s=3)
    assert res.timed_out
    orphan = read_pid(pidfile)
    try:
        assert wait_for(lambda: not pid_alive(orphan), 5), "orphan escaped the per-process kill domain"
    finally:
        if pid_alive(orphan):
            kill_tree(orphan)


def test_process_group_terminate_is_isolated(tmp_path):
    groups = [ProcessGroup(), ProcessGroup()]
    pidfiles = [tmp_path / "a.pid", tmp_path / "b.pid"]
    results: list = [None, None]

    def run(i: int) -> None:
        results[i] = run_process(_orphan_cmd(pidfiles[i]), tmp_path, timeout_s=60, on_start=groups[i].add)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(2)]
    for th in threads:
        th.start()
    orphans: list[int] = []
    try:
        assert wait_for(lambda: all(p.exists() and p.read_text() for p in pidfiles))
        orphans = [read_pid(p) for p in pidfiles]
        assert groups[0].strict and groups[0].terminate()
        threads[0].join(10)
        assert not threads[0].is_alive() and results[0].exit_code != 0
        assert wait_for(lambda: not pid_alive(orphans[0]), 5)
        assert pid_alive(orphans[1]) and threads[1].is_alive(), "group B must be untouched"
    finally:
        for g in groups:
            g.terminate()
            g.close()
        for th in threads:
            th.join(10)
        for p in orphans:
            if pid_alive(p):
                kill_tree(p)
    assert not threads[1].is_alive()


def test_process_group_add_after_close_is_noop():
    g = ProcessGroup()
    g.close()
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        assert g.add(p) is False
    finally:
        p.wait(10)
