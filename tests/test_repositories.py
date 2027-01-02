import asyncio
import json
import sys

import pytest

from agent_lab import execution, worktree
from agent_lab.approvals import Inbox
from agent_lab.mcp_server import (
    get_repository_review,
    list_repositories,
    request_repository_task,
)
from agent_lab.repositories import Registry, branch, git
from agent_lab.tasks import TaskQueue


@pytest.fixture
def project(tmp_path, monkeypatch):
    from datetime import timedelta

    from agent_lab.models import ProviderQuota
    from agent_lab.providers import Verification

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
    root = tmp_path / "test repo"
    root.mkdir()
    git(root, "init")
    (root / "src").mkdir()
    (root / "src/mod.py").write_text("value = 1\n")
    (root / "src/link.py").symlink_to("../other.py")
    (root / "src/mirror").symlink_to("../")
    (root / "other.py").write_text("personal = 22\n")
    git(root, "add", ".")
    commit(root)
    (root / "src/mod.py").write_text("staged = 2\n")
    git(root, "add", "src/mod.py")
    (root / "src/mod.py").write_text("unstaged = 3\n")
    q = TaskQueue()
    Registry(q).add("demo", root, ["src"], True)
    inbox = Inbox(q)
    return root, inbox, q.add("Explain constants")["id"]


def commit(root):
    git(
        root,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=f@test.invalid",
        "commit",
        "-m",
        "test",
    )


def ask(project, paths=None, mode="edit"):
    return asyncio.run(
        request_repository_task(project[2], "demo", paths or ["src/mod.py"], mode)
    )


def answer(monkeypatch, edits=None):
    doc = {
        "summary": "Done",
        "edits": edits
        or [
            {"path": "src/mod.py", "old": "value = 1", "new": "value = 2"},
            {"path": "src/new.py", "old": "", "new": "flag = True\n"},
        ],
    }
    command = [
        sys.executable,
        "-c",
        "import sys;s=sys.stdin.read();assert 'value = 1' in s and 'staged' not in s "
        "and 'personal' not in s;print(" + repr(json.dumps(doc)) + ")",
    ]
    monkeypatch.setattr(execution, "command", lambda _: command)


def test_isolated_edit_and_branch(project, monkeypatch):
    root, inbox, tid = project
    before = git(root, "status", "--porcelain")
    answer(monkeypatch)
    req = ask(project, ["src/mod.py", "src/new.py"])["request"]
    rid = req["id"]
    assert not inbox.work_once(20, 0)
    assert req["scope"]["new"] == ["src/new.py"]
    assert ask(project, mode="read")["ok"] is False
    inbox.decide(rid, True)
    assert inbox.work_once(20, 0)
    assert not inbox.work_once(20, 0)
    assert inbox.queue.show(tid)["status"] == "completed"
    review = get_repository_review(rid)["review"]
    assert review["files"] == ["src/mod.py", "src/new.py"]
    assert "+value = 2" in review["patch"]
    assert "not run" in review["tests"]
    with pytest.raises(ValueError, match="declined"):
        branch(inbox.queue, rid, lambda *_: False)
    assert not git(root, "branch", "--list", "agent-lab/*")
    ref = branch(inbox.queue, rid, lambda *_: True)
    assert git(root, "show", ref + ":src/mod.py") == b"value = 2\n"
    assert git(root, "show", ref + ":src/new.py") == b"flag = True\n"
    assert git(root, "status", "--porcelain") == before
    assert git(root, "show", ":src/mod.py") == b"staged = 2\n"
    assert (root / "src/mod.py").read_text() == "unstaged = 3\n"
    assert not (root / "src/new.py").exists()
    assert len(git(root, "worktree", "list").splitlines()) == 1
    with pytest.raises(ValueError):
        branch(inbox.queue, rid, lambda *_: True)


@pytest.mark.parametrize(
    "path",
    [
        "/etc/passwd",
        "src/../other.py",
        "other.py",
        "src/secret.txt",
        "src/link.py",
        "src/.env",
        "src/.git/x.py",
        "src/a;rm.py",
        "src/xx.exe",
    ],
)
def test_scope(project, path):
    assert not ask(project, [path])["ok"]


def test_read_only(project, monkeypatch):
    root, inbox, tid = project
    reg = Registry(inbox.queue)
    reg.remove("demo")
    reg.add("demo", root, ["src/mod.py"])
    assert not ask(project)["ok"]
    assert "root" not in list_repositories()["repositories"][0]
    req = ask(project, mode="read")["request"]
    assert not inbox.work_once(20, 0)
    inbox.decide(req["id"], True)
    monkeypatch.setattr(
        execution,
        "command",
        lambda _: [sys.executable, "-c", "import sys; print(sys.stdin.read())"],
    )
    inbox.work_once(0, 0)
    result = inbox.queue.show(tid)["result"]
    assert "value = 1" in result
    assert "unstaged" not in result and "personal" not in result
    assert not get_repository_review(req["id"])["ok"]


@pytest.mark.parametrize("change", ["commit", "remove", "reregister"])
def test_binding(project, change):
    root, inbox, tid = project
    req = ask(project)["request"]
    inbox.decide(req["id"], True)
    reg = Registry(inbox.queue)
    if change == "commit":
        commit(root)
    else:
        reg.remove("demo")
        if change == "reregister":
            reg.add("demo", root, ["src"], True)
    inbox.work_once(0, 0)
    assert inbox.queue.show(tid)["status"] == "pending"
    assert inbox.snapshot()["items"][0]["state"] == "blocked"


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        ("other.py", "personal", "p"),
        ("src/mod.py", "unknown", "a"),
        ("src/mod.py", "1", "("),
        ("src/mod.py", "1", "1"),
        ("src/mirror/new.py", "", "x=1\n"),
    ],
)
def test_bad_edits(project, monkeypatch, path, old, new):
    root, inbox, tid = project
    answer(monkeypatch, [{"path": path, "old": old, "new": new}])
    req = ask(project, ["src/mod.py", "src/mirror/new.py"])["request"]
    inbox.decide(req["id"], True)
    inbox.work_once(0, 0)
    assert inbox.queue.show(tid)["status"] == "failed"
    assert not get_repository_review(req["id"])["ok"]
    assert not (root / "new.py").exists()


def test_failed_tests_block_branch(project, monkeypatch):
    root, inbox, tid = project
    reg = Registry(inbox.queue)
    reg.remove("demo")
    image = "sha256:" + "a" * 64
    reg.add("demo", root, ["src"], True, image)
    answer(monkeypatch)

    def tests(work, selected, deadline, cancelled):
        assert selected == image and work != root
        assert (work / "src/new.py").is_file()
        return False

    monkeypatch.setattr(worktree, "run_tests", tests)
    req = ask(project, ["src/mod.py", "src/new.py"])["request"]
    inbox.decide(req["id"], True)
    inbox.work_once(0, 0)
    assert inbox.queue.show(tid)["status"] == "failed"
    assert "failed" in inbox.review(req["id"])["tests"]
    with pytest.raises(ValueError):
        branch(inbox.queue, req["id"], lambda *_: True)


def test_container_policy(tmp_path, monkeypatch):
    import time

    (tmp_path / "docker").write_text("""#!/bin/sh
echo "$@" > "$LOG"
for arg in "$@"; do
case "$arg" in
type=bind,*) dir=${arg#*src=}; dir=${dir%%,*};
    test ! -e "$dir/.git" && test -f "$dir/module.py" || exit 1 ;;
esac
done
""")
    (tmp_path / "docker").chmod(0o700)
    work = tmp_path / "work"
    work.mkdir()
    (work / ".git").touch()
    (work / "module.py").touch()
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("LOG", str(tmp_path / "log"))
    assert worktree.run_tests(
        work, "sha256:" + "a" * 64, time.monotonic() + 10, lambda: False
    )
    args = (tmp_path / "log").read_text()
    for arg in (
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--pull=never",
        "dst=/project,readonly",
        "--user=65534:65534",
    ):
        assert arg in args
