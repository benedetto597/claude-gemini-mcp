"""Run acceptance-criteria commands through a configured shell."""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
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
_USER_PROFILES = (".bash_profile", ".bash_login", ".profile", ".bashrc")
_VOLATILE_ENV_KEYS = frozenset({"SHLVL", "_", "PWD", "OLDPWD", "CHERE_INVOKING"})
_DUMP_ENV_CODE = "import json, os; print(json.dumps(dict(os.environ)))"
_LOGIN_ENV_TIMEOUT_S = 60.0
_LOGIN_ENV_LOCK = threading.Lock()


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


def _inner_bash(bash: str) -> str:
    """Use <git root>/usr/bin/bash.exe directly; bin/bash.exe is a wrapper that rewrites PATH and SHELL."""
    p = Path(bash)
    if p.name.lower() == "bash.exe" and p.parent.name.lower() == "bin":
        cand = p.parent.parent / "usr" / "bin" / "bash.exe"
        if cand.is_file():
            return str(cand)
    return bash


@lru_cache(maxsize=8)
def login_env(bash: str) -> dict[str, str] | None:
    """Capture Git Bash login env once per server (bash -lc costs 3-6s vs 0.3-0.5s for bash -c)."""
    if sys.platform != "win32":
        return None
    home = os.environ.get("HOME") or os.environ.get("USERPROFILE")
    if home:
        home_dir = Path(home)
        if any((home_dir / name).exists() for name in _USER_PROFILES):
            return None
    py = sys.executable.replace("\\", "/")
    probe = f"{shlex.quote(py)} -I -c {shlex.quote(_DUMP_ENV_CODE)}"
    try:
        res = run_process([bash, "-lc", probe], Path.cwd(), _LOGIN_ENV_TIMEOUT_S, env={"CHERE_INVOKING": "1"})
    except OSError:
        return None
    if not res.ok:
        return None
    lines = [line for line in res.output.splitlines() if line.strip()]
    if not lines:
        return None
    try:
        parsed = json.loads(lines[-1])
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    base_keys = {k.upper(): k for k in os.environ}
    base_vals = {k.upper(): v for k, v in os.environ.items()}
    diff: dict[str, str] = {}
    for k, v in parsed.items():
        if not isinstance(k, str) or not isinstance(v, str):
            return None
        ku = k.upper()
        if ku in _VOLATILE_ENV_KEYS:
            continue
        if base_vals.get(ku) != v:
            diff[base_keys.get(ku, k)] = v
    return diff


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
    if shell == "bash":
        bash = bash_path or detect_bash()
        with _LOGIN_ENV_LOCK:
            captured = login_env(bash)
        if captured is not None:
            ps1 = captured.get("PS1")
            # Non-interactive bash unsets inherited PS1 at startup, whereas /etc/profile exports it.
            cmd = f"export PS1={shlex.quote(ps1)}\n{command}" if ps1 is not None else command
            return run_process([_inner_bash(bash), "-c", cmd], cwd, timeout_s, env=captured, on_start=on_start)
        # CHERE_INVOKING keeps Git Bash login shells in cwd instead of $HOME.
        return run_process([bash, "-lc", command], cwd, timeout_s, env={"CHERE_INVOKING": "1"}, on_start=on_start)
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
