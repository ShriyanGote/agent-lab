"""Subscription-only probes. Never expose raw CLI output or auth details."""

import json
import logging
import os
import selectors
import signal
import subprocess
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from tempfile import TemporaryDirectory

from .models import ProviderQuota
from .t3 import UsageError, parse_usage

logger = logging.getLogger(__name__)
DEFAULT_MAX_AGE = timedelta(minutes=10)
EXECUTION_PROVIDERS = ("Claude", "Codex")


class Reason(StrEnum):
    """Why a provider cannot run a task. Values are part of the MCP output."""

    CLI_MISSING = "cli_missing"
    UNSUPPORTED_CLI = "unsupported_cli"
    NOT_SIGNED_IN = "not_signed_in"
    SUBSCRIPTION_REQUIRED = "subscription_required"
    T3_UNAVAILABLE = "t3_unavailable"
    ACCOUNT_MISMATCH = "account_mismatch"
    QUOTA_STALE = "quota_stale"
    QUOTA_WINDOW_ENDED = "quota_window_ended"
    QUOTA_EXHAUSTED = "quota_exhausted"
    QUOTA_UNVERIFIED = "quota_unverified"
    PROBE_TIMEOUT = "probe_timeout"
    PROBE_FAILED = "probe_failed"


_REFRESH = "Check Usage > Limits in T3 Code and retry once its reading is newer."
# Fixed (message, action) text only. {cli} becomes the provider name.
_DIAGNOSTICS = {
    Reason.CLI_MISSING: (
        "The {cli} CLI was not found.",
        "Install it and make sure it is on the PATH of the Agent Lab process.",
    ),
    Reason.UNSUPPORTED_CLI: (
        "The installed {cli} CLI lacks the flags needed for restricted runs.",
        "Update the {cli} CLI, then retry.",
    ),
    Reason.NOT_SIGNED_IN: (
        "Could not confirm a {cli} sign-in.",
        "Sign in to the {cli} CLI with your subscription account, then retry.",
    ),
    Reason.SUBSCRIPTION_REQUIRED: (
        "The {cli} CLI is not using a subscription sign-in.",
        "Sign in with your subscription account. API keys are not supported.",
    ),
    Reason.T3_UNAVAILABLE: (
        "T3 usage could not be read, or T3 reported a failed reading.",
        "Check that T3 Code is running and run `t3 usage limits` locally.",
    ),
    Reason.ACCOUNT_MISMATCH: (
        "T3 does not report exactly one account matching the {cli} sign-in.",
        "Use the same account in T3 Code and the {cli} CLI.",
    ),
    Reason.QUOTA_STALE: ("Quota data is too old.", _REFRESH),
    Reason.QUOTA_WINDOW_ENDED: (
        "A quota window has reset since the last check.",
        _REFRESH,
    ),
    Reason.QUOTA_EXHAUSTED: (
        "The subscription usage limit has been reached.",
        "Wait for the quota to reset, then retry.",
    ),
    Reason.QUOTA_UNVERIFIED: (
        "Quota data is missing or incomplete, so it cannot be verified.",
        "Check usage access for this provider in T3 Code, then retry.",
    ),
    Reason.PROBE_TIMEOUT: (
        "The provider check timed out.",
        "Check that the {cli} CLI and T3 Code respond, then retry.",
    ),
    Reason.PROBE_FAILED: (
        "The provider check failed or returned unexpected data.",
        "Check the {cli} sign-in and version, then retry.",
    ),
}


class Rejected(ValueError):
    """A failed check. Carries a reason code, never raw CLI output."""

    def __init__(self, reason: Reason, quota: ProviderQuota | None = None):
        super().__init__(reason.value)
        self.reason = reason
        self.quota = quota


@dataclass(frozen=True)
class Verification:
    provider: str
    reason: Reason | None  # None means verified
    quota: ProviderQuota | None
    max_age: timedelta = DEFAULT_MAX_AGE

    @property
    def verified(self) -> bool:
        return self.reason is None

    @property
    def message(self) -> str:
        if self.reason is None:
            return "Ready for execution."
        if self.reason is Reason.QUOTA_STALE and self.quota and self.quota.checked_at:
            age = int((now() - self.quota.checked_at).total_seconds() // 60)
            limit = self.max_age.total_seconds() / 60
            return (
                f"Quota data is {age} min old. "
                f"Execution needs data under {limit:g} min old."
            )
        return _DIAGNOSTICS[self.reason][0].format(cli=self.provider)

    @property
    def action(self) -> str | None:
        if self.reason is None:
            return None
        return _DIAGNOSTICS[self.reason][1].format(cli=self.provider)

    def report(self) -> dict:
        """Return JSON-ready diagnostics without account identifiers."""
        return {
            "provider": self.provider,
            "verified": self.verified,
            "reason": self.reason.value if self.reason else None,
            "message": self.message,
            "action": self.action,
            "quota": self.quota.model_dump(mode="json") if self.quota else None,
        }


class VerificationError(ValueError):
    """No provider can run a task. The message and results are safe to show."""

    def __init__(self, results: list[Verification]):
        self.results = results
        details = " ".join(f"{r.provider}: {r.message} {r.action}" for r in results)
        super().__init__(f"No verified provider. {details}".strip())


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
                        raise ValueError("Unexpected app-server output")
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
        if not account:
            raise Rejected(Reason.NOT_SIGNED_IN)
        if account["type"] != "chatgpt":
            raise Rejected(Reason.SUBSCRIPTION_REQUIRED)
        limits = call("account/rateLimits/read", {}, 3)["rateLimits"]
        if limits.get("rateLimitReachedType"):
            raise Rejected(Reason.QUOTA_EXHAUSTED)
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


def rejection(q: ProviderQuota, max_age: timedelta = DEFAULT_MAX_AGE) -> Reason | None:
    """Return why a quota reading cannot authorize a run, or None if it can."""
    instant = now()
    resets = (q.weekly_resets_at, q.session_resets_at)
    if q.checked_at is None or q.checked_at > instant:
        return Reason.QUOTA_UNVERIFIED
    if instant - q.checked_at >= max_age:
        return Reason.QUOTA_STALE
    if any(reset is not None and reset <= instant for reset in resets):
        return Reason.QUOTA_WINDOW_ENDED
    if q.session_remaining_percent is None:
        return Reason.QUOTA_UNVERIFIED
    if q.weekly_remaining_percent <= 0 or q.session_remaining_percent <= 0:
        return Reason.QUOTA_EXHAUSTED
    # Only a full, unused session may omit its reset.
    if q.weekly_resets_at is None or (
        q.session_resets_at is None and q.session_remaining_percent != 100
    ):
        return Reason.QUOTA_UNVERIFIED
    return None


def _probe(args, failure: Reason):
    """Run a JSON probe, keeping its output and error text out of the rejection."""
    try:
        return read_json(args)
    except FileNotFoundError as error:
        missing = Reason.T3_UNAVAILABLE if args[0] == "t3" else Reason.CLI_MISSING
        raise Rejected(missing) from error
    except subprocess.TimeoutExpired as error:
        raise Rejected(Reason.PROBE_TIMEOUT) from error
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise Rejected(failure) from error


def claude_quota(max_age: timedelta = DEFAULT_MAX_AGE):
    auth = _probe(["claude", "auth", "status"], Reason.NOT_SIGNED_IN)
    if not auth["loggedIn"]:
        raise Rejected(Reason.NOT_SIGNED_IN)
    if auth["authMethod"] != "claude.ai" or not auth["email"]:
        raise Rejected(Reason.SUBSCRIPTION_REQUIRED)
    # T3 polls independently and has no supported refresh command, so give it one
    # chance to replace an unusable reading.
    for attempt in range(2):
        report = _probe(["t3", "usage", "limits"], Reason.T3_UNAVAILABLE)
        if report.get("notices"):
            raise Rejected(Reason.T3_UNAVAILABLE)
        accounts = [
            a
            for a in report["accounts"]
            if a.get("driver") in ("claude", "claudeAgent")
            and a.get("email") == auth["email"]
        ]
        if len(accounts) != 1:
            raise Rejected(Reason.ACCOUNT_MISMATCH)
        quota, reason = None, Reason.QUOTA_UNVERIFIED
        try:
            quota = parse_usage(json.dumps({"accounts": accounts}))[0]
            reason = rejection(quota, max_age)
        except UsageError:
            pass
        if reason is None:
            return quota
        if attempt == 0:
            time.sleep(1)
    raise Rejected(reason, quota)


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


def _verify(provider: str, max_age: timedelta) -> Verification:
    reason, quota = None, None
    try:
        if not supported(provider):
            raise Rejected(Reason.UNSUPPORTED_CLI)
        quota = claude_quota(max_age) if provider == "Claude" else codex_quota()
        reason = rejection(quota, max_age)
    except Rejected as error:
        reason, quota = error.reason, error.quota
    except FileNotFoundError:
        reason = Reason.CLI_MISSING
    except (TimeoutError, subprocess.TimeoutExpired):
        reason = Reason.PROBE_TIMEOUT
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        UsageError,
        subprocess.SubprocessError,
    ) as error:
        # The exception text may hold account details, so only log its type.
        logger.warning("%s probe failed (%s)", provider, type(error).__name__)
        reason = Reason.PROBE_FAILED
    return Verification(provider, reason, quota, max_age)


def verify_providers(max_age: timedelta = DEFAULT_MAX_AGE) -> list[Verification]:
    """Check every provider that can execute tasks, without running a prompt."""
    return [_verify(provider, max_age) for provider in EXECUTION_PROVIDERS]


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
