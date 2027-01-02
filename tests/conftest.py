import pytest


@pytest.fixture(autouse=True)
def default_config(monkeypatch):
    """Keep a developer's own settings out of the tests."""
    monkeypatch.delenv("AGENT_LAB_CONFIG", raising=False)


@pytest.fixture
def edited(tmp_path, monkeypatch):
    """A repository with one approved and completed edit: value 1 becomes 2."""
    import json
    import sys
    from types import SimpleNamespace

    from agent_lab import execution
    from agent_lab.approvals import Inbox
    from agent_lab.models import ProviderQuota
    from agent_lab.providers import Verification, now
    from agent_lab.repositories import Registry, git
    from agent_lab.tasks import TaskQueue

    monkeypatch.setenv("AGENT_LAB_DB_PATH", str(tmp_path / "queue"))
    quota = ProviderQuota(
        provider_name="Codex",
        subscription_plan="Plus",
        session_remaining_percent=100,
        weekly_remaining_percent=95,
        checked_at=now(),
        session_resets_at=None,
        weekly_resets_at=now().replace(year=now().year + 1, day=1),
    )
    verified = Verification("Codex", None, quota)
    monkeypatch.setattr(execution, "verify_providers", lambda _: [verified])
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src/mod.py").write_text("value = 1\n")
    (root / "src/other.py").write_text("other = 1\n")
    (root / "tests/test_mod.py").write_text(
        "from mod import value\n\n\ndef test_value():\n    assert value == 2\n"
    )

    def commit():
        git(root, "add", ".")
        identity = ("-c", "user.name=Fixture", "-c", "user.email=f@test.invalid")
        git(root, *identity, "commit", "-m", "test")

    git(root, "init")
    commit()
    queue = TaskQueue()
    registry, inbox = Registry(queue), Inbox(queue)
    registry.add("demo", root, ["src", "tests"], writable=["src/mod.py"])

    def edit(new="value = 2"):
        task = queue.add("Change the value")
        scope = registry.split_selection("demo", ["src", "tests"], ["src/mod.py"])
        request = inbox.submit(execution.propose(queue, task["id"]), scope)
        edits = [{"path": "src/mod.py", "old": "value = 1", "new": new}]
        answer = json.dumps({"summary": "Done", "edits": edits})
        command = [sys.executable, "-c", f"print({answer!r})"]
        monkeypatch.setattr(execution, "command", lambda _: command)
        inbox.decide(request["id"], True)
        assert inbox.work_once(0, 0)
        assert queue.show(task["id"])["status"] == "completed"
        return request["id"]

    return SimpleNamespace(
        root=root,
        queue=queue,
        inbox=inbox,
        registry=registry,
        commit=commit,
        edit=edit,
        rid=edit(),
    )
