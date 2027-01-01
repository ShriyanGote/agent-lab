"""Provider recommendation from current quota snapshots."""

from .models import ProviderQuota


def recommend_provider(quotas: list[ProviderQuota]) -> str:
    """Choose the provider with the most remaining quota.

    Weekly quota is the primary signal. Session quota breaks ties, with an
    unavailable session value treated as neutral. Input order breaks remaining
    ties, making recommendations stable and predictable.
    """
    if not quotas:
        raise ValueError("At least one provider quota is required.")
    selected = max(
        enumerate(quotas),
        key=lambda pair: (
            pair[1].weekly_remaining_percent,
            pair[1].session_remaining_percent
            if pair[1].session_remaining_percent is not None
            else -1,
            -pair[0],
        ),
    )[1]
    return selected.provider_name
