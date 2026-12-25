import pytest

from claude_gemini_mcp.models import AcceptanceCriterion, IterationRecord, Task, TaskStatus
from claude_gemini_mcp.store import TaskStore


def make_task(store: TaskStore, repo="repoA", status=TaskStatus.CREATED) -> Task:
    tid = store.next_id()
    t = Task(
        id=tid, repo_path=repo, base_branch="main", base_commit="abc", branch=f"gemini/{tid}",
        worktree_path="w", title="t", spec="s", status=status,
        acceptance_criteria=[AcceptanceCriterion(id="AC-1", description="d", type="command", command="true")],
    )
    store.save(t)
    return t


@pytest.fixture
def store(tmp_path):
    return TaskStore(tmp_path / "state.db")


def test_next_id_sequential(store):
    assert store.next_id() == "T-0001"
    assert store.next_id() == "T-0002"
    make_task(store)
    assert store.next_id() == "T-0004"


def test_save_get_roundtrip(store):
    t = make_task(store)
    t.history.append(IterationRecord(round=1, iteration=1, commit="c1", agent_ok=True, summary="hi"))
    t.acceptance_criteria[0].status = "pass"
    store.save(t)
    got = store.get(t.id)
    assert got.history[0].summary == "hi"
    assert got.acceptance_criteria[0].status == "pass"


def test_get_missing_raises_keyerror(store):
    with pytest.raises(KeyError):
        store.get("T-9999")


def test_list_filters_by_repo(store):
    make_task(store, repo="repoA")
    b = make_task(store, repo="repoB")
    assert [t.id for t in store.list("repoB")] == [b.id]
    assert len(store.list()) == 2


def test_mark_interrupted_only_running(store):
    r = make_task(store, status=TaskStatus.RUNNING)
    make_task(store, status=TaskStatus.CHECKS_PASSED)
    assert store.mark_interrupted() == [r.id]
    assert store.get(r.id).status == TaskStatus.INTERRUPTED


def test_next_id_unique_across_store_instances(tmp_path):
    s1, s2 = TaskStore(tmp_path / "db"), TaskStore(tmp_path / "db")
    assert s1.next_id() != s2.next_id()


def test_save_never_overwrites_final_status(store):
    t = make_task(store)
    stale = store.get(t.id)
    t.status = TaskStatus.DISCARDED
    store.save(t)
    stale.status = TaskStatus.INTERRUPTED
    store.save(stale)
    assert store.get(t.id).status == TaskStatus.DISCARDED


def test_mark_interrupted_skips_tasks_owned_by_live_process(store):
    import os
    t = make_task(store, status=TaskStatus.RUNNING)
    t.owner_pid = os.getpid()
    store.save(t)
    dead = make_task(store, status=TaskStatus.RUNNING)
    dead.owner_pid = 999_999_9
    store.save(dead)
    assert store.mark_interrupted() == [dead.id]
    assert store.get(t.id).status == TaskStatus.RUNNING


def test_ids_continue_after_legacy_db_without_ids_table(tmp_path):
    import sqlite3
    db = tmp_path / "legacy.db"
    s = TaskStore(db)
    make_task(s)
    make_task(s)
    with sqlite3.connect(db) as c:
        c.execute("DROP TABLE ids")
    assert TaskStore(db).next_id() == "T-0003"


def test_mark_interrupted_does_not_read_closed_tasks(store):
    """It runs when a session opens the store: closed tasks (hundreds) must not be loaded into memory."""
    import sqlite3
    closed = make_task(store)
    closed.status = TaskStatus.MERGED
    store.save(closed)
    with sqlite3.connect(store.db_path) as c:
        c.execute("UPDATE tasks SET data='{}' WHERE id=?", (closed.id,))
    dead = make_task(store, status=TaskStatus.RUNNING)
    dead.owner_pid = 999_999_9
    store.save(dead)
    assert store.mark_interrupted() == [dead.id]
