"""Command-line interface for agent-lab."""

import argparse
import sys
from datetime import datetime

from .t3 import UsageError, collect_usage


def _reset(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M") if value else "-"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent-lab")
    usage = parser.add_subparsers(required=True).add_parser("usage")
    usage.add_argument(
        "--timeout", type=float, default=15, help="Seconds to wait for T3"
    )
    args = parser.parse_args(argv)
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
