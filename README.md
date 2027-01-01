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

## Recommendations

Rank the providers for a task using its type and the quota left on each one.

```bash
uv run agent-lab recommend "Fix the crash in the login endpoint"
uv run agent-lab recommend "Review this pull request" --json
uv run agent-lab recommend "Write unit tests" --config my-config.toml
```

The output lists ranked providers with their scores, remaining quotas and the
reasons behind them, then any excluded providers. Nothing is executed or
switched, and no AI API is called. Quotas come from the same cached T3 data as
`usage`, and `--timeout` works the same way. The same quotas, configuration and
time always give the same result.

### Classification

A task is classified as architecture, implementation, debugging, research,
testing, code review or documentation. The type with the most matching keywords
wins, and `task_priority` breaks ties. If nothing matches, the type is unknown
and providers are ranked by quota only.

### Scoring

Scores run from 0 to 100 and are a weighted average of these metrics.

| Metric | Default weight | Value |
| --- | --- | --- |
| Suitability | 40% | Configured preference for the task type |
| Session | 25% | Session quota left |
| Weekly | 25% | Weekly quota left |
| Reset | 10% | Higher when quotas reset sooner, averaged over known windows |

A metric with no data is left out and its weight is shared proportionally among
the others. A provider without a session limit is therefore scored on weights of
about 53% suitability, 33% weekly and 13% reset. Ties go to the higher
suitability, then alphabetical order. Several accounts for one provider are
ranked separately.

### Missing, stale and exhausted quotas

| Situation | Result |
| --- | --- |
| Session or weekly quota at 0% | Excluded as `exhausted` |
| Window reset since the last check | Cached value ignored, weight redistributed |
| No current value for any window | Excluded as `unavailable` |
| No weekly quota reported by T3 | Excluded as `unavailable` |
| Checked over 60 minutes ago, or at an unknown time | Ranked with a warning, or excluded as `stale` |

The command exits with status 1 if no provider is eligible, if T3 fails or if the
configuration is invalid. With `--json`, the report is still printed to stdout
when no provider is eligible. Other errors only go to stderr.

### Configuration

Defaults live in
[`default_config.toml`](src/agent_lab/recommendation/default_config.toml). The
suitability values are subjective starting points, not benchmark results. To
change settings, pass a file with just the values you want to override.

```toml
[weights]
suitability = 60

[freshness]
max_age_minutes = 30
stale_policy = "exclude"

[providers.codex]
documentation = 90
```

Tables are merged with the defaults, while lists such as keywords are replaced.
Weights are relative and need not add up to 100.

## Persistent task queue

Tasks are stored locally in SQLite at `~/.agent-lab/tasks.sqlite3`. Set
`AGENT_LAB_DB_PATH` to use another database. SQLite WAL mode and immediate
write transactions protect updates and claims when multiple CLI processes use
the queue.

```bash
uv run agent-lab task add "Review the latest changes" --priority 10
uv run agent-lab task list
uv run agent-lab task list --status pending --json
uv run agent-lab task show 3b4f...
uv run agent-lab task cancel 3b4f...
uv run agent-lab task retry 3b4f...
uv run agent-lab task next
```

Priority is an integer; larger values are claimed first, with creation time
breaking ties. `task next` applies the intelligent recommendation engine to the
claimed task's description and current quota data. It atomically changes the
task from `pending` to `running` and records the recommended and assigned
provider. It does not start an agent. Add `--json` to add, list, show, cancel
or retry; `task next --json` returns JSON too. Failed or cancelled tasks can be
retried, which increments the retry count and clears prior result and error
values.

Each task includes a UUID, description, priority, status, recommended and
assigned providers, UTC creation and update timestamps, retry count, result,
and error. Supported states are `pending`, `running`, `completed`, `failed`,
and `cancelled`.

## Supervised execution on macOS and Linux

Start with a new, non-sensitive task. Commands below use an isolated queue.
Keep the same terminal open and replace TASK_ID with the full ID printed by add.

```bash
export AGENT_LAB_DB_PATH="$(mktemp -d)/smoke.sqlite3"
uv run agent-lab task add "Explain cache eviction in three sentences"
uv run agent-lab execute TASK_ID --timeout 120
uv run agent-lab task show TASK_ID
unset AGENT_LAB_DB_PATH
```

Read the task and provider before typing RUN. The provider receives the task
description and can consume subscription quota. No fallback to an API key
is configured. Do not put secrets in descriptions. Results (up to 64,000
characters) are local plaintext visible to clients with queue access. Treat
agent output as untrusted. Use a trusted host, CLI installation and MCP client.

For T3, restart the agent session and ask it to call `execute_task` with a
specific pending task ID. The MCP client must support interactive form
elicitation and show it to a human. A missing or declined response blocks the
launch. There is no model-supplied approval parameter. If forms are unavailable,
use the interactive CLI on the same host and database. Keep the host awake.
The provider runs in a child process, not a new T3 thread. Use `get_task` for
results. Client disconnects may leave an approved worker running.

- One launch per approval, expiring after two minutes. The provider is selected
  again after approval. Changed routing or a changed task requires fresh approval.
  Use `preview_next_task` for discovery. Do not use `task next` before execution.
  That legacy command claims a task for manual work and never launches an agent.
- Dispatch checks supported CLI flags, subscription login and both quota windows.
  Codex uses its local app-server account and rate-limit RPCs for a fresh reading.
  Claude uses a matching claude.ai login and T3 account. T3 only exposes cached
  limits, so we poll again after one second for a newer reading and skip Claude
  if still stale. Refresh usage in T3 if necessary. Dispatch rejects readings
  ten minutes old, future checks, expired resets, unknown or depleted windows.
  A full unused session can omit its reset. Antigravity remains preview-only.
  Advisory rankings can therefore differ from execution. Probes cannot guarantee
  successful inference. Unsupported CLI versions are skipped.
- This version produces advisory text in a temporary directory. Claude uses
  restricted print mode with built-in and MCP tools denied. Codex uses ephemeral
  read-only exec with shell disabled and user config ignored. No project is
  mounted for edits. These controls are not an OS isolation boundary. Use only
  trusted local configurations. Approvals authorize the prompt, not deployments,
  purchases, repository changes or external actions.
- SQLite atomically claims the reviewed task version per ID. Different IDs
  represent distinct jobs even with identical descriptions. There is no automatic
  retry. Failed or cancelled tasks allow two explicit retries, each requiring
  new approval. Timeout covers the provider run (1–300 seconds, default 120),
  separate from bounded probes and approval. Cancellation or timeout kills
  the local process group. Remote processing may already have consumed quota.
  A hard host crash can leave an active_runs marker. Never blindly requeue it.
  Verify the worker stopped and inspect the outcome before manual recovery.

## Local MCP server

The project includes a local MCP server built with the official Python MCP SDK
and FastMCP. It uses stdio, reads quotas through the existing T3 collector,
uses the existing recommendation engine and works with the existing SQLite
queue. It uses no HTTP listener.

Install project dependencies, then start it directly with:

```bash
uv sync
uv run agent-lab mcp
```

The MCP server provides `get_usage`, `recommend_agent`, `create_task`,
`list_tasks`, `get_task`, `cancel_task`, `retry_task`, `preview_next_task`, and `execute_task`.
The preview tool ranks the highest-priority pending task without changing its
status. Responses are structured JSON. Quota responses contain provider names,
plans, percentages and reset/check times; account email addresses and raw T3
account records are never returned.

The server process needs `uv` on `PATH`, access to the repository and the `t3`
CLI with usage access configured. It uses `~/.agent-lab/tasks.sqlite3` by
default. If you use `AGENT_LAB_DB_PATH`, pass the same value in the MCP server's
environment so MCP tools see the same queue as the CLI.

### T3 Code

Open **Settings → Tools → Add server**, choose a command server, and use
`uv` as the command. Add these arguments, replacing the project path with its
absolute path:

```text
run
--project
/absolute/path/to/agent-lab
agent-lab
mcp
```

T3 Code can also store this under `mcpServers` in its settings:

```json
{
  "mcpServers": {
    "agent-lab": {
      "command": "uv",
      "args": [
        "run", "--project", "/absolute/path/to/agent-lab",
        "agent-lab", "mcp"
      ]
    }
  }
}
```

### Claude Code

Register it for all projects with the Claude Code CLI:

```bash
claude mcp add --scope user agent-lab -- \
  uv run --project /absolute/path/to/agent-lab agent-lab mcp
claude mcp list
```

Use `/mcp` inside Claude Code to check the connection.

### Codex

Add this entry to `~/.codex/config.toml`, replacing the project path:

```toml
[mcp_servers.agent-lab]
command = "uv"
args = ["run", "--project", "/absolute/path/to/agent-lab", "agent-lab", "mcp"]
```

Use `codex mcp list` to verify it is configured. The same stdio command can
be registered in other MCP-compatible clients.

For client configuration details, see the [T3 Code MCP docs](https://t3.codes/docs/tools),
[Claude Code MCP docs](https://code.claude.com/docs/en/mcp), and
[Codex configuration reference](https://developers.openai.com/codex/config-reference/).

## Architecture

The framework is meant to run agents across several AI providers, using the
quota left on each subscription to decide where work goes. It is planned as
layers, each depending only on the ones below it:

| Layer | Responsibility | Status |
| --- | --- | --- |
| Orchestration | Persistent queue and task assignment | Queue and supervised text execution implemented |
| Recommendation (`agent_lab.recommendation`) | Classify tasks and rank providers, without running anything | Implemented |
| Providers | Read subscription quotas via T3 Code | Quotas implemented |
| Models (`agent_lab.models`) | Validated data types shared by every layer | Implemented |

The collector in `agent_lab.t3` translates T3 responses into shared models.
The recommendation engine takes those models, a configuration and the current
time, and does no I/O beyond loading its configuration. The CLI in `agent_lab.cli`
connects the two and renders the output. Tests use synthetic fixtures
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
| `checked_at` | `datetime` | Timezone required; converted to UTC |

Session percentage and all timestamps may be `None`. All field keys are required and unknown fields are rejected.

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
    checked_at=datetime(2030, 1, 1, 12, tzinfo=UTC),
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
