"""Deterministic, quota-aware agent recommendations.

This package only ranks providers. It never runs, contacts or switches agents.
"""

from .classifier import Classification, classify
from .config import ConfigError, RecommendationConfig, TaskType, load_config
from .engine import Recommendation, recommend

__all__ = [
    "Classification",
    "ConfigError",
    "Recommendation",
    "RecommendationConfig",
    "TaskType",
    "classify",
    "load_config",
    "recommend",
]
