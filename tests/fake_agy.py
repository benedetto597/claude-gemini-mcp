"""Fake Antigravity CLI used by tests.

argv: fake_agy.py <prompt_file> [extra_args...]
env FAKE_AGY_SCENARIO: path to JSON
  {"calls": [{writes, writes_b64, deletes, stdout, exit_code, sleep_s, sleep_after_s}, ...]}
writes maps {rel_path: utf8_text}; writes_b64 maps {rel_path: base64_str} written as raw bytes.
sleep_s waits before the writes; sleep_after_s waits after them (timeout with partial work).
The N-th invocation uses calls[N-1] (last entry repeats). Each prompt is copied to
<scenario>.prompt<N>.md and sys.argv[1:] is saved as JSON to <scenario>.argv<N>.json.
"""
import base64
import json
import os
import sys
import time
from pathlib import Path


def main() -> int:
    scenario = Path(os.environ["FAKE_AGY_SCENARIO"])
    counter = scenario.with_suffix(".count")
    n = int(counter.read_text()) + 1 if counter.exists() else 1
    counter.write_text(str(n))
    prompt_file = Path(sys.argv[1])
    scenario.with_name(f"{scenario.stem}.prompt{n}.md").write_text(
        prompt_file.read_text(encoding="utf-8"), encoding="utf-8")
    scenario.with_name(f"{scenario.stem}.argv{n}.json").write_text(
        json.dumps(sys.argv[1:]), encoding="utf-8")
    calls = json.loads(scenario.read_text(encoding="utf-8"))["calls"]
    call = calls[min(n, len(calls)) - 1]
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
    time.sleep(call.get("sleep_after_s", 0))
    sys.stdout.write(call.get("stdout", 'done\n```json\n{"summary": "ok", "ac_self_report": {}, "open_questions": []}\n```\n'))
    return call.get("exit_code", 0)


if __name__ == "__main__":
    sys.exit(main())
