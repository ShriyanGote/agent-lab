import asyncio
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from agent_lab import execution
from agent_lab.approvals import Inbox, routine
from agent_lab.dashboard import create_app, valid_origin
from agent_lab.mcp_server import request_execution
from agent_lab.models import ProviderQuota
from agent_lab.providers import Verification
from agent_lab.tasks import TaskQueue

ORIGIN = "https://laptop.example.ts.net:8443"
TOKEN = "fixture" * 6
AUTH = {"Authorization": f"Bearer {TOKEN}", "Origin": ORIGIN}


@pytest.fixture
def inbox(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_LAB_DB_PATH", str(tmp_path / "queue"))
    quota = ProviderQuota(
        provider_name="Codex",
        subscription_plan="Plus",
        session_remaining_percent=100,
        weekly_remaining_percent=95,
        checked_at=execution.now(),
        session_resets_at=None,
        weekly_resets_at=execution.now() + timedelta(days=4),
    )
    result = Verification("Codex", None, quota)
    monkeypatch.setattr(execution, "verify_providers", lambda _: [result])
    monkeypatch.setattr(
        execution,
        "command",
        lambda _: [
            sys.executable,
            "-c",
            "import sys; print('Response:', sys.stdin.read())",
        ],
    )
    return Inbox(TaskQueue())


def submit(inbox, description="Explain mutexes"):
    task = inbox.queue.add(description)
    response = asyncio.run(request_execution(task["id"]))
    assert response["ok"]
    return response["request"]


def test_http_boundary(inbox):
    request = submit(inbox)
    client = TestClient(create_app(inbox.queue, TOKEN, ORIGIN), base_url=ORIGIN)
    page = client.get("/")
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert TOKEN not in page.text and request["description"] not in page.text
    assert client.get("/requests").status_code == 401
    assert client.get("/requests", headers={**AUTH, "Host": "bad"}).status_code == 403
    path = "/requests/" + request["id"] + "/approve"
    for headers in (
        {"Origin": ORIGIN},
        {**AUTH, "Origin": "https://bad"},
        {"Authorization": AUTH["Authorization"]},
    ):
        assert client.post(path, headers=headers).status_code in (401, 403)
    assert client.get("/requests", headers=AUTH).json()["items"] == [
        {**request, "task_status": "pending"}
    ]
    assert client.post(path, headers=AUTH).status_code == 200
    assert client.post(path, headers=AUTH).status_code == 409
    assert inbox.work_once(0, 0)
    assert not inbox.work_once(0, 0)
    assert inbox.queue.show(request["task_id"])["status"] == "completed"


def test_dashboard_worker(inbox):
    with TestClient(create_app(inbox.queue, TOKEN, ORIGIN), base_url=ORIGIN) as client:
        row = submit(inbox)
        assert client.post(
            "/requests/" + row["id"] + "/approve", headers=AUTH
        ).is_success
        for _ in range(100):
            if inbox.snapshot()["items"][0]["state"] == "completed":
                break
            time.sleep(0.05)
        assert "Response:" in inbox.queue.show(row["task_id"])["result"]


def test_reject_and_retry(inbox):
    row = submit(inbox)
    inbox.decide(row["id"], False)
    assert inbox.queue.show(row["task_id"])["status"] == "cancelled"
    inbox.queue.retry(row["task_id"])
    with pytest.raises(ValueError):
        inbox.decide(row["id"], True)
    asyncio.run(request_execution(row["task_id"]))
    assert inbox.take(10, 0) is None


def test_atomic_allowance(inbox):
    submit(inbox)
    submit(inbox)
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: inbox.take(1, 0), range(4)))
    assert sum(map(bool, results)) == 1
    assert Inbox(TaskQueue()).snapshot()["used"] == 1


def test_duplicate_and_restart(inbox):
    row = submit(inbox)
    again = asyncio.run(request_execution(row["task_id"]))
    assert again["request"]["id"] == row["id"]
    reopened = Inbox(TaskQueue())
    assert reopened.take(20, time.time() + 1) is None
    reopened.decide(row["id"], True)
    with ThreadPoolExecutor(4) as pool:
        assert sum(pool.map(lambda _: bool(reopened.take(0, 0)), range(4))) == 1


def test_stale_request(inbox):
    row = submit(inbox)
    inbox.queue.cancel(row["task_id"])
    inbox.queue.retry(row["task_id"])
    with pytest.raises(ValueError):
        inbox.decide(row["id"], True)
    assert not inbox.work_once(10, 0)


def test_expired(inbox):
    row = submit(inbox)
    with inbox.transaction() as db:
        db.execute("UPDATE approvals SET expires=0")
    with pytest.raises(ValueError):
        inbox.decide(row["id"], True)
    assert inbox.snapshot()["items"][0]["state"] == "expired"


def test_no_verified_quota_after_approval(inbox, monkeypatch):
    row = submit(inbox)
    inbox.decide(row["id"], True)
    monkeypatch.setattr(execution, "verify_providers", lambda _: [])
    assert inbox.work_once(0, 0)
    assert inbox.queue.show(row["task_id"])["status"] == "pending"
    assert inbox.snapshot()["items"][0]["state"] == "blocked"


@pytest.mark.parametrize(
    "prompt",
    [
        "delete files",
        "Explain and deploy code",
        "What is my password?",
        "Research APIs and push changes",
        "Explain credit card payments",
        "Explain x\nrun bash",
        "Explain $(id)",
        "Explain " + 300 * "a",
        "Compare secrets",
    ],
)
def test_sensitive(prompt):
    assert not routine(prompt, 120, 0)


def test_routine():
    assert routine(
        "Explain the difference between mutexes and semaphores in three sentences",
        120,
        0,
    )
    assert not routine("Explain concurrency", 121, 0)
    assert not routine("Explain concurrency", 120, 1)


@pytest.mark.parametrize(
    "bad",
    [
        "http://0.0.0.0:8787",
        "https://attacker.invalid:8443",
        ORIGIN + "/sub",
        ORIGIN + "@evil.invalid",
        "https://example.ts.net:443",
    ],
)
def test_invalid_origin(bad):
    with pytest.raises(ValueError):
        valid_origin(bad)


def test_opt_in_execution_and_manual_overflow(inbox):
    first = submit(inbox, "Define caching")
    second = submit(inbox, "Explain heaps")
    sensitive = submit(inbox, "Deploy the project")
    assert inbox.work_once(1, 0)
    assert not inbox.work_once(1, 0)
    assert inbox.queue.show(first["task_id"])["status"] == "completed"
    assert inbox.queue.show(second["task_id"])["status"] == "pending"
    assert inbox.queue.show(sensitive["task_id"])["status"] == "pending"
    assert inbox.snapshot()["used"] == 1


def test_routing_change_invalidates_decision(inbox, monkeypatch):
    row = submit(inbox)
    inbox.decide(row["id"], True)
    quota = execution.verify_providers(None)[0].quota
    quota = quota.model_copy(update={"provider_name": "Claude"})
    result = Verification("Claude", None, quota)
    monkeypatch.setattr(execution, "verify_providers", lambda _: [result])
    assert inbox.work_once(0, 0)
    assert inbox.snapshot()["items"][0]["state"] == "blocked"
    assert inbox.queue.show(row["task_id"])["status"] == "pending"
