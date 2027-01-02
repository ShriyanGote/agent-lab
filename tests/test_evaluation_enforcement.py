"""Branch creation requires a current passing evaluation, or a human override."""

import asyncio
import json
import sqlite3
import subprocess
import sys
import threading
import time

import pytest
from test_evaluation import IMAGE, PROFILE, TOKEN, done, evaluations, sandbox, sql

from agent_lab import cli, repositories
from agent_lab.approvals import Inbox
from agent_lab.dashboard import create_app
from agent_lab.evaluation import Evaluations, parse_profile
from agent_lab.mcp_server import get_evaluation, mcp
from agent_lab.repositories import BranchAudit, branch, git

__all__ = ["evaluations", "sandbox"]  # Fixtures
REASON = "Known flaky test, checked by hand"


def approve(*_):
    return True


def branches(edited):
    return git(edited.root, "branch", "--list", "agent-lab/*").decode().split()


def audit(edited):
    return BranchAudit(edited.queue).entries(edited.rid)


def test_passing_evaluation_allows_branch(edited, evaluations, sandbox):
    result = evaluations.evaluate(edited.rid)
    never = pytest.fail
    ref = branch(edited.queue, edited.rid, approve, never)
    assert git(edited.root, "show", ref + ":src/mod.py") == b"value = 2\n"
    record = audit(edited)[0]
    assert record["evaluation_id"] == result["id"]
    assert record["patch_sha256"] == result["patch_sha256"]
    assert record["profile_sha256"] == result["profile_sha256"]
    assert (record["outcome"], record["override"]) == ("created", False)


@pytest.mark.parametrize(
    ("run", "status"),
    [
        (done(1), "failed"),
        (done(127), "incomplete"),
        (done(None, b"", "timeout"), "timed_out"),
    ],
)
def test_override_needs_a_reason_and_is_recorded(
    edited, evaluations, sandbox, run, status
):
    sandbox["pytest"] = run
    evaluations.evaluate(edited.rid)
    with pytest.raises(ValueError, match="Branch blocked"):
        branch(edited.queue, edited.rid, approve)
    for reason in (None, True, "", "   ", "too short", "x" * 501, "line one\nline two"):
        with pytest.raises(ValueError, match="one-line reason"):
            branch(edited.queue, edited.rid, approve, lambda _, r=reason: r)
    # An override does not replace the normal confirmation.
    with pytest.raises(ValueError, match="declined"):
        branch(edited.queue, edited.rid, lambda *_: False, lambda _: REASON)
    assert not branches(edited) and not audit(edited)

    branch(edited.queue, edited.rid, approve, lambda _: REASON)
    record = audit(edited)[0]
    assert record["override"] and record["reason"] == REASON
    assert record["evaluation_status"] == status
    assert record["user"] and record["outcome"] == "created"


@pytest.mark.parametrize("state", ["not_evaluated", "stale", "interrupted", "running"])
def test_missing_results_cannot_be_overridden(edited, evaluations, sandbox, state):
    if state != "not_evaluated":
        evaluations.evaluate(edited.rid)
    if state == "stale":
        text = PROFILE.replace('"-q"', '"-x"')
        evaluations.configure("demo", parse_profile(text), IMAGE)
    elif state != "not_evaluated":
        sql(edited, "UPDATE evaluations SET status='running'")
        if state == "interrupted":
            sql(edited, "UPDATE evaluations SET expires=0")
    assert evaluations.result(edited.rid)["status"] == state
    with pytest.raises(ValueError, match="Branch blocked"):
        branch(edited.queue, edited.rid, approve, pytest.fail)
    assert not branches(edited) and not audit(edited)
    if state != "running":
        evaluations.evaluate(edited.rid)
        assert branch(edited.queue, edited.rid, approve)


def test_repository_without_a_profile(edited, capsys):
    result = get_evaluation(edited.rid)["evaluation"]
    assert result["status"] == "not_configured"
    assert result["message"].startswith("UNEVALUATED")
    assert cli.main(["eval", "show", edited.rid]) == 1
    assert "UNEVALUATED" in capsys.readouterr().out
    assert branch(edited.queue, edited.rid, approve)
    assert audit(edited)[0]["evaluation_status"] == "not_configured"


def test_disabling_the_profile_does_not_clear_a_failure(edited, evaluations, sandbox):
    sandbox["pytest"] = done(1)
    evaluations.evaluate(edited.rid)
    evaluations.disable("demo")
    with pytest.raises(ValueError, match="out of date"):
        branch(edited.queue, edited.rid, approve, pytest.fail)


def test_concurrent_evaluations_of_one_request(edited, evaluations, sandbox):
    evaluations.evaluate(edited.rid)
    started, release = threading.Event(), threading.Event()

    def wait(_):
        started.set()
        assert release.wait(20)

    sandbox["inspect"] = wait
    results = []
    worker = threading.Thread(
        target=lambda: results.append(Evaluations(edited.queue).evaluate(edited.rid))
    )
    worker.start()
    try:
        assert started.wait(20)
        for _ in range(3):
            with pytest.raises(ValueError, match="already running"):
                evaluations.evaluate(edited.rid)
        # The earlier pass stops counting while its replacement runs.
        assert evaluations.result(edited.rid)["status"] == "running"
        with pytest.raises(ValueError, match="still running"):
            branch(edited.queue, edited.rid, approve, pytest.fail)
    finally:
        release.set()
        worker.join()
    assert results[0]["status"] == "passed"
    with sqlite3.connect(edited.queue.database) as db:
        assert db.execute("SELECT count(*) FROM evaluations").fetchone()[0] == 2


def test_killed_evaluator_is_interrupted(edited, evaluations, sandbox):
    evaluations.evaluate(edited.rid)
    ended = subprocess.Popen([sys.executable, "-c", ""])
    ended.wait()
    sql(edited, "UPDATE evaluations SET status='running', pid=?", ended.pid)
    assert evaluations.result(edited.rid)["status"] == "interrupted"
    assert evaluations.evaluate(edited.rid)["status"] == "passed"


def test_crash_during_evaluation(edited, evaluations, sandbox):
    evaluations.evaluate(edited.rid)
    sandbox["inspect"] = lambda _: (_ for _ in ()).throw(KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):
        evaluations.evaluate(edited.rid)
    assert evaluations.result(edited.rid)["status"] == "interrupted"


def change_patch(edited, evaluations):
    review = edited.inbox.review(edited.rid)
    review["patch"] = review["patch"].replace("value = 2", "value = 3")
    sql(edited, "UPDATE reviews SET data=?", json.dumps(review))


def change_profile(edited, evaluations):
    evaluations.configure("demo", parse_profile(PROFILE), "sha256:" + "b" * 64)


def evaluate_again(edited, evaluations):
    evaluations.evaluate(edited.rid)


def change_commit(edited, evaluations):
    (edited.root / "src/other.py").write_text("other = 2\n")
    edited.commit()


def change_permissions(edited, evaluations):
    sql(edited, "UPDATE repositories SET writable='[\"tests\"]'")


CHANGES = [
    change_patch,
    change_profile,
    evaluate_again,
    change_commit,
    change_permissions,
]


@pytest.mark.parametrize("change", CHANGES)
def test_change_while_confirming(edited, evaluations, sandbox, change):
    evaluations.evaluate(edited.rid)

    def confirm(*_):
        change(edited, evaluations)
        return True

    with pytest.raises(ValueError):
        branch(edited.queue, edited.rid, confirm)
    assert not branches(edited) and not audit(edited)


@pytest.mark.parametrize("change", CHANGES)
def test_change_just_before_creation(edited, evaluations, sandbox, monkeypatch, change):
    evaluations.evaluate(edited.rid)
    real = repositories.git

    def changing(root, *args, **options):
        result = real(root, *args, **options)
        if args[0] == "commit-tree":
            monkeypatch.setattr(repositories, "git", real)
            change(edited, evaluations)
        return result

    monkeypatch.setattr(repositories, "git", changing)
    with pytest.raises(ValueError):
        branch(edited.queue, edited.rid, approve)
    assert not branches(edited)
    assert audit(edited)[0]["outcome"] == "failed"


def test_forged_pass_is_not_trusted(edited, evaluations, sandbox):
    sandbox["pytest"] = done(1)
    evaluations.evaluate(edited.rid)
    sql(edited, "UPDATE evaluations SET status='passed'")
    assert evaluations.result(edited.rid)["status"] == "failed"
    sql(edited, "UPDATE evaluations SET checks='[]'")
    assert evaluations.result(edited.rid)["status"] == "incomplete"
    with pytest.raises(ValueError, match="Branch blocked"):
        branch(edited.queue, edited.rid, approve)


def test_audit_records_are_permanent(edited, evaluations, sandbox):
    evaluations.evaluate(edited.rid)
    branch(edited.queue, edited.rid, approve)
    for query in (
        "DELETE FROM branch_audit",
        "UPDATE branch_audit SET reason='edited'",
        "UPDATE branch_audit SET outcome='failed'",
    ):
        with pytest.raises(sqlite3.IntegrityError, match="permanent"):
            sql(edited, query)


def test_override_is_not_reachable_remotely(edited, evaluations, sandbox):
    tools = asyncio.run(mcp.list_tools())
    assert tools
    for tool in tools:
        assert "branch" not in tool.name and "override" not in tool.name
        properties = tool.inputSchema["properties"]
        assert not {"override", "reason", "profile", "image"} & set(properties)
    paths = {route.path for route in create_app(edited.queue, TOKEN).routes}
    assert not any("branch" in path or "override" in path for path in paths)
    assert not hasattr(Inbox, "override")


def test_command_line_override(edited, evaluations, sandbox, monkeypatch, capsys):
    sandbox["pytest"] = done(1)
    evaluations.evaluate(edited.rid)
    command = ["repo", "branch", edited.rid]
    # Without a terminal, as when an agent or script runs it.
    assert cli.main([*command, "--override"]) == 1
    assert "interactive terminal" in capsys.readouterr().err

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    replies = []
    monkeypatch.setattr("builtins.input", lambda _: replies.pop(0))
    assert cli.main(command) == 1
    assert "required check failed" in capsys.readouterr().err

    phrase = "OVERRIDE " + evaluations.gate(edited.rid).patch_sha256[:8]
    for answers in (["short"], [REASON, "OVERRIDE"], [REASON, phrase, "no"]):
        replies[:] = answers
        assert cli.main([*command, "--override"]) == 1
    assert not branches(edited)
    replies[:] = [REASON, phrase, "BRANCH"]
    assert cli.main([*command, "--override"]) == 0
    assert len(branches(edited)) == 1
    capsys.readouterr()
    assert cli.main(["repo", "audit", edited.rid]) == 0
    assert json.loads(capsys.readouterr().out)[0]["reason"] == REASON


def test_running_evaluation_expires(edited, evaluations, sandbox, monkeypatch):
    evaluations.evaluate(edited.rid)
    sql(edited, "UPDATE evaluations SET status='running'")
    assert evaluations.result(edited.rid)["status"] == "running"
    now = time.time()
    monkeypatch.setattr("agent_lab.evaluation.time.time", lambda: now + 9999)
    assert evaluations.result(edited.rid)["status"] == "interrupted"
