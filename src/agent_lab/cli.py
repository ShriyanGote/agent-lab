"""Command-line interface for agent-lab."""

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

from .models import ProviderQuota
from .recommendation import ConfigError, Recommendation, load_config, recommend
from .t3 import UsageError, collect_usage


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


def _recommend(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    result = recommend(args.task, collect_usage(args.timeout), config, _now())
    if args.json:
        print(result.model_dump_json(indent=2))
    else:
        _print_recommendation(result)
    if result.recommended is None:
        print("agent-lab: No provider is currently eligible.", file=sys.stderr)
        return 1
    return 0


def _task(value: str) -> str:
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
    commands.add_parser("usage", parents=[common], help="Show remaining quotas")
    command = commands.add_parser(
        "recommend", parents=[common], help="Rank providers for a task"
    )
    command.add_argument("task", type=_task, help="Task description")
    command.add_argument("--json", action="store_true", help="Print JSON")
    command.add_argument(
        "--config", type=Path, help="TOML file overriding the default settings"
    )
    args = parser.parse_args(argv)
    try:
        if args.command == "recommend":
            return _recommend(args)
        _print_usage(collect_usage(args.timeout))
    except (ConfigError, UsageError) as error:
        print(f"agent-lab: {error}", file=sys.stderr)
        return 1
    return 0
