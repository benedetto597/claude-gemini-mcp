"""SQLite persistence for tasks (one JSON blob per task)."""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

from .models import Task, TaskStatus
from .proc import pid_alive

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    repo_path TEXT NOT NULL,
    status TEXT NOT NULL,
    data TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ids (n INTEGER PRIMARY KEY AUTOINCREMENT);
"""
_FINAL = ("merged", "kept", "discarded")


class TaskStore:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._conn() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(_SCHEMA)
            c.execute(
                "INSERT INTO ids(n) SELECT m FROM (SELECT MAX(CAST(SUBSTR(id, 3) AS INTEGER)) AS m FROM tasks) "
                "WHERE m IS NOT NULL AND NOT EXISTS (SELECT 1 FROM ids)"
            )

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=30)
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def next_id(self) -> str:
        """Reserve a new id (atomic across processes sharing the db)."""
        with self._conn() as c:
            n = c.execute("INSERT INTO ids DEFAULT VALUES").lastrowid
        return f"T-{n:04d}"

    def save(self, task: Task) -> None:
        task.touch()
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO tasks(id, repo_path, status, data, updated_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET repo_path=excluded.repo_path, status=excluded.status, "
                "data=excluded.data, updated_at=excluded.updated_at "
                f"WHERE tasks.status NOT IN {_FINAL}",
                (task.id, task.repo_path, task.status.value, task.model_dump_json(), task.updated_at),
            )

    def claim(
        self,
        task: Task,
        expected_status: TaskStatus,
        expected_pid: int | None,
        expected_updated_at: str,
    ) -> bool:
        """Atomically claim a non-final task if status, owner_pid, and updated_at still match."""
        expected_status_val = expected_status.value if isinstance(expected_status, TaskStatus) else expected_status
        task.touch()
        with self._lock, self._conn() as c:
            cur = c.execute(
                "UPDATE tasks SET repo_path=?, status=?, data=?, updated_at=? "
                "WHERE id=? AND status=? AND json_extract(data, '$.owner_pid') IS ? "
                f"AND updated_at=? AND status NOT IN {_FINAL}",
                (
                    task.repo_path,
                    task.status.value,
                    task.model_dump_json(),
                    task.updated_at,
                    task.id,
                    expected_status_val,
                    expected_pid,
                    expected_updated_at,
                ),
            )
            return cur.rowcount == 1

    def get(self, task_id: str) -> Task:
        with self._conn() as c:
            row = c.execute("SELECT data FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(task_id)
        return Task.model_validate_json(row[0])

    def list(self, repo_path: str | None = None) -> list[Task]:
        q = "SELECT data FROM tasks"
        args: tuple = ()
        if repo_path is not None:
            q += " WHERE repo_path=?"
            args = (repo_path,)
        q += " ORDER BY id DESC"
        with self._conn() as c:
            rows = c.execute(q, args).fetchall()
        return [Task.model_validate_json(r[0]) for r in rows]

    def mark_interrupted(self, include_pid: int | None = None) -> list[str]:
        """running → interrupted, except tasks whose owner process is still alive
        (another Claude Code session). Tasks owned by include_pid are always marked."""
        with self._conn() as c:
            rows = c.execute(
                "SELECT data FROM tasks WHERE status=? ORDER BY id DESC",
                (TaskStatus.RUNNING.value,),
            ).fetchall()
        ids = []
        for (raw,) in rows:
            t = Task.model_validate_json(raw)
            if t.status == TaskStatus.RUNNING and (t.owner_pid == include_pid or not pid_alive(t.owner_pid)):
                t.status = TaskStatus.INTERRUPTED
                self.save(t)
                ids.append(t.id)
        return ids
