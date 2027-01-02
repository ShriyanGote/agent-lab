import asyncio
import json
import os
import stat
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from agent_lab.tasks import TaskQueue

ROOT = Path(__file__).resolve().parents[1]
EXPECTED_TOOLS = {
    "get_usage",
    "get_provider_health",
    "recommend_agent",
    "create_task",
    "list_tasks",
    "get_task",
    "cancel_task",
    "retry_task",
    "preview_next_task",
    "execute_task",
    "test_approval",
    "request_execution",
    "request_repository_task",
    "get_repository_review",
    "get_evaluation",
    "get_ai_review",
    "list_repositories",
}


def _fake_t3(directory: Path) -> None:
    accounts = [
        json.loads((ROOT / "tests" / "fixtures" / f"{name}.json").read_text())[
            "accounts"
        ][0]
        for name in ("claude", "codex", "antigravity")
    ]
    accounts[0]["email"] = "private@example.invalid"
    payload = json.dumps({"accounts": accounts})
    executable = directory / "t3"
    executable.write_text(f"#!{sys.executable}\nprint({payload!r})\n")
    executable.chmod(
        executable.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
    )


def test_stdio_client_exercises_all_tools_and_preserves_queue(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    _fake_t3(fake_bin)
    database = tmp_path / "agent-lab.sqlite3"
    existing_task = TaskQueue(database).add("Write tests for queue", priority=20)
    environment = os.environ.copy()
    environment["AGENT_LAB_DB_PATH"] = str(database)
    environment["PATH"] = f"{fake_bin}{os.pathsep}{environment.get('PATH', '')}"
    server = StdioServerParameters(
        command=sys.executable,
        args=["-c", "from agent_lab.cli import main; main(['mcp'])"],
        cwd=ROOT,
        env=environment,
    )

    async def exercise_client() -> None:
        async with stdio_client(server) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as client:
                await client.initialize()
                tools = await client.list_tools()
                assert {tool.name for tool in tools.tools} == EXPECTED_TOOLS

                check = (await client.call_tool("test_approval")).structuredContent
                assert check["error"]["code"] == "approval_unsupported"
                usage = (await client.call_tool("get_usage")).structuredContent
                assert usage["ok"] is True
                assert len(usage["quotas"]) == 3
                assert "private@example.invalid" not in json.dumps(usage)
                assert "session_resets_at" in usage["quotas"][0]

                recommendation = (
                    await client.call_tool(
                        "recommend_agent", {"task_description": "Write unit tests"}
                    )
                ).structuredContent
                assert recommendation["ok"] is True
                report = recommendation["recommendation"]
                assert report["recommended"] in {"Claude", "Codex", "Antigravity"}
                assert report["ranked"][0]["explanation"]
                assert "private@example.invalid" not in json.dumps(recommendation)

                created = (
                    await client.call_tool(
                        "create_task",
                        {"description": "Inspect a pull request", "priority": 7},
                    )
                ).structuredContent
                assert created["ok"] is True
                task_id = created["task"]["id"]
                assert created["task"]["status"] == "pending"

                listed = (
                    await client.call_tool("list_tasks", {"status": "pending"})
                ).structuredContent
                assert listed["ok"] is True
                assert {task["id"] for task in listed["tasks"]} == {
                    existing_task["id"],
                    task_id,
                }
                assert (
                    await client.call_tool("list_tasks", {"status": "running"})
                ).structuredContent["tasks"] == []

                detailed = (
                    await client.call_tool("get_task", {"task_id": task_id})
                ).structuredContent
                assert detailed["task"]["description"] == "Inspect a pull request"

                preview = (
                    await client.call_tool("preview_next_task")
                ).structuredContent
                assert preview["ok"] is True
                assert preview["task"]["id"] == existing_task["id"]
                assert preview["recommendation"]["recommended"] is not None
                unchanged = (
                    await client.call_tool("get_task", {"task_id": existing_task["id"]})
                ).structuredContent
                assert unchanged["task"]["status"] == "pending"

                cancelled = (
                    await client.call_tool("cancel_task", {"task_id": task_id})
                ).structuredContent
                assert cancelled["task"]["status"] == "cancelled"
                retried = (
                    await client.call_tool("retry_task", {"task_id": task_id})
                ).structuredContent
                assert retried["task"]["status"] == "pending"
                assert retried["task"]["retry_count"] == 1

                invalid = (
                    await client.call_tool("create_task", {"description": "   "})
                ).structuredContent
                assert invalid["ok"] is False
                assert invalid["error"]["code"] == "invalid_input"
                missing = (
                    await client.call_tool("get_task", {"task_id": "not-a-uuid"})
                ).structuredContent
                assert missing["ok"] is False
                assert missing["error"]["code"] == "invalid_input"

    asyncio.run(exercise_client())

    persisted = TaskQueue(database).show(existing_task["id"])
    assert persisted["status"] == "pending"
