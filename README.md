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

The `--config` option applies to one `recommend` run. To use a file everywhere,
including the MCP server, dashboard and execution, set `AGENT_LAB_CONFIG` to its
path. Use the same value for the MCP server and the dashboard, as different
settings can change routing after approval and block the run.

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

For native in-chat confirmations, restart the agent session and ask it to call `execute_task` with a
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
  if still stale. Dispatch rejects readings at least ten minutes old by default,
  future checks, expired resets, unknown or depleted windows.
  See [Provider verification](#provider-verification).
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

### Provider verification

Call the read-only `get_provider_health` MCP tool to check whether Claude and
Codex can run tasks now. It sends no prompt and leaves the queue unchanged.
Antigravity is not listed because it cannot execute tasks.

Each provider has `verified`, `reason`, `message`, `action` and `quota` fields.
If none can be verified, `repository_blocked` and `dispatch_blocked` errors
include the same details under `providers`, and the task stays pending. Account
emails and raw CLI output are never included.

| Reason | Meaning |
| --- | --- |
| `cli_missing` | The provider CLI is not on the PATH |
| `unsupported_cli` | The CLI lacks the flags needed for restricted runs |
| `not_signed_in` | A provider sign-in could not be confirmed |
| `subscription_required` | The CLI uses an API key or other non-subscription sign-in |
| `t3_unavailable` | T3 could not be read, or it reported a failed reading |
| `account_mismatch` | T3 does not list exactly one account matching the CLI sign-in |
| `quota_stale` | The reading is too old |
| `quota_window_ended` | A window has reset since the reading |
| `quota_exhausted` | A session or weekly limit is used up |
| `quota_unverified` | Quota data is missing, incomplete or dated in the future |
| `probe_timeout` | A check took too long |
| `probe_failed` | A check failed or returned unexpected data |

Execution needs quota data under 10 minutes old, while recommendations only
warn after 60 minutes. A provider can therefore rank first but be blocked. To
change the execution limit, set this in the file named by `AGENT_LAB_CONFIG`,
then restart the MCP server and dashboard:

```toml
[freshness]
execution_max_age_minutes = 30
```

The maximum is 60. A higher value accepts older readings, so a run is more
likely to start after the quota has been used up elsewhere.

Agent Lab cannot refresh Claude's reading itself. `t3 usage limits` only returns
cached data and, according to the
[T3 Code usage docs](https://t3.codes/docs/usage), never refreshes providers.
Check **Usage > Limits** in T3 Code and retry once the reading is newer. Codex is
read live from its CLI, so it does not depend on the T3 cache.

## Phone approvals and supervised mode

Use `request_execution(task_id)` from T3 when in-chat approval forms do not work.
The tool creates a persistent request for a specific pending task, provider,
attempt and timeout. It does not grant approval. You can close T3 and return later.
The Mac needs to stay awake and connected to serve the inbox and run jobs.
Use the same database and trusted CLI paths for the MCP server and dashboard.

### Start on the Mac

For local review, run `uv run agent-lab dashboard` in a private Terminal window
and open http://127.0.0.1:8787 there. For your phone, use this alternative.
Check `tailscale serve status` first. Keep T3 on port 443 and pick an unused
HTTPS port for Agent Lab. Only use Serve on your private tailnet, never Funnel.

```bash
tailscale serve --bg --https=8443 http://127.0.0.1:8787
# Replace the example with the exact HTTPS origin printed above, no trailing slash
uv run agent-lab dashboard --origin https://machine.example.ts.net:8443
```

Open that HTTPS origin in Safari with Tailscale connected. Paste the dashboard
key from the Mac directly into the page. Never send it through chat, a URL,
a screenshot or a shared terminal. Startup generates a fresh random bearer key.
It stays in the browser tab's session storage until locked or closed. Restart
the dashboard to invalidate all keys. Approvals stay in the SQLite database.
To stop sharing, press Ctrl+C and run `tailscale serve --https=8443 off`.
Serve persists across reboots. Remove this route when retiring the dashboard.

### Request and decide

1. Restart T3's agent session after updating. Confirm `request_execution` is listed.
2. Try “Use Agent Lab to create a task called Explain cache eviction. Call
   request_execution for that new ID once. Stop and tell me the request ID.”
3. Open the dashboard. Check the complete task and destination. Approve once
   to send its description to the provider, or reject to cancel the task.
   The inbox updates every five seconds. Use `get_task` in T3 for the stored result.
4. Requests expire after 24 hours. Approval is single-use for up to two minutes
   including routing checks. A change in provider or task invalidates that decision.
   If blocked or expired, verify the task is pending and request again.
   A crash during processing can strand a processing record. Verify the child
   stopped and inspect its result before manual recovery. Never blindly replay it.

The separate `execute_task` tool still uses an interactive form. If the client
cancels it, nothing runs. Do not use `task next` to preview or request work.
No approval endpoint or key is provided through MCP.

### Optional automatic allowance

Default is zero. Append `--auto-limit 3` when starting the dashboard to
preauthorize up to three short text requests per UTC day (maximum 20).
This applies to **all clients sharing this queue**, only for new
`request_execution` submissions after startup, never bare queued tasks.
The count persists across restarts and includes blocked automatic attempts.
Each request must be under two minutes old, on its first attempt, with a timeout
of at most 120s. Single-line questions starting with Explain, Compare, Define,
Describe, Research, What is or How does must also pass a conservative text filter.
Other requests need manual approval. This heuristic cannot recognize all
sensitive data. Leave the limit at zero for confidential work. A task count
does not enforce a dollar or token limit. Check subscription billing settings.

Both paths retain the restricted text executor. No repository writes, shell
access, deployment or purchase capability is added by the dashboard. The
filter never grants more tools. Requests and history contain plaintext task
descriptions. The dashboard binds to IPv4 loopback and checks the configured
host, Origin and bearer token. Limit tailnet access to trusted devices.
This is a separate approval path from MCP, not protection against another
process with access to the same OS account, browser session, code or SQLite file.
Keep T3 in supervised mode and never grant an untrusted agent shell access to
this service or its database.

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

The MCP server provides `get_usage`, `get_provider_health`, `recommend_agent`, `create_task`,
`list_tasks`, `get_task`, `cancel_task`, `retry_task`, `preview_next_task`, `execute_task`,
`test_approval`, `request_execution`, `get_evaluation` and `get_ai_review`.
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
| Evaluation (`agent_lab.evaluation`) | Check completed repository edits in containers | Implemented |
| AI review (`agent_lab.ai_review`) | Have a different provider review completed edits | Implemented |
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

Before opening a pull request, run the same checks as CI:

```bash
uv sync --locked
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pytest
```

[GitHub Actions](.github/workflows/ci.yml) runs these on pull requests and
pushes to `main`. Tests replace provider CLIs with mocks, so neither CI nor local
runs need Claude, Codex, T3 or any credentials. If you change dependencies, run
`uv lock` and commit `uv.lock`, or the checks fail.

A second CI job builds the [evaluation image](#automated-evaluation) and runs
`tests/test_evaluation_docker.py` in real containers. These tests are skipped
locally unless `AGENT_LAB_EVAL_IMAGE` is set to the image ID.

## Repository tasks

Restart the dashboard and T3 after upgrading. Register only trusted local Git
projects. Start with one file in a personal repository, for example from the
Agent Lab checkout.

```sh
uv run agent-lab repo add agent-lab . \
  --allow README.md --allow src --allow tests --write README.md
uv run agent-lab repo list
```

This lets tasks read all three paths but edit only `README.md`. Both options
accept files or directories and can be repeated. `--read` is another name for
`--allow`. Each `--write` path must be within an `--allow` path. Omit `--write`
for read-only access, or use `--edit` instead to make every allowed path editable.

To change permissions, run `uv run agent-lab repo remove agent-lab` and add the
repository again. Existing registrations keep their current access. Removing one
invalidates its open requests and any finished edits without a branch.
Check file contents for secrets first. Filename filters cannot detect all
sensitive data. Requests, results and patches are stored locally in plaintext.

1. Use `list_repositories` and `create_task` in T3.
2. Call `request_repository_task` with the task ID, repository alias and
   [read and write scopes](#read-and-write-scopes). Save the request ID.
3. Check the provider, commit and the **Can read** and **Can change** lists on
   the dashboard. Every repository request requires manual approval, even with a
   daily allowance. Only selected committed text files go into the provider
   prompt. Local staged and unstaged content stays out of the prompt.
4. Read the answer with `get_task`. For edits, open **View changes** or use
   `get_repository_review` with the request ID. Agent Lab applies exact
   replacements in a temporary detached worktree, checks the diff and parses
   changed Python, JSON and TOML files. The temporary checkout is discarded.
5. To keep a successful edit, run `uv run agent-lab repo branch REQUEST_ID`
   in Terminal. Review the patch again and type `BRANCH` to create a local
   `agent-lab/REQUEST_ID` branch. Your current checkout and index stay in place.
   Push and open a PR separately if desired. If HEAD or registration changes,
   request a fresh review.

### Read and write scopes

```text
read_paths=["README.md", "src/", "tests/"]
write_paths=["README.md"]
```

- `read_paths` takes up to 12 files or directories. Directories include their
  tracked text files, leaving out symlinks, hidden files, unsupported types and
  sensitive-looking names. The total limit is 100 files and 300,000 bytes.
  All of it is sent to the provider, so larger scopes use more quota.
- `write_paths` takes up to 12 individual files, including new ones. Each must
  be covered by `read_paths` and by the repository's write permissions. Omit it
  for a read-only task.

An edit to any other file fails the whole task, and no patch is saved. Agent Lab
checks the write scope when you submit, before the run, when applying edits and
again before creating a branch.

The older form, `files=["README.md"]` with `mode="read"` or `mode="edit"`, still
works. It gives every listed file the same access, up to 12 files and 96,000 bytes.

### Project tests

Project tests are optional. To run pytest on edits, register with
`--image sha256:...` using the full ID of a trusted local Docker image
containing Python, pytest and all project dependencies. The container sees the
entire committed project with edits, excluding Git metadata, mounted read-only.
It has no network and shares the task deadline. Failed or unavailable configured
tests block branch creation. Without an image, only static checks run.

## Automated evaluation

Agent Lab can run tests, linting, formatting and type checks on completed
repository edits. Checks run in Docker containers against a copy of the base
commit with the stored patch applied, never in your checkout.

### Set up Agent Lab's own profile

The built-in `agent-lab` profile runs the same commands as CI. Start Docker,
register the repository with [repo add](#repository-tasks), then run:

```bash
docker build -f docker/evaluation.Dockerfile -t agent-lab-evaluation .
uv run agent-lab eval configure agent-lab --profile agent-lab \
  --image "$(docker image inspect --format '{{.Id}}' agent-lab-evaluation)"
```

Restart the dashboard. It then evaluates each edit you approve once the edit
completes. Rebuild the image and configure it again when `uv.lock` changes.
Configure it again too if you remove and re-add the repository.

```bash
uv run agent-lab eval run REQUEST_ID          # Run the checks now
uv run agent-lab eval show REQUEST_ID --json  # Read the latest result
uv run agent-lab eval disable agent-lab       # Stop evaluating edits
```

`run` and `show` exit with status 0 only if the evaluation passed. Results also
appear on the dashboard, in the `repo branch` prompt and through the read-only
`get_evaluation` MCP tool. Edits finished before the dashboard started, or while
it was stopped, need `eval run`. A patch can only be evaluated while the
repository is still at its base commit.

### Results

| Overall status | Meaning |
| --- | --- |
| `passed` | Every required check passed |
| `failed` | A required check failed |
| `timed_out` | A required check ran out of time, and none failed |
| `incomplete` | A required check was skipped or unavailable |
| `stale` | The patch, base commit, repository, profile or image has changed |
| `running` | The evaluation has not finished |
| `interrupted` | The evaluation stopped before it had a result |
| `not_evaluated` | A profile is configured, but no evaluation has run |
| `not_configured` | The repository has no profile, so the patch is unevaluated |

Each check is `passed`, `failed`, `skipped`, `unavailable` or `timed_out`, with
its exit code, duration and the end of its output. Optional checks are reported
but do not affect the overall status. Each result stores the task and request
IDs, base commit, image, and SHA-256 hashes of the patch and profile.

### Branch creation

Once a repository has a profile, `repo branch` needs a current `passed` result
for that exact patch. It checks the patch, result, profile, image, base commit
and write scope again immediately before creating the branch. You still review
the patch and type `BRANCH`.

| Status | What to do |
| --- | --- |
| `failed`, `timed_out`, `incomplete` | Fix and request a new edit, run it again, or override |
| `stale`, `interrupted`, `not_evaluated` | Run `eval run REQUEST_ID`. These cannot be overridden |
| `running` | Wait. Only one evaluation per request can run at a time |
| `not_configured` | Allowed, but shown as `UNEVALUATED` |

To accept a result that did not pass, run this yourself in a terminal:

```bash
uv run agent-lab repo branch REQUEST_ID --override
uv run agent-lab repo audit REQUEST_ID
```

The override shows the results, asks for a reason and makes you type a phrase
tied to the patch. Every branch decision is saved with its evaluation, user,
time, and any override reason. `repo audit` lists them. There is no override in
MCP or the dashboard.

This protects against mistakes and MCP clients, not against an agent with shell
access to your account, which could imitate a terminal, edit the database or use
Git directly. Do not give agents shell access outside a sandbox.

### Your own profiles

Pass a TOML file with `--file` instead of `--profile`:

```toml
name = "my-project"
timeout = 600                # Seconds for the whole evaluation, up to 1800
required = ["tests", "lint"] # tests, lint, format or types

[[checks]]
name = "Unit tests"
kind = "tests"
command = ["pytest", "-q"]
timeout = 300                # Up to 900

[[checks]]
name = "Lint"
kind = "lint"
command = ["ruff", "check", "."]
timeout = 60
```

| Kind | Allowed commands, optionally after `uv run` |
| --- | --- |
| `tests` | `pytest`, `python -m pytest`, `python -m unittest` |
| `lint` | `ruff check` |
| `format` | `ruff format --check`, `black --check` |
| `types` | `mypy`, `pyright` |

Commands run without a shell. Absolute paths, `..` and options that skip or
weaken a check, such as `--exit-zero`, are refused. The image must contain the
tools and dependencies, as containers have no network. The project is read-only,
so tests must write to `/tmp`. Set `executable_tmp = true` if tests run programs
from it.

### Security and limits

- Only the `eval` command configures profiles. The profile is stored outside the
  repository, and MCP clients cannot change it or start an evaluation.
- Each check gets a new container with no network, a read-only filesystem, no
  capabilities, an unprivileged user, 1 GB of memory, one CPU and 128 processes.
  Only the patched copy is mounted. Host environment variables and Docker proxy
  settings are not passed in, and the image must match its configured ID exactly.
  Containers share the host's Docker kernel, so they are not a perfect boundary.
- A check that prints over 5 MB is stopped. Only the last 2,000 characters are kept.
  Treat that text as untrusted.
- **A pass is evidence, not proof.** Edited code runs inside the test process and
  could fake a passing result. Results list changed tests and check settings, which
  can also weaken a check. Always review the patch.
- If Agent Lab is killed during a check, its container can keep running until the
  next evaluation removes it.
- Evaluation never approves, retries, branches or merges.

## Independent AI review

A provider that did not write a patch can review it before you create a branch.
The review is advice. It does not replace evaluation, your own review or typing
`BRANCH`, and it cannot block a branch either.

```bash
uv run agent-lab review run REQUEST_ID          # Send the patch for review
uv run agent-lab review show REQUEST_ID --json  # Read the latest result
```

`review run` needs a completed edit, still at its base commit. If the repository
has an evaluation profile, run the evaluation first. A failed evaluation can still
be reviewed, and the reviewer sees the results.

Your original approval only covered the provider that wrote the patch. So
`review run` shows which provider will review it, the files it will share and
their size, and asks you to type `REVIEW`. It uses that provider's subscription
quota. Both commands exit with status 0 only for a current approval. The result
also appears in the `repo branch` prompt and the read-only `get_ai_review` MCP
tool. MCP clients cannot start a review.

### How a review works

1. Agent Lab checks quota and health as it does for
   [execution](#provider-verification), leaves out the provider that wrote the
   patch and picks the best of the rest. If none is available, it explains why and
   sends nothing.
2. The reviewer gets the task, the diff, the approved files at the base commit and
   the evaluation results. It does not get the author's summary of the change.
3. It runs with the same restrictions as other tasks: text only, without tools or
   access to your checkout.
4. Its answer must match a strict format: a verdict, a summary, and findings with a
   severity, file, explanation and suggested fix. Anything else is `invalid`.

| Status | Meaning |
| --- | --- |
| `completed` | The verdict is `approve`, `request_changes` or `inconclusive` |
| `timed_out`, `failed`, `invalid`, `interrupted` | There is no verdict. Run it again |
| `stale` | The patch or base commit changed, or the repository was removed |
| `running`, `not_reviewed` | There is no result yet |

Only `approved: true` is an approval. An approval that lists a `critical` or `high`
finding is recorded as `request_changes`. Each result stores the request ID, base
commit, patch SHA-256, both providers and the evaluation the reviewer saw. The
newest review counts, even if it failed after an earlier approval.

### Limits

- Only Claude and Codex can run, so if one is out of quota, the other's patches
  cannot be reviewed until it resets.
- Repository text is marked as untrusted data, but it could still mislead the
  reviewer. Restricted execution limits the harm to a wrong review.
- The reviewer only sees files in the approved scope, and runs nothing itself.
- Agent Lab never revises, retries or merges because of a review.
