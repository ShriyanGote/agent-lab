import asyncio
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace

import pytest

from agent_lab import execution as ex
from agent_lab import providers as p
from agent_lab.mcp_server import execute_task
from agent_lab.models import ProviderQuota
from agent_lab.tasks import TaskQueue


def quota(name="Codex"):
    return ProviderQuota(
        provider_name=name,
        subscription_plan="Pro",
        checked_at=p.now(),
        weekly_resets_at=p.now() + timedelta(days=1),
        session_resets_at=None,
        weekly_remaining_percent=90,
        session_remaining_percent=100,
    )


def verified(name="Codex"):
    return p.Verification(name, None, quota(name))


@pytest.fixture
def ready(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_LAB_DB_PATH", str(tmp_path / "queue"))
    monkeypatch.setattr(ex, "verify_providers", lambda _: [verified()])
    monkeypatch.setattr(
        ex,
        "command",
        lambda _: [sys.executable, "-c", "import sys; print(sys.stdin.read())"],
    )
    q = TaskQueue()
    return q, q.add("Discuss caching $(false)")["id"]


def test_claim_race(ready):
    q, tid = ready
    plan = ex.propose(q, tid)

    def launch(_):
        try:
            return ex.run_approved(q, plan)["status"]
        except ValueError:
            return "blocked"

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(launch, range(2))) == ["blocked", "completed"]
    assert "$(false)" in q.show(tid)["result"]


def test_retry_invalidates_approval(ready):
    q, tid = ready
    plan = ex.propose(q, tid)
    q.cancel(tid)
    q.retry(tid)
    with pytest.raises(ValueError):
        ex.run_approved(q, plan)


def test_recheck(ready, monkeypatch):
    q, tid = ready
    plan = ex.propose(q, tid)
    for results in ([], [verified("Claude")]):
        monkeypatch.setattr(ex, "verify_providers", lambda _, r=results: r)
        with pytest.raises(ValueError):
            ex.run_approved(q, plan)
    assert q.show(tid)["status"] == "pending"


def test_cancel_guards(ready):
    q, tid = ready
    q.start_run(q.show(tid), "Claude")
    q.cancel(tid)
    with pytest.raises(ValueError):
        q.retry(tid)
    assert q.finish_run(tid, "late", None)["status"] == "cancelled"
    assert q.retry(tid)["status"] == "pending"


def test_failure_limit(ready, monkeypatch):
    q, tid = ready
    monkeypatch.setattr(ex, "command", lambda _: ["/no/such/agent"])
    for attempt in range(3):
        if attempt:
            q.retry(tid)
        assert ex.run_approved(q, ex.propose(q, tid))["status"] == "failed"
    with pytest.raises(ValueError, match="limit"):
        q.retry(tid)


def test_timeout(ready, monkeypatch):
    q, tid = ready
    monkeypatch.setattr(
        ex, "command", lambda _: [sys.executable, "-c", "import time;time.sleep(10)"]
    )
    assert "timed out" in ex.run_approved(q, ex.propose(q, tid, 1))["error"]


@pytest.mark.parametrize("answer", ["accept", "decline", "unsupported"])
def test_elicit(ready, answer):
    q, tid = ready

    async def elicit(message, schema):
        assert tid in message and "Codex" in message
        if answer == "unsupported":
            raise RuntimeError
        return SimpleNamespace(action=answer, data=schema(approve=True))

    params = SimpleNamespace(capabilities=SimpleNamespace(elicitation={}))
    ctx = SimpleNamespace(elicit=elicit, session=SimpleNamespace(client_params=params))
    response = asyncio.run(execute_task(tid, ctx))
    assert response["ok"] == (answer == "accept")
    assert q.show(tid)["status"] == ("completed" if answer == "accept" else "pending")


@pytest.mark.parametrize(
    "change",
    [
        {"session_remaining_percent": None},
        {"weekly_remaining_percent": 0},
        {"checked_at": None},
        {"checked_at": p.now() - timedelta(hours=19)},
        {"checked_at": p.now() + timedelta(minutes=5)},
        {"session_resets_at": p.now() - timedelta(minutes=1)},
    ],
)
def test_unknown_and_expired(change):
    assert p.rejection(quota().model_copy(update=change))


def test_refresh(monkeypatch):
    monkeypatch.setattr(p, "supported", lambda _: True)
    email = "test@example.invalid"

    def report(age):
        return {
            "accounts": [
                {
                    "driver": "claude",
                    "email": email,
                    "limits": {
                        "checkedAt": (p.now() - timedelta(minutes=age)).isoformat(),
                        "windows": [
                            {"kind": "session", "remainingPercent": 100},
                            {
                                "kind": "weekly",
                                "remainingPercent": 40,
                                "resetsAt": (p.now() + timedelta(days=1)).isoformat(),
                            },
                        ],
                    },
                }
            ]
        }

    auth = {"loggedIn": True, "email": email, "authMethod": "claude.ai"}
    monkeypatch.setattr(p.time, "sleep", lambda _: None)
    monkeypatch.setattr(p, "codex_quota", lambda: (_ for _ in ()).throw(TimeoutError()))
    for age, expected in [(60, 0), (1, 1)]:
        replies = iter([auth, report(65), report(age)])
        monkeypatch.setattr(
            p, "read_json", lambda _, responses=replies: next(responses)
        )
        assert sum(r.verified for r in p.verify_providers()) == expected


def test_live_protocol(tmp_path, monkeypatch):
    binary = tmp_path / "codex"
    binary.write_text(
        f"#!{sys.executable}\n"
        + """
import sys,json,time,os
assert "OPENAI_API_KEY" not in os.environ
def window(minutes):
    return dict(usedPercent=20,windowDurationMins=minutes,resetsAt=int(time.time())+99)
answers={"initialize":{},"account/read":{"account":{"type":"chatgpt","planType":"plus"}},
    "account/rateLimits/read":{"rateLimits":{"primary":window(300),"secondary":window(10080)}}}
for line in sys.stdin:
    req=json.loads(line)
    if "id" in req:
        print(json.dumps({"id":req["id"],"result":answers[req["method"]]}),flush=True)
"""
    )
    binary.chmod(0o700)
    monkeypatch.setenv("OPENAI_API_KEY", "fake")
    monkeypatch.setenv("PATH", str(tmp_path) + ":" + os.environ["PATH"])
    assert p.codex_quota().weekly_remaining_percent == 80


def test_stdio_approval_flow(tmp_path):
    from mcp import ClientSession, StdioServerParameters, types
    from mcp.client.stdio import stdio_client

    db = tmp_path / "tasks.db"
    task = TaskQueue(db).add("Explain virtual memory")

    def fake(name, body):
        path = tmp_path / name
        path.write_text(f"#!{sys.executable}\nimport sys,json,time\n" + body)
        path.chmod(0o700)

    fake(
        "claude",
        """
if "--help" in sys.argv:
    print("--restricted --strict-mcp-config --tools")
elif "auth" in sys.argv:
    print(json.dumps(dict(loggedIn=True,authMethod="claude.ai",email="test")))
else:
    assert "--restricted" in sys.argv and "Explain virtual memory" in sys.stdin.read()
    print("Test answer")
""",
    )
    fake(
        "t3",
        """
windows=[dict(kind="session",remainingPercent=100),
         dict(kind="weekly",remainingPercent=90,resetsAt=time.time()+3600)]
account=dict(driver="claude",email="test",limits=dict(checkedAt=time.time(),windows=windows))
print(json.dumps(dict(accounts=[account])))
""",
    )
    server = StdioServerParameters(
        command=sys.executable,
        args=["-c", "from agent_lab.mcp_server import run_stdio;run_stdio()"],
        env={**os.environ, "PATH": str(tmp_path), "AGENT_LAB_DB_PATH": str(db)},
    )

    async def approve(ctx, params):
        assert task["id"] in params.message
        return types.ElicitResult(action="accept", content={"approve": True})

    async def exercise():
        async with stdio_client(server) as (read, write):
            async with ClientSession(
                read, write, elicitation_callback=approve
            ) as client:
                await client.initialize()
                response = await client.call_tool(
                    "execute_task", {"task_id": task["id"]}
                )
                assert response.structuredContent["ok"], response

    asyncio.run(exercise())
    assert TaskQueue(db).show(task["id"])["result"] == "Test answer"


@pytest.mark.parametrize(
    "answer,code",
    [
        ("timeout", "approval_timeout"),
        ("decline", "approval_declined"),
        ("cancel", "approval_cancelled"),
        ("denied", "approval_declined"),
        ("malformed", "approval_invalid"),
        ("error", "approval_error"),
        ("rpc", "approval_rpc_error"),
        ("missing", "approval_unsupported"),
        ("accept", None),
    ],
)
def test_probe_only(answer, code):
    from mcp.shared.exceptions import McpError
    from mcp.types import ErrorData

    from agent_lab.mcp_server import test_approval

    async def elicit(message, schema):
        assert "test only" in message
        if answer == "timeout":
            raise TimeoutError
        if answer == "error":
            raise RuntimeError("private")
        if answer in ("rpc", "missing"):
            raise McpError(
                ErrorData(
                    code=-32601 if answer == "missing" else -32602, message="private"
                )
            )
        if answer == "malformed":
            return SimpleNamespace(action="accept", data=None)
        return SimpleNamespace(
            action="accept" if answer == "denied" else answer,
            data=schema(approve=answer == "accept"),
        )

    params = SimpleNamespace(capabilities=SimpleNamespace(elicitation={}))
    ctx = SimpleNamespace(elicit=elicit, session=SimpleNamespace(client_params=params))
    result = asyncio.run(test_approval(ctx))
    assert "private" not in str(result)
    assert result["ok"] == (code is None)
    if code:
        assert result["error"]["code"] == code
