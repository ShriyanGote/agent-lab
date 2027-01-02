"""Separate read and write scopes, from registration to branch creation."""

import asyncio
import json
import os
import sqlite3
import sys
import time
from datetime import timedelta
from uuid import uuid4

import pytest

from agent_lab import cli, execution, repositories, worktree
from agent_lab.approvals import Inbox
from agent_lab.mcp_server import list_repositories, request_repository_task
from agent_lab.models import ProviderQuota
from agent_lab.providers import Verification
from agent_lab.repositories import Registry, branch, git, writable_files
from agent_lab.tasks import TaskQueue

READ = ["README.md", "src/", "tests/"]


def commit(root):
    git(root, "add", ".")
    identity = ("-c", "user.name=Fixture", "-c", "user.email=f@test.invalid")
    git(root, *identity, "commit", "-m", "test")


@pytest.fixture
def root(tmp_path, monkeypatch):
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
    root = tmp_path / "project"
    for name, text in {
        "README.md": "# Demo\n",
        "src/mod.py": "value = 1\n",
        "src/pkg/deep.py": "deep = 1\n",
        "src/secret.txt": "HIDDEN\n",
        "src/.env": "HIDDEN\n",
        "src/image.bin": "HIDDEN\n",
        "tests/test_mod.py": "def test_ok(): pass\n",
        "private.py": "PERSONAL = 1\n",
    }.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    (root / "src/link.py").symlink_to("../private.py")
    (root / "src/mirror").symlink_to("../")
    git(root, "init")
    commit(root)
    return root


@pytest.fixture
def project(root):
    queue = TaskQueue()
    Registry(queue).add("demo", root, READ, writable=["README.md", "src/pkg"])
    return root, Inbox(queue), queue.add("Document the module")["id"]


def ask(project, read=READ, write=(), **extra):
    return asyncio.run(
        request_repository_task(
            project[2],
            "demo",
            read_paths=list(read),
            write_paths=list(write),
            **extra,
        )
    )


def run(project, monkeypatch, request, edits):
    answer = json.dumps({"summary": "Done", "edits": edits})
    command = [
        sys.executable,
        "-c",
        "import sys; s = sys.stdin.read(); assert 'value = 1' in s\n"
        "assert 'PERSONAL' not in s and 'HIDDEN' not in s\n"
        f"print({answer!r})",
    ]
    monkeypatch.setattr(execution, "command", lambda _: command)
    _, inbox, tid = project
    inbox.decide(request["id"], True)
    assert inbox.work_once(0, 0)
    return inbox.queue.show(tid)


def edit(path, old, new):
    return {"path": path, "old": old, "new": new}


def test_read_everything_write_one_file(project, monkeypatch):
    root, inbox, _ = project
    request = ask(project, write=["README.md"])["request"]
    scope = request["scope"]
    assert scope["mode"] == "edit"
    assert scope["read_paths"] == ["README.md", "src", "tests"]
    assert scope["write_paths"] == ["README.md"]
    assert scope["paths"] == [
        "README.md",
        "src/mod.py",
        "src/pkg/deep.py",
        "tests/test_mod.py",
    ]
    assert scope["skipped"] == 5
    # Neither a daily allowance nor time passing replaces human approval.
    assert not inbox.work_once(20, 0)

    task = run(project, monkeypatch, request, [edit("README.md", "Demo", "Docs")])
    assert task["status"] == "completed"
    assert inbox.review(request["id"])["files"] == ["README.md"]
    ref = branch(inbox.queue, request["id"], lambda *_: True)
    assert git(root, "show", ref + ":README.md") == b"# Docs\n"
    assert git(root, "diff", "--name-only", "HEAD", ref) == b"README.md\n"
    assert (root / "README.md").read_text() == "# Demo\n"


@pytest.mark.parametrize(
    "bad",
    [
        edit("src/mod.py", "1", "2"),
        edit("src/../README.md", "Demo", "x"),
        edit("./README.md", "Demo", "x"),
        edit("/etc/hosts.txt", "a", "b"),
        edit("private.py", "1", "2"),
        edit("src/mirror/README.md", "Demo", "x"),
        edit("src/link.py", "1", "2"),
        edit("src/added.py", "", "x = 1\n"),
        edit("readme.md", "Demo", "x"),
    ],
)
def test_one_unauthorized_edit_rejects_everything(project, monkeypatch, bad):
    root, inbox, _ = project
    request = ask(project, write=["README.md"])["request"]
    edits = [edit("README.md", "Demo", "Docs"), bad]
    assert run(project, monkeypatch, request, edits)["status"] == "failed"
    with pytest.raises(ValueError, match="No review"):
        inbox.review(request["id"])
    with pytest.raises(ValueError):
        branch(inbox.queue, request["id"], lambda *_: True)
    assert git(root, "status", "--porcelain") == b""


@pytest.mark.parametrize(
    ("read", "write", "message"),
    [
        (READ, ["src/mod.py"], "not authorized"),
        (READ, ["private.py"], "not authorized"),
        (["README.md"], ["src/pkg/deep.py"], "must also be in read_paths"),
        (READ, ["src/pkg"], "individual text files"),
        (READ, ["src/pkg/"], "individual text files"),
        (READ, ["src/pkg/../mod.py"], "individual text files"),
        (READ, ["/README.md"], "individual text files"),
        (READ, ["src/pkg/secret.txt"], "individual text files"),
        (READ, ["README.md", "README.md"], "duplicated"),
        (["private.py"], [], "not allowed"),
        (["src2"], [], "not allowed"),
        (["../project/README.md"], [], "relative paths"),
        (["."], [], "relative paths"),
        ([""], [], "relative paths"),
        (["src//"], [], "relative paths"),
        (["src/link.py"], [], "regular text files"),
        (["src/mirror"], [], "regular text files"),
        (["src/image.bin"], [], "regular text files"),
        (["src/mirror/README.md"], [], "must be tracked"),
        (["src/nothing"], [], "must be tracked"),
        ([], [], "Specify files or read_paths"),
        (["README.md"] * 13, [], "1 to 12"),
        (READ, ["README.md"] * 13, "1 to 12"),
    ],
)
def test_rejected_requests(project, read, write, message):
    response = ask(project, read, write)
    assert response["error"]["code"] == "repository_blocked"
    assert message in response["error"]["message"]
    assert project[1].snapshot()["items"] == []
    assert project[1].queue.show(project[2])["status"] == "pending"


def test_new_file_in_write_scope(project, monkeypatch):
    root, inbox, _ = project
    request = ask(project, write=["src/pkg/new.py"])["request"]
    assert request["scope"]["new"] == ["src/pkg/new.py"]
    edits = [edit("src/pkg/new.py", "", "flag = True\n")]
    assert run(project, monkeypatch, request, edits)["status"] == "completed"
    ref = branch(inbox.queue, request["id"], lambda *_: True)
    assert git(root, "show", ref + ":src/pkg/new.py") == b"flag = True\n"


def test_new_file_behind_symlink(root):
    queue = TaskQueue()
    registry = Registry(queue)
    registry.add("demo", root, ["src"], editable=True)
    for path in ("src/mirror/new.py", "src/mod.py/new.py"):
        with pytest.raises(ValueError, match="symlink"):
            registry.split_selection("demo", ["src"], [path])


def test_symlink_in_worktree_is_refused(tmp_path):
    work = (tmp_path / "work").resolve()
    work.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("keep")
    (work / "a.md").symlink_to(outside)
    scope = {"mode": "edit", "paths": ["a.md"], "write_paths": ["a.md"], "new": []}
    response = json.dumps({"edits": [edit("a.md", "keep", "lost")]})
    with pytest.raises(ValueError, match="Symlink"):
        worktree.apply_edits(work, scope, response, time.monotonic() + 10)
    assert outside.read_text() == "keep"


def test_read_only_split_request(project, monkeypatch):
    request = ask(project)["request"]
    assert request["scope"]["mode"] == "read"
    assert request["scope"]["write_paths"] == []
    assert request["scope"]["image"] is None
    edits = [edit("README.md", "Demo", "Docs")]
    assert run(project, monkeypatch, request, edits)["status"] == "completed"
    with pytest.raises(ValueError, match="No review"):
        project[1].review(request["id"])


def test_prompt_marks_writable_files(project):
    root, inbox, _ = project
    registry = Registry(inbox.queue)
    scope = registry.split_selection("demo", READ, ["README.md"])
    text = worktree.prompt(root, scope, "Task", time.monotonic() + 10)
    payload = json.loads(text.split("\n")[-1])
    assert payload["writable"] == ["README.md"]
    assert set(payload["files"]) == set(scope["paths"])
    assert "read-only context" in text


def test_read_limits(project, monkeypatch):
    monkeypatch.setattr(repositories, "MAX_READ_FILES", 3)
    assert "Select fewer" in ask(project)["error"]["message"]
    monkeypatch.setattr(repositories, "MAX_READ_FILES", 100)
    monkeypatch.setattr(repositories, "MAX_READ_BYTES", 20)
    assert "Select fewer" in ask(project)["error"]["message"]


def test_conflicting_arguments(project):
    for extra in ({"files": ["README.md"]}, {"mode": "edit"}):
        assert not ask(project, **extra)["ok"]
    assert not ask(project, write=["README.md"], mode="read")["ok"]
    assert not asyncio.run(request_repository_task(project[2], "demo"))["ok"]


def decided(project):
    request = ask(project, write=["README.md"])["request"]
    project[1].decide(request["id"], True)
    return request


@pytest.mark.parametrize("change", ["commit", "write", "read", "scope"])
def test_approval_is_bound_to_permissions(project, change):
    root, inbox, tid = project
    request = decided(project)
    with sqlite3.connect(os.environ["AGENT_LAB_DB_PATH"]) as db:
        if change == "commit":
            (root / "README.md").write_text("# Changed\n")
            commit(root)
        elif change == "write":
            db.execute("UPDATE repositories SET writable='[\"src/pkg\"]'")
        elif change == "read":
            db.execute("UPDATE repositories SET allowed='[\"README.md\"]'")
        else:
            scope = request["scope"] | {"write_paths": ["src/mod.py"]}
            db.execute("UPDATE approvals SET scope=?", (json.dumps(scope),))
    assert inbox.work_once(0, 0)
    assert inbox.snapshot()["items"][0]["state"] == "blocked"
    assert inbox.queue.show(tid)["status"] == "pending"


def test_branch_rechecks_write_scope(project, monkeypatch):
    root, inbox, _ = project
    request = ask(project, write=["README.md"])["request"]
    run(project, monkeypatch, request, [edit("README.md", "Demo", "Docs")])
    review = inbox.review(request["id"])
    patch = review["patch"].replace("README.md", "src/mod.py")
    patch = patch.replace("# Demo", "value = 1").replace("# Docs", "value = 2")
    forged = review | {"patch": patch, "files": ["src/mod.py"]}
    with sqlite3.connect(os.environ["AGENT_LAB_DB_PATH"]) as db:
        db.execute("UPDATE reviews SET data=?", (json.dumps(forged),))
    with pytest.raises(ValueError, match="scope mismatch"):
        branch(inbox.queue, request["id"], lambda *_: True)
    assert not git(root, "branch", "--list", "agent-lab/*")


def test_registration_keeps_writes_within_reads(root):
    registry = Registry(TaskQueue())
    for writable in (["private.py"], ["src2"], ["../README.md"]):
        with pytest.raises(ValueError):
            registry.add("demo", root, READ, writable=writable)
    with pytest.raises(ValueError, match="not both"):
        registry.add("demo", root, READ, True, writable=["README.md"])
    registry.add("demo", root, ["src"], writable=["src/pkg"])
    entry = registry.entries()[0]
    # Older running processes only understand this flag, so they must deny edits.
    assert entry["editable"] == 0
    entry["writable"] = '["src/pkg", "private.py"]'
    assert repositories.write_roots(entry) == ["src/pkg"]


def test_files_form_respects_write_scope(project):
    registry = Registry(project[1].queue)
    assert registry.selection("demo", "edit", ["README.md"])["paths"] == ["README.md"]
    assert registry.selection("demo", "read", ["src/mod.py"])["mode"] == "read"
    with pytest.raises(ValueError, match="read-only"):
        registry.selection("demo", "edit", ["src/mod.py"])


def test_command_line_and_listing(root, capsys):
    add = ["repo", "add", "demo", str(root), "--read", "src", "--allow", "README.md"]
    assert cli.main([*add, "--write", "README.md"]) == 0
    assert cli.main(["repo", "list"]) == 0
    listed = json.loads(capsys.readouterr().out)[0]
    assert listed["read_paths"] == ["README.md", "src"]
    assert listed["write_paths"] == ["README.md"]
    public = list_repositories()["repositories"][0]
    assert public == {
        "name": "demo",
        "editable": True,
        "allowed": ["README.md", "src"],
        "read_paths": ["README.md", "src"],
        "write_paths": ["README.md"],
    }
    with pytest.raises(SystemExit):
        cli.main([*add, "--write", "README.md", "--edit"])


@pytest.mark.parametrize("editable", [0, 1])
def test_registration_and_request_from_before_upgrade(root, monkeypatch, editable):
    """Uses the previous table layout and the previous stored scope format."""
    queue = TaskQueue()
    tid = queue.add("Update the value")["id"]
    registration = str(uuid4())
    with sqlite3.connect(os.environ["AGENT_LAB_DB_PATH"]) as db:
        db.execute("""CREATE TABLE repositories(
            name TEXT PRIMARY KEY, registration TEXT NOT NULL, root TEXT UNIQUE,
            allowed TEXT NOT NULL, editable INTEGER NOT NULL, image TEXT)""")
        db.execute(
            "INSERT INTO repositories VALUES (?,?,?,?,?,?)",
            ("demo", registration, str(root.resolve()), '["src"]', editable, None),
        )
    scope = {
        "repository": "demo",
        "registration": registration,
        "mode": "edit" if editable else "read",
        "paths": ["src/mod.py"],
        "new": [],
        "base": git(root, "rev-parse", "HEAD").decode().strip(),
        "image": None,
    }
    inbox = Inbox(queue)
    pending = inbox.submit(execution.propose(queue, tid), scope)

    assert Registry(queue).entries()[0]["registration"] == registration
    assert writable_files(scope) == (["src/mod.py"] if editable else [])
    # Asking again still returns the same open request.
    repeated = asyncio.run(
        request_repository_task(tid, "demo", ["src/mod.py"], scope["mode"])
    )
    assert repeated["request"]["id"] == pending["id"]
    project = (root, inbox, tid)
    edits = [edit("src/mod.py", "1", "2")]
    assert run(project, monkeypatch, pending, edits)["status"] == "completed"
    if editable:
        ref = branch(queue, pending["id"], lambda *_: True)
        assert git(root, "show", ref + ":src/mod.py") == b"value = 2\n"
    else:
        with pytest.raises(ValueError):
            Registry(queue).selection("demo", "edit", ["src/mod.py"])
