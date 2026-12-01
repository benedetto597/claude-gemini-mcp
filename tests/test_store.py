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
    make_task(store)
    assert store.next_id() == "T-0002"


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
