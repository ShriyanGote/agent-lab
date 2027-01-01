# agent-lab

A Python-based AI agent orchestration framework.

**Status:** early scaffold. The only thing implemented so far is the provider
quota data model. There are no external API integrations, and no API keys are
needed.

## Architecture

The framework is meant to run agents across several AI providers, using the
quota left on each subscription to decide where work goes. It is planned as
layers, each depending only on the ones below it:

| Layer | Responsibility | Status |
| --- | --- | --- |
| Orchestration | Choose a provider for each task and run agents | Planned |
| Providers | Fetch quota and call models, one adapter per provider | Planned |
| Models (`agent_lab.models`) | Validated data types shared by every layer | Implemented |

Models do no I/O. Provider adapters will translate each provider's response into
these shared types, so orchestration code never handles provider-specific formats
and can be tested with mock data.

### Layout

```text
src/agent_lab/
└── models/
    └── quota.py      # ProviderQuota
tests/
└── test_quota.py     # Unit tests using mock data
```

### `ProviderQuota`

An immutable snapshot of the usage left on one provider subscription.

| Field | Type | Rules |
| --- | --- | --- |
| `provider_name` | `str` | Not blank |
| `subscription_plan` | `str` | Not blank |
| `session_remaining_percent` | `float` | 0 (exhausted) to 100 (unused) |
| `weekly_remaining_percent` | `float` | 0 (exhausted) to 100 (unused) |
| `session_resets_at` | `datetime` | Timezone required; converted to UTC |
| `weekly_resets_at` | `datetime` | Timezone required; converted to UTC |

All fields are required and unknown fields are rejected.

```python
from datetime import UTC, datetime

from agent_lab.models import ProviderQuota

quota = ProviderQuota(
    provider_name="mock-provider",
    subscription_plan="pro",
    session_remaining_percent=62.5,
    weekly_remaining_percent=80,
    session_resets_at=datetime(2030, 1, 1, 17, tzinfo=UTC),
    weekly_resets_at=datetime(2030, 1, 7, tzinfo=UTC),
)
print(quota.model_dump_json(indent=2))
```

## Development

Requires [uv](https://docs.astral.sh/uv/), which installs Python 3.12 if needed.

```bash
uv sync                  # Install dependencies
uv run pytest            # Run tests
uv run ruff check .      # Lint
uv run ruff format .     # Format
```
