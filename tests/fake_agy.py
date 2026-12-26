"""Fake Antigravity CLI used by tests.

argv: fake_agy.py <prompt_file> [extra_args...]
env FAKE_AGY_SCENARIO: path to JSON, either
  {"calls": [call, ...]}                      shared by every task, or
  {"by_task": {"T-0001": [call, ...], ...}}   per task (key = worktree dir name = task id),
                                              for tasks running in parallel.
call = {writes, writes_b64, deletes, run, stdout, exit_code, until, sleep_s, sleep_after_s, spawn}
writes maps {rel_path: utf8_text}; writes_b64 maps {rel_path: base64_str} written as raw bytes.
run is a list of argv lists executed in the worktree after the writes (e.g. git add / rebase --continue).
until names a file next to the scenario: the call waits for it before the writes, so the test decides
when it ends instead of guessing a duration (exit code 97 if nobody creates it in UNTIL_LIMIT_S).
sleep_s waits before the writes; sleep_after_s waits after them (timeout with partial work).
spawn = {"child_s": N, "orphan_s": M}: start a child process sleeping N s and/or an orphaned
grandchild sleeping M s (its parent exits at once), before sleeping.
The N-th invocation uses calls[N-1] (last entry repeats). Per invocation <prefix> = <scenario stem>
(shared) or <scenario stem>.<task id> (by_task), and next to the scenario it writes:
<prefix>.prompt<N>.md (prompt copy), <prefix>.argv<N>.json (sys.argv[1:]),
<prefix>.run<N>.json at start ({"pid", "start"}) and again at exit (adds "end"),
<prefix>.child<N>.pid / <prefix>.orphan<N>.pid for spawned processes.
"""
import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path

UNTIL_LIMIT_S = 500  # below the timeout of the fake_agy fixture
_QUIET = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}


def _spawn(spec: dict, prefix: Path, n: int) -> None:
    if "child_s" in spec:
        child = subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({spec['child_s']})"], **_QUIET)
        Path(f"{prefix}.child{n}.pid").write_text(str(child.pid))
    if "orphan_s" in spec:
        target = Path(f"{prefix}.orphan{n}.pid")
        code = (
            "import subprocess, sys\n"
            "q = subprocess.DEVNULL\n"
            f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep({spec['orphan_s']})'],"
            " stdin=q, stdout=q, stderr=q)\n"
            f"open(r'{target}', 'w').write(str(p.pid))\n"
        )
        subprocess.run([sys.executable, "-c", code], check=True, **_QUIET)  # intermediate exits -> orphan


def main() -> int:
    scenario = Path(os.environ["FAKE_AGY_SCENARIO"])
    data = json.loads(scenario.read_text(encoding="utf-8"))
    if "by_task" in data:
        key = Path.cwd().name
        calls = data["by_task"][key]
        prefix = scenario.with_name(f"{scenario.stem}.{key}")
    else:
        calls = data["calls"]
        prefix = scenario.with_name(scenario.stem)
    counter = Path(f"{prefix}.count")
    n = int(counter.read_text()) + 1 if counter.exists() else 1
    counter.write_text(str(n))
    run = {"pid": os.getpid(), "start": time.time()}
    run_file = Path(f"{prefix}.run{n}.json")
    prompt_file = Path(sys.argv[1])
    Path(f"{prefix}.prompt{n}.md").write_text(prompt_file.read_text(encoding="utf-8"), encoding="utf-8")
    Path(f"{prefix}.argv{n}.json").write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
    # last: tests take this file as "the call has started" and may kill the process right after
    run_file.write_text(json.dumps(run), encoding="utf-8")
    call = calls[min(n, len(calls)) - 1]
    if call.get("spawn"):
        _spawn(call["spawn"], prefix, n)
    if call.get("until"):
        signal, deadline = scenario.with_name(call["until"]), time.monotonic() + UNTIL_LIMIT_S
        while not signal.exists():
            if time.monotonic() > deadline:
                print(f"{signal.name} never arrived")
                return 97
            time.sleep(0.05)
    time.sleep(call.get("sleep_s", 0))
    for rel, content in call.get("writes", {}).items():
        p = Path.cwd() / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    for rel, b64 in call.get("writes_b64", {}).items():
        p = Path.cwd() / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(base64.b64decode(b64))
    for rel in call.get("deletes", []):
        (Path.cwd() / rel).unlink(missing_ok=True)
    for cmd in call.get("run", []):
        subprocess.run(cmd, cwd=Path.cwd(), **_QUIET)
    time.sleep(call.get("sleep_after_s", 0))
    run["end"] = time.time()
    run_file.write_text(json.dumps(run), encoding="utf-8")
    sys.stdout.write(call.get("stdout", 'done\n```json\n{"summary": "ok", "ac_self_report": {}, "open_questions": []}\n```\n'))
    return call.get("exit_code", 0)


if __name__ == "__main__":
    sys.exit(main())
