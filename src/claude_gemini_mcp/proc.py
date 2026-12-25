"""Subprocess runner with timeout, process-tree kill and log streaming.

Kill domains on Windows (nested Job Objects, Windows 8+):
  server job (KILL_ON_JOB_CLOSE)  -> everything dies if the MCP server dies, even hard-killed
    task job (ProcessGroup)       -> cancelling one task kills all its processes, orphans included,
                                     without touching other tasks running in parallel
      process job                 -> timeout of one command kills only that command's tree
Processes start suspended and are resumed only after joining every job, so no grandchild can
escape between CreateProcess and AssignProcessToJobObject. On POSIX each process gets its own
session/process group (killpg).
"""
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
READER_GRACE_S = 5  # wait for the last output once the process has ended


@dataclass
class ProcResult:
    exit_code: int | None
    output: str
    timed_out: bool

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


if WIN:
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _ntdll = ctypes.WinDLL("ntdll")
    _ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
    _ntdll.NtResumeProcess.restype = ctypes.c_long

    class _BasicLimits(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _IoCounters(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("ReadOps", "WriteOps", "OtherOps", "ReadBytes",
                                                    "WriteBytes", "OtherBytes")]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _BasicLimits), ("IoInfo", _IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

_CREATE_SUSPENDED = 0x00000004
_job_handle = None
_job_lock = threading.Lock()


def _new_job(kill_on_close: bool) -> int | None:
    if not WIN:
        return None
    handle = _k32.CreateJobObjectW(None, None)
    if not handle:
        return None
    if kill_on_close:
        info = _ExtendedLimits()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not _k32.SetInformationJobObject(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            _k32.CloseHandle(handle)
            return None
    return handle


def _job() -> int | None:
    """Job object with KILL_ON_JOB_CLOSE: children die when this server process dies, even if hard-killed."""
    global _job_handle
    with _job_lock:
        if _job_handle is None and WIN:
            _job_handle = _new_job(kill_on_close=True)
        return _job_handle


def _assign(job: int | None, proc: subprocess.Popen) -> bool:
    if not (WIN and job):
        return False
    return bool(_k32.AssignProcessToJobObject(job, int(proc._handle)))


def _assign_to_job(proc: subprocess.Popen) -> None:
    _assign(_job(), proc)  # best effort


def _resume(proc: subprocess.Popen) -> None:
    if WIN:
        _ntdll.NtResumeProcess(int(proc._handle))


class ProcessGroup:
    """Kill domain of one task: every process registered here (and everything they spawn,
    orphans included) can be terminated together without affecting other tasks.

    Windows: a Job Object nested under the server job. POSIX: the process groups (sessions)
    of the registered processes. Thread-safe; add() after close() is a no-op."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._handle = _new_job(kill_on_close=False)
        self._pgids: set[int] = set()
        self._closed = False

    @property
    def strict(self) -> bool:
        """True when termination is guaranteed to reach orphans (Windows job available or POSIX)."""
        return bool(self._handle) or not WIN

    def add(self, proc: subprocess.Popen) -> bool:
        with self._lock:
            if self._closed:
                return False
            if WIN:
                return _assign(self._handle, proc)
            try:
                self._pgids.add(os.getpgid(proc.pid))
                return True
            except (ProcessLookupError, PermissionError):
                return False

    def terminate(self) -> bool:
        """Kill every process of the group. Returns False if there was no kill domain to use."""
        with self._lock:
            if WIN:
                return bool(self._handle) and bool(_k32.TerminateJobObject(self._handle, 1))
            for pgid in self._pgids:
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
            return True

    def close(self) -> None:
        """Release the handle. Survivors stay in the server job (killed when the server exits)."""
        with self._lock:
            self._closed = True
            if WIN and self._handle:
                _k32.CloseHandle(self._handle)
            self._handle = None


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    if WIN:
        handle = _k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = wintypes.DWORD()
        ok = _k32.GetExitCodeProcess(handle, ctypes.byref(code))
        _k32.CloseHandle(handle)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def kill_tree(pid: int) -> None:
    if WIN:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True, stdin=subprocess.DEVNULL)
    else:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def _kill(proc: subprocess.Popen, proc_job: int | None) -> None:
    if WIN and proc_job and _k32.TerminateJobObject(proc_job, 1):
        return
    kill_tree(proc.pid)


def _close_job(proc_job: int | None) -> None:
    if WIN and proc_job:
        _k32.CloseHandle(proc_job)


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
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | _CREATE_SUSPENDED
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(
        argv, cwd=str(cwd),
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
        env={**os.environ, **(env or {})}, **kwargs,
    )
    # Job order matters (outer to inner): server job, task job (via on_start), process job.
    proc_job = None
    try:
        if WIN:
            _assign_to_job(proc)
        if on_start:
            on_start(proc)
        if WIN:
            proc_job = _new_job(kill_on_close=False)
            if proc_job and not _assign(proc_job, proc):
                _k32.CloseHandle(proc_job)
                proc_job = None
    except BaseException:
        _resume(proc)
        _kill(proc, proc_job)
        _close_job(proc_job)
        raise
    _resume(proc)

    lines: deque[str] = deque(maxlen=_MAX_MEMORY_LINES)
    log_fh = None
    if log_path is not None:
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        log_fh = open(log_path, "a", encoding="utf-8")

    output_lock = threading.Lock()
    finished = False  # guarded by output_lock

    def _reader() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            with output_lock:
                if finished:
                    continue  # keep draining: a full or closed pipe would block or break the writer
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
        _kill(proc, proc_job)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    # A process left in the background can keep the output open, and the reader alive, after this returns.
    reader.join(timeout=READER_GRACE_S)
    _close_job(proc_job)
    with output_lock:
        finished = True
        output = "".join(lines)
        if log_fh:
            log_fh.close()
    return ProcResult(None if timed_out else proc.returncode, output, timed_out)
