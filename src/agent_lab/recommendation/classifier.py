"""Keyword-based task classification."""

import re

from pydantic import BaseModel, ConfigDict

from .config import RecommendationConfig, TaskType


class Classification(BaseModel):
    """The chosen task type and why. No type means no keyword matched."""

    model_config = ConfigDict(frozen=True)

    task_type: TaskType | None
    matched_keywords: list[str]


def _contains(text: str, keyword: str) -> bool:
    phrase = r"\s+".join(map(re.escape, keyword.split()))
    return re.search(rf"(?<!\w){phrase}(?!\w)", text, re.IGNORECASE) is not None


def classify(description: str, config: RecommendationConfig) -> Classification:
    """Pick the type with the most matches, breaking ties by configured priority."""
    matches = {
        task: [
            keyword
            # Ignore repeated keywords so duplicates cannot inflate the count.
            for keyword in dict.fromkeys(map(str.lower, config.keywords[task]))
            if _contains(description, keyword)
        ]
        for task in config.task_priority
    }
    best = max(matches, key=lambda task: len(matches[task]))
    if not matches[best]:
        return Classification(task_type=None, matched_keywords=[])
    return Classification(task_type=best, matched_keywords=matches[best])
