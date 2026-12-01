import dataclasses

from claude_gemini_mcp import worker
from claude_gemini_mcp.models import AcceptanceCriterion, Feedback, Task


def make_task(worktree) -> Task:
    return Task(
        id="T-0001", repo_path="r", base_branch="main", base_commit="abc", branch="gemini/T-0001",
        worktree_path=str(worktree), title="Sumar", spec="Implementa add()",
        acceptance_criteria=[
            AcceptanceCriterion(id="AC-1", description="tests pasan", type="command", command="pytest -q"),
            AcceptanceCriterion(id="AC-2", description="código limpio", type="review"),
        ],
        context_files=["src/app.py"], protected_paths=["tests/*"],
        feedback=[Feedback(ac_id="AC-2", comment="renombra x a total")],
    )


def test_render_prompt_contains_acs_feedback_and_failures(tmp_path):
    p = worker.render_prompt(make_task(tmp_path), {"AC-1": "AssertionError boom"})
    for needle in ["Sumar", "Implementa add()", "AC-1", "pytest -q", "AC-2", "código limpio",
                   "src/app.py", "tests/*", "renombra x a total", "AssertionError boom", "ac_self_report"]:
        assert needle in p, needle


def test_render_prompt_empty_sections(tmp_path):
    t = make_task(tmp_path)
    t.feedback, t.context_files, t.protected_paths = [], [], []
    p = worker.render_prompt(t, {})
    assert p.count("(ninguno)") >= 4
    assert "$" not in p.replace("$(", "")


def test_parse_json_block():
    out = 'blah\n```json\n{"summary": "hecho", "ac_self_report": {"AC-1": "ok"}, "open_questions": ["¿y?"]}\n```\n'
    assert worker.parse_agent_output(out) == ("hecho", {"AC-1": "ok"}, ["¿y?"])


def test_parse_bare_json_object():
    out = 'texto {"summary": "bare", "open_questions": []} fin'
    assert worker.parse_agent_output(out)[0] == "bare"


def test_parse_no_json_falls_back_to_tail():
    out = "x" * 10_000 + "FINAL"
    summary, report, questions = worker.parse_agent_output(out)
    assert len(summary) <= 800 and summary.endswith("FINAL")
    assert report == {} and questions == []


def test_build_argv_model_prepended(settings):
    s = dataclasses.replace(settings, agy_path="agy", agy_args=["-p", "go {prompt_file}"], model="m1")
    assert worker.build_agy_argv(s, tmp := __import__("pathlib").Path("P.md")) == ["agy", "--model", "m1", "-p", f"go {tmp}"]
    s2 = dataclasses.replace(s, agy_args=["--model={model}", "-p", "x"])
    assert worker.build_agy_argv(s2, tmp) == ["agy", "--model=m1", "-p", "x"]


def test_run_agent_with_fake_writes_file(tmp_path, fake_agy):
    settings, set_calls, prompt = fake_agy
    wt = tmp_path / "wt"
    wt.mkdir()
    set_calls([{"writes": {"out.txt": "hola"}}])
    log = tmp_path / "logs" / "r1-i1.log"
    res = worker.run_agent(make_task(wt), "PROMPT-TEXT", settings, log)
    assert res.ok and res.summary == "ok"
    assert (wt / "out.txt").read_text(encoding="utf-8") == "hola"
    assert (wt / ".cgm" / "prompt.md").read_text(encoding="utf-8") == "PROMPT-TEXT"
    assert "PROMPT-TEXT" in prompt(1)
    assert "done" in log.read_text(encoding="utf-8")


def test_run_agent_nonzero_exit_error(tmp_path, fake_agy):
    settings, set_calls, _ = fake_agy
    set_calls([{"stdout": "a\nb\nquota exceeded\n", "exit_code": 2}])
    res = worker.run_agent(make_task(tmp_path), "p", settings, tmp_path / "l.log")
    assert not res.ok and "quota exceeded" in res.error


def test_run_agent_missing_binary_message(tmp_path, settings):
    s = dataclasses.replace(settings, agy_path="no-such-agy-binary")
    res = worker.run_agent(make_task(tmp_path), "p", s, tmp_path / "l.log")
    assert not res.ok
    assert "agy no encontrado" in res.error and "no-such-agy-binary" in res.error


def test_run_agent_timeout(tmp_path, fake_agy):
    settings, set_calls, _ = fake_agy
    set_calls([{"sleep_s": 5}])
    s = dataclasses.replace(settings, agy_timeout_s=1)
    res = worker.run_agent(make_task(tmp_path), "p", s, tmp_path / "l.log")
    assert not res.ok and res.timed_out and "timeout" in res.error


def test_run_agent_cgm_dir_is_self_ignoring(git_repo, fake_agy):
    import subprocess
    settings, _, _ = fake_agy
    worker.run_agent(make_task(git_repo), "p", settings, git_repo.parent / "l.log")
    status = subprocess.run(["git", "status", "--porcelain"], cwd=git_repo, capture_output=True, text=True).stdout
    assert ".cgm" not in status


def test_run_agent_resolves_cmd_shim_on_windows(tmp_path, fake_agy, monkeypatch):
    import os
    import sys
    if sys.platform != "win32":
        import pytest
        pytest.skip("Windows only")
    from conftest import FAKE_AGY
    settings, set_calls, _ = fake_agy
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "fakeagy.cmd").write_text(f'@"{sys.executable}" "{FAKE_AGY}" %*\r\n', encoding="utf-8")
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ["PATH"])
    s = dataclasses.replace(settings, agy_path="fakeagy", agy_args=["{prompt_file}"])
    wt = tmp_path / "wt"
    wt.mkdir()
    res = worker.run_agent(make_task(wt), "p", s, tmp_path / "l.log")
    assert res.ok, res.error
