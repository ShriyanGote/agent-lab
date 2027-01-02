"""Real container checks. Set AGENT_LAB_EVAL_IMAGE to the evaluation image ID."""

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from agent_lab import worktree
from agent_lab.evaluation import Evaluations, builtin_profiles, parse_profile

IMAGE = os.environ.get("AGENT_LAB_EVAL_IMAGE")
ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(
    not IMAGE or not shutil.which("docker"),
    reason="AGENT_LAB_EVAL_IMAGE and Docker are needed",
)
PROFILE = """
name = "demo"
timeout = 120
required = ["tests", "lint"]
[[checks]]
name = "Tests"
kind = "tests"
command = ["pytest", "-q"]
timeout = 60
[[checks]]
name = "Lint"
kind = "lint"
command = ["ruff", "check", "."]
timeout = 60
[[checks]]
name = "Types"
kind = "types"
command = ["mypy", "src"]
timeout = 60
"""


def test_checks_see_the_patch(edited):
    evaluations = Evaluations(edited.queue)
    evaluations.configure("demo", parse_profile(PROFILE), IMAGE)
    result = evaluations.evaluate(edited.rid)
    # mypy is not in the image, and is optional in this profile.
    assert result["status"] == "passed", result
    statuses = {c["name"]: c["status"] for c in result["checks"]}
    assert statuses["Types"] == "unavailable"
    assert "1 passed" in result["checks"][0]["summary"]

    failed = evaluations.evaluate(edited.edit("value = 3"))
    assert failed["status"] == "failed"
    assert "assert 3 == 2" in failed["checks"][0]["summary"]


def run(src, test, seconds=60, **options):
    (src / "test_it.py").write_text(test)
    end = time.monotonic() + seconds
    command = ["pytest", "-q"]
    return worktree.run_sandboxed(src, IMAGE, command, end, lambda: False, **options)


def test_container_limits(tmp_path):
    result = run(
        tmp_path,
        """
import os, pathlib, socket
import pytest

def test_limits():
    with pytest.raises(OSError):
        pathlib.Path("/project/new").write_text("x")
    with pytest.raises(OSError):
        pathlib.Path("/opt/new").write_text("x")
    with pytest.raises(OSError):
        socket.create_connection(("1.1.1.1", 53), 2)
    assert os.getuid() == 65534
    assert not os.path.exists("/var/run/docker.sock")
    script = pathlib.Path("/tmp/run.sh")
    script.write_text("#!/bin/sh\\n")
    script.chmod(0o700)
    with pytest.raises(PermissionError):
        os.execv(script, [str(script)])
""",
    )
    assert result.exit_code == 0, result.output.decode()
    assert not (tmp_path / "new").exists()


def test_timeout_removes_the_container(tmp_path):
    source = "import time\ndef test_wait(): time.sleep(99)\n"
    assert run(tmp_path, source, 5).stopped == "timeout"
    listing = ["docker", "ps", "-q", "--filter", f"ancestor={IMAGE}"]
    mounts = ["docker", "inspect", "--format", "{{json .Mounts}}"]
    for container in subprocess.check_output(listing, text=True).split():
        found = subprocess.run([*mounts, container], capture_output=True, text=True)
        assert str(tmp_path) not in found.stdout


def test_agent_lab_profile_passes_on_itself(tmp_path):
    """The built-in profile, run on this checkout's tracked and new files."""
    src = tmp_path / "src"
    ignored = shutil.ignore_patterns(".git", ".venv", ".*_cache", "__pycache__")
    shutil.copytree(ROOT, src, symlinks=True, ignore=ignored)
    profile = builtin_profiles()["agent-lab"]
    for check in profile.checks:
        result = worktree.run_sandboxed(
            src,
            IMAGE,
            check.command,
            time.monotonic() + check.timeout,
            lambda: False,
            executable_tmp=profile.executable_tmp,
        )
        assert result.exit_code == 0, result.output.decode()
