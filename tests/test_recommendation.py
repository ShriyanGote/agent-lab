import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from agent_lab.cli import main
from agent_lab.models import ProviderQuota
from agent_lab.recommendation import (
    ConfigError,
    TaskType,
    classify,
    load_config,
    recommend,
)
from agent_lab.t3 import UsageError

NOW = datetime(2030, 1, 1, 12, tzinfo=UTC)
CONFIG = load_config()


def quota(name="Claude", session=80, weekly=60, **overrides):
    return ProviderQuota(
        **{
            "provider_name": name,
            "subscription_plan": "Pro",
            "session_remaining_percent": session,
            "weekly_remaining_percent": weekly,
            "session_resets_at": None
            if session is None
            else NOW + timedelta(hours=2.5),
            "weekly_resets_at": NOW + timedelta(hours=42),
            "checked_at": NOW - timedelta(minutes=5),
        }
        | overrides
    )


def run(*quotas, task="Implement a feature", config=CONFIG):
    return recommend(task, quotas, config, NOW)


def configure(tmp_path, text):
    path = tmp_path / "config.toml"
    path.write_text(text)
    return load_config(path)


# Classification


@pytest.mark.parametrize(
    ("task", "expected"),
    [
        ("Design a scalable system", "architecture"),
        ("Implement the export endpoint", "implementation"),
        ("Debug the crash on startup", "debugging"),
        ("Research alternatives to Redis", "research"),
        ("Write unit tests for the parser", "testing"),
        ("Review this pull request", "code_review"),
        ("Update the README", "documentation"),
        ("FIX THE BUG", "debugging"),
        ("add unit\n tests", "testing"),
        # Most matches wins over priority
        ("Fix a typo in the README", "documentation"),
        # Equal matches use priority
        ("Add documentation", "documentation"),
    ],
)
def test_classify(task, expected):
    assert classify(task, CONFIG).task_type == expected


def test_classify_matches_whole_words_only():
    result = classify("The latest address prefixes", CONFIG)
    assert result.task_type is None
    assert result.matched_keywords == []


def test_classification_rules_are_configurable(tmp_path):
    config = configure(
        tmp_path, '[keywords]\nresearch = ["C++", "spike", "Spike", "a.b"]'
    )
    result = classify("Spike on C++ and axb", config)
    assert result.task_type == TaskType.RESEARCH
    assert result.matched_keywords == ["c++", "spike"]


# Scoring


def test_score_uses_configured_weights():
    (item,) = run(quota()).ranked
    # Suitability 90, session 80, weekly 60, reset mean(50, 75)
    assert item.score == 77.25
    assert {name: m.weight for name, m in item.metrics.items()} == {
        "suitability": 0.4,
        "session": 0.25,
        "weekly": 0.25,
        "reset": 0.1,
    }
    assert item.metrics["reset"].value == 62.5


def test_missing_session_is_normalized_not_penalized(tmp_path):
    (item,) = run(quota(session=None)).ranked
    assert item.metrics["session"] is None
    assert item.score == pytest.approx((90 * 40 + 60 * 25 + 75 * 10) / 75, abs=0.01)
    total = sum(m.weight for m in item.metrics.values() if m)
    assert total == pytest.approx(1, abs=0.001)  # Reported weights are rounded.
    assert any("Session quota not reported" in line for line in item.explanation)
    # With every available metric perfect, a missing one costs nothing.
    config = configure(tmp_path, "[providers.antigravity]\nimplementation = 100")
    perfect = quota("Antigravity", None, 100, weekly_resets_at=None)
    assert run(perfect, config=config).ranked[0].score == 100


def test_missing_reset_time_is_normalized():
    (item,) = run(quota(session_resets_at=None, weekly_resets_at=None)).ranked
    assert item.metrics["reset"] is None
    assert item.score == pytest.approx((90 * 40 + 80 * 25 + 60 * 25) / 90, abs=0.01)


def test_sooner_reset_scores_higher():
    soon = quota(subscription_plan="soon", weekly_resets_at=NOW + timedelta(hours=1))
    late = quota(subscription_plan="late", weekly_resets_at=NOW + timedelta(days=30))
    result = run(late, soon)
    assert [i.quota.subscription_plan for i in result.ranked] == ["soon", "late"]
    # Resets beyond the window length are clamped to 0, not negative.
    assert result.ranked[1].metrics["reset"].value == 25


def test_unknown_task_ranks_by_quota_only():
    result = run(quota("Claude", 10, 10), quota("Codex", 90, 90), task="Hello")
    assert result.classification.task_type is None
    assert result.recommended == "Codex"
    assert result.ranked[0].metrics["suitability"] is None


def test_ranking_is_independent_of_input_order():
    quotas = [quota("Claude"), quota("Codex"), quota("Antigravity")]
    result = run(*quotas)
    assert result == run(*reversed(quotas))
    assert [(i.rank, i.provider) for i in result.ranked] == [
        (1, "Codex"),
        (2, "Claude"),
        (3, "Antigravity"),
    ]


def test_ties_are_alphabetical():
    result = run(quota("Codex"), quota("Claude"), task="Hello")
    assert result.ranked[0].score == result.ranked[1].score
    assert result.recommended == "Claude"


# Exclusions and data quality


@pytest.mark.parametrize(
    ("session", "weekly", "window"),
    [(0, 50, "Session"), (50, 0, "Weekly"), (None, 0, "Weekly")],
)
def test_exhausted_provider_is_excluded(session, weekly, window):
    result = run(quota("Claude", session, weekly), quota("Codex", 1, 1))
    assert result.recommended == "Codex"
    excluded = {item.provider: item for item in result.excluded}["Claude"]
    assert excluded.reason == "exhausted"
    assert excluded.explanation.startswith(f"{window} quota is exhausted, resets in")


def test_exhausted_window_that_has_reset_is_not_excluded():
    (item,) = run(quota(session=0, session_resets_at=NOW)).ranked
    assert item.metrics["session"] is None
    assert any("reset since the last check" in line for line in item.explanation)


def test_no_current_window_is_unavailable():
    result = run(quota(session=None, weekly_resets_at=NOW - timedelta(hours=1)))
    assert result.recommended is None
    assert {i.provider: i.reason for i in result.excluded}["Claude"] == "unavailable"


def test_unreported_providers_are_listed_as_unavailable():
    result = run(quota("Claude"))
    assert [(i.provider, i.reason) for i in result.excluded] == [
        ("Antigravity", "unavailable"),
        ("Codex", "unavailable"),
    ]


def test_unconfigured_provider_is_excluded():
    result = run(quota("Other"))
    assert not result.ranked
    assert "Other" in [item.provider for item in result.excluded]


@pytest.mark.parametrize(
    ("checked_at", "stale"),
    [
        (NOW - timedelta(minutes=60), False),
        (NOW - timedelta(minutes=61), True),
        (NOW + timedelta(minutes=1), False),
        (None, True),
    ],
)
def test_stale_data(tmp_path, checked_at, stale):
    item = quota(checked_at=checked_at)
    (ranked,) = run(item).ranked
    assert ranked.stale is stale
    assert any("Warning" in line for line in ranked.explanation) is stale

    strict = configure(tmp_path, '[freshness]\nstale_policy = "exclude"')
    result = run(item, config=strict)
    assert bool(result.ranked) is not stale
    reasons = {i.provider: i.reason for i in result.excluded}
    assert reasons.get("Claude") == ("stale" if stale else None)


def test_no_metric_with_positive_weight(tmp_path):
    config = configure(tmp_path, "[weights]\nsuitability = 0\nweekly = 0\nreset = 0")
    result = run(quota(session=None), config=config)
    assert not result.ranked


# Configuration


def test_default_weights():
    assert CONFIG.weights.model_dump() == {
        "suitability": 40,
        "session": 25,
        "weekly": 25,
        "reset": 10,
    }
    assert set(CONFIG.providers) == {"claude", "codex", "antigravity"}


def test_partial_config_changes_only_named_values(tmp_path):
    config = configure(tmp_path, "[providers.claude]\nimplementation = 100")
    assert config.providers["claude"][TaskType.IMPLEMENTATION] == 100
    assert config.providers["claude"][TaskType.TESTING] == 85
    assert config.weights == CONFIG.weights
    assert run(quota("Claude"), quota("Codex"), config=config).recommended == "Claude"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[weights", "Invalid TOML"),
        ("[weights]\nsession = -1", "weights.session"),
        ("[weights]\nsession = nan", "weights.session"),
        ("[weights]\nsession = true", "weights.session"),
        ("[weights]\nspeed = 1", "weights.speed"),
        (
            "[weights]\nsuitability = 0\nsession = 0\nweekly = 0\nreset = 0",
            "at least one weight",
        ),
        ("[providers.claude]\ntesting = 101", "providers.claude.testing"),
        ("[providers.other]\ntesting = 1", "providers.other"),
        ('[keywords]\ntesting = [" "]', "keywords.testing"),
        ('[freshness]\nstale_policy = "ignore"', "freshness.stale_policy"),
        ('task_priority = ["testing"]', "task_priority"),
        ("weights = 1", "weights"),
    ],
)
def test_invalid_config(tmp_path, text, message):
    with pytest.raises(ConfigError, match=message):
        configure(tmp_path, text)


def test_missing_config_file(tmp_path):
    with pytest.raises(ConfigError, match="Could not read"):
        load_config(tmp_path / "missing.toml")


# CLI


@pytest.fixture
def collect():
    with (
        patch("agent_lab.cli._now", return_value=NOW),
        patch("agent_lab.cli.collect_usage") as mock,
    ):
        mock.return_value = [
            quota("Claude"),
            quota("Codex", session=0),
            quota("Antigravity", session=None),
        ]
        yield mock


def test_cli_text(collect, capsys):
    assert main(["recommend", "Implement a feature", "--timeout", "3"]) == 0
    collect.assert_called_once_with(3)
    out = capsys.readouterr().out
    assert "Task type: implementation (matched: implement, feature)" in out
    assert "Recommended: Claude" in out
    rows = [line.split() for line in out.splitlines()]
    assert ["2", "Antigravity", "Pro", "72.7", "-", "60%"] in rows
    assert ["1", "Claude", "Pro", "77.2", "80%", "60%"] in rows
    assert "Codex (exhausted): Session quota is exhausted, resets in 2h 30m" in out


def test_cli_json(collect, capsys):
    assert main(["recommend", "--json", "Implement a feature"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["recommended"] == "Claude"
    assert data["classification"]["task_type"] == "implementation"
    assert data["ranked"][0]["score"] == 77.25
    assert data["ranked"][0]["quota"]["weekly_remaining_percent"] == 60
    assert data["ranked"][1]["metrics"]["session"] is None
    assert data["excluded"][0]["reason"] == "exhausted"


def test_cli_no_eligible_provider(collect, capsys):
    collect.return_value = [quota(weekly=0)]
    assert main(["recommend", "--json", "Hello"]) == 1
    out, err = capsys.readouterr()
    assert json.loads(out)["recommended"] is None
    assert "No provider" in err


def test_cli_collector_error(collect, capsys):
    collect.side_effect = UsageError("T3 is down")
    assert main(["recommend", "--json", "Hello"]) == 1
    out, err = capsys.readouterr()
    assert not out
    assert "T3 is down" in err


def test_cli_config(collect, capsys, tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("[weights]\nsuitability = -1")
    assert main(["recommend", "Hello", "--config", str(path)]) == 1
    assert "weights.suitability" in capsys.readouterr().err
    collect.assert_not_called()


def test_cli_blank_task(collect, capsys):
    with pytest.raises(SystemExit) as error:
        main(["recommend", "  "])
    assert error.value.code == 2
    assert "must not be blank" in capsys.readouterr().err
