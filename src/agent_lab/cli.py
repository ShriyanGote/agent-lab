"""Command-line interface for agent-lab."""

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from . import ai_review, evaluation, repositories
from .models import ProviderQuota
from .recommendation import ConfigError, Recommendation, load_config, recommend
from .t3 import UsageError, collect_usage
from .tasks import TaskNotFoundError, TaskQueue


def _now() -> datetime:
    return datetime.now(UTC)


def _reset(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M") if value else "-"


def _percent(value: float | None) -> str:
    return "-" if value is None else f"{value:g}%"


def _print_table(rows: list[tuple[str, ...]]) -> None:
    widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
    for row in rows:
        print(
            "  ".join(
                cell.ljust(width) for cell, width in zip(row, widths, strict=True)
            ).rstrip()
        )


def _print_usage(quotas: list[ProviderQuota]) -> None:
    rows = [
        (
            "Provider",
            "Plan",
            "Session left",
            "Reset (UTC)",
            "Weekly left",
            "Reset (UTC)",
        )
    ]
    for quota in quotas:
        rows.append(
            (
                quota.provider_name,
                quota.subscription_plan,
                _percent(quota.session_remaining_percent),
                _reset(quota.session_resets_at),
                _percent(quota.weekly_remaining_percent),
                _reset(quota.weekly_resets_at),
            )
        )
    _print_table(rows)


def _print_recommendation(result: Recommendation) -> None:
    task_type = result.classification.task_type
    if task_type:
        keywords = ", ".join(result.classification.matched_keywords)
        print(f"Task type: {task_type.label} (matched: {keywords})")
    else:
        print("Task type: unknown (no keywords matched, ranking by quota only)")
    print(f"Recommended: {result.recommended or 'none'}")

    if result.ranked:
        print()
        rows = [("Rank", "Provider", "Plan", "Score", "Session left", "Weekly left")]
        for item in result.ranked:
            session, weekly = item.metrics["session"], item.metrics["weekly"]
            rows.append(
                (
                    str(item.rank),
                    item.provider,
                    item.quota.subscription_plan,
                    f"{item.score:.1f}",
                    _percent(session and session.value),
                    _percent(weekly and weekly.value),
                )
            )
        _print_table(rows)
    for item in result.ranked:
        print(f"\n{item.rank}. {item.provider}")
        for line in item.explanation:
            print(f"   - {line}")
    if result.excluded:
        print("\nExcluded")
        for item in result.excluded:
            print(f"   - {item.provider} ({item.reason}): {item.explanation}")


def _recommend(task: str, timeout: float, config_path: Path | None) -> Recommendation:
    config = load_config(config_path)
    return recommend(task, collect_usage(timeout), config, _now())


def _print_task_list(items: list[dict]) -> None:
    if not items:
        print("No tasks.")
        return
    print("ID  Priority  Status     Description")
    for item in items:
        print(
            f"{item['id']}  {item['priority']:<8}  "
            f"{item['status']:<9}  {item['description']}"
        )


def _run_task(args: argparse.Namespace) -> int:
    queue = TaskQueue()
    if args.task_command == "add":
        result = queue.add(args.description, args.priority)
    elif args.task_command == "list":
        result = queue.list(args.status)
    elif args.task_command == "show":
        result = queue.show(args.id)
    elif args.task_command == "cancel":
        result = queue.cancel(args.id)
    elif args.task_command == "retry":
        result = queue.retry(args.id)
    else:
        config = load_config(args.config)
        quotas = collect_usage(args.timeout)

        def select_provider(description: str) -> str:
            recommendation = recommend(description, quotas, config, _now())
            if recommendation.recommended is None:
                raise ValueError(
                    "No provider is currently eligible for this task; "
                    "it remains pending."
                )
            return recommendation.recommended

        result = queue.next(select_provider)

    if args.as_json:
        print(json.dumps(result, indent=2))
    elif isinstance(result, list):
        _print_task_list(result)
    elif result is None:
        print("No pending tasks.")
    else:
        for key, value in result.items():
            print(f"{key}: {value if value is not None else '-'}")
    return 0


def _task_description(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("task description must not be blank")
    return value.strip()


def main(argv: list[str] | None = None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--timeout", type=float, default=15, help="Seconds to wait for T3"
    )
    parser = argparse.ArgumentParser(prog="agent-lab")
    commands = parser.add_subparsers(dest="command", required=True)
    repositories.configure(commands)
    evaluation.configure(commands)
    ai_review.configure(commands)
    commands.add_parser("usage", parents=[common], help="Show remaining quotas")
    commands.add_parser("mcp", help="Run the local MCP server over stdio")
    recommendation = commands.add_parser(
        "recommend", parents=[common], help="Rank providers for a task"
    )
    recommendation.add_argument("task", type=_task_description, help="Task description")
    recommendation.add_argument("--json", action="store_true", dest="as_json")
    recommendation.add_argument("--config", type=Path)

    task = commands.add_parser("task", help="Manage the persistent task queue")
    task_commands = task.add_subparsers(dest="task_command", required=True)
    add = task_commands.add_parser("add")
    add.add_argument("description")
    add.add_argument("--priority", type=int, default=0)
    listing = task_commands.add_parser("list")
    listing.add_argument(
        "--status", choices=("pending", "running", "completed", "failed", "cancelled")
    )
    for command in (
        add,
        listing,
        task_commands.add_parser("show"),
        task_commands.add_parser("cancel"),
        task_commands.add_parser("retry"),
    ):
        command.add_argument("--json", action="store_true", dest="as_json")
    for name in ("show", "cancel", "retry"):
        task_commands.choices[name].add_argument("id")
    next_task = task_commands.add_parser("next")
    next_task.add_argument("--timeout", type=float, default=15)
    next_task.add_argument("--config", type=Path)
    next_task.add_argument("--json", action="store_true", dest="as_json")

    dashboard = commands.add_parser("dashboard", help="Serve the local approval inbox")
    dashboard.add_argument("--origin", default="http://127.0.0.1:8787")
    dashboard.add_argument(
        "--auto-limit",
        type=int,
        default=0,
        help="Opt in to 1-20 short text requests per UTC day (default: manual)",
    )
    execute = commands.add_parser("execute", help="Approve and run one pending task")
    execute.add_argument("id")
    execute.add_argument("--timeout", type=int, default=120)
    args = parser.parse_args(argv)
    try:
        if args.command == "repo":
            repositories.run_cli(args)
            return 0
        if args.command == "eval":
            return evaluation.run_cli(args)
        if args.command == "review":
            return ai_review.run_cli(args)
        if args.command == "dashboard":
            from .dashboard import serve

            serve(args.origin, args.auto_limit)
            return 0
        if args.command == "execute":
            from .execution import propose, run_approved

            if not sys.stdin.isatty() or not sys.stdout.isatty():
                raise ValueError("Execution requires an interactive terminal.")
            queue = TaskQueue()
            proposal = propose(queue, args.id, args.timeout)
            print(proposal.message())
            if input("Type RUN to approve: ") != "RUN":
                print("Declined. Task remains pending.")
                return 1
            task = run_approved(queue, proposal)
            print(json.dumps(task, indent=2))
            return 0 if task["status"] == "completed" else 1
        if args.command == "recommend":
            result = _recommend(args.task, args.timeout, args.config)
            if args.as_json:
                print(result.model_dump_json(indent=2))
            else:
                _print_recommendation(result)
            if result.recommended is None:
                print("agent-lab: No provider is currently eligible.", file=sys.stderr)
                return 1
            return 0
        if args.command == "usage":
            _print_usage(collect_usage(args.timeout))
            return 0
        if args.command == "mcp":
            from .mcp_server import run_stdio

            run_stdio()
            return 0
        return _run_task(args)
    except (
        TimeoutError,
        ConfigError,
        UsageError,
        TaskNotFoundError,
        ValueError,
    ) as error:
        print(f"agent-lab: {error}", file=sys.stderr)
        return 1
