"""Read cached subscription quotas from T3 Code."""

import math
import subprocess

from pydantic import BaseModel, Field, ValidationError

from .models import ProviderQuota
from .models.quota import Percentage, UtcDatetime

PROVIDERS = {
    "claude": "Claude",
    "claudeAgent": "Claude",
    "codex": "Codex",
    "antigravity": "Antigravity",
}


class UsageError(Exception):
    """A user-facing failure that does not expose T3 account details."""


class _Window(BaseModel):
    kind: str
    remaining: Percentage = Field(alias="remainingPercent", strict=True)
    reset: UtcDatetime | None = Field(None, alias="resetsAt")
    model_ids: list[str] = Field(default_factory=list, alias="modelIds")


class _Limits(BaseModel):
    checked_at: UtcDatetime | None = Field(None, alias="checkedAt")
    windows: list[_Window]

    def select(self, kind: str) -> _Window | None:
        # Prefer account-wide limits. For multiple pools report the tightest one.
        return min(
            (window for window in self.windows if window.kind == kind),
            key=lambda window: (bool(window.model_ids), window.remaining),
            default=None,
        )


class _Report(BaseModel):
    accounts: list[dict]


def parse_usage(output: str) -> list[ProviderQuota]:
    quotas = []
    try:
        report = _Report.model_validate_json(output)
        for account in report.accounts:
            driver = account.get("driver")
            if not isinstance(driver, str):
                raise UsageError("Invalid T3 account driver.")
            if driver not in PROVIDERS:
                continue
            if account.get("limits") is None:
                continue  # Signed in, but no usage data is available.
            limits = _Limits.model_validate(account.get("limits"))
            weekly = limits.select("weekly")
            if weekly is None:
                continue
            session = limits.select("session")
            quotas.append(
                ProviderQuota(
                    provider_name=PROVIDERS[driver],
                    subscription_plan=account.get("plan") or "Unknown",
                    session_remaining_percent=session.remaining if session else None,
                    session_resets_at=session.reset if session else None,
                    weekly_remaining_percent=weekly.remaining,
                    weekly_resets_at=weekly.reset,
                    checked_at=limits.checked_at,
                )
            )
    except ValidationError as error:
        raise UsageError("Invalid JSON or unexpected T3 usage data.") from error
    if not quotas:
        raise UsageError(
            "No supported weekly limits found. Check T3 sign-in and usage access."
        )
    return quotas


def collect_usage(timeout: float = 15) -> list[ProviderQuota]:
    if not math.isfinite(timeout) or timeout <= 0:
        raise UsageError("Timeout must be a positive finite number.")
    try:
        result = subprocess.run(
            ["t3", "usage", "limits"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=True,
        )
    except FileNotFoundError as error:
        raise UsageError("Install T3 Code and ensure t3 is on PATH.") from error
    except subprocess.TimeoutExpired as error:
        raise UsageError(f"T3 timed out after {timeout:g} seconds.") from error
    except subprocess.CalledProcessError as error:
        detail = f"{error.stderr} {error.stdout}".lower()
        if any(
            word in detail
            for word in (
                "auth",
                "login",
                "log in",
                "sign in",
                "401",
                "403",
                "forbidden",
            )
        ):
            raise UsageError("T3 authentication failed. Sign in again.") from error
        raise UsageError(
            f"T3 exited with status {error.returncode}. Check the local server."
        ) from error
    except (OSError, UnicodeError) as error:
        raise UsageError("Could not run t3 or read its output.") from error
    return parse_usage(result.stdout)
