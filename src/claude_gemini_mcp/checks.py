"""Run acceptance-criteria commands through a configured shell."""
from __future__ import annotations

import shutil
import subprocess
import sys
from functools import lru_cache
from pathlib import Path
from typing import Callable

from .models import AcceptanceCriterion, ShellName
from .proc import ProcResult, run_process

TAIL_LINES = 15
_GIT_BASH_CANDIDATES = [
    r"C:\Program Files\Git\bin\bash.exe",
    r"C:\Program Files (x86)\Git\bin\bash.exe",
]


@lru_cache(maxsize=1)
def detect_bash() -> str:
    if sys.platform == "win32":
        for cand in _GIT_BASH_CANDIDATES:
            if Path(cand).is_file():
                return cand
        found = shutil.which("bash")
        if found and "system32" not in found.lower():
            return found
        raise FileNotFoundError("No se encontró Git Bash; define bash_path en config.toml o usa ac_shell='powershell'")
    return shutil.which("bash") or "/bin/bash"


def shell_argv(shell: ShellName, command: str, bash_path: str | None) -> list[str]:
    if shell == "bash":
        return [bash_path or detect_bash(), "-lc", command]
    if shell == "powershell":
        return ["powershell", "-NoProfile", "-NonInteractive", "-Command", command]
    if shell == "cmd":
        return ["cmd", "/d", "/c", command]
    raise ValueError(f"shell desconocido: {shell}")


def run_command(command: str, cwd: Path, shell: ShellName, bash_path: str | None, timeout_s: float,
                on_start: Callable[[subprocess.Popen], None] | None = None) -> ProcResult:
    # CHERE_INVOKING keeps Git Bash login shells in cwd instead of $HOME.
    return run_process(shell_argv(shell, command, bash_path), cwd, timeout_s,
                       env={"CHERE_INVOKING": "1"}, on_start=on_start)


def tail(text: str, n: int = TAIL_LINES) -> str:
    return "\n".join(text.rstrip("\n").splitlines()[-n:])


def run_checks(
    criteria: list[AcceptanceCriterion], cwd: Path, default_shell: ShellName, bash_path: str | None,
    on_start: Callable[[subprocess.Popen], None] | None = None,
) -> dict[str, ProcResult]:
    results: dict[str, ProcResult] = {}
    for ac in criteria:
        if ac.type != "command":
            continue
        assert ac.command is not None
        res = run_command(ac.command, cwd, ac.shell or default_shell, bash_path, ac.timeout_s, on_start)
        results[ac.id] = res
        ac.status = "pass" if res.ok else "fail"
        out = tail(res.output)
        if res.timed_out:
            out = (out + "\n" if out else "") + f"[timeout tras {ac.timeout_s}s]"
        ac.last_output = out
    return results
