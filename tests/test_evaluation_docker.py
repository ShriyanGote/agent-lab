"""Real container checks. Set AGENT_LAB_EVAL_IMAGE to the evaluation image ID."""

import json
import os
import shutil
import signal
import subprocess
import sys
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


def run(folder, test, seconds=60, **options):
    # Private folders, as with a strict umask, must still be readable inside.
    work, src = folder / "work", folder / "src"
    work.mkdir(mode=0o700)
    (work / "test_it.py").write_text(test)
    (work / "test_it.py").chmod(0o600)
    worktree.container_copy(work, src)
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
    assert not (tmp_path / "src/new").exists()


def test_timeout_removes_the_container(tmp_path):
    source = "import time\ndef test_wait(): time.sleep(99)\n"
    assert run(tmp_path, source, 5).stopped == "timeout"
    listing = ["docker", "ps", "-q", "--filter", f"ancestor={IMAGE}"]
    mounts = ["docker", "inspect", "--format", "{{json .Mounts}}"]
    for container in subprocess.check_output(listing, text=True).split():
        found = subprocess.run([*mounts, container], capture_output=True, text=True)
        assert str(tmp_path) not in found.stdout


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


def test_environment_has_no_host_values(tmp_path, monkeypatch):
    """Neither host variables nor the Docker client's proxy settings get in."""
    monkeypatch.setenv("AGENT_LAB_TEST_TOKEN", "HOSTSECRET")
    monkeypatch.setenv("HTTPS_PROXY", "http://user:HOSTSECRET@proxy.invalid:1")
    endpoint = docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    monkeypatch.setenv("DOCKER_HOST", os.environ.get("DOCKER_HOST") or endpoint)
    config = tmp_path / "docker-config"
    config.mkdir()
    proxy = "http://user:HOSTSECRET@proxy.invalid:1"
    proxies = {"httpProxy": proxy, "httpsProxy": proxy, "noProxy": "HOSTSECRET"}
    proxies |= {"ftpProxy": proxy, "allProxy": proxy}
    (config / "config.json").write_text(json.dumps({"proxies": {"default": proxies}}))
    monkeypatch.setenv("DOCKER_CONFIG", str(config))
    source = """
import os
def test_environment():
    text = repr(dict(os.environ))
    assert "HOSTSECRET" not in text and "AGENT_LAB" not in text
    for name in os.environ:
        assert "PROXY" not in name.upper() or os.environ[name] == ""
"""
    result = run(tmp_path, source)
    assert result.exit_code == 0, result.output.decode()


def test_only_the_project_copy_is_mounted(tmp_path):
    source = """
def test_mounts():
    lines = [l.split() for l in open("/proc/self/mountinfo")]
    points = {l[4]: l[5].split(",") for l in lines}
    allowed = ("/proc", "/sys", "/dev")
    own = {p for p in points if p != "/" and not p.startswith(allowed)}
    docker = {"/etc/resolv.conf", "/etc/hostname", "/etc/hosts"}
    init = {"/sbin/docker-init", "/usr/sbin/docker-init"}
    assert own - docker - init == {"/project", "/tmp"}
    assert "ro" in points["/project"] and "ro" in points["/"]
    assert "noexec" in points["/tmp"]
    status = open("/proc/self/status").read()
    assert "CapEff:\\t0000000000000000" in status
    assert "NoNewPrivs:\\t1" in status
"""
    result = run(tmp_path, source)
    assert result.exit_code == 0, result.output.decode()


def test_image_must_match_its_exact_id():
    assert worktree.image_available(IMAGE)
    tag = "agent-lab-identity-test"
    docker("tag", IMAGE, tag)
    try:
        # A tag can be moved to another image, so it is not an identity.
        assert not worktree.image_available(tag)
    finally:
        docker("rmi", tag)
    assert not worktree.image_available("sha256:" + "0" * 64)


def test_container_of_a_killed_process_is_removed(tmp_path):
    # The child thinks it is 1970, so its container has already expired.
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys, time\nfrom agent_lab import worktree\n"
            "end = time.monotonic() + 60\nworktree.time.time = lambda: 0\n"
            "command = ['python', '-c', 'import time; time.sleep(60)']\n"
            "worktree.run_sandboxed(*sys.argv[1:], command, end, lambda: False)",
            str(tmp_path),
            IMAGE,
        ]
    )

    def running():
        label = f"label={worktree.EXPIRES_LABEL}"
        ids = docker("ps", "-q", "--filter", label).split()
        mounts = [docker("inspect", "--format", "{{json .Mounts}}", i) for i in ids]
        return any(str(tmp_path) in mount for mount in mounts)

    try:
        for _ in range(100):
            if running():
                break
            time.sleep(0.1)
        child.send_signal(signal.SIGKILL)
        child.wait()
        assert running()
    finally:
        child.kill()
        worktree.remove_expired_containers()
    assert not running()


def test_agent_lab_profile_passes_on_itself(tmp_path):
    """The built-in profile, run on this checkout's tracked and new files."""
    src = tmp_path / "src"
    ignored = shutil.ignore_patterns(".git", ".venv", ".*_cache", "__pycache__")
    shutil.copytree(ROOT, tmp_path / "work", symlinks=True, ignore=ignored)
    worktree.container_copy(tmp_path / "work", src)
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
