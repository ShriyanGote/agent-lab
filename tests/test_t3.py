import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_lab.cli import main
from agent_lab.t3 import UsageError, collect_usage


def account(name):
    path = Path(__file__).parent / "fixtures" / f"{name}.json"
    return json.loads(path.read_text())["accounts"][0]


@pytest.fixture
def run():
    with patch("agent_lab.t3.subprocess.run") as mock:
        mock.return_value.stdout = json.dumps(
            {"accounts": [account(name) for name in ("claude", "codex", "antigravity")]}
        )
        yield mock


def test_collect(run):
    claude, codex, anti = collect_usage(3.5)
    run.assert_called_once_with(
        ["t3", "usage", "limits"],
        capture_output=True,
        text=True,
        timeout=3.5,
        check=True,
    )
    assert claude.provider_name == "Claude"
    assert claude.session_remaining_percent == 100
    assert claude.session_resets_at is None
    assert claude.weekly_remaining_percent == 72
    assert codex.subscription_plan == "Plus"
    assert codex.session_remaining_percent == 0
    assert codex.weekly_remaining_percent == 42.5
    assert codex.session_resets_at == datetime(2030, 1, 1, 17, tzinfo=UTC)
    assert codex.weekly_resets_at == datetime(2030, 1, 7, 17, tzinfo=UTC)
    assert anti.session_remaining_percent is anti.session_resets_at is None
    assert anti.weekly_remaining_percent == 65
    assert anti.weekly_resets_at is None
    assert anti.checked_at == datetime(2030, 1, 1, 11, 55, tzinfo=UTC)


def test_multiple_windows(run):
    item = account("claude")
    item.pop("plan")
    windows = item["limits"]["windows"]
    windows.extend(
        [
            dict(windows[1], remainingPercent=60),
            dict(windows[1], remainingPercent=1, modelIds=["mock"]),
        ]
    )
    run.return_value.stdout = json.dumps({"accounts": [{"driver": "other"}, item]})
    (quota,) = collect_usage()
    assert quota.weekly_remaining_percent == 60
    assert quota.subscription_plan == "Unknown"


def test_account_without_limits_does_not_hide_others(run):
    accounts = [{"driver": "claude", "limits": None}, {"driver": "antigravity"}]
    run.return_value.stdout = json.dumps({"accounts": [*accounts, account("codex")]})
    (quota,) = collect_usage()
    assert quota.provider_name == "Codex"


def test_missing_check_time(run):
    item = account("codex")
    del item["limits"]["checkedAt"]
    run.return_value.stdout = json.dumps({"accounts": [item]})
    (quota,) = collect_usage()
    assert quota.checked_at is None


@pytest.mark.parametrize("value", [-1, 101, True, None])
def test_bad_percentage(run, value):
    item = account("codex")
    item["limits"]["windows"][0]["remainingPercent"] = value
    run.return_value.stdout = json.dumps({"accounts": [item]})
    with pytest.raises(UsageError, match="Invalid"):
        collect_usage()


@pytest.mark.parametrize(
    "output",
    [
        "garbage",
        "{}",
        "null",
        '{"accounts":[]}',
        '{"accounts":[{"driver":"codex","limits":{"windows":[]}}]}',
    ],
)
def test_invalid_or_unavailable(run, output):
    run.return_value.stdout = output
    with pytest.raises(UsageError):
        collect_usage()


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf")])
def test_invalid_timeout(run, timeout):
    with pytest.raises(UsageError, match="Timeout"):
        collect_usage(timeout)
    run.assert_not_called()


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (FileNotFoundError(), "PATH"),
        (PermissionError(), "Could not run"),
        (subprocess.TimeoutExpired("t3", 5), "timed out"),
        (
            subprocess.CalledProcessError(1, "t3", stderr="Unauthorized private"),
            "authentication",
        ),
        (subprocess.CalledProcessError(2, "t3", stderr="private"), "status 2"),
    ],
)
def test_cli_errors(run, capsys, failure, message):
    run.side_effect = failure
    assert main(["usage"]) == 1
    out, err = capsys.readouterr()
    assert not out
    assert message in err
    assert "private" not in err


def test_table(run, capsys):
    assert main(["usage", "--timeout", "2"]) == 0
    assert run.call_args.kwargs["timeout"] == 2
    header, claude, codex, anti = capsys.readouterr().out.splitlines()
    assert "Weekly left" in header
    assert "Claude" in claude and "100%" in claude
    assert "Codex" in codex and "42.5%" in codex
    assert anti.split() == ["Antigravity", "Pro", "-", "-", "65%", "-"]
