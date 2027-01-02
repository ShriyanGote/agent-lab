"""Provider verification with mocked CLIs. No real provider is contacted."""

import asyncio
import json
import subprocess
import sys
from datetime import timedelta

import pytest

from agent_lab import mcp_server
from agent_lab import providers as p
from agent_lab.approvals import Inbox
from agent_lab.execution import propose, provider_health
from agent_lab.recommendation import ConfigError, load_config
from agent_lab.tasks import TaskQueue

EMAIL = "private@example.invalid"
AUTH = {"loggedIn": True, "authMethod": "claude.ai", "email": EMAIL}


def report(age=1, session=80, weekly=70, **extra):
    """A T3 usage report whose Claude reading is age minutes old."""
    reset = (p.now() + timedelta(hours=2)).isoformat()
    windows = [
        {"kind": "session", "remainingPercent": session, "resetsAt": reset},
        {"kind": "weekly", "remainingPercent": weekly, "resetsAt": reset},
    ]
    checked = (p.now() - timedelta(minutes=age)).isoformat()
    account = {
        "driver": "claudeAgent",
        "email": EMAIL,
        "limits": {"checkedAt": checked, "windows": windows},
    }
    return {"accounts": [account], "notices": [], **extra}


@pytest.fixture
def probes(monkeypatch):
    """Claude is healthy and Codex is not installed, unless a test changes it."""
    replies = {"claude": AUTH, "t3": report()}

    def read_json(args):
        reply = replies[args[0]]
        if isinstance(reply, Exception):
            raise reply
        return reply

    def codex():
        raise FileNotFoundError("/private/path/codex")

    monkeypatch.setattr(p, "read_json", read_json)
    monkeypatch.setattr(p, "supported", lambda _: True)
    monkeypatch.setattr(p, "codex_quota", codex)
    monkeypatch.setattr(p.time, "sleep", lambda _: None)
    return replies


@pytest.fixture
def task(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_LAB_DB_PATH", str(tmp_path / "queue"))
    queue = TaskQueue()
    return queue, queue.add("Explain caching")


def claude():
    return p.verify_providers()[0]


def test_verified(probes):
    result = claude()
    assert result.verified and result.reason is None and result.action is None
    assert result.quota.session_remaining_percent == 80
    assert result.report()["message"] == "Ready for execution."


TIMEOUT = subprocess.TimeoutExpired("x", 10)


@pytest.mark.parametrize(
    ("probe", "reply", "reason"),
    [
        ("claude", FileNotFoundError(), "cli_missing"),
        ("claude", ValueError(EMAIL), "not_signed_in"),
        ("claude", AUTH | {"loggedIn": False}, "not_signed_in"),
        ("claude", AUTH | {"authMethod": "api_key"}, "subscription_required"),
        ("claude", AUTH | {"email": None}, "subscription_required"),
        ("claude", {}, "probe_failed"),
        ("claude", [], "probe_failed"),
        ("claude", TIMEOUT, "probe_timeout"),
        ("claude", AUTH | {"email": "other@example.invalid"}, "account_mismatch"),
        ("t3", FileNotFoundError(), "t3_unavailable"),
        ("t3", ValueError(EMAIL), "t3_unavailable"),
        ("t3", TIMEOUT, "probe_timeout"),
        ("t3", report(notices=[EMAIL]), "t3_unavailable"),
        ("t3", report(accounts=[]), "account_mismatch"),
        ("t3", report(age=11), "quota_stale"),
        ("t3", report(age=-5), "quota_unverified"),
        ("t3", report(session=0), "quota_exhausted"),
        ("t3", report(weekly=0), "quota_exhausted"),
        ("t3", report(session="?"), "quota_unverified"),
    ],
)
def test_rejections_are_specific_and_sanitized(probes, probe, reply, reason):
    probes[probe] = reply
    result = claude()
    assert not result.verified
    assert result.reason == reason
    assert result.message and result.action
    assert "example.invalid" not in json.dumps(result.report())


def test_every_reason_has_diagnostics():
    for reason in p.Reason:
        result = p.Verification("Claude", reason, None)
        assert result.message and result.action
        assert "{" not in result.message + result.action


def test_unsupported_cli(probes, monkeypatch):
    monkeypatch.setattr(p, "supported", lambda name: name != "Claude")
    assert claude().reason == "unsupported_cli"


def test_supported_requires_every_flag(tmp_path, monkeypatch):
    binary = tmp_path / "claude"
    monkeypatch.setenv("PATH", str(tmp_path))
    for flags, expected in (
        ("--restricted --strict-mcp-config --tools", True),
        ("--tools", False),
    ):
        binary.write_text(f"#!{sys.executable}\nprint({flags!r})\n")
        binary.chmod(0o700)
        assert p.supported("Claude") is expected


@pytest.mark.parametrize(
    ("account", "limits", "reason"),
    [
        (None, {}, "not_signed_in"),
        ({"type": "apiKey"}, {}, "subscription_required"),
        ({"type": "chatgpt"}, {"rateLimitReachedType": "primary"}, "quota_exhausted"),
        ({"type": "chatgpt"}, {}, "probe_failed"),
    ],
)
def test_codex_rejections(tmp_path, monkeypatch, account, limits, reason):
    answers = {
        "initialize": {},
        "account/read": {"account": account},
        "account/rateLimits/read": {"rateLimits": limits},
    }
    binary = tmp_path / "codex"
    binary.write_text(
        f"#!{sys.executable}\nimport sys, json\nanswers = {answers!r}\n"
        "if '--help' in sys.argv:\n"
        "    sys.exit(print('--ignore-user-config --sandbox --ephemeral'))\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    if 'id' in req:\n"
        "        reply = {'id': req['id'], 'result': answers[req['method']]}\n"
        "        print(json.dumps(reply), flush=True)\n"
    )
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    missing, codex = p.verify_providers()
    assert missing.reason == "cli_missing"
    assert codex.reason == reason


def configure(tmp_path, monkeypatch, text):
    path = tmp_path / "private-config.toml"
    path.write_text(text)
    monkeypatch.setenv("AGENT_LAB_CONFIG", str(path))


def test_execution_freshness_is_configurable(probes, tmp_path, monkeypatch):
    probes["t3"] = report(age=20)
    stale = provider_health()[0]
    assert stale.reason == "quota_stale"
    assert "20 min old" in stale.message and "under 10 min" in stale.message

    configure(tmp_path, monkeypatch, "[freshness]\nexecution_max_age_minutes = 30")
    assert provider_health()[0].verified
    probes["t3"] = report(age=31)
    assert provider_health()[0].reason == "quota_stale"


def test_freshness_default_and_bounds(tmp_path, monkeypatch):
    freshness = load_config().freshness
    assert freshness.execution_max_age_minutes == 10
    assert freshness.max_age_minutes == 60
    for value in ("0", "-1", "61", "inf", "true"):
        configure(
            tmp_path, monkeypatch, f"[freshness]\nexecution_max_age_minutes = {value}"
        )
        with pytest.raises(ConfigError, match="execution_max_age_minutes"):
            load_config()


def test_health_tool(probes, task):
    queue, item = task
    probes["t3"] = report(age=15)
    result = asyncio.run(mcp_server.get_provider_health())
    assert result["ok"]
    assert [
        (r["provider"], r["verified"], r["reason"]) for r in result["providers"]
    ] == [
        ("Claude", False, "quota_stale"),
        ("Codex", False, "cli_missing"),
    ]
    text = json.dumps(result)
    assert EMAIL not in text and "/private/path" not in text
    assert queue.list() == [item]


def test_invalid_config_hides_path(probes, task, tmp_path, monkeypatch):
    queue, item = task
    configure(tmp_path, monkeypatch, "[oops")
    health = asyncio.run(mcp_server.get_provider_health())
    assert health["error"]["code"] == "invalid_config"
    blocked = asyncio.run(mcp_server.request_execution(item["id"]))
    assert blocked["error"]["code"] == "dispatch_blocked"
    assert "private-config" not in json.dumps([health, blocked])
    assert queue.show(item["id"]) == item


def test_blocked_requests_explain_and_keep_task(probes, task, monkeypatch):
    queue, item = task
    probes["t3"] = report(age=15)
    monkeypatch.setattr(mcp_server.Registry, "selection", lambda *_: {})
    responses = {
        "repository_blocked": mcp_server.request_repository_task(
            item["id"], "demo", ["README.md"]
        ),
        "dispatch_blocked": mcp_server.request_execution(item["id"]),
    }
    for code, call in responses.items():
        error = asyncio.run(call)["error"]
        assert error["code"] == code
        assert error["message"].startswith("No verified provider. Claude: ")
        assert "15 min old" in error["message"]
        assert [r["reason"] for r in error["providers"]] == [
            "quota_stale",
            "cli_missing",
        ]
        assert EMAIL not in json.dumps(error)
    assert queue.show(item["id"]) == item
    assert Inbox(queue).snapshot()["items"] == []


def test_dashboard_note_explains_block(probes, task):
    queue, item = task
    inbox = Inbox(queue)
    request = inbox.submit(propose(queue, item["id"]))
    inbox.decide(request["id"], True)
    probes["t3"] = report(age=15)
    assert inbox.work_once(0, 0)
    row = inbox.snapshot()["items"][0]
    assert row["state"] == "blocked" and "15 min old" in row["note"]
    assert queue.show(item["id"]) == item


def test_strict_recommendation_settings(probes, task, tmp_path, monkeypatch):
    queue, item = task
    probes["t3"] = report(age=5)
    configure(
        tmp_path,
        monkeypatch,
        '[freshness]\nmax_age_minutes = 1\nstale_policy = "exclude"',
    )
    with pytest.raises(ValueError, match="exclude every verified provider"):
        propose(queue, item["id"])
    assert queue.show(item["id"]) == item
