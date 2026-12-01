import pytest
from pydantic import ValidationError

from claude_gemini_mcp.models import AcceptanceCriterion, Task, TaskStatus


def _task(acs):
    return Task(
        id="T-0001", repo_path="r", base_branch="main", base_commit="abc", branch="gemini/T-0001",
        worktree_path="w", title="t", spec="s", acceptance_criteria=acs,
    )


def test_command_ac_requires_command():
    with pytest.raises(ValidationError):
        AcceptanceCriterion(id="AC-1", description="d", type="command")


def test_review_ac_rejects_command():
    with pytest.raises(ValidationError):
        AcceptanceCriterion(id="AC-1", description="d", type="review", command="echo")


def test_ac_id_pattern():
    with pytest.raises(ValidationError):
        AcceptanceCriterion(id="X-1", description="d", type="review")


def test_task_rejects_duplicate_ac_ids():
    ac = AcceptanceCriterion(id="AC-1", description="d", type="review")
    with pytest.raises(ValidationError):
        _task([ac, ac])


def test_task_defaults():
    t = _task([AcceptanceCriterion(id="AC-1", description="d", type="command", command="true")])
    assert t.status == TaskStatus.CREATED
    assert t.max_inner_iterations == 3 and t.max_outer_rounds == 3 and t.outer_round == 0
    assert t.acceptance_criteria[0].timeout_s == 300
    assert t.acceptance_criteria[0].status == "pending"
