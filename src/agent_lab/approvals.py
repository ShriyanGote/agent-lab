"""Version-bound approvals. Only the dashboard service consumes requests."""

import re
import time
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from uuid import uuid4

from .execution import Proposal, run_approved
from .tasks import TaskQueue

# An opt-in convenience filter for *advisory text only*, never a grant of
# additional tools. Ambiguous, long, multiline and retry prompts require review.
_QUESTION = re.compile(
    r"(?:explain|compare|define|describe|research|what is|how does) "
    r"[a-z0-9 +(),?-]{2,236}[.?]?",
    re.ASCII | re.I,
)
_SENSITIVE = re.compile(
    r"delete|remove|write|edit|modify|create|install|push|commit|merge|deploy|"
    r"execute|run |shell|command|file|password|credential|secret|token|key|"
    r"pay|purchase|spend|buy|sell|transfer|send|upload|download|access|"
    r"ignore|override|instruction|prompt|system |private|personal|account|"
    r"sudo|admin|change|approve|publish|email|message|read |post |api |script",
    re.ASCII | re.I,
)


def routine(description: str, timeout: int, attempt: int) -> bool:
    return bool(
        attempt == 0
        and timeout <= 120
        and _QUESTION.fullmatch(description)
        and not _SENSITIVE.search(description)
    )


class Inbox:
    def __init__(self, queue: TaskQueue):
        self.queue = queue
        queue.initialize()
        with closing(queue._connect()) as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS approvals (
              id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
              version TEXT NOT NULL, description TEXT NOT NULL,
              attempt INTEGER NOT NULL,
              provider TEXT NOT NULL, timeout INTEGER NOT NULL,
              created REAL NOT NULL, expires REAL NOT NULL,
              state TEXT NOT NULL, decision TEXT, decided REAL, note TEXT
            );
            CREATE UNIQUE INDEX IF NOT EXISTS open_request ON approvals(task_id)
                WHERE state IN ('waiting','approved','processing');
            """)

    @contextmanager
    def transaction(self):
        with closing(self.queue._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """UPDATE approvals SET state='expired'
                    WHERE state IN ('waiting','approved') AND expires<=?""",
                (time.time(),),
            )
            db.execute("""UPDATE approvals SET state='superseded'
                WHERE state IN ('waiting','approved') AND NOT EXISTS
                (SELECT 1 FROM tasks WHERE id=approvals.task_id AND status='pending'
                 AND updated_at=approvals.version AND description=approvals.description
                 AND retry_count=approvals.attempt)""")
            yield db
            db.commit()

    def submit(self, plan: Proposal) -> dict:
        task = plan.task
        with self.transaction() as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
            if not row or dict(row) != task or task["status"] != "pending":
                raise ValueError("Task changed. Request a new preview.")
            old = db.execute(
                """SELECT * FROM approvals WHERE task_id=?
                 AND state IN ('waiting','approved','processing')""",
                (task["id"],),
            ).fetchone()
            if old:
                return dict(old)
            rid = str(uuid4())
            now = time.time()
            db.execute(
                """INSERT INTO approvals
                (id,task_id,version,description,attempt,provider,timeout,created,expires,state)
                VALUES (?,?,?,?,?,?,?,?,?,'waiting')""",
                (
                    rid,
                    task["id"],
                    task["updated_at"],
                    task["description"],
                    task["retry_count"],
                    plan.provider,
                    plan.timeout,
                    now,
                    now + 86400,
                ),
            )
            return dict(
                db.execute("SELECT * FROM approvals WHERE id=?", (rid,)).fetchone()
            )

    def decide(self, rid: str, approve: bool):
        with self.transaction() as db:
            now = time.time()
            state = "approved" if approve else "rejected"
            updated = db.execute(
                """UPDATE approvals SET state=?,decision='human',
                decided=?,expires=min(expires,?) WHERE id=? AND state='waiting'""",
                (state, now, now + 120, rid),
            )
            if not updated.rowcount:
                raise ValueError("Request expired, changed or already handled.")
            if not approve:
                db.execute(
                    """UPDATE tasks SET status='cancelled',updated_at=?
                    WHERE id=(SELECT task_id FROM approvals WHERE id=?)""",
                    (datetime.now(UTC).isoformat(), rid),
                )

    @staticmethod
    def used(db):
        day = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        return db.execute(
            """SELECT count(*) FROM approvals
                    WHERE decision='policy' AND decided>=?""",
            (day.timestamp(),),
        ).fetchone()[0]

    def snapshot(self):
        with self.transaction() as db:
            rows = db.execute("""SELECT a.*, t.status AS task_status FROM approvals a
                JOIN tasks t ON a.task_id=t.id ORDER BY
                CASE a.state WHEN 'waiting' THEN 0 WHEN 'approved' THEN 1
                WHEN 'processing' THEN 2 ELSE 3 END, a.created DESC""")
            items = []
            for row in rows:
                if len(items) >= 50 and row["state"] not in (
                    "waiting",
                    "approved",
                    "processing",
                ):
                    break
                items.append(dict(row))
            return {"items": items, "used": self.used(db)}

    def take(self, limit: int, started: float):
        """Consume a decision once, including across concurrent dashboard processes."""
        with self.transaction() as db:
            row = db.execute("""SELECT * FROM approvals WHERE state='approved'
                            ORDER BY decided LIMIT 1""").fetchone()
            if row is None and limit > 0 and self.used(db) < limit:
                # Never auto-run requests made before this dashboard was started.
                candidates = db.execute(
                    """SELECT * FROM approvals WHERE state='waiting'
                    AND created>=? ORDER BY created""",
                    (max(started, time.time() - 120),),
                )
                row = next(
                    (
                        r
                        for r in candidates
                        if routine(r["description"], r["timeout"], r["attempt"])
                    ),
                    None,
                )
            if row is None:
                return None
            db.execute(
                """UPDATE approvals SET state='processing',
                decision=coalesce(decision,'policy'),decided=coalesce(decided,?)
                WHERE id=?""",
                (time.time(), row["id"]),
            )
            return dict(row)

    def work_once(self, limit: int, started: float):
        row = self.take(limit, started)
        if not row:
            return False
        end = min(
            row["expires"],
            row["created"] + 120 if row["decision"] is None else row["expires"],
        )
        state, note = "blocked", "Task or availability changed. Submit a new request."
        try:
            task = self.queue.show(row["task_id"])
            if (
                task["updated_at"] == row["version"]
                and task["description"] == row["description"]
                and task["retry_count"] == row["attempt"]
                and task["status"] == "pending"
            ):
                plan = Proposal(
                    task,
                    row["provider"],
                    row["timeout"],
                    time.monotonic() + end - time.time(),
                )
                result = run_approved(self.queue, plan)
                state, note = result["status"], result["error"]
        except ValueError:
            pass
        finally:
            with self.transaction() as db:
                db.execute(
                    "UPDATE approvals SET state=?,note=? WHERE id=?",
                    (state, note, row["id"]),
                )
        return True
