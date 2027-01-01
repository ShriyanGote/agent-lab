"""Provider quota model."""

from datetime import UTC, datetime
from typing import Annotated

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
)


def _to_utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


NonEmptyStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Percentage = Annotated[float, Field(ge=0, le=100, allow_inf_nan=False)]
UtcDatetime = Annotated[AwareDatetime, AfterValidator(_to_utc)]


class ProviderQuota(BaseModel):
    """Immutable snapshot of the usage left on one provider subscription.

    Percentages run from 0 (exhausted) to 100 (unused). Reset timestamps must
    include a timezone and are normalized to UTC.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider_name: NonEmptyStr
    subscription_plan: NonEmptyStr
    session_remaining_percent: Percentage | None
    weekly_remaining_percent: Percentage
    session_resets_at: UtcDatetime | None
    weekly_resets_at: UtcDatetime | None
