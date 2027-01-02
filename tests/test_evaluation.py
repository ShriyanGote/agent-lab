"""Evaluation rules with a mocked container. See test_evaluation_docker.py too."""

import json
import re
import sqlite3
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent_lab import cli, evaluation, worktree
from agent_lab.dashboard import create_app
from agent_lab.evaluation import (
    Check,
    EvaluationCancelled,
    Evaluations,
    builtin_profiles,
    clean,
    overall,
    parse_profile,
)
from agent_lab.mcp_server import get_evaluation
from agent_lab.repositories import branch, git

ROOT = Path(__file__).resolve().parents[1]
IMAGE = "sha256:" + "a" * 64
TOKEN = "test-token-" + "x" * 24
PROFILE = """
name = "demo"
timeout = 60
required = ["tests", "lint"]
[[checks]]
name = "Tests"
kind = "tests"
command = ["pytest", "-q"]
timeout = 30
[[checks]]
name = "Lint"
kind = "lint"
command = ["ruff", "check", "."]
timeout = 30
"""


def done(code=0, output=b"ok", stopped=None):
    return worktree.SandboxRun(code, output, stopped)


@pytest.fixture
def sandbox(monkeypatch):
    """Replace the container. Maps a program name to its result."""
    runs = {"pytest": done(), "ruff": done(), "calls": []}

    def run(src, image, command, deadline, cancelled, **options):
        runs["calls"].append((src, image, command, options))
        if callable(runs.get("inspect")):
            runs["inspect"](src)
        return runs[command[0]]

    monkeypatch.setattr(worktree, "run_sandboxed", run)
    monkeypatch.setattr(worktree, "image_available", lambda _: True)
    monkeypatch.setattr(worktree, "remove_expired_containers", lambda: None)
    return runs


@pytest.fixture
def evaluations(edited):
    result = Evaluations(edited.queue)
    result.configure("demo", parse_profile(PROFILE), IMAGE)
    return result


def sql(edited, query, *values):
    with sqlite3.connect(edited.queue.database) as db:
        db.execute(query, values)


def test_passing_evaluation(edited, evaluations, sandbox):
    def inspect(src):
        # The patched copy is checked, without Git data or the active checkout.
        assert (src / "src/mod.py").read_text() == "value = 2\n"
        assert not (src / ".git").exists() and edited.root not in src.parents

    sandbox["inspect"] = inspect
    before = git(edited.root, "status", "--porcelain")
    result = evaluations.evaluate(edited.rid)
    review = edited.inbox.review(edited.rid)
    head = git(edited.root, "rev-parse", "HEAD").decode().strip()
    assert result["status"] == "passed"
    assert result["request_id"] == edited.rid
    assert edited.queue.show(result["task_id"])["status"] == "completed"
    assert result["base"] == head and result["image"] == IMAGE
    assert result["patch_sha256"] == evaluation._sha256(review["patch"])
    assert result["duration"] >= 0 and result["affects_checks"] == []
    assert [(c["name"], c["status"], c["exit_code"]) for c in result["checks"]] == [
        ("Tests", "passed", 0),
        ("Lint", "passed", 0),
        ("Format", "skipped", None),
        ("Types", "skipped", None),
    ]
    assert git(edited.root, "status", "--porcelain") == before
    assert (edited.root / "src/mod.py").read_text() == "value = 1\n"
    assert Evaluations(edited.queue).result(edited.rid) == result


@pytest.mark.parametrize(
    ("run", "status", "total", "text"),
    [
        (done(1, b"1 failed"), "failed", "failed", "1 failed"),
        (done(5, b"no tests ran"), "failed", "failed", "no tests"),
        (done(137), "failed", "failed", "memory limit"),
        (done(None, b"x", "output"), "failed", "failed", "too much output"),
        (done(None, b"x", "timeout"), "timed_out", "timed_out", "Stopped after"),
        (done(125), "unavailable", "incomplete", "could not start"),
        (done(127), "unavailable", "incomplete", "could not start"),
    ],
)
def test_check_statuses(edited, evaluations, sandbox, run, status, total, text):
    sandbox["pytest"] = run
    result = evaluations.evaluate(edited.rid)
    assert result["checks"][0]["status"] == status
    assert text in result["checks"][0]["summary"]
    assert result["status"] == total
    # Other checks still run, so one failure does not hide another.
    assert result["checks"][1]["status"] == "passed"


def test_only_passing_required_checks_count():
    def check(status, required=True):
        return {"status": status, "required": required}

    assert overall([check("passed"), check("failed", False)]) == "passed"
    for status in ("skipped", "unavailable", "unknown"):
        assert overall([check("passed"), check(status)]) == "incomplete"
    assert overall([check("timed_out"), check("unavailable")]) == "timed_out"
    assert overall([check("timed_out"), check("failed")]) == "failed"
    assert overall([]) == overall([check("passed", False)]) == "incomplete"


def test_required_kind_without_a_command(edited, evaluations, sandbox):
    text = PROFILE.replace('"lint"]', '"lint", "types"]')
    evaluations.configure("demo", parse_profile(text), IMAGE)
    result = evaluations.evaluate(edited.rid)
    assert result["checks"][-1]["status"] == "skipped"
    assert result["checks"][-1]["required"]
    assert result["status"] == "incomplete"


def test_missing_image(edited, evaluations, sandbox, monkeypatch):
    monkeypatch.setattr(worktree, "image_available", lambda _: False)
    result = evaluations.evaluate(edited.rid)
    assert result["status"] == "incomplete" and not sandbox["calls"]
    assert {c["status"] for c in result["checks"][:2]} == {"unavailable"}
    assert "image is unavailable" in result["checks"][0]["summary"]


def test_time_limit_skips_remaining_checks(edited, evaluations, sandbox, monkeypatch):
    clock = time.monotonic
    offset = [0]
    monkeypatch.setattr(
        evaluation.time, "monotonic", lambda: clock() + offset[0], raising=True
    )
    sandbox["inspect"] = lambda _: offset.__setitem__(0, 61)
    result = evaluations.evaluate(edited.rid)
    assert [c["status"] for c in result["checks"][:2]] == ["passed", "skipped"]
    assert result["status"] == "incomplete"


@pytest.mark.parametrize("change", ["patch", "base", "profile", "image", "disabled"])
def test_stale_results_never_count(edited, evaluations, sandbox, change):
    assert evaluations.evaluate(edited.rid)["status"] == "passed"
    if change == "patch":
        review = edited.inbox.review(edited.rid)
        review["patch"] = review["patch"].replace("value = 2", "value = 3")
        data = json.dumps(review)
        sql(edited, "UPDATE reviews SET data=? WHERE request_id=?", data, edited.rid)
    elif change == "base":
        sql(edited, "UPDATE evaluations SET base=?", "b" * 40)
    elif change == "profile":
        text = PROFILE.replace('"-q"', '"-x"')
        evaluations.configure("demo", parse_profile(text), IMAGE)
    elif change == "image":
        evaluations.configure("demo", parse_profile(PROFILE), "sha256:" + "b" * 64)
    else:
        evaluations.disable("demo")
    result = evaluations.result(edited.rid)
    assert result["status"] == "stale" and result["previous_status"] == "passed"
    assert result["stale_reason"]
    assert get_evaluation(edited.rid)["evaluation"]["status"] == "stale"
    if change in ("patch", "profile", "image"):
        assert evaluations.evaluate(edited.rid)["status"] == "passed"


def test_another_request_does_not_share_results(edited, evaluations, sandbox):
    evaluations.evaluate(edited.rid)
    other = edited.edit("value = 5")
    assert evaluations.result(other)["status"] == "not_evaluated"


def test_forged_patch_outside_write_scope(edited, evaluations, sandbox):
    review = edited.inbox.review(edited.rid)
    patch = review["patch"].replace("src/mod.py", "src/other.py")
    patch = patch.replace("value = ", "other = ")
    for files in (["src/other.py"], ["src/mod.py"]):
        data = json.dumps(review | {"patch": patch, "files": files})
        sql(edited, "UPDATE reviews SET data=?", data)
        result = evaluations.evaluate(edited.rid)
        assert result["status"] == "incomplete" and not sandbox["calls"]
        assert "scope mismatch" in result["checks"][0]["summary"]


def test_symlink_patch_is_refused(edited, evaluations, sandbox):
    patch = (
        "diff --git a/src/mod.py b/src/mod.py\n"
        "deleted file mode 100644\n--- a/src/mod.py\n+++ /dev/null\n"
        "@@ -1 +0,0 @@\n-value = 1\n"
        "diff --git a/src/mod.py b/src/mod.py\n"
        "new file mode 120000\n--- /dev/null\n+++ b/src/mod.py\n"
        "@@ -0,0 +1 @@\n+/etc/passwd\n\\ No newline at end of file\n"
    )
    data = json.dumps({"files": ["src/mod.py"], "patch": patch})
    sql(edited, "UPDATE reviews SET data=?", data)
    result = evaluations.evaluate(edited.rid)
    assert result["status"] == "incomplete" and not sandbox["calls"]


def test_changed_commit_or_permissions(edited, evaluations, sandbox):
    (edited.root / "src/other.py").write_text("other = 2\n")
    edited.commit()
    result = evaluations.evaluate(edited.rid)
    assert result["status"] == "incomplete" and not sandbox["calls"]
    edited.registry.remove("demo")
    edited.registry.add("demo", edited.root, ["src"])
    with pytest.raises(ValueError, match="No validation profile"):
        evaluations.evaluate(edited.rid)


def test_removing_the_repository_makes_results_stale(edited, evaluations, sandbox):
    assert evaluations.evaluate(edited.rid)["status"] == "passed"
    edited.registry.remove("demo")
    assert evaluations.result(edited.rid)["status"] == "stale"


def test_only_completed_approved_edits(edited, evaluations, sandbox):
    for column, value in (("state", "failed"), ("decision", "policy")):
        sql(edited, "UPDATE approvals SET state='completed', decision='human'")
        sql(edited, f"UPDATE approvals SET {column}=?", value)
        with pytest.raises(ValueError, match="Only completed"):
            evaluations.evaluate(edited.rid)
    with pytest.raises(ValueError, match="Only completed"):
        evaluations.evaluate("missing")
    assert not sandbox["calls"]


@pytest.mark.parametrize(
    ("kind", "command"),
    [
        ("tests", ["bash", "-c", "pytest"]),
        ("tests", ["python", "-c", "print()"]),
        ("tests", ["python", "-m", "http.server"]),
        ("tests", ["/tmp/pytest"]),
        ("tests", ["uv", "run", "--with", "evil", "pytest"]),
        ("tests", ["uv", "run"]),
        ("tests", ["ruff", "check", "."]),
        ("tests", ["pytest", "--collect-only"]),
        ("tests", ["pytest", "tests;id"]),
        ("tests", ["pytest", "$(id)"]),
        ("tests", ["pytest", "../outside"]),
        ("tests", ["pytest", "--rootdir=/etc"]),
        ("lint", ["ruff", "check", "--exit-zero", "."]),
        ("lint", ["ruff", "check", "--fix=true", "."]),
        ("format", ["ruff", "format", "."]),
        ("types", ["mypy", "/etc"]),
    ],
)
def test_command_allowlist(kind, command):
    with pytest.raises(ValueError, match="not allowed"):
        Check(name="Bad", kind=kind, command=command, timeout=5)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("timeout = 60", "timeout = 99999"),
        ("timeout = 60", "timeout = 0"),
        ('required = ["tests", "lint"]', "required = []"),
        ('name = "Lint"', 'name = "Tests"'),
        ('name = "demo"', 'name = "demo"\nshell = true'),
        ('name = "demo"', "name = "),
    ],
)
def test_invalid_profiles(old, new):
    with pytest.raises(ValueError, match="Invalid validation profile"):
        parse_profile(PROFILE.replace(old, new))


def test_edited_database_cannot_bypass_allowlist(edited, evaluations, sandbox):
    sql(
        edited,
        "UPDATE evaluation_profiles SET profile=replace(profile, 'pytest', 'bash')",
    )
    with pytest.raises(ValueError):
        evaluations.evaluate(edited.rid)
    assert not sandbox["calls"]


def test_agent_lab_profile_matches_ci():
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    job = workflow.split("\n  test:\n")[1].split("\n  evaluation:\n")[0]
    commands = re.findall(r"run: (uv run .+)", job)
    profile = builtin_profiles()["agent-lab"]
    assert [" ".join(check.command) for check in profile.checks] == commands
    assert {check.kind for check in profile.checks} == set(profile.required)


def test_output_is_bounded_and_printable():
    text = clean(b"\x1b[31mred\x1b[0m\x07 \xff " + "\u202e".encode() + b"x" * 9999)
    assert len(text) == evaluation.MAX_SUMMARY
    assert clean(b"\x1b[31mred\x1b[0m\x07\n" + "\u202eok".encode()) == "red\nok"


def test_changes_to_checks_are_flagged():
    for path in ("tests/a.py", "src/test_x.py", "pyproject.toml", "a/conftest.py"):
        assert evaluation.affects_checks(path)
    assert not evaluation.affects_checks("src/contest.py")


def test_cancelled_evaluation_never_counts(edited, evaluations, sandbox):
    with pytest.raises(EvaluationCancelled):
        evaluations.evaluate(edited.rid, lambda: True)
    assert evaluations.result(edited.rid)["status"] == "interrupted"


def test_command_line(edited, evaluations, sandbox, capsys):
    assert cli.main(["eval", "show", edited.rid]) == 1
    sandbox["ruff"] = done(1, b"bad\x1b[2J line")
    assert cli.main(["eval", "run", edited.rid]) == 1
    output = capsys.readouterr().out
    assert "Lint (required): failed, exit 1" in output and "\x1b" not in output
    sandbox["ruff"] = done()
    assert cli.main(["eval", "run", edited.rid, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "passed"
    setup = ["eval", "configure", "demo", "--image", IMAGE, "--profile"]
    assert cli.main([*setup, "agent-lab"]) == 0
    assert cli.main([*setup, "other"]) == 1
    assert cli.main(["eval", "configure", "x", "--image", IMAGE, "--file", "no"]) == 1
    assert cli.main(["eval", "disable", "demo"]) == 0
    assert cli.main(["eval", "disable", "demo"]) == 1
    assert cli.main(["eval", "run", edited.rid]) == 1


def test_mcp_is_read_only(edited, evaluations, sandbox):
    assert get_evaluation(edited.rid)["evaluation"]["status"] == "not_evaluated"
    assert not sandbox["calls"]
    evaluations.evaluate(edited.rid)
    assert get_evaluation(edited.rid)["evaluation"]["status"] == "passed"
    assert not get_evaluation("not-a-uuid")["ok"]


def test_evaluation_does_not_replace_branch_approval(edited, evaluations, sandbox):
    evaluations.evaluate(edited.rid)
    assert not git(edited.root, "branch", "--list", "agent-lab/*")
    with pytest.raises(ValueError, match="declined"):
        branch(edited.queue, edited.rid, lambda *_: False)


def test_dashboard_evaluates_new_edits(edited, evaluations, sandbox):
    sandbox["pytest"] = done(1, b"secret detail")
    headers = {"Authorization": "Bearer " + TOKEN}
    app = create_app(edited.queue, TOKEN)
    url = "http://127.0.0.1:8787"
    with TestClient(app, base_url=url) as client:
        rid = edited.edit("value = 4")
        for _ in range(200):
            items = client.get("/requests", headers=headers).json()["items"]
            found = {i["id"]: i["evaluation"]["status"] for i in items}
            if found[rid] == "failed":
                break
            time.sleep(0.05)
        # Edits from before the dashboard started are left alone.
        assert found == {rid: "failed", edited.rid: "not_evaluated"}
        assert "secret detail" not in json.dumps(items)
        detail = client.get("/evaluations/" + rid, headers=headers).json()
        assert detail["checks"][0]["summary"] == "secret detail"
        assert client.get("/evaluations/" + rid).status_code == 401


def test_sandbox_stops_runaway_commands(tmp_path, monkeypatch):
    log = tmp_path / "log"
    docker = tmp_path / "docker"
    docker.write_text(
        f"#!{sys.executable}\nimport sys, time\n"
        f"open({str(log)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
        "if sys.argv[1] == 'rm': sys.exit()\n"
        "if 'flood' in sys.argv:\n    while True: print('x' * 9999)\n"
        "print('started', flush=True)\n"
        "if 'sleep' in sys.argv: time.sleep(30)\n"
        "sys.exit(3)\n"
    )
    docker.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))

    def run(argument, seconds=10, cancelled=lambda: False):
        end = time.monotonic() + seconds
        return worktree.run_sandboxed(
            tmp_path, IMAGE, ["pytest", argument], end, cancelled
        )

    assert run("x") == worktree.SandboxRun(3, b"started\n")
    assert run("sleep", 1).stopped == "timeout"
    assert run("sleep", cancelled=lambda: True).stopped == "cancelled"
    flooded = run("flood")
    assert flooded.stopped == "output"
    assert len(flooded.output) == worktree.KEPT_OUTPUT
    calls = log.read_text().splitlines()
    for option in ("--network=none", "--read-only", "--cap-drop=ALL", "--memory=1g"):
        assert option in calls[0]
    assert "noexec" in calls[0] and "dst=/project,readonly" in calls[0]
    assert sum(call.startswith("rm -f agent-lab-") for call in calls) == 3
