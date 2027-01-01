import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_lab.cli import main
from agent_lab.models import ProviderQuota
from agent_lab.recommendation import load_config, recommend
from agent_lab.tasks import TaskNotFoundError, TaskQueue


@pytest.fixture
def queue(tmp_path: Path) -> TaskQueue:
    return TaskQueue(tmp_path / "tasks.sqlite3")


def quota(name: str, weekly: float, session: float | None) -> ProviderQuota:
    return ProviderQuota(
        provider_name=name,
        subscription_plan="test",
        session_remaining_percent=session,
        weekly_remaining_percent=weekly,
        session_resets_at=None,
        weekly_resets_at=None,
        checked_at=datetime.now(UTC),
    )


def test_add_list_show_and_fields(queue):
    task = queue.add("first task", priority=2)
    assert len(task["id"]) == 36
    assert task["status"] == "pending"
    assert task["priority"] == 2
    assert task["retry_count"] == 0
    assert task["result"] is task["error"] is None
    assert isinstance(datetime.fromisoformat(task["created_at"]), datetime)
    assert queue.show(task["id"]) == task
    assert queue.list() == [task]
    assert queue.list("running") == []


@pytest.mark.parametrize("description", ["", "   "])
def test_blank_description_rejected(queue, description):
    with pytest.raises(ValueError, match="blank"):
        queue.add(description)


def test_priority_order_and_stable_tie_break(queue):
    low = queue.add("low", 1)
    first_high = queue.add("first high", 9)
    second_high = queue.add("second high", 9)
    task = queue.next("Claude")
    assert task["id"] == first_high["id"]
    assert [row["id"] for row in queue.list("pending")] == [
        second_high["id"],
        low["id"],
    ]


def test_cancel_retry_and_state_guards(queue):
    task = queue.add("retry me")
    cancelled = queue.cancel(task["id"])
    assert cancelled["status"] == "cancelled"
    retried = queue.retry(task["id"])
    assert retried["status"] == "pending"
    assert retried["retry_count"] == 1
    running = queue.next("Codex")
    with pytest.raises(ValueError, match="Cannot retry"):
        queue.retry(running["id"])
    cancelled = queue.cancel(running["id"])
    assert cancelled["status"] == "cancelled"


def test_missing_task(queue):
    with pytest.raises(TaskNotFoundError):
        queue.show("missing")
    with pytest.raises(TaskNotFoundError):
        queue.cancel("missing")


def test_recommendation_uses_task_suitability_and_quota():
    result = recommend(
        "write tests",
        [quota("Claude", 80, 80), quota("Codex", 80, 80)],
        load_config(),
        datetime.now(UTC),
    )
    assert result.classification.task_type.value == "testing"
    assert result.recommended == "Codex"


def test_next_uses_mocked_quota_and_json_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AGENT_LAB_DB_PATH", str(tmp_path / "cli.sqlite3"))
    added = main(["task", "add", "write tests", "--priority", "4", "--json"])
    assert added == 0
    task = json.loads(capsys.readouterr().out)
    with patch(
        "agent_lab.cli.collect_usage",
        return_value=[quota("Claude", 30, 90), quota("Codex", 80, 1)],
    ):
        assert main(["task", "next", "--json"]) == 0
    claimed = json.loads(capsys.readouterr().out)
    assert claimed["id"] == task["id"]
    assert claimed["status"] == "running"
    assert claimed["recommended_provider"] == "Claude"
    assert claimed["assigned_provider"] == "Claude"
    assert main(["task", "show", task["id"], "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == task["id"]


def test_concurrent_next_claims_unique_tasks(queue):
    expected = {queue.add(f"task {number}")["id"] for number in range(8)}
    claimed: list[str] = []
    failures: list[BaseException] = []

    def claim() -> None:
        try:
            task = queue.next("Claude")
            if task:
                claimed.append(task["id"])
        except BaseException as error:  # surfaced in the parent thread
            failures.append(error)

    workers = [threading.Thread(target=claim) for _ in range(8)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert not failures
    assert len(claimed) == len(set(claimed)) == 8
    assert set(claimed) == expected
    assert all(item["status"] == "running" for item in queue.list())
