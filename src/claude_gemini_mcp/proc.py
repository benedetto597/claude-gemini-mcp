"""Subprocess runner with timeout, process-tree kill and log streaming."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

WIN = sys.platform == "win32"
_MAX_MEMORY_LINES = 5000


@dataclass
class ProcResult:
    exit_code: int | None
    output: str
    timed_out: bool

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


def kill_tree(pid: int) -> None:
    if WIN:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
    else:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def run_process(
    argv: list[str],
    cwd: Path,
    timeout_s: float,
    stdin_text: str | None = None,
    log_path: Path | None = None,
    on_start: Callable[[subprocess.Popen], None] | None = None,
    env: dict[str, str] | None = None,
) -> ProcResult:
    kwargs: dict = {}
    if WIN:
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(
        argv, cwd=str(cwd),
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
        env={**os.environ, **(env or {})}, **kwargs,
    )
    if on_start:
        on_start(proc)

    lines: deque[str] = deque(maxlen=_MAX_MEMORY_LINES)
    log_fh = None
    if log_path is not None:
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        log_fh = open(log_path, "a", encoding="utf-8")

    def _reader() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.append(line)
            if log_fh:
                log_fh.write(line)
                log_fh.flush()

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()
    if stdin_text is not None:
        try:
            assert proc.stdin is not None
            proc.stdin.write(stdin_text)
            proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass

    timed_out = False
    try:
        proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_tree(proc.pid)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    reader.join(timeout=5)
    if log_fh:
        log_fh.close()
    return ProcResult(None if timed_out else proc.returncode, "".join(lines), timed_out)
