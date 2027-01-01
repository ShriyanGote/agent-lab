"""Subscription-only probes. Never expose raw CLI output or auth details."""

import json
import os
import selectors
import signal
import subprocess
import time
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from tempfile import TemporaryDirectory

from .models import ProviderQuota
from .t3 import UsageError, parse_usage


def now():
    return datetime.now(UTC)


@contextmanager
def process(args):
    # No inherited API keys, project settings or caller-provided command lines.
    env = {
        k: os.environ[k]
        for k in ("HOME", "PATH", "USER", "LANG", "TMPDIR")
        if k in os.environ
    }
    with (
        TemporaryDirectory() as cwd,
        subprocess.Popen(
            args,
            cwd=cwd,
            env=env,
            start_new_session=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as child,
    ):
        try:
            yield child
        finally:
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            child.wait()


def read_json(args):
    with process(args) as child:
        output, _ = child.communicate(timeout=10)
        if child.returncode:
            raise ValueError("Probe failed")
        return json.loads(output)


def codex_quota():
    """Use the signed-in CLI's live app-server quota, including after resets."""
    end = time.monotonic() + 12
    with process(["codex", "app-server"]) as child, selectors.DefaultSelector() as sel:
        sel.register(child.stdout, selectors.EVENT_READ)
        buf = b""

        def send(method, params, request_id=None):
            req = {"method": method, "params": params}
            if request_id is not None:
                req["id"] = request_id
            child.stdin.write(json.dumps(req).encode() + b"\n")
            child.stdin.flush()

        def call(method, params, request_id):
            nonlocal buf
            send(method, params, request_id)
            while time.monotonic() < end:
                if b"\n" not in buf:
                    if not sel.select(max(0, end - time.monotonic())):
                        break
                    block = os.read(child.stdout.fileno(), 65536)
                    if not block or len(buf) > 2**20:
                        break
                    buf += block
                    continue
                line, buf = buf.split(b"\n", 1)
                msg = json.loads(line)
                if msg.get("id") == request_id and "method" not in msg:
                    return msg["result"]
            raise TimeoutError

        call("initialize", {"clientInfo": {"name": "agent_lab", "version": "0.1.0"}}, 1)
        send("initialized", {})
        account = call("account/read", {"refreshToken": False}, 2)["account"]
        if account["type"] != "chatgpt":
            raise ValueError("Subscription sign-in required")
        limits = call("account/rateLimits/read", {}, 3)["rateLimits"]
        if limits.get("rateLimitReachedType"):
            raise ValueError("Exhausted")
        windows = []
        for key, kind, minutes in (
            ("primary", "session", 300),
            ("secondary", "weekly", 10080),
        ):
            window = limits[key]
            used = window["usedPercent"]
            if (
                type(used) not in (int, float)
                or window["windowDurationMins"] != minutes
            ):
                raise ValueError("Unverified window")
            windows.append(
                {
                    "kind": kind,
                    "remainingPercent": 100 - used,
                    "resetsAt": window["resetsAt"],
                }
            )
        return parse_usage(
            json.dumps(
                {
                    "accounts": [
                        {
                            "driver": "codex",
                            "plan": account["planType"],
                            "limits": {
                                "checkedAt": now().isoformat(),
                                "windows": windows,
                            },
                        }
                    ]
                }
            )
        )[0]


def usable(q: ProviderQuota):
    instant = now()
    return (
        q.checked_at is not None
        and timedelta(0) <= instant - q.checked_at < timedelta(minutes=10)
        and q.weekly_remaining_percent > 0
        and (q.session_remaining_percent or 0) > 0
        and q.weekly_resets_at is not None
        and q.weekly_resets_at > instant
        and (
            q.session_resets_at > instant
            if q.session_resets_at
            else q.session_remaining_percent == 100
        )
    )


def claude_quota():
    auth = read_json(["claude", "auth", "status"])
    if not auth["loggedIn"] or auth["authMethod"] != "claude.ai" or not auth["email"]:
        raise ValueError("Subscription sign-in required")
    # T3 polls independently. Give it a chance to replace a stale reading.
    for attempt in range(2):
        report = read_json(["t3", "usage", "limits"])
        if report.get("notices"):
            raise ValueError("T3 reported errors")
        accounts = [
            a
            for a in report["accounts"]
            if a.get("driver") in ("claude", "claudeAgent")
            and a.get("email") == auth["email"]
        ]
        if len(accounts) != 1:
            raise ValueError("Ambiguous account")
        try:
            quota = parse_usage(json.dumps({"accounts": accounts}))[0]
            if usable(quota):
                return quota
        except UsageError:
            pass
        if attempt == 0:
            time.sleep(1)
    raise ValueError("No verified quota")


def supported(provider):
    if provider == "Codex":
        args = ["codex", "exec", "--help"]
        flags = (b"--ignore-user-config", b"--sandbox", b"--ephemeral")
    else:
        args = ["claude", "--help"]
        flags = (b"--restricted", b"--strict-mcp-config", b"--tools")
    with process(args) as child:
        help_text, _ = child.communicate(timeout=5)
        return child.returncode == 0 and all(flag in help_text for flag in flags)


def available():
    result = []
    for probe in (claude_quota, codex_quota):
        try:
            q = probe()
            if usable(q) and supported(q.provider_name):
                result.append(q)
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            UsageError,
            subprocess.SubprocessError,
        ):
            continue
    return result


def command(provider):
    if provider == "Claude":
        return [
            "claude",
            "-p",
            "--restricted",
            "--tools",
            "",
            "--strict-mcp-config",
            "--disallowedTools",
            "mcp__*",
            "--disable-slash-commands",
            "--no-session-persistence",
            "--output-format",
            "text",
        ]
    if provider == "Codex":
        return [
            "codex",
            "exec",
            "--ignore-user-config",
            "--sandbox",
            "read-only",
            "--disable",
            "shell_tool",
            "--ephemeral",
            "--skip-git-repo-check",
            "-c",
            'web_search="disabled"',
            "-",
        ]
    raise ValueError("Unsupported provider")
