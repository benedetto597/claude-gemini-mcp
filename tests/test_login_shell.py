"""`bash -lc` costs seconds per command on Windows: its environment is captured once and reused with `bash -c`."""
import json
import os
import sys
import threading

import pytest

from claude_gemini_mcp import checks

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Git Bash only")
# PS1 is the interactive prompt: a non-login, non-interactive bash drops it.
VOLATILE = {"SHLVL", "_", "PWD", "OLDPWD", "CHERE_INVOKING", "DUMP_PY", "PS1"}
DUMP = '"$DUMP_PY" -I -c "import json, os; print(json.dumps(dict(os.environ)))"'


@pytest.fixture
def argvs(monkeypatch, tmp_path):
    """Every argv started through run_process, with a clean cache and a home without bash profiles."""
    seen: list[list[str]] = []
    real = checks.run_process

    def spy(argv, *args, **kwargs):
        seen.append(list(argv))
        return real(argv, *args, **kwargs)

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("DUMP_PY", sys.executable.replace("\\", "/"))
    monkeypatch.setattr(checks, "run_process", spy)
    clear = checks.login_env.cache_clear  # a test may replace login_env itself
    clear()
    yield seen
    clear()


def _logins(argvs) -> int:
    return sum(1 for a in argvs if any(x.startswith("-") and not x.startswith("--") and "l" in x for x in a[1:2]))


def run(command, tmp_path, timeout=60):
    res = checks.run_command(command, tmp_path, "bash", None, timeout)
    assert res.ok, res.output
    return res.output


def test_the_login_shell_starts_once(argvs, tmp_path):
    assert [run(f"echo {i}", tmp_path).strip() for i in range(3)] == ["0", "1", "2"]
    assert _logins(argvs) == 1 and len(argvs) == 4


def test_commands_see_the_same_environment_as_in_a_login_shell(argvs, tmp_path):
    fast = json.loads(run(DUMP, tmp_path))
    direct = checks.run_process([checks.detect_bash(), "-lc", DUMP], tmp_path, 60, env={"CHERE_INVOKING": "1"})
    login = json.loads(direct.output)
    assert {k: v for k, v in fast.items() if k not in VOLATILE} == {k: v for k, v in login.items() if k not in VOLATILE}
    assert "MSYSTEM_PREFIX" in fast  # only a login shell sets it


def test_cwd_is_the_requested_folder(argvs, tmp_path):
    folder = tmp_path / "with space"
    folder.mkdir()
    (folder / "here.txt").write_text("x", encoding="utf-8")
    run("true", tmp_path)
    assert "here.txt" in run("ls", folder)


def test_later_changes_of_the_server_environment_are_visible(argvs, tmp_path, monkeypatch):
    run("true", tmp_path)
    monkeypatch.setenv("CGM_TEST_LATER", "yes")
    assert run("echo $CGM_TEST_LATER", tmp_path).strip() == "yes"


@pytest.mark.parametrize("name", [".bash_profile", ".bash_login", ".profile", ".bashrc"])
def test_user_profiles_keep_the_real_login_shell(argvs, tmp_path, name):
    (tmp_path / "home" / name).write_text("greet() { echo from-profile; }\n", encoding="utf-8", newline="\n")
    assert "from-profile" in run("greet", tmp_path)
    assert "from-profile" in run("greet", tmp_path)
    assert _logins(argvs) == 2


def test_falls_back_to_the_login_shell_when_the_capture_fails(argvs, tmp_path, monkeypatch):
    monkeypatch.setattr(checks, "login_env", lambda bash: None)
    assert run("echo ok", tmp_path).strip() == "ok"
    assert _logins(argvs) == 1 and len(argvs) == 1


def test_parallel_tasks_share_one_capture(argvs, tmp_path):
    out: list[str] = []
    threads = [threading.Thread(target=lambda: out.append(run("echo x", tmp_path).strip())) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert out == ["x"] * 4 and _logins(argvs) == 1


def test_timeout_still_kills_the_command(argvs, tmp_path):
    run("true", tmp_path)
    res = checks.run_command("sleep 30", tmp_path, "bash", None, 1)
    assert res.timed_out and not res.ok


def test_explicit_bash_path_is_respected(argvs, tmp_path):
    bash = checks.detect_bash()
    assert checks.run_command("echo ok", tmp_path, "bash", bash, 60).output.strip() == "ok"
    assert _logins(argvs) == 1 and os.path.dirname(argvs[0][0]) == os.path.dirname(bash)
