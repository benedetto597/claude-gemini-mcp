"""SQLite persistence for tasks (one JSON blob per task)."""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

from .models import Task, TaskStatus

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    repo_path TEXT NOT NULL,
    status TEXT NOT NULL,
    data TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


class TaskStore:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._conn() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(_SCHEMA)

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=30)
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def next_id(self) -> str:
        with self._conn() as c:
            row = c.execute("SELECT MAX(CAST(SUBSTR(id, 3) AS INTEGER)) FROM tasks").fetchone()
        return f"T-{(row[0] or 0) + 1:04d}"

    def save(self, task: Task) -> None:
        task.touch()
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO tasks(id, repo_path, status, data, updated_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET repo_path=excluded.repo_path, status=excluded.status, "
                "data=excluded.data, updated_at=excluded.updated_at",
                (task.id, task.repo_path, task.status.value, task.model_dump_json(), task.updated_at),
            )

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

    def mark_interrupted(self) -> list[str]:
        ids = []
        for t in self.list():
            if t.status == TaskStatus.RUNNING:
                t.status = TaskStatus.INTERRUPTED
                self.save(t)
                ids.append(t.id)
        return ids
