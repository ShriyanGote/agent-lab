"""Load and validate recommendation settings from TOML."""

import os
import tomllib
from enum import StrEnum
from importlib.resources import files
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ..models.quota import NonEmptyStr

ProviderKey = Literal["claude", "codex", "antigravity"]
Weight = Annotated[float, Field(ge=0, allow_inf_nan=False, strict=True)]
Positive = Annotated[float, Field(gt=0, allow_inf_nan=False, strict=True)]
Suitability = Annotated[float, Field(ge=0, le=100, allow_inf_nan=False, strict=True)]


class ConfigError(Exception):
    """A user-facing configuration problem."""


class TaskType(StrEnum):
    ARCHITECTURE = "architecture"
    IMPLEMENTATION = "implementation"
    DEBUGGING = "debugging"
    RESEARCH = "research"
    TESTING = "testing"
    CODE_REVIEW = "code_review"
    DOCUMENTATION = "documentation"

    @property
    def label(self) -> str:
        return self.value.replace("_", " ")


class _Settings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Weights(_Settings):
    suitability: Weight
    session: Weight
    weekly: Weight
    reset: Weight

    @model_validator(mode="after")
    def _not_all_zero(self) -> Self:
        if not any(self.model_dump().values()):
            raise ValueError("at least one weight must be positive")
        return self


class Freshness(_Settings):
    max_age_minutes: Positive
    # Capped so that hours-old quota data can never authorize a run.
    execution_max_age_minutes: Annotated[Positive, Field(le=60)]
    stale_policy: Literal["warn", "exclude"]


class Windows(_Settings):
    session_hours: Positive
    weekly_hours: Positive


class RecommendationConfig(_Settings):
    task_priority: list[TaskType]
    weights: Weights
    freshness: Freshness
    windows: Windows
    keywords: dict[TaskType, list[NonEmptyStr]]
    providers: dict[ProviderKey, dict[TaskType, Suitability]]

    @model_validator(mode="after")
    def _covers_every_task(self) -> Self:
        if sorted(self.task_priority) != sorted(TaskType):
            raise ValueError("task_priority must list every task type exactly once")
        tables = {"keywords": self.keywords} | {
            f"providers.{name}": table for name, table in self.providers.items()
        }
        for name, table in tables.items():
            if missing := [task.value for task in TaskType if task not in table]:
                raise ValueError(f"{name} is missing {', '.join(missing)}")
        return self


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            value = _merge(merged[key], value)
        merged[key] = value
    return merged


def load_config(path: Path | None = None) -> RecommendationConfig:
    """Return the packaged defaults, overlaid with a TOML file.

    Without a path, the file named by AGENT_LAB_CONFIG is used if it is set.
    """
    if path is None and (configured := os.environ.get("AGENT_LAB_CONFIG")):
        path = Path(configured).expanduser()
    defaults = files(__package__).joinpath("default_config.toml")
    data = tomllib.loads(defaults.read_text(encoding="utf-8"))
    if path is not None:
        try:
            data = _merge(data, tomllib.loads(path.read_text(encoding="utf-8")))
        except OSError as error:
            raise ConfigError(
                f"Could not read config {path}: {error.strerror}."
            ) from error
        except ValueError as error:  # Invalid TOML or UTF-8
            raise ConfigError(f"Invalid TOML in {path}: {error}") from error
    try:
        return RecommendationConfig.model_validate(data)
    except ValidationError as error:
        details = "; ".join(
            ": ".join(filter(None, (".".join(map(str, e["loc"])), e["msg"])))
            for e in error.errors()
        )
        raise ConfigError(f"Invalid config {path or 'defaults'}: {details}") from error
