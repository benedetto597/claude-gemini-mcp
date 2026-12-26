import sys
import threading
import time

import pytest

from claude_gemini_mcp import checks, proc
from claude_gemini_mcp.models import AcceptanceCriterion
from claude_gemini_mcp.proc import run_process

WIN = sys.platform == "win32"


def test_run_command_bash_ok(tmp_path):
    r = checks.run_command("echo hola", tmp_path, "bash", None, 30)
    assert r.ok and "hola" in r.output


def test_run_command_nonzero_fails(tmp_path):
    r = checks.run_command("exit 3", tmp_path, "bash", None, 30)
    assert not r.ok and r.exit_code == 3


def test_run_command_timeout_kills(tmp_path):
    start = time.monotonic()
    r = checks.run_command("sleep 5", tmp_path, "bash", None, 1)
    assert r.timed_out and not r.ok
    assert time.monotonic() - start < 4


@pytest.mark.skipif(not WIN, reason="Windows only")
def test_run_command_powershell(tmp_path):
    r = checks.run_command("Write-Output ps-ok", tmp_path, "powershell", None, 60)
    assert r.ok and "ps-ok" in r.output


def test_run_checks_sets_status_and_tail(tmp_path):
    acs = [
        AcceptanceCriterion(id="AC-1", description="many lines", type="command",
                            command="for i in $(seq 1 20); do echo line$i; done; exit 1"),
        AcceptanceCriterion(id="AC-2", description="ok", type="command", command="true"),
    ]
    res = checks.run_checks(acs, tmp_path, "bash", None)
    assert set(res) == {"AC-1", "AC-2"}
    assert acs[0].status == "fail" and acs[1].status == "pass"
    tail = acs[0].last_output.splitlines()
    assert len(tail) == 15 and tail[-1] == "line20"


def test_run_checks_skips_review_acs(tmp_path):
    acs = [AcceptanceCriterion(id="AC-1", description="r", type="review")]
    assert checks.run_checks(acs, tmp_path, "bash", None) == {}
    assert acs[0].status == "pending"


def test_run_checks_per_ac_shell_override(tmp_path):
    shell = "cmd" if WIN else "bash"
    acs = [AcceptanceCriterion(id="AC-1", description="c", type="command", command="echo x", shell=shell)]
    checks.run_checks(acs, tmp_path, "powershell", None)
    assert acs[0].status == "pass"


@pytest.mark.skipif(not WIN, reason="Windows only")
def test_detect_bash_not_wsl():
    path = checks.detect_bash().lower()
    assert "system32" not in path and path.endswith("bash.exe")


def test_run_process_missing_executable_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        run_process(["definitely-not-a-real-binary-xyz"], tmp_path, 5)


def test_run_process_stdin_and_log(tmp_path):
    log = tmp_path / "out.log"
    r = run_process([sys.executable, "-c", "import sys; print(sys.stdin.read().upper())"], tmp_path, 30,
                    stdin_text="abc", log_path=log)
    assert r.ok and "ABC" in r.output
    assert "ABC" in log.read_text(encoding="utf-8")


def test_late_output_of_a_background_process_is_drained_and_ignored(tmp_path, monkeypatch):
    """The command ends, but something it started keeps its output open and writes later."""
    crashes = []
    monkeypatch.setattr(threading, "excepthook", crashes.append)
    monkeypatch.setattr(proc, "READER_GRACE_S", 1)
    go, done, log = tmp_path / "go", tmp_path / "done", tmp_path / "out.log"
    background = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "deadline = time.monotonic() + 60\n"
        f"while not Path({str(go)!r}).exists() and time.monotonic() < deadline: time.sleep(0.05)\n"
        "for _ in range(5000): print('tarde ' * 20)\n"  # far more than a pipe holds
        "sys.stdout.flush()\n"
        f"Path({str(done)!r}).write_text('ok')\n"
    )
    command = (
        "import subprocess, sys\n"
        "print('a tiempo', flush=True)\n"
        f"subprocess.Popen([sys.executable, '-c', {background!r}], stdout=sys.stdout, stderr=sys.stdout)\n"
    )
    r = run_process([sys.executable, "-c", command], tmp_path, 60, log_path=log)
    assert r.ok and r.output == "a tiempo\n"
    go.touch()
    deadline = time.monotonic() + 20
    while not done.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert done.exists(), "nobody read its output: it broke or got stuck writing"
    assert crashes == []
    assert log.read_text(encoding="utf-8") == "a tiempo\n"


def test_bash_runs_in_cwd(tmp_path):
    r = checks.run_command("echo x > marker.txt", tmp_path, "bash", None, 30)
    assert r.ok and (tmp_path / "marker.txt").exists()


@pytest.mark.skipif(not WIN, reason="Windows only")
def test_children_die_when_parent_is_hard_killed(tmp_path):
    import subprocess
    script = tmp_path / "parent.py"
    pidfile = tmp_path / "child.pid"
    script.write_text(
        "import sys, time\n"
        "from pathlib import Path\n"
        "from claude_gemini_mcp.proc import run_process\n"
        f"pf = Path(r'{pidfile}')\n"
        "run_process([sys.executable, '-c', 'import time; time.sleep(60)'], Path('.'), 120,\n"
        "            on_start=lambda p: pf.write_text(str(p.pid)))\n", encoding="utf-8")
    parent = subprocess.Popen([sys.executable, str(script)], cwd=tmp_path)
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text():
            break
        time.sleep(0.1)
    child = int(pidfile.read_text())
    parent.kill()
    parent.wait()
    from claude_gemini_mcp.proc import pid_alive
    for _ in range(50):
        if not pid_alive(child):
            break
        time.sleep(0.1)
    alive = pid_alive(child)
    if alive:
        subprocess.run(["taskkill", "/F", "/PID", str(child)], capture_output=True)
    assert not alive
