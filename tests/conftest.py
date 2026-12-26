import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from claude_gemini_mcp.config import Settings

# Server subprocesses must import this checkout too (pytest's `pythonpath` only covers this process),
# even when the venv has an editable install pointing at another worktree.
_SRC = str(Path(__file__).resolve().parents[1] / "src")
os.environ["PYTHONPATH"] = os.pathsep.join(p for p in (_SRC, os.environ.get("PYTHONPATH")) if p)


@pytest.fixture
def settings(tmp_path):
    return Settings(data_dir=tmp_path / "data")


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout.strip()


@pytest.fixture(scope="session")
def _repo_template(tmp_path_factory) -> Path:
    """Built once: every test copies it instead of paying six git processes."""
    repo = tmp_path_factory.mktemp("template") / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Test User")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "core.autocrlf", "false")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src" / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "tests" / "test_app.py").write_text("ORIGINAL\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    shutil.rmtree(repo / ".git" / "hooks", ignore_errors=True)  # samples: only slow the copy down
    return repo


@pytest.fixture
def git_repo(tmp_path, _repo_template) -> Path:
    """Repo in a path containing a space, branch main, one commit."""
    repo = tmp_path / "my repo"
    shutil.copytree(_repo_template, repo)
    git(repo, "update-index", "-q", "--refresh")  # copied files have new timestamps
    return repo


def wait_for(pred, timeout: float = 15.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.1)
    return pred()


def agent_started(run_file: Path, timeout: float = 120.0) -> bool:
    """Wait for the start marker of a fake_agy call (<prefix>.run<N>.json)."""
    return bool(wait_for(lambda: run_file.exists() and run_file.read_text(encoding="utf-8"), timeout))


FAKE_AGY = Path(__file__).parent / "fake_agy.py"


def fake_argv(tmp_path: Path, n: int) -> list[str]:
    import json
    return json.loads((tmp_path / f"scenario.argv{n}.json").read_text(encoding="utf-8"))


@pytest.fixture
def fake_agy(tmp_path, monkeypatch):
    """Returns (settings, set_calls). set_calls(list_of_call_dicts) writes the scenario."""
    import json
    import sys

    scenario = tmp_path / "scenario.json"
    monkeypatch.setenv("FAKE_AGY_SCENARIO", str(scenario))
    s = Settings(data_dir=tmp_path / "data", agy_path=sys.executable,
                 agy_args=[str(FAKE_AGY), "{prompt_file}"], agy_timeout_s=600)  # only a safety net

    def set_calls(calls):
        scenario.write_text(json.dumps({"calls": calls}), encoding="utf-8")

    def prompt(n: int) -> str:
        return (tmp_path / f"scenario.prompt{n}.md").read_text(encoding="utf-8")

    set_calls([{}])
    return s, set_calls, prompt
