# agent-lab

A Python-based AI agent orchestration framework.

## Subscription usage

Install [uv](https://docs.astral.sh/uv/) and T3 Code with the `t3` CLI on
your PATH. Start the local T3 server, sign in to your providers and enable
usage access. From the repository root run

```bash
uv run agent-lab usage
uv run agent-lab usage --timeout 30
```

The command reads cached data from `t3 usage limits` with a default timeout
of 15 seconds. It shows remaining percentages and UTC reset times for Claude,
Codex and Antigravity. A dash means the value was unavailable. An unused
Claude session may have no reset time, and Antigravity may only report weekly
usage. A missing plan appears as `Unknown`.

Each account with a weekly limit gets one row. For each period, the collector
prefers account-wide windows and shows the lowest remaining percentage among
equally specific windows. If no supported weekly limits are available, or T3
fails, the command prints an error to stderr and exits with status 1.
Run `t3 usage limits` locally to diagnose server or sign-in issues. Its raw
output can contain account details.

## Persistent task queue

Tasks are stored locally in SQLite at `~/.agent-lab/tasks.sqlite3`. Set
`AGENT_LAB_DB_PATH` to use another database, which is useful for isolated
projects and tests. SQLite WAL mode and immediate write transactions protect
updates and task claims when multiple CLI processes use the queue.

```bash
agent-lab task add "Review the latest changes" --priority 10
agent-lab task list
agent-lab task list --status pending --json
agent-lab task show 3b4f...
agent-lab task cancel 3b4f...
agent-lab task retry 3b4f...
agent-lab task next
```

Priority is an integer; larger values are claimed first, with creation time
breaking ties. `task next` collects quotas, recommends the provider with the
most weekly quota (session quota breaks ties), and atomically changes the
selected task from `pending` to `running`. It records both the recommendation
and assignment but does not start an agent. Add `--json` to add, list, show,
cancel or retry; `task next --json` returns JSON too. Failed or cancelled tasks
can be retried, which increments the retry count and clears previous result
and error values.

Each task includes a UUID, description, priority, status, recommended and
assigned providers, UTC creation and update timestamps, retry count, result,
and error. Supported states are `pending`, `running`, `completed`, `failed`,
and `cancelled`.

## Architecture

The framework is meant to run agents across several AI providers, using the
quota left on each subscription to decide where work goes. It is planned as
layers, each depending only on the ones below it:

| Layer | Responsibility | Status |
| --- | --- | --- |
| Orchestration | Persistent queue and quota-based provider recommendation | Queue implemented; agent execution planned |
| Providers | Read subscription quotas via T3 Code | Quotas implemented |
| Models (`agent_lab.models`) | Validated data types shared by every layer | Implemented |

The collector in `agent_lab.t3` translates T3 responses into shared models.
The CLI in `agent_lab.cli` renders the table. Tests use synthetic fixtures
and mocked subprocess calls, so T3 is only needed for live usage.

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

Session percentage and both reset times may be `None`. All field keys are required and unknown fields are rejected.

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
