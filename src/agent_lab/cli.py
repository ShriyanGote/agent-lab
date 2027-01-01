"""Command-line interface for agent-lab."""

import argparse
import json
import sys
from datetime import datetime

from .recommendation import recommend_provider
from .t3 import UsageError, collect_usage
from .tasks import TaskNotFoundError, TaskQueue


def _reset(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M") if value else "-"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent-lab")
    commands = parser.add_subparsers(dest="command", required=True)
    usage = commands.add_parser("usage")
    usage.add_argument(
        "--timeout", type=float, default=15, help="Seconds to wait for T3"
    )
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
    next_task.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    if args is not None and getattr(args, "command", None) == "task":
        queue = TaskQueue()
        try:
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
                provider = recommend_provider(collect_usage(args.timeout))
                result = queue.next(provider)
            if args.as_json:
                print(json.dumps(result, indent=2))
            elif isinstance(result, list):
                if not result:
                    print("No tasks.")
                else:
                    print("ID  Priority  Status     Description")
                    for item in result:
                        print(
                            f"{item['id']}  {item['priority']:<8}  "
                            f"{item['status']:<9}  {item['description']}"
                        )
            elif result is None:
                print("No pending tasks.")
            else:
                for key, value in result.items():
                    print(f"{key}: {value if value is not None else '-'}")
            return 0
        except (TaskNotFoundError, ValueError, UsageError) as error:
            print(f"agent-lab: {error}", file=sys.stderr)
            return 1

    try:
        quotas = collect_usage(args.timeout)
    except UsageError as error:
        print(f"agent-lab: {error}", file=sys.stderr)
        return 1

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
        session = quota.session_remaining_percent
        rows.append(
            (
                quota.provider_name,
                quota.subscription_plan,
                "-" if session is None else f"{session:g}%",
                _reset(quota.session_resets_at),
                f"{quota.weekly_remaining_percent:g}%",
                _reset(quota.weekly_resets_at),
            )
        )
    widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
    for row in rows:
        print(
            "  ".join(
                cell.ljust(width) for cell, width in zip(row, widths, strict=True)
            ).rstrip()
        )
    return 0
