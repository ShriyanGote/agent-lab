"""Rank providers for a task from quota snapshots.

Everything here is a pure function of its arguments, including the clock.
"""

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict

from ..models import ProviderQuota
from ..models.quota import UtcDatetime
from .classifier import Classification, classify
from .config import RecommendationConfig, TaskType

MetricName = Literal["suitability", "session", "weekly", "reset"]


class _Result(BaseModel):
    model_config = ConfigDict(frozen=True)


class Metric(_Result):
    """A 0 to 100 value and its share (0 to 1) of the normalized weights."""

    value: float
    weight: float


class RankedProvider(_Result):
    rank: int
    provider: str
    score: float
    metrics: dict[MetricName, Metric | None]
    quota: ProviderQuota
    stale: bool
    explanation: list[str]


class ExcludedProvider(_Result):
    provider: str
    reason: Literal["exhausted", "stale", "unavailable"]
    quota: ProviderQuota | None
    explanation: str


class Recommendation(_Result):
    task: str
    classification: Classification
    generated_at: UtcDatetime
    recommended: str | None
    ranked: list[RankedProvider]
    excluded: list[ExcludedProvider]


def _duration(delta: timedelta) -> str:
    minutes = max(0, int(delta.total_seconds() // 60))
    days, minutes = divmod(minutes, 24 * 60)
    hours, minutes = divmod(minutes, 60)
    if days:
        return f"{days}d {hours}h"
    return f"{hours}h {minutes}m" if hours else f"{minutes}m"


def _staleness(
    quota: ProviderQuota, config: RecommendationConfig, now: datetime
) -> str | None:
    if quota.checked_at is None:
        return "Quota data has no check time, so its freshness is unknown"
    age = now - quota.checked_at
    if age > timedelta(minutes=config.freshness.max_age_minutes):
        return f"Quota data is stale, last checked {_duration(age)} ago"
    return None


def _evaluate(
    quota: ProviderQuota,
    task: TaskType | None,
    config: RecommendationConfig,
    now: datetime,
) -> RankedProvider | ExcludedProvider:
    def exclude(reason, explanation: str) -> ExcludedProvider:
        return ExcludedProvider(
            provider=quota.provider_name,
            reason=reason,
            quota=quota,
            explanation=explanation,
        )

    suitability = config.providers.get(quota.provider_name.lower())
    if suitability is None:
        return exclude("unavailable", "No preferences are configured")

    values: dict[MetricName, float | None] = dict.fromkeys(
        ("suitability", "session", "weekly", "reset")
    )
    notes = []
    if task is None:
        notes.append("Task type unknown, so suitability was not scored")
    else:
        values["suitability"] = suitability[task]
        notes.append(f"Suitability for {task.label}: {suitability[task]:g}/100")

    resets = []
    for name, remaining, reset, hours in (
        (
            "session",
            quota.session_remaining_percent,
            quota.session_resets_at,
            config.windows.session_hours,
        ),
        (
            "weekly",
            quota.weekly_remaining_percent,
            quota.weekly_resets_at,
            config.windows.weekly_hours,
        ),
    ):
        label = name.capitalize()
        if remaining is None:
            notes.append(f"{label} quota not reported, weight redistributed")
            continue
        if reset is not None and reset <= now:
            # The cached figure describes a window that has already ended.
            notes.append(
                f"{label} quota reset since the last check, weight redistributed"
            )
            continue
        until = f", resets in {_duration(reset - now)}" if reset else ""
        if remaining == 0:
            return exclude("exhausted", f"{label} quota is exhausted{until}")
        values[name] = remaining
        notes.append(f"{label} quota: {remaining:g}% left{until}")
        if reset is not None:
            # Sooner is better, as spent quota is replenished earlier.
            share = (reset - now) / timedelta(hours=hours)
            resets.append(100 * (1 - min(share, 1)))

    if values["session"] is None and values["weekly"] is None:
        return exclude("unavailable", "No current quota data, refresh usage in T3 Code")
    stale = _staleness(quota, config, now)
    if stale and config.freshness.stale_policy == "exclude":
        return exclude("stale", stale)
    if stale:
        notes.append(f"Warning: {stale[0].lower()}{stale[1:]}")
    if resets:
        values["reset"] = sum(resets) / len(resets)
    else:
        notes.append("Reset time not reported, weight redistributed")

    weights = config.weights.model_dump()
    total = sum(weights[name] for name, value in values.items() if value is not None)
    if total == 0:
        return exclude("unavailable", "No data for any metric with a positive weight")
    metrics = {
        name: None
        if value is None
        else Metric(value=round(value, 2), weight=round(weights[name] / total, 4))
        for name, value in values.items()
    }
    score = sum(
        value * weights[name] / total
        for name, value in values.items()
        if value is not None
    )
    return RankedProvider(
        rank=0,  # Assigned once every provider is scored.
        provider=quota.provider_name,
        score=round(score, 2),
        metrics=metrics,
        quota=quota,
        stale=stale is not None,
        explanation=notes,
    )


def recommend(
    task: str,
    quotas: Iterable[ProviderQuota],
    config: RecommendationConfig,
    now: datetime,
) -> Recommendation:
    """Rank quotas for a task. Configured providers without one are excluded."""
    classification = classify(task, config)
    ranked, excluded = [], []
    for quota in quotas:
        result = _evaluate(quota, classification.task_type, config, now)
        (ranked if isinstance(result, RankedProvider) else excluded).append(result)

    def order(item: RankedProvider) -> tuple:
        suitability = item.metrics["suitability"]
        return (
            -item.score,
            -suitability.value if suitability else 0,
            item.provider,
            item.quota.subscription_plan,
        )

    ranked.sort(key=order)
    ranked = [
        item.model_copy(update={"rank": rank}) for rank, item in enumerate(ranked, 1)
    ]
    seen = {item.provider.lower() for item in [*ranked, *excluded]}
    excluded.extend(
        ExcludedProvider(
            provider=name.capitalize(),
            reason="unavailable",
            quota=None,
            explanation="No weekly quota data reported, check sign-in in T3 Code",
        )
        for name in config.providers
        if name not in seen
    )
    excluded.sort(key=lambda item: item.provider)
    return Recommendation(
        task=task,
        classification=classification,
        generated_at=now,
        recommended=ranked[0].provider if ranked else None,
        ranked=ranked,
        excluded=excluded,
    )
