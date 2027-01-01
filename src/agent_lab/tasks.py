"""SQLite-backed persistent task queue."""

import os
import sqlite3
import uuid
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

STATUSES = ("pending", "running", "completed", "failed", "cancelled")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def default_database_path() -> Path:
    return Path(
        os.environ.get("AGENT_LAB_DB_PATH", "~/.agent-lab/tasks.sqlite3")
    ).expanduser()


class TaskNotFoundError(LookupError):
    """Raised when a task UUID does not exist."""


class TaskQueue:
    """Task storage with SQLite transactions safe for concurrent processes."""

    def __init__(self, database: str | Path | None = None):
        self.database = (
            Path(database) if database is not None else default_database_path()
        )

    def _connect(self) -> sqlite3.Connection:
        self.database.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.database, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def initialize(self) -> None:
        with closing(self._connect()) as connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    description TEXT NOT NULL CHECK(length(trim(description)) > 0),
                    priority INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL CHECK(status IN (
                        'pending','running','completed','failed','cancelled'
                    )),
                    recommended_provider TEXT,
                    assigned_provider TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    retry_count INTEGER NOT NULL DEFAULT 0 CHECK(retry_count >= 0),
                    result TEXT,
                    error TEXT
                )"""
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS tasks_pending_order "
                "ON tasks(status, priority DESC, created_at, id)"
            )

    @staticmethod
    def _dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row is not None else None

    def add(self, description: str, priority: int = 0) -> dict[str, Any]:
        if not description.strip():
            raise ValueError("Task description must not be blank.")
        if isinstance(priority, bool) or not isinstance(priority, int):
            raise ValueError("Priority must be an integer.")
        self.initialize()
        now = _now()
        task_id = str(uuid.uuid4())
        with closing(self._connect()) as connection:
            connection.execute(
                "INSERT INTO tasks(id, description, priority, status, "
                "created_at, updated_at) "
                "VALUES(?,?,?,'pending',?,?)",
                (task_id, description.strip(), priority, now, now),
            )
            return self._dict(
                connection.execute(
                    "SELECT * FROM tasks WHERE id=?", (task_id,)
                ).fetchone()
            )  # type: ignore[return-value]

    def list(self, status: str | None = None) -> list[dict[str, Any]]:
        self.initialize()
        if status is not None and status not in STATUSES:
            raise ValueError(f"Invalid status: {status}")
        query = "SELECT * FROM tasks"
        params: tuple[str, ...] = ()
        if status:
            query += " WHERE status=?"
            params = (status,)
        query += (
            " ORDER BY CASE status WHEN 'pending' THEN 0 "
            "WHEN 'running' THEN 1 ELSE 2 END, priority DESC, created_at, id"
        )
        with closing(self._connect()) as connection:
            return [dict(row) for row in connection.execute(query, params).fetchall()]

    def show(self, task_id: str) -> dict[str, Any]:
        self.initialize()
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM tasks WHERE id=?", (task_id,)
            ).fetchone()
        if row is None:
            raise TaskNotFoundError(task_id)
        return dict(row)

    def cancel(self, task_id: str) -> dict[str, Any]:
        self.initialize()
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "UPDATE tasks SET status='cancelled', updated_at=? "
                "WHERE id=? AND status IN ('pending','running')",
                (_now(), task_id),
            )
            row = connection.execute(
                "SELECT * FROM tasks WHERE id=?", (task_id,)
            ).fetchone()
            connection.commit()
        if row is None:
            raise TaskNotFoundError(task_id)
        if cursor.rowcount == 0 and row["status"] != "cancelled":
            raise ValueError(f"Cannot cancel a task with status '{row['status']}'.")
        return dict(row)

    def retry(self, task_id: str) -> dict[str, Any]:
        self.initialize()
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "UPDATE tasks SET status='pending', retry_count=retry_count+1, "
                "updated_at=?, result=NULL, error=NULL, assigned_provider=NULL "
                "WHERE id=? AND status IN ('failed','cancelled')",
                (_now(), task_id),
            )
            row = connection.execute(
                "SELECT * FROM tasks WHERE id=?", (task_id,)
            ).fetchone()
            connection.commit()
        if row is None:
            raise TaskNotFoundError(task_id)
        if cursor.rowcount == 0:
            raise ValueError(f"Cannot retry a task with status '{row['status']}'.")
        return dict(row)

    def next(
        self, recommended_provider: str | Callable[[str], str]
    ) -> dict[str, Any] | None:
        """Atomically claim the top task, selecting its provider inside the claim."""
        self.initialize()
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT id, description FROM tasks WHERE status='pending' "
                "ORDER BY priority DESC, created_at, id LIMIT 1"
            ).fetchone()
            if row is None:
                connection.commit()
                return None
            task_id = row["id"]
            provider = (
                recommended_provider(row["description"])
                if callable(recommended_provider)
                else recommended_provider
            )
            now = _now()
            connection.execute(
                "UPDATE tasks SET status='running', recommended_provider=?, "
                "assigned_provider=?, updated_at=? WHERE id=? AND status='pending'",
                (provider, provider, now, task_id),
            )
            task = connection.execute(
                "SELECT * FROM tasks WHERE id=?", (task_id,)
            ).fetchone()
            connection.commit()
        return dict(task)
