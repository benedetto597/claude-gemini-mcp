from claude_gemini_mcp.git_ops import FileStat
from claude_gemini_mcp.models import AcceptanceCriterion, IterationRecord, Task, TaskStatus
from claude_gemini_mcp.report import build_report, truncate_tail


def make_task(n_acs=2, out="") -> Task:
    acs = [AcceptanceCriterion(id=f"AC-{i}", description=f"criterio {i}", type="command",
                               command=f"pytest -k c{i}", status="fail", last_output=out)
           for i in range(1, n_acs)]
    acs.append(AcceptanceCriterion(id=f"AC-{n_acs}", description="revisión", type="review"))
    t = Task(id="T-0007", repo_path="r", base_branch="main", base_commit="abc", branch="gemini/T-0007",
             worktree_path="w", title="t", spec="s", acceptance_criteria=acs,
             status=TaskStatus.CHECKS_FAILED, outer_round=2)
    t.history.append(IterationRecord(round=2, iteration=2, commit="c", agent_ok=True,
                                     summary="Implementé X", open_questions=["¿usar Y?"]))
    return t


def test_report_has_header_files_and_ac_lines():
    r = build_report(make_task(out="AssertionError: boom"), [FileStat("src/a.py", 42, 3)], 3000)
    assert r.startswith("task T-0007 · ronda 2/3 · iter 2/3 · status: checks_failed")
    assert "src/a.py (+42 −3)" in r
    assert "AC-1 [command] FAIL" in r and "AssertionError: boom" in r
    assert "AC-2 [review] PENDING" in r and "revisión" in r
    assert "Implementé X" in r and "¿usar Y?" in r


def test_report_respects_cap_with_huge_inputs():
    files = [FileStat(f"src/f{i}.py", i, i) for i in range(500)]
    t = make_task(n_acs=50, out="\n".join("x" * 100 for _ in range(15)))
    r = build_report(t, files, 3000)
    assert len(r) <= 3000
    for i in range(1, 51):
        assert f"AC-{i} " in r


def test_report_lists_protected_violations_and_notes():
    t = make_task()
    t.history[-1].protected_violations = ["tests/test_x.py"]
    t.last_error = "agy falló"
    r = build_report(t, [], 3000, notes=["nota extra"])
    assert "tests/test_x.py" in r and "agy falló" in r and "nota extra" in r


def test_truncate_tail_keeps_tail():
    s = truncate_tail("a" * 100 + "FIN", 20)
    assert len(s) <= 20 + 40 and s.endswith("FIN") and "truncado" in s
    assert truncate_tail("corto", 20) == "corto"
