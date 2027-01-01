from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from pydantic import ValidationError

from agent_lab.models import ProviderQuota

PERCENT_FIELDS = ["session_remaining_percent", "weekly_remaining_percent"]
TIMESTAMP_FIELDS = ["session_resets_at", "weekly_resets_at", "checked_at"]
TEXT_FIELDS = ["provider_name", "subscription_plan"]


@pytest.fixture
def quota_data() -> dict[str, Any]:
    """Mock quota data for a fictional provider."""
    return {
        "provider_name": "mock-provider",
        "subscription_plan": "pro",
        "session_remaining_percent": 62.5,
        "weekly_remaining_percent": 80,
        "session_resets_at": datetime(2030, 1, 1, 17, 0, tzinfo=UTC),
        "weekly_resets_at": datetime(2030, 1, 7, 0, 0, tzinfo=UTC),
        "checked_at": datetime(2030, 1, 1, 12, 0, tzinfo=UTC),
    }


def assert_rejected(data: dict[str, Any], field: str, error_type: str) -> None:
    """Assert validation fails for exactly one field and reason."""
    with pytest.raises(ValidationError) as exc_info:
        ProviderQuota.model_validate(data)
    errors = [(e["loc"], e["type"]) for e in exc_info.value.errors()]
    assert errors == [((field,), error_type)]


def test_valid_quota_exposes_all_fields(quota_data):
    assert ProviderQuota(**quota_data).model_dump() == quota_data


@pytest.mark.parametrize("field", PERCENT_FIELDS)
@pytest.mark.parametrize("value", [0, 100])
def test_percentage_bounds_are_inclusive(quota_data, field, value):
    quota = ProviderQuota(**quota_data | {field: value})
    assert getattr(quota, field) == value


@pytest.mark.parametrize("field", PERCENT_FIELDS)
@pytest.mark.parametrize(
    ("value", "error_type"),
    [
        (-0.1, "greater_than_equal"),
        (100.1, "less_than_equal"),
        (float("nan"), "finite_number"),
    ],
)
def test_invalid_percentage_is_rejected(quota_data, field, value, error_type):
    assert_rejected(quota_data | {field: value}, field, error_type)


@pytest.mark.parametrize("field", TIMESTAMP_FIELDS)
def test_naive_timestamp_is_rejected(quota_data, field):
    naive = quota_data[field].replace(tzinfo=None)
    assert_rejected(quota_data | {field: naive}, field, "timezone_aware")


@pytest.mark.parametrize("field", TIMESTAMP_FIELDS)
def test_timestamp_is_normalized_to_utc(quota_data, field):
    local = datetime(2030, 1, 1, 12, 0, tzinfo=timezone(timedelta(hours=-5)))
    value = getattr(ProviderQuota(**quota_data | {field: local}), field)
    assert value == datetime(2030, 1, 1, 17, 0, tzinfo=UTC)
    assert value.tzinfo is UTC


@pytest.mark.parametrize("field", TEXT_FIELDS)
def test_blank_text_is_rejected(quota_data, field):
    assert_rejected(quota_data | {field: "   "}, field, "string_too_short")


@pytest.mark.parametrize("field", list(ProviderQuota.model_fields))
def test_every_field_is_required(quota_data, field):
    del quota_data[field]
    assert_rejected(quota_data, field, "missing")


def test_unknown_field_is_rejected(quota_data):
    assert_rejected(quota_data | {"api_key": "x"}, "api_key", "extra_forbidden")


def test_quota_is_immutable(quota_data):
    quota = ProviderQuota(**quota_data)
    with pytest.raises(ValidationError, match="frozen"):
        quota.session_remaining_percent = 10


def test_json_round_trip(quota_data):
    quota = ProviderQuota(**quota_data)
    assert ProviderQuota.model_validate_json(quota.model_dump_json()) == quota
